"""Uma chamada de papel, de ponta a ponta: escolha, contagem, teto, nova tentativa, substituto e validação.

O cliente que fala com o fornecedor entra por parâmetro (`Cliente`), e este módulo não abre conexão. Os testes
usam um cliente falso. Regras (ADR 0002):

- Modelo cujo fornecedor não tem cliente é pulado, com o motivo.
- Antes da primeira tentativa em cada modelo, o fornecedor conta a entrada, porque cada um tem o seu
  tokenizador. A contagem decide se a entrada cabe no limite do contexto e entra no custo máximo.
- Antes de cada tentativa, o livro confere o custo máximo da chamada com os tetos e grava a reserva; a chamada
  só sai depois disso. Depois dela, a reserva é liquidada com o custo real. Teto atingido para a tarefa: não se
  troca para um modelo mais barato em silêncio, porque isso trocaria qualidade por orçamento sem ninguém ver.
- Custo desconhecido conta o máximo: quando o pedido pode ter chegado ao fornecedor e o uso não voltou inteiro
  (rede, erro no meio do stream, erro inesperado), a liquidação é pelo máximo, com o resultado `incerto`. Só
  conta zero o erro que o fornecedor respondeu antes de gerar (`incerto=False` ou `sem_cobranca`).
- Reserva aberta da tarefa (uma execução anterior parou entre a chamada e a liquidação) ou tarefa longa demais
  para o teto: `PrecisaHumano`, sem chamar.
- Erro transitório (429, 5xx, sobrecarga, rede) ou recusa: uma nova tentativa, respeitando o retry-after. Na
  segunda falha, ou com retry-after longo demais, o papel passa ao substituto, e a troca vai para o log. O que
  o fornecedor cobrou, mesmo de uma resposta que parou no meio, entra no gasto.
- Saída fora do schema: uma nova tentativa e, depois, o substituto. A saída nunca é consertada aqui.
- Saída truncada no limite de saída para tudo: o `max_saida` do papel está errado, e trocar de modelo
  esconderia isso.
- Qualquer outro erro (chave errada, pedido malformado, limite de gasto do console) para tudo: trocar de
  fornecedor esconderia o defeito.
- Custo real acima do máximo previsto quer dizer que a contagem de entrada estava errada: a chamada para com
  `ErroCusto`, porque o teto deixou de valer.
- Sem candidato que atenda, a tarefa para com `PrecisaHumano`, com o motivo de cada modelo.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol

from . import esquema
from .custo import (ErroCusto, Livro, PrecisaResponsavel, Reserva, TetoAtingido, Tetos, Uso, custo_maximo,
                    custo_real, saida_efetiva)
from .roteamento import ErroRoteamento, Modelo, Roteamento, Tarefa, escolher, excede_contexto, preco_vencido

TENTATIVAS_POR_MODELO = 2


@dataclass(frozen=True)
class Prompt:
    """O que vai para o modelo numa chamada de papel: instrução fixa do papel e o material da tarefa."""

    sistema: str
    usuario: str


@dataclass(frozen=True)
class Pedido:
    tarefa: str
    papel: str
    sha: str
    tokens_entrada: int  # estimativa para a escolha; o teto usa a contagem do fornecedor de cada modelo
    max_saida: int
    conteudo: Any  # o que o cliente envia ao fornecedor (um `Prompt`); este módulo não olha
    schema: dict | None = None  # quando há, a saída precisa casar com ele
    fornecedor_autor: str | None = None
    dado_pessoal_cliente: bool = False
    esforco: str | None = None  # low, medium, high...; sem valor, vale o padrão do modelo


@dataclass(frozen=True)
class Resposta:
    saida: Any
    uso: Uso | None  # None: o fornecedor não informou o uso, e a chamada conta o máximo


class ErroTransitorio(Exception):
    """429, 5xx, sobrecarga ou rede. `retry_after` em segundos, quando o fornecedor informa. `uso` vem quando a
    resposta parou no meio e o fornecedor já tinha contado tokens.

    `incerto` diz que não há como saber o que foi cobrado (rede, stream interrompido), e então a chamada conta o
    máximo. É o padrão: só o cliente que recebeu uma resposta de erro do fornecedor, antes de gerar, passa
    `incerto=False`."""

    def __init__(self, motivo: str, retry_after: float | None = None, uso: Uso | None = None,
                 incerto: bool = True):
        super().__init__(motivo)
        self.retry_after = retry_after
        self.uso = uso
        self.incerto = incerto


class Recusa(Exception):
    """O modelo recusou. A recusa pode ser cobrada, então o uso vem junto quando o fornecedor informa."""

    def __init__(self, motivo: str, uso: Uso | None = None):
        super().__init__(motivo)
        self.uso = uso


class SaidaTruncada(Exception):
    """A saída parou no limite pedido. Foi cobrada, e o uso vem junto (sem uso, conta o máximo)."""

    def __init__(self, motivo: str, uso: Uso | None):
        super().__init__(motivo)
        self.uso = uso


class Cliente(Protocol):
    def atende(self, modelo: Modelo) -> bool: ...

    def contar(self, modelo: Modelo, pedido: Pedido) -> int: ...

    def chamar(self, modelo: Modelo, pedido: Pedido, max_saida: int) -> Resposta: ...


class PrecisaHumano(Exception):
    def __init__(self, papel: str, motivos: list[str]):
        super().__init__(f"{papel}: nenhum modelo atendeu. " + "; ".join(motivos))
        self.motivos = motivos


@dataclass(frozen=True)
class Resultado:
    modelo: Modelo
    saida: Any
    custo_usd: Decimal
    motivos: tuple[str, ...] = ()  # por que os modelos antes deste ficaram de fora; vai para a descrição do PR


def _agora() -> datetime:
    return datetime.now(UTC)


def _em_utc(agora: Callable[[], datetime]) -> datetime:
    """O instante em UTC. O dia do teto e o da validade do preço são dias UTC, qualquer que seja o fuso do
    relógio; relógio sem fuso é erro, porque não há como saber que dia é."""
    instante = agora()
    if instante.tzinfo is None:
        raise ValueError("o relógio do orquestrador precisa ter fuso (datetime com tzinfo)")
    return instante.astimezone(UTC)


@dataclass
class _Contexto:
    pedido: Pedido
    livro: Livro
    agora: Callable[[], datetime]
    relogio: Callable[[], float]
    motivos: list[str] = field(default_factory=list)

    def liquidar(self, modelo: Modelo, reserva: Reserva, resultado: str, inicio: float, uso: Uso | None,
                 incerto: bool = False, detalhe: str = "") -> Decimal:
        """Liquida a reserva com o que o fornecedor cobrou. Incerto: pelo máximo. Acima do máximo: liquida com o
        custo real e para com `ErroCusto`."""
        duracao = round(self.relogio() - inicio, 3)
        conhecido = custo_real(modelo, uso) if uso is not None else Decimal(0)
        if incerto:
            custo = max(reserva.maximo_usd, conhecido)
            detalhe = f"{resultado}: {detalhe}" + (f"; uso parcial {uso}" if uso is not None else "")
            resultado = "incerto"
        else:
            custo = conhecido
        acima = custo > reserva.maximo_usd
        if acima:
            resultado = "acima_do_maximo"
            detalhe = f"máximo previsto US$ {reserva.maximo_usd}; {detalhe}"
        self.livro.liquidar(reserva, em=_em_utc(self.agora), resultado=resultado, custo=custo, uso=uso,
                            duracao_s=duracao, detalhe=detalhe)
        if acima:
            raise ErroCusto(f"{modelo.chave}: custo real US$ {custo} acima do máximo previsto US$ "
                            f"{reserva.maximo_usd}. A contagem de entrada ou o limite de saída estão errados, e o "
                            "teto deixou de valer")
        return custo


def chamar(pedido: Pedido, roteamento: Roteamento, cliente: Cliente, livro: Livro, tetos: Tetos, *,
           agora: Callable[[], datetime] = _agora, dormir: Callable[[float], None] = time.sleep,
           relogio: Callable[[], float] = time.monotonic) -> Resultado:
    papel = roteamento.papel(pedido.papel)
    if papel.agente:
        raise ErroRoteamento(f"{pedido.papel}: papel de agente roda no executor, não por chamada direta")
    escolha = escolher(roteamento, pedido.papel,
                       Tarefa(pedido.tokens_entrada, pedido.fornecedor_autor, pedido.dado_pessoal_cliente,
                              _em_utc(agora).date()))
    ctx = _Contexto(pedido, livro, agora, relogio)
    ctx.motivos.extend(f"{chave}: {motivo}" for chave, motivo in escolha.pulados)

    for modelo in escolha.candidatos:
        if not cliente.atende(modelo):
            ctx.motivos.append(f"{modelo.chave}: sem cliente para o fornecedor {modelo.fornecedor}")
            continue
        max_saida = saida_efetiva(modelo, pedido.max_saida)
        maximo: Decimal | None = None
        motivo = ""
        for tentativa in range(1, TENTATIVAS_POR_MODELO + 1):
            inicio = relogio()
            reserva: Reserva | None = None
            try:
                if maximo is None:
                    tokens = cliente.contar(modelo, pedido)
                    excesso = excede_contexto(roteamento, modelo, tokens)
                    if excesso is not None:
                        motivo = f"{tokens} tokens pela contagem do fornecedor: {excesso}"
                        break
                    maximo = custo_maximo(modelo, tokens, max_saida)
                # A validade é conferida de novo antes de cada tentativa: a meia-noite UTC pode passar durante
                # a contagem ou a espera de um 429.
                instante = _em_utc(agora)
                vencido = preco_vencido(modelo, instante.date())
                if vencido is not None:
                    motivo = vencido
                    break
                reserva = livro.reservar(tetos, em=instante, tarefa=pedido.tarefa, papel=pedido.papel,
                                         fornecedor=modelo.fornecedor, modelo=modelo.chave, tentativa=tentativa,
                                         maximo=maximo, sha=pedido.sha)
                inicio = relogio()
                resposta = cliente.chamar(modelo, pedido, max_saida)
            except PrecisaResponsavel as e:
                raise PrecisaHumano(pedido.papel, [*ctx.motivos, str(e)]) from e
            except TetoAtingido:
                raise
            except ErroTransitorio as e:
                motivo = f"erro transitório: {e}"
                if reserva is not None:
                    ctx.liquidar(modelo, reserva, "transitorio", inicio, e.uso, e.incerto, str(e))
                espera = roteamento.espera_padrao_s
                if e.retry_after is not None:
                    espera = max(Decimal(0), Decimal(str(e.retry_after)))
                if tentativa == TENTATIVAS_POR_MODELO or espera > roteamento.espera_maxima_s:
                    break
                dormir(float(espera))
                continue
            except Recusa as e:
                motivo = f"recusa: {e}"
                if reserva is not None:
                    ctx.liquidar(modelo, reserva, "recusa", inicio, e.uso, e.uso is None, str(e))
                continue
            except SaidaTruncada as e:
                if reserva is not None:
                    ctx.liquidar(modelo, reserva, "truncada", inicio, e.uso, e.uso is None, str(e))
                raise
            except Exception as e:
                if reserva is not None:
                    ctx.liquidar(modelo, reserva, "erro", inicio, getattr(e, "uso", None),
                                 not getattr(e, "sem_cobranca", False), f"{type(e).__name__}: {e}")
                raise

            erros = esquema.validar(resposta.saida, pedido.schema) if pedido.schema is not None else []
            if erros:
                motivo = f"saída fora do schema: {erros[0]}"
                ctx.liquidar(modelo, reserva, "saida_invalida", inicio, resposta.uso, resposta.uso is None,
                             erros[0])
                continue
            custo = ctx.liquidar(modelo, reserva, "ok", inicio, resposta.uso, resposta.uso is None,
                                 "" if resposta.uso is not None else "sem uso informado")
            return Resultado(modelo, resposta.saida, custo, tuple(ctx.motivos))

        ctx.motivos.append(f"{modelo.chave}: {motivo}")

    if escolha.humano_no_fim:
        ctx.motivos.append("a lista do papel termina em humano")
    raise PrecisaHumano(pedido.papel, ctx.motivos)
