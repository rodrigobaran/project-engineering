"""Custo das chamadas: o livro com reserva e os três tetos (ADR 0002, decisões 1 e 6; ADR 0003, decisão 2).

O teto compara o gasto com o **custo máximo possível** da chamada, e não com o custo esperado: entrada contada
mais a saída máxima pedida, no preço da faixa que vale para essa entrada. A consequência prática é que
`max_saida` vira decisão de custo: 128 mil tokens de saída do Fable 5.2 custam US$ 5,12, mais que o teto de
uma tarefa.

O livro guarda um arquivo por mês UTC, `custo/AAAA-MM.jsonl`, só de acréscimo, num `Armazem` com escrita
condicional (`estado.py`). Cada chamada vira duas linhas:

- `reserva`, gravada **antes** da chamada, com o custo máximo. Autorizar e reservar são um passo só: ler o
  arquivo, somar o gasto, conferir os tetos de tarefa, dia e mês e gravar a reserva. Se outro processo gravou
  no meio, o passo recomeça do zero, com a soma de novo.
- `liquidacao`, gravada depois, com o custo real, no arquivo do mês da reserva. Uma por reserva.

Gasto = liquidações + reservas abertas pelo máximo. Quando o pedido pode ter chegado ao fornecedor e o uso não
voltou, a liquidação é pelo máximo, com o resultado `incerto`; o responsável concilia depois com o valor do
console (linha `conciliacao`). Reserva aberta o responsável fecha à mão com uma liquidação `manual`.

O dia e o mês são os da reserva, em UTC. O teto da tarefa lê o mês corrente e o anterior; tarefa que começou
antes do mês anterior para e vai para o responsável. Reserva aberta do mês anterior conta também no mês
corrente, até ser fechada. Linha ilegível no livro é erro, nunca é pulada: sem o livro inteiro, não há como
saber quanto já se gastou.

O que sobra: o custo máximo depende da contagem de entrada do fornecedor, que é estimativa. Quando o custo real
passa do máximo, `chamada.py` registra e para, mas depois da cobrança.
"""
from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from .estado import Armazem, RespostaPerdida, VersaoDesatualizada
from .roteamento import Modelo

MILHAO = Decimal(1_000_000)
SEXTA_CASA = Decimal("0.000001")  # um milionésimo de dólar
VARIAVEL_TAREFA = "ORQ_TETO_TAREFA_USD"
VARIAVEL_DIA = "ORQ_TETO_DIA_USD"
VARIAVEL_MES = "ORQ_TETO_MES_USD"
TETO_MES_PADRAO = Decimal(100)  # decisão do responsável no ADR 0003; a variável pode baixar ou subir
PASTA = "custo"
CORRIDAS = 8  # quantas vezes seguidas o passo recomeça porque outro processo gravou antes
RESULTADOS = frozenset({"ok", "transitorio", "recusa", "saida_invalida", "truncada", "erro", "acima_do_maximo",
                        "incerto", "manual"})


class ErroCusto(ValueError):
    pass


class TetoAtingido(Exception):
    """A chamada não foi feita: o custo máximo dela passaria de um teto."""


class PrecisaResponsavel(Exception):
    """O livro não deixa a tarefa seguir sozinha: reserva aberta dela ou tarefa longa demais para o teto."""


@dataclass(frozen=True)
class Uso:
    entrada: int
    saida: int
    cache_leitura: int = 0
    cache_escrita: int = 0


def _arredondar(valor: Decimal) -> Decimal:
    """Para cima, na sexta casa: o erro de arredondamento nunca joga a favor do gasto."""
    return valor.quantize(SEXTA_CASA, rounding=ROUND_CEILING)


def _preco(modelo: Modelo):
    if modelo.preco is None:
        raise ErroCusto(f"{modelo.chave}: sem preço declarado")
    return modelo.preco


def saida_efetiva(modelo: Modelo, max_saida: int) -> int:
    if max_saida <= 0:
        raise ErroCusto("max_saida precisa ser positivo")
    return min(max_saida, modelo.saida_max) if modelo.saida_max else max_saida


def custo_maximo(modelo: Modelo, tokens_entrada: int, max_saida: int) -> Decimal:
    """O mais que esta chamada pode custar. `tokens_entrada` é um limite superior, contado antes. Cada token de
    entrada conta pelo maior preço que ele pode ter, o de escrita de cache incluído."""
    preco = _preco(modelo)
    entrada, saida, _ = preco.vigente(tokens_entrada)
    taxa = max(entrada, preco.escrita_cache(tokens_entrada))
    return _arredondar((tokens_entrada * taxa + saida_efetiva(modelo, max_saida) * saida) / MILHAO)


def custo_real(modelo: Modelo, uso: Uso) -> Decimal:
    if min(uso.entrada, uso.saida, uso.cache_leitura, uso.cache_escrita) < 0:
        raise ErroCusto(f"{modelo.chave}: uso com contagem negativa: {uso}")
    preco = _preco(modelo)
    total = uso.entrada + uso.cache_leitura + uso.cache_escrita
    entrada, saida, cache = preco.vigente(total)
    escrita = preco.escrita_cache(total)
    return _arredondar((uso.entrada * entrada + uso.cache_leitura * cache + uso.cache_escrita * escrita
                        + uso.saida * saida) / MILHAO)


# --- tetos ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tetos:
    tarefa: Decimal
    dia: Decimal
    mes: Decimal = TETO_MES_PADRAO

    @classmethod
    def do_ambiente(cls, ambiente: Mapping[str, str] | None = None) -> Tetos:
        """Lê os tetos das variáveis de ambiente. Faltando o da tarefa ou o do dia, falha: sem teto, o
        orquestrador não gasta. O do mês, sem variável, é US$ 100."""
        ambiente = os.environ if ambiente is None else ambiente
        valores = []
        for nome in (VARIAVEL_TAREFA, VARIAVEL_DIA, VARIAVEL_MES):
            bruto = ambiente.get(nome, "").strip()
            if not bruto and nome == VARIAVEL_MES:
                valores.append(TETO_MES_PADRAO)
                continue
            if not bruto:
                raise ErroCusto(f"{nome} ausente: sem teto, nenhuma chamada é feita")
            try:
                valor = Decimal(bruto)
            except InvalidOperation as e:
                raise ErroCusto(f"{nome}: {bruto!r} não é número") from e
            if not valor.is_finite() or valor <= 0:
                raise ErroCusto(f"{nome}: precisa ser positivo")
            valores.append(valor)
        return cls(*valores)


# --- linhas do livro -----------------------------------------------------------------------------------


def _utc(instante: datetime) -> datetime:
    if instante.tzinfo is None:
        raise ErroCusto("instante sem fuso: o dia do teto é o dia UTC")
    return instante.astimezone(UTC)


def arquivo_do_mes(instante: datetime) -> str:
    return f"{PASTA}/{_utc(instante):%Y-%m}.jsonl"


def _mes_anterior(instante: datetime) -> datetime:
    i = _utc(instante)
    return datetime(i.year - 1, 12, 1, tzinfo=UTC) if i.month == 1 else datetime(i.year, i.month - 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Reserva:
    id: str
    em: datetime  # UTC
    tarefa: str
    tarefa_desde: date  # dia UTC da primeira reserva da tarefa
    papel: str
    fornecedor: str
    modelo: str
    tentativa: int
    maximo_usd: Decimal
    sha: str

    @property
    def arquivo(self) -> str:
        return arquivo_do_mes(self.em)


@dataclass(frozen=True)
class Liquidacao:
    id: str
    em: datetime
    resultado: str
    entrada: int
    saida: int
    cache_leitura: int
    cache_escrita: int
    custo_usd: Decimal
    duracao_s: float
    detalhe: str = ""


@dataclass(frozen=True)
class Conciliacao:
    """O valor do console para uma liquidação `incerto`, posto à mão pelo responsável."""

    id: str
    em: datetime
    custo_usd: Decimal
    detalhe: str = ""


_TIPOS = {"reserva": Reserva, "liquidacao": Liquidacao, "conciliacao": Conciliacao}
_CAMPOS = {tipo: {f for f in classe.__dataclass_fields__} for tipo, classe in _TIPOS.items()}
_DECIMAIS = {"maximo_usd", "custo_usd"}
_INTEIROS = {"tentativa", "entrada", "saida", "cache_leitura", "cache_escrita"}


def _linha(tipo: str, objeto) -> str:
    dados = asdict(objeto)
    for chave, valor in dados.items():
        if isinstance(valor, Decimal):
            dados[chave] = str(valor)
        elif isinstance(valor, datetime):
            dados[chave] = _utc(valor).isoformat()
        elif isinstance(valor, date):
            dados[chave] = valor.isoformat()
    dados["tipo"] = tipo
    return json.dumps(dados, ensure_ascii=False, sort_keys=True)


def _objeto(dados: dict):
    tipo = dados.pop("tipo", None)
    if tipo not in _TIPOS:
        raise ValueError(f"tipo desconhecido: {tipo!r}")
    obrigatorios = {f for f, d in _TIPOS[tipo].__dataclass_fields__.items() if f != "detalhe"}
    if not obrigatorios <= set(dados) <= _CAMPOS[tipo]:
        raise ValueError(f"campos de {tipo}: esperava {sorted(_CAMPOS[tipo])}, veio {sorted(dados)}")
    for chave in _DECIMAIS & set(dados):
        if not isinstance(dados[chave], str):
            raise ValueError(f"{chave} precisa ser texto decimal")
        dados[chave] = Decimal(dados[chave])
        if not dados[chave].is_finite() or dados[chave] < 0:
            raise ValueError(f"{chave} negativo ou inválido")
    for chave in _INTEIROS & set(dados):
        if not isinstance(dados[chave], int) or isinstance(dados[chave], bool) or dados[chave] < 0:
            raise ValueError(f"{chave} precisa ser inteiro não negativo")
    for chave in ("em",):
        instante = datetime.fromisoformat(dados[chave])
        if instante.tzinfo is None:
            raise ValueError("em sem fuso")
        dados[chave] = instante.astimezone(UTC)
    if "tarefa_desde" in dados:
        dados["tarefa_desde"] = date.fromisoformat(dados["tarefa_desde"])
    if "duracao_s" in dados and not isinstance(dados["duracao_s"], int | float):
        raise ValueError("duracao_s precisa ser número")
    for chave in ("id", "tarefa", "papel", "fornecedor", "modelo", "sha", "resultado", "detalhe"):
        if chave in dados and not isinstance(dados[chave], str):
            raise ValueError(f"{chave} precisa ser texto")
    if tipo == "liquidacao" and dados["resultado"] not in RESULTADOS:
        raise ValueError(f"resultado desconhecido: {dados['resultado']!r}")
    return tipo, _TIPOS[tipo](**dados)


@dataclass
class Mes:
    """Um arquivo do livro, lido e conferido inteiro."""

    caminho: str
    reservas: dict[str, Reserva] = field(default_factory=dict)
    liquidacoes: dict[str, Liquidacao] = field(default_factory=dict)
    conciliacoes: dict[str, Conciliacao] = field(default_factory=dict)

    @classmethod
    def ler(cls, texto: str | None, caminho: str) -> Mes:
        mes = cls(caminho)
        for n, linha in enumerate((texto or "").splitlines(), start=1):
            if not linha.strip():
                continue
            try:
                dados = json.loads(linha)
                if not isinstance(dados, dict):
                    raise ValueError("a linha não é um objeto")
                tipo, objeto = _objeto(dados)
                mes._acrescentar(tipo, objeto)
            except (ValueError, TypeError, KeyError, InvalidOperation) as e:
                raise ErroCusto(f"{caminho}:{n}: linha ilegível no livro de custo ({e}); "
                                "sem o livro inteiro não há como saber o gasto") from e
        return mes

    def _acrescentar(self, tipo: str, objeto) -> None:
        if tipo == "reserva":
            if objeto.id in self.reservas:
                raise ValueError(f"reserva {objeto.id} repetida")
            if objeto.arquivo != self.caminho:
                raise ValueError(f"reserva {objeto.id} de outro mês")
            self.reservas[objeto.id] = objeto
        elif tipo == "liquidacao":
            if objeto.id not in self.reservas:
                raise ValueError(f"liquidação sem reserva antes dela: {objeto.id}")
            if objeto.id in self.liquidacoes:
                raise ValueError(f"segunda liquidação da reserva {objeto.id}")
            self.liquidacoes[objeto.id] = objeto
        else:
            liquidacao = self.liquidacoes.get(objeto.id)
            if liquidacao is None or liquidacao.resultado != "incerto":
                raise ValueError(f"conciliação só vale depois de uma liquidação incerto: {objeto.id}")
            if objeto.id in self.conciliacoes:
                raise ValueError(f"segunda conciliação da reserva {objeto.id}")
            self.conciliacoes[objeto.id] = objeto

    def aberta(self, id_: str) -> bool:
        return id_ not in self.liquidacoes

    def gasto(self, id_: str) -> Decimal:
        if id_ in self.conciliacoes:
            return self.conciliacoes[id_].custo_usd
        if id_ in self.liquidacoes:
            return self.liquidacoes[id_].custo_usd
        return self.reservas[id_].maximo_usd


@dataclass(frozen=True)
class Gastos:
    tarefa: Decimal
    dia: Decimal
    mes: Decimal


def _somar(atual: Mes, anterior: Mes, tarefa: str, dia: date) -> Gastos:
    da_tarefa = do_dia = do_mes = Decimal(0)
    for r in atual.reservas.values():
        g = atual.gasto(r.id)
        do_mes += g
        if r.tarefa == tarefa:
            da_tarefa += g
        if r.em.date() == dia:
            do_dia += g
    for r in anterior.reservas.values():
        g = anterior.gasto(r.id)
        if r.tarefa == tarefa:
            da_tarefa += g
        if anterior.aberta(r.id):
            do_mes += g
    return Gastos(da_tarefa, do_dia, do_mes)


def _novo_id() -> str:
    return uuid.uuid4().hex


class Livro:
    """O livro de custo num `Armazem`. Toda escrita é condicional: se o arquivo mudou, o passo recomeça."""

    def __init__(self, armazem: Armazem, *, novo_id: Callable[[], str] = _novo_id, corridas: int = CORRIDAS):
        self.armazem = armazem
        self._novo_id = novo_id
        self.corridas = corridas

    def mes(self, instante: datetime) -> Mes:
        caminho = arquivo_do_mes(instante)
        texto, _ = self.armazem.ler(caminho)
        return Mes.ler(texto, caminho)

    def _ler(self, caminho: str) -> tuple[str | None, str | None, Mes]:
        texto, versao = self.armazem.ler(caminho)
        return texto, versao, Mes.ler(texto, caminho)

    def gastos(self, tarefa: str, instante: datetime) -> Gastos:
        instante = _utc(instante)
        return _somar(self.mes(instante), self.mes(_mes_anterior(instante)), tarefa, instante.date())

    def abertas(self, instante: datetime, tarefa: str | None = None) -> list[Reserva]:
        """Reservas sem liquidação no mês de `instante` e no anterior."""
        abertas = []
        for mes in (self.mes(_mes_anterior(instante)), self.mes(instante)):
            abertas += [r for r in mes.reservas.values()
                        if mes.aberta(r.id) and (tarefa is None or r.tarefa == tarefa)]
        return abertas

    def reservar(self, tetos: Tetos, *, em: datetime, tarefa: str, papel: str, fornecedor: str, modelo: str,
                 tentativa: int, maximo: Decimal, sha: str) -> Reserva:
        """Confere os três tetos e grava a reserva, num passo só. Levanta `TetoAtingido` sem gravar nada."""
        if not maximo.is_finite() or maximo < 0:
            raise ErroCusto(f"custo máximo inválido: {maximo}")
        em = _utc(em)
        caminho = arquivo_do_mes(em)
        anterior = arquivo_do_mes(_mes_anterior(em))
        id_ = self._novo_id()
        for _ in range(self.corridas):
            texto, versao, atual = self._ler(caminho)
            if id_ in atual.reservas:  # uma escrita sem resposta tinha entrado
                return atual.reservas[id_]
            _, _, mes_anterior = self._ler(anterior)
            da_tarefa = [r for m in (mes_anterior, atual) for r in m.reservas.values() if r.tarefa == tarefa]
            for m in (mes_anterior, atual):
                for r in m.reservas.values():
                    if r.tarefa == tarefa and m.aberta(r.id):
                        raise PrecisaResponsavel(
                            f"tarefa {tarefa}: a reserva {r.id} ({r.papel}, {r.modelo}) está aberta. A chamada "
                            "talvez tenha sido enviada; ela não é repetida às cegas. Feche a reserva à mão "
                            "com o valor do console")
            desde = min((r.tarefa_desde for r in da_tarefa), default=em.date())
            if desde < _mes_anterior(em).date():
                raise PrecisaResponsavel(f"tarefa {tarefa}: começou em {desde.isoformat()}, antes do mês "
                                         "anterior; o teto da tarefa não tem como ser somado")
            gastos = _somar(atual, mes_anterior, tarefa, em.date())
            for nome, gasto, teto in (("tarefa " + tarefa, gastos.tarefa, tetos.tarefa),
                                      ("dia " + em.date().isoformat(), gastos.dia, tetos.dia),
                                      (f"mês {em:%Y-%m}", gastos.mes, tetos.mes)):
                if gasto + maximo > teto:
                    raise TetoAtingido(f"{nome}: gasto US$ {gasto} + máximo da chamada US$ {maximo} "
                                       f"passa do teto de US$ {teto}")
            reserva = Reserva(id_, em, tarefa, desde, papel, fornecedor, modelo, tentativa, maximo, sha)
            try:
                self._acrescentar(caminho, texto, versao, _linha("reserva", reserva),
                                  f"custo: reserva {id_[:12]}")
                return reserva
            except (VersaoDesatualizada, RespostaPerdida):
                continue
        _, _, atual = self._ler(caminho)
        if id_ in atual.reservas:
            return atual.reservas[id_]
        raise ErroCusto(f"{caminho}: o livro mudou {self.corridas} vezes seguidas durante a reserva; "
                        "nenhuma chamada foi feita")

    def liquidar(self, reserva: Reserva, *, em: datetime, resultado: str, custo: Decimal, uso: Uso | None = None,
                 duracao_s: float = 0.0, detalhe: str = "") -> Liquidacao:
        """Grava o custo da chamada no arquivo do mês da reserva. Uma segunda liquidação é erro."""
        if resultado not in RESULTADOS:
            raise ErroCusto(f"resultado desconhecido: {resultado!r}")
        if not custo.is_finite() or custo < 0:
            raise ErroCusto(f"reserva {reserva.id}: custo inválido US$ {custo}")
        uso = uso or Uso(0, 0)
        liquidacao = Liquidacao(reserva.id, _utc(em), resultado, uso.entrada, uso.saida, uso.cache_leitura,
                                uso.cache_escrita, custo, duracao_s, detalhe)
        enviada = False
        for _ in range(self.corridas):
            texto, versao, mes = self._ler(reserva.arquivo)
            if reserva.id not in mes.reservas:
                raise ErroCusto(f"reserva {reserva.id} não está em {reserva.arquivo}")
            if reserva.id in mes.liquidacoes:
                if enviada and mes.liquidacoes[reserva.id] == liquidacao:
                    return liquidacao  # uma escrita sem resposta tinha entrado
                raise ErroCusto(f"reserva {reserva.id}: segunda liquidação")
            try:
                self._acrescentar(reserva.arquivo, texto, versao, _linha("liquidacao", liquidacao),
                                  f"custo: liquidação {reserva.id[:12]}")
                return liquidacao
            except RespostaPerdida:
                enviada = True
            except VersaoDesatualizada:
                continue
        _, _, mes = self._ler(reserva.arquivo)
        if enviada and mes.liquidacoes.get(reserva.id) == liquidacao:
            return liquidacao
        raise ErroCusto(f"{reserva.arquivo}: o livro mudou {self.corridas} vezes seguidas durante a liquidação; "
                        f"a reserva {reserva.id} continua aberta e conta pelo máximo")

    def _acrescentar(self, caminho: str, texto: str | None, versao: str | None, linha: str, mensagem: str) -> None:
        base = texto or ""
        if base and not base.endswith("\n"):
            base += "\n"
        self.armazem.gravar(caminho, base + linha + "\n", versao, mensagem)
