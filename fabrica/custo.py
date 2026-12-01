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
antes do mês anterior para e vai para o responsável. Linha ilegível no livro é erro, nunca é pulada: sem o
livro inteiro, não há como saber quanto já se gastou.

Virada do mês: a primeira reserva de um mês grava uma linha `virada` no arquivo do mês anterior, com o `sha`
dele, antes de gravar a própria; depois da virada, aquele arquivo não aceita reserva. Sem isso, uma execução
com o relógio ainda no mês anterior e outra já no mês novo gravariam em arquivos diferentes, cada uma com o seu
`sha`, e passariam juntas do teto. A virada parte da virada do último mês que tem arquivo (meses sem reserva
não têm) e leva adiante as reservas que continuam abertas, de qualquer mês, e o dia em que começou cada tarefa
vista no último ano. Reserva aberta de um mês anterior conta no mês corrente e bloqueia a sua tarefa até ser
fechada; tarefa que começou antes do mês anterior vai para o responsável.

O que sobra: o custo máximo depende da contagem de entrada do fornecedor, que é estimativa. Quando o custo real
passa do máximo, `chamada.py` registra e para, mas depois da cobrança.
"""
from __future__ import annotations

import contextlib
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
LEMBRAR_MESES = 12  # a virada lembra o início de cada tarefa por um ano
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


def _meses_antes(dia: date, meses: int) -> date:
    total = dia.year * 12 + dia.month - 1 - meses
    return date(total // 12, total % 12 + 1, 1)


def _inicio_do_mes(caminho: str) -> date:
    ano, mes = caminho.removeprefix(f"{PASTA}/").removesuffix(".jsonl").split("-")
    return date(int(ano), int(mes), 1)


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


@dataclass(frozen=True)
class Pendente:
    """Reserva aberta levada de um mês para o seguinte pela virada."""

    id: str
    arquivo: str
    tarefa: str
    maximo_usd: Decimal


@dataclass(frozen=True)
class Virada:
    """Fecha o mês: depois dela, o arquivo não aceita reserva, só liquidação e conciliação.

    A primeira reserva de um mês grava a virada no arquivo do mês anterior, com o `sha` dele, antes de gravar
    a própria. Assim uma execução atrasada (ainda no mês anterior) e uma adiantada (já no mês novo) não passam
    juntas pelo teto: a escrita de uma muda o `sha` que a outra precisa. A virada leva adiante as reservas que
    continuam abertas e o dia em que começou cada tarefa vista no mês fechado e no anterior a ele."""

    id: str
    em: datetime
    abertas: tuple[Pendente, ...]
    tarefas: tuple[tuple[str, date], ...]  # (tarefa, desde)

    def desde(self, tarefa: str) -> date | None:
        return dict(self.tarefas).get(tarefa)


_TIPOS = {"reserva": Reserva, "liquidacao": Liquidacao, "conciliacao": Conciliacao, "virada": Virada}
_CAMPOS = {tipo: set(classe.__dataclass_fields__) for tipo, classe in _TIPOS.items()}
_DECIMAIS = {"maximo_usd", "custo_usd"}
_INTEIROS = {"tentativa", "entrada", "saida", "cache_leitura", "cache_escrita"}
_TEXTOS = ("id", "tarefa", "papel", "fornecedor", "modelo", "sha", "resultado", "detalhe", "arquivo")


def _texto_json(valor):
    if isinstance(valor, Decimal):
        return str(valor)
    if isinstance(valor, datetime):
        return _utc(valor).isoformat()
    if isinstance(valor, date):
        return valor.isoformat()
    return valor


def _linha(tipo: str, objeto) -> str:
    if isinstance(objeto, Virada):
        dados = {"id": objeto.id, "em": _texto_json(objeto.em),
                 "abertas": [{k: _texto_json(v) for k, v in asdict(p).items()} for p in objeto.abertas],
                 "tarefas": {t: d.isoformat() for t, d in objeto.tarefas}}
    else:
        dados = {k: _texto_json(v) for k, v in asdict(objeto).items()}
    dados["tipo"] = tipo
    return json.dumps(dados, ensure_ascii=False, sort_keys=True)


def _campos_simples(dados: dict, obrigatorios: set[str], permitidos: set[str], onde: str) -> dict:
    if not obrigatorios <= set(dados) <= permitidos:
        raise ValueError(f"campos de {onde}: esperava {sorted(permitidos)}, veio {sorted(dados)}")
    for chave in _DECIMAIS & set(dados):
        if not isinstance(dados[chave], str):
            raise ValueError(f"{chave} precisa ser texto decimal")
        dados[chave] = Decimal(dados[chave])
        if not dados[chave].is_finite() or dados[chave] < 0:
            raise ValueError(f"{chave} negativo ou inválido")
    for chave in _INTEIROS & set(dados):
        if not isinstance(dados[chave], int) or isinstance(dados[chave], bool) or dados[chave] < 0:
            raise ValueError(f"{chave} precisa ser inteiro não negativo")
    for chave in _TEXTOS:
        if chave in dados and not isinstance(dados[chave], str):
            raise ValueError(f"{chave} precisa ser texto")
    if "em" in dados:
        instante = datetime.fromisoformat(dados["em"])
        if instante.tzinfo is None:
            raise ValueError("em sem fuso")
        dados["em"] = instante.astimezone(UTC)
    if "tarefa_desde" in dados:
        dados["tarefa_desde"] = date.fromisoformat(dados["tarefa_desde"])
    duracao = dados.get("duracao_s", 0)
    if not isinstance(duracao, int | float) or isinstance(duracao, bool):
        raise ValueError("duracao_s precisa ser número")
    return dados


def _objeto(dados: dict):
    tipo = dados.pop("tipo", None)
    if tipo not in _TIPOS:
        raise ValueError(f"tipo desconhecido: {tipo!r}")
    if tipo == "virada":
        _campos_simples(dados, _CAMPOS["virada"], _CAMPOS["virada"], "virada")
        if not isinstance(dados["abertas"], list) or not isinstance(dados["tarefas"], dict):
            raise ValueError("virada: abertas é lista e tarefas é objeto")
        campos_p = set(Pendente.__dataclass_fields__)
        abertas = tuple(Pendente(**_campos_simples(dict(p), campos_p, campos_p, "pendente"))
                        if isinstance(p, dict) else _erro("pendente precisa ser objeto") for p in dados["abertas"])
        tarefas = []
        for tarefa, desde in sorted(dados["tarefas"].items()):
            if not isinstance(desde, str):
                raise ValueError("desde da tarefa precisa ser data")
            tarefas.append((tarefa, date.fromisoformat(desde)))
        return tipo, Virada(dados["id"], dados["em"], abertas, tuple(tarefas))
    obrigatorios = {f for f in _TIPOS[tipo].__dataclass_fields__ if f != "detalhe"}
    _campos_simples(dados, obrigatorios, _CAMPOS[tipo], tipo)
    if tipo == "liquidacao" and dados["resultado"] not in RESULTADOS:
        raise ValueError(f"resultado desconhecido: {dados['resultado']!r}")
    return tipo, _TIPOS[tipo](**dados)


def _erro(motivo: str):
    raise ValueError(motivo)


@dataclass
class Mes:
    """Um arquivo do livro, lido e conferido inteiro."""

    caminho: str
    reservas: dict[str, Reserva] = field(default_factory=dict)
    liquidacoes: dict[str, Liquidacao] = field(default_factory=dict)
    conciliacoes: dict[str, Conciliacao] = field(default_factory=dict)
    virada: Virada | None = None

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
        if tipo == "virada":
            if self.virada is not None:
                raise ValueError("segunda virada no mesmo mês")
            self.virada = objeto
        elif tipo == "reserva":
            if self.virada is not None:
                raise ValueError(f"reserva {objeto.id} depois da virada do mês")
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

    def pendentes(self) -> list[Pendente]:
        return [Pendente(r.id, self.caminho, r.tarefa, r.maximo_usd) for r in self.reservas.values()
                if self.aberta(r.id)]

    def tarefas(self) -> dict[str, date]:
        desde: dict[str, date] = {}
        for r in self.reservas.values():
            desde[r.tarefa] = min(desde.get(r.tarefa, r.tarefa_desde), r.tarefa_desde)
        return desde


@dataclass(frozen=True)
class Gastos:
    tarefa: Decimal
    dia: Decimal
    mes: Decimal


def _novo_id() -> str:
    return uuid.uuid4().hex


class Livro:
    """O livro de custo num `Armazem`. Toda escrita é condicional: se o arquivo mudou, o passo recomeça."""

    def __init__(self, armazem: Armazem, *, novo_id: Callable[[], str] = _novo_id, corridas: int = CORRIDAS):
        self.armazem = armazem
        self._novo_id = novo_id
        self.corridas = corridas

    def mes(self, instante: datetime) -> Mes:
        return self._ler(arquivo_do_mes(instante))[2]

    def _ler(self, caminho: str) -> tuple[str | None, str | None, Mes]:
        texto, versao = self.armazem.ler(caminho)
        return texto, versao, Mes.ler(texto, caminho)

    # --- leitura do que conta ------------------------------------------------------------------------

    def _antigas(self, anterior: Mes) -> list[Pendente]:
        """Reservas abertas de meses antes do anterior, levadas pela virada. Contam pelo máximo."""
        if anterior.virada is None:
            return []
        return [p for p in anterior.virada.abertas if p.arquivo != anterior.caminho]

    def _ainda_aberta(self, pendente: Pendente, cache: dict[str, Mes]) -> bool:
        if pendente.arquivo not in cache:
            cache[pendente.arquivo] = self._ler(pendente.arquivo)[2]
        mes = cache[pendente.arquivo]
        return pendente.id in mes.reservas and mes.aberta(pendente.id)

    def _somar(self, atual: Mes, anterior: Mes, tarefa: str, dia: date) -> Gastos:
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
        for p in self._antigas(anterior):  # contam pelo máximo até a próxima virada, o lado seguro
            do_mes += p.maximo_usd
        return Gastos(da_tarefa, do_dia, do_mes)

    def gastos(self, tarefa: str, instante: datetime) -> Gastos:
        instante = _utc(instante)
        return self._somar(self.mes(instante), self.mes(_mes_anterior(instante)), tarefa, instante.date())

    def abertas(self, instante: datetime, tarefa: str | None = None) -> list[Pendente]:
        """Reservas sem liquidação: do mês de `instante`, do anterior e as que a virada trouxe de antes."""
        instante = _utc(instante)
        atual, anterior = self.mes(instante), self.mes(_mes_anterior(instante))
        cache = {atual.caminho: atual, anterior.caminho: anterior}
        todas = anterior.pendentes() + atual.pendentes()
        todas += [p for p in self._antigas(anterior) if self._ainda_aberta(p, cache)]
        return [p for p in todas if tarefa is None or p.tarefa == tarefa]

    # --- virada --------------------------------------------------------------------------------------

    def _existente_antes(self, caminho: str) -> str | None:
        """O último arquivo do livro antes de `caminho`. Meses sem nenhuma reserva não têm arquivo."""
        anteriores = [c for c in self.armazem.listar(PASTA) if c < caminho]
        return anteriores[-1] if anteriores else None

    def _fechar(self, caminho: str, texto: str | None, versao: str | None, mes: Mes, em: datetime) -> None:
        """Grava a virada em `caminho` (o mês anterior ao corrente), com o `sha` lido.

        A virada lê a do último mês que tem arquivo, mesmo com meses vazios no meio, para levar adiante as
        reservas abertas e o início das tarefas. Se esse mês ainda não foi fechado, fecha ele primeiro."""
        abertas, tarefas = mes.pendentes(), {}
        antes = self._existente_antes(caminho)
        if antes is not None:
            texto_a, versao_a, mes_antes = self._ler(antes)
            if mes_antes.virada is None:
                self._fechar(antes, texto_a, versao_a, mes_antes, em)
                texto_a, versao_a, mes_antes = self._ler(antes)
            cache = {caminho: mes, antes: mes_antes}
            abertas += mes_antes.pendentes()
            abertas += [p for p in self._antigas(mes_antes) if self._ainda_aberta(p, cache)]
            tarefas = dict(mes_antes.virada.tarefas) if mes_antes.virada else {}
            for tarefa, desde in mes_antes.tarefas().items():
                tarefas[tarefa] = min(tarefas.get(tarefa, desde), desde)
        for tarefa, desde in mes.tarefas().items():
            tarefas[tarefa] = min(tarefas.get(tarefa, desde), desde)
        limite = _meses_antes(_inicio_do_mes(caminho), LEMBRAR_MESES)
        lembradas = tuple(sorted((t, d) for t, d in tarefas.items() if d >= limite))
        virada = Virada(self._novo_id(), _utc(em), tuple(abertas), lembradas)
        self._acrescentar(caminho, texto, versao, _linha("virada", virada), f"custo: virada de {caminho}")

    # --- reserva e liquidação ------------------------------------------------------------------------

    def reservar(self, tetos: Tetos, *, em: datetime, tarefa: str, papel: str, fornecedor: str, modelo: str,
                 tentativa: int, maximo: Decimal, sha: str) -> Reserva:
        """Confere os três tetos e grava a reserva, num passo só. Levanta `TetoAtingido` sem gravar nada."""
        if not maximo.is_finite() or maximo < 0:
            raise ErroCusto(f"custo máximo inválido: {maximo}")
        em = _utc(em)
        caminho = arquivo_do_mes(em)
        caminho_anterior = arquivo_do_mes(_mes_anterior(em))
        id_ = self._novo_id()
        for _ in range(self.corridas):
            texto, versao, atual = self._ler(caminho)
            if id_ in atual.reservas:  # uma escrita sem resposta tinha entrado
                return atual.reservas[id_]
            if atual.virada is not None:
                raise ErroCusto(f"{caminho} já foi fechado por uma execução do mês seguinte: o relógio deste "
                                "runner está atrasado. Nenhuma chamada foi feita")
            texto_a, versao_a, anterior = self._ler(caminho_anterior)
            if anterior.virada is None:
                # Recusa ou resposta perdida: outro processo fechou, ou a nossa virada entrou. A volta seguinte
                # relê os dois arquivos e decide.
                with contextlib.suppress(VersaoDesatualizada, RespostaPerdida):
                    self._fechar(caminho_anterior, texto_a, versao_a, anterior, em)
                continue
            self._conferir_tarefa(tarefa, atual, anterior, {caminho: atual, caminho_anterior: anterior})
            desde = min(d for d in (atual.tarefas().get(tarefa), anterior.tarefas().get(tarefa),
                                    anterior.virada.desde(tarefa), em.date()) if d is not None)
            gastos = self._somar(atual, anterior, tarefa, em.date())
            for nome, gasto, teto in (("tarefa " + tarefa, gastos.tarefa, tetos.tarefa),
                                      ("dia " + em.date().isoformat(), gastos.dia, tetos.dia),
                                      (f"mês {em:%Y-%m}", gastos.mes, tetos.mes)):
                if gasto + maximo > teto:
                    raise TetoAtingido(f"{nome}: gasto US$ {gasto} + máximo da chamada US$ {maximo} "
                                       f"passa do teto de US$ {teto}")
            reserva = Reserva(id_, em, tarefa, desde, papel, fornecedor, modelo, tentativa, maximo, sha)
            try:
                self._acrescentar(caminho, texto, versao, _linha("reserva", reserva), f"custo: reserva {id_[:12]}")
                return reserva
            except (VersaoDesatualizada, RespostaPerdida):
                continue
        _, _, atual = self._ler(caminho)
        if id_ in atual.reservas:
            return atual.reservas[id_]
        raise ErroCusto(f"{caminho}: o livro mudou {self.corridas} vezes seguidas durante a reserva; "
                        "nenhuma chamada foi feita")

    def _conferir_tarefa(self, tarefa: str, atual: Mes, anterior: Mes, cache: dict[str, Mes]) -> None:
        """Reserva aberta da tarefa (de qualquer mês que a virada trouxe) ou tarefa que começou antes do mês
        anterior: a tarefa vai para o responsável."""
        abertas = [p for p in anterior.pendentes() + atual.pendentes() if p.tarefa == tarefa]
        abertas += [p for p in self._antigas(anterior) if p.tarefa == tarefa and self._ainda_aberta(p, cache)]
        if abertas:
            p = abertas[0]
            raise PrecisaResponsavel(f"tarefa {tarefa}: a reserva {p.id} ({p.arquivo}) está aberta. A chamada "
                                     "talvez tenha sido enviada; ela não é repetida às cegas. Feche a reserva à "
                                     "mão com o valor do console")
        candidatos = [d for d in (atual.tarefas().get(tarefa), anterior.tarefas().get(tarefa),
                                  anterior.virada.desde(tarefa) if anterior.virada else None) if d is not None]
        if candidatos and min(candidatos) < _inicio_do_mes(anterior.caminho):
            raise PrecisaResponsavel(f"tarefa {tarefa}: começou em {min(candidatos).isoformat()}, antes do mês "
                                     "anterior; o teto da tarefa não tem como ser somado")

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
