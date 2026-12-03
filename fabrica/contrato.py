"""Contrato com a API de verdade: uma chamada mínima por fornecedor, pelo mesmo caminho do orquestrador.

As respostas de teste em `tests/respostas/` foram montadas a partir da documentação. Este contrato confere que
a API ainda responde no formato que elas supõem: contagem, streaming, saída estruturada, uso e custo. Roda só
à mão (workflow `contrato`), com a chave no ambiente. Os tetos são fixos e pequenos (US$ 0,01), e a chamada
custa menos de US$ 0,001. O livro de custo do contrato fica numa pasta temporária, não no repositório de estado.
"""
from __future__ import annotations

import os
import sys
import tempfile
import traceback
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from . import chamada, roteamento
from .anthropic import ClienteAnthropic, ErroFornecedor
from .custo import ErroCusto, Livro, TetoAtingido, Tetos
from .estado import ArmazemPasta
from .transporte import RedirecionamentoRecusado, Transporte

TETO_USD = Decimal("0.01")
# O que reprova o contrato (código 1): a API respondeu de um jeito que as respostas de teste não supõem.
FALHAS_DO_CONTRATO = (ErroFornecedor, chamada.ErroTransitorio, chamada.Recusa, chamada.SaidaTruncada,
                      ErroCusto, TetoAtingido, RedirecionamentoRecusado)


# Erros que só existem se a API respondeu. ErroTransitorio conta quando não é a rede.
_RESPOSTAS_DE_ERRO = (chamada.Recusa, chamada.SaidaTruncada, ErroFornecedor, RedirecionamentoRecusado)


class _Observado:
    """O cliente da API, anotando se ela respondeu: devolveu uma resposta (que depois pode sair do schema), recusou,
    cortou ou deu erro que não é de rede (529, 500, overloaded no stream). É o que separa "a API respondeu errado"
    (1) de "nada foi conferido" (2), com ou sem a contagem de uso, que o livro não tem quando ela falta."""

    def __init__(self, interno: ClienteAnthropic):
        self.interno = interno
        self.api_respondeu = False

    def _anotar(self, erro: Exception) -> None:
        if isinstance(erro, _RESPOSTAS_DE_ERRO) or (
                isinstance(erro, chamada.ErroTransitorio) and not str(erro).startswith("rede:")):
            self.api_respondeu = True

    def atende(self, modelo):
        return self.interno.atende(modelo)

    def contar(self, modelo, pedido):
        try:
            return self.interno.contar(modelo, pedido)
        except Exception as e:
            self._anotar(e)
            raise

    def chamar(self, modelo, pedido, max_saida):
        try:
            resposta = self.interno.chamar(modelo, pedido, max_saida)
        except Exception as e:
            self._anotar(e)
            raise
        self.api_respondeu = True
        return resposta


def _conferiu(falha: Exception, api_respondeu: bool) -> bool:
    """A falha diz algo da API? `PrecisaHumano` diz quando a API respondeu no caminho (saídas fora do schema,
    recusas, 529, overloaded); sem isso (preço vencido, rede, contagem boa e rede caída), não diz."""
    if isinstance(falha, chamada.PrecisaHumano):
        return api_respondeu
    if not isinstance(falha, FALHAS_DO_CONTRATO):
        return False
    return not (isinstance(falha, chamada.ErroTransitorio) and str(falha).startswith("rede:"))
SCHEMA = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}


def anthropic(ambiente: Mapping[str, str] | None = None, transporte: Transporte | None = None) -> int:
    ambiente = os.environ if ambiente is None else ambiente
    rota = roteamento.carregar()
    try:
        cliente = _Observado(ClienteAnthropic.do_ambiente(ambiente, transporte))
    except ErroFornecedor as e:
        print(f"contrato anthropic: não rodou: {e}", file=sys.stderr)
        return 2  # sem chave, nada foi conferido: não é falha do contrato
    pedido = chamada.Pedido(
        tarefa="contrato-anthropic", papel="triagem", sha=ambiente.get("GITHUB_SHA", "local"),
        tokens_entrada=100, max_saida=1024, esforco="low", schema=SCHEMA,
        conteudo=chamada.Prompt("Responda só com o JSON pedido.", 'Responda exatamente {"ok": true}.'))
    with tempfile.TemporaryDirectory() as pasta:
        livro = Livro(ArmazemPasta(Path(pasta)))
        inicio = datetime.now(UTC)
        try:
            r = chamada.chamar(pedido, rota, cliente, livro, Tetos(TETO_USD, TETO_USD, TETO_USD))
        except Exception as e:  # qualquer falha reprova o contrato, com o tipo e o motivo
            falha: Exception | None = e
        else:
            falha = None
        fim = datetime.now(UTC)
        for instante in [inicio] if (inicio.year, inicio.month) == (fim.year, fim.month) else [inicio, fim]:
            mes = livro.mes(instante)
            for reserva in mes.reservas.values():
                liq = mes.liquidacoes.get(reserva.id)
                if liq is None:
                    linha = (f"{reserva.modelo} tentativa {reserva.tentativa}: reserva aberta, "
                             f"máximo US$ {reserva.maximo_usd}")
                else:
                    linha = (f"{reserva.modelo} tentativa {reserva.tentativa}: {liq.resultado}; entrada {liq.entrada}, "
                             f"saída {liq.saida}, cache {liq.cache_leitura}+{liq.cache_escrita}; US$ {liq.custo_usd} "
                             f"(máximo {reserva.maximo_usd}); {liq.duracao_s} s {liq.detalhe}")
                print(linha.rstrip())
    if falha is not None:
        if not _conferiu(falha, cliente.api_respondeu):  # disco, rede, preço vencido, erro inesperado
            if not isinstance(falha, FALHAS_DO_CONTRATO + (chamada.PrecisaHumano, OSError)):
                traceback.print_exception(falha, file=sys.stderr)
            print(f"contrato anthropic: não rodou: {type(falha).__name__}: {falha}", file=sys.stderr)
            return 2
        print(f"contrato anthropic: FALHOU: {type(falha).__name__}: {falha}", file=sys.stderr)
        return 1
    print(f"contrato anthropic: OK com {r.modelo.id}, saída {r.saida}, US$ {r.custo_usd}")
    return 0
