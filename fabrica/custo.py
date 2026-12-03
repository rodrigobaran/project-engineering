"""Custo das chamadas: o livro com reserva e os três tetos (ADR 0002, decisões 1 e 6; ADR 0003, decisão 2).

O teto compara o gasto com o **custo máximo possível** da chamada, e não com o custo esperado: entrada contada
mais a saída máxima pedida, no preço da faixa que vale para essa entrada. A consequência prática é que
`max_saida` vira decisão de custo: 128 mil tokens de saída do Fable 5.2 custam US$ 5,12, mais que o teto de
uma tarefa.

O livro é um arquivo só, `custo/livro.jsonl`, num `Armazem` com escrita condicional (`estado.py`): toda
escrita manda a versão (`sha`) que leu, e é recusada se outro processo gravou antes. Um arquivo só quer dizer
uma versão só, então reserva, liquidação e virada do mês nunca passam sem se ver. Cada chamada vira duas
linhas:

- `reserva`, gravada **antes** da chamada, com o custo máximo. Autorizar e reservar são um passo só: ler o
  livro, somar o gasto, conferir os tetos de tarefa, dia e mês e gravar a reserva. Se outro processo gravou
  no meio, o passo recomeça do zero, com a soma de novo.
- `liquidacao`, gravada depois, com o custo real. Uma por reserva.

Gasto = liquidações + reservas abertas pelo máximo. Quando o pedido pode ter chegado ao fornecedor e o uso não
voltou, a liquidação é pelo máximo, com o resultado `incerto`; o responsável concilia depois com o valor do
console (linha `conciliacao`). Reserva aberta o responsável fecha à mão com uma liquidação `manual`.

Virada do mês: a primeira linha do livro é a `abertura`, com o mês UTC da folha. A primeira reserva de um mês
novo copia o livro para `custo/arquivo/AAAA-MM.jsonl` e recomeça o livro com uma abertura que leva as reservas
ainda abertas e o histórico de cada tarefa (o dia em que começou e quanto gastou). Uma execução com o relógio
atrás do mês do livro para. Reserva aberta de um mês anterior conta no mês corrente e bloqueia a sua tarefa até
ser fechada; tarefa que começou antes do mês anterior vai para o responsável. O histórico não esquece tarefa.

O dia é o da reserva, em UTC. Linha ilegível no livro é erro, nunca é pulada: sem o livro inteiro, não há como
saber quanto já se gastou.

O que sobra: o custo máximo depende da contagem de entrada do fornecedor, que é estimativa. Quando o custo real
passa do máximo, `chamada.py` registra e para, mas depois da cobrança.
"""
from __future__ import annotations

import json
import os
import re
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
ARQUIVO = f"{PASTA}/livro.jsonl"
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


def mes_de(instante: datetime) -> str:
    return f"{_utc(instante):%Y-%m}"


def arquivo_do_mes(mes: str) -> str:
    """Onde a folha de um mês fica guardada depois da virada."""
    return f"{PASTA}/arquivo/{mes}.jsonl"


def _inicio(mes: str) -> date:
    ano, numero = mes.split("-")
    return date(int(ano), int(numero), 1)


def _mes_anterior(mes: str) -> str:
    ano, numero = (int(x) for x in mes.split("-"))
    return f"{ano - 1}-12" if numero == 1 else f"{ano}-{numero - 1:02d}"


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
    """Reserva aberta levada de um mês para o seguinte pela abertura."""

    id: str
    mes: str
    tarefa: str
    maximo_usd: Decimal


@dataclass(frozen=True)
class Historico:
    """O que a abertura guarda de cada tarefa: o dia em que começou e o gasto já fechado dos meses anteriores.

    As reservas da tarefa que continuam abertas não entram aqui: vão em `abertas` e contam pelo que forem
    liquidadas depois, no mês em que forem."""

    desde: date
    gasto_usd: Decimal


@dataclass(frozen=True)
class Abertura:
    """A primeira linha do livro: o mês da folha, as reservas abertas que vieram de antes e cada tarefa já vista.

    Não esquece tarefa: a de um ano atrás que voltar ainda começou antes do mês anterior e vai para o
    responsável."""

    id: str
    em: datetime
    mes: str
    abertas: tuple[Pendente, ...]
    tarefas: tuple[tuple[str, Historico], ...]

    def historico(self, tarefa: str) -> Historico | None:
        return dict(self.tarefas).get(tarefa)


_TIPOS = {"reserva": Reserva, "liquidacao": Liquidacao, "conciliacao": Conciliacao}
_CAMPOS = {tipo: set(classe.__dataclass_fields__) for tipo, classe in _TIPOS.items()}
_DECIMAIS = {"maximo_usd", "custo_usd", "gasto_usd"}
_INTEIROS = {"tentativa", "entrada", "saida", "cache_leitura", "cache_escrita"}
_TEXTOS = ("id", "tarefa", "papel", "fornecedor", "modelo", "sha", "resultado", "detalhe", "mes")
_MES = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


def _texto_json(valor):
    if isinstance(valor, Decimal):
        return str(valor)
    if isinstance(valor, datetime):
        return _utc(valor).isoformat()
    if isinstance(valor, date):
        return valor.isoformat()
    return valor


def _linha(tipo: str, objeto) -> str:
    if isinstance(objeto, Abertura):
        dados = {"id": objeto.id, "em": _texto_json(objeto.em), "mes": objeto.mes,
                 "abertas": [{k: _texto_json(v) for k, v in asdict(p).items()} for p in objeto.abertas],
                 "tarefas": {t: {k: _texto_json(v) for k, v in asdict(h).items()} for t, h in objeto.tarefas}}
    else:
        dados = {k: _texto_json(v) for k, v in asdict(objeto).items()}
    dados["tipo"] = tipo
    return json.dumps(dados, ensure_ascii=False, sort_keys=True)


def _campos(dados, obrigatorios: set[str], permitidos: set[str], onde: str) -> dict:
    if not isinstance(dados, dict):
        raise ValueError(f"{onde} precisa ser objeto")
    if not obrigatorios <= set(dados) <= permitidos:
        raise ValueError(f"campos de {onde}: esperava {sorted(permitidos)}, veio {sorted(dados)}")
    dados = dict(dados)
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
    if "mes" in dados and not _MES.fullmatch(dados["mes"]):
        raise ValueError(f"mês inválido: {dados['mes']!r}")
    if "em" in dados:
        if not isinstance(dados["em"], str):
            raise ValueError("em precisa ser texto")
        instante = datetime.fromisoformat(dados["em"])
        if instante.tzinfo is None:
            raise ValueError("em sem fuso")
        dados["em"] = instante.astimezone(UTC)
    for chave in ("tarefa_desde", "desde"):
        if chave in dados:
            if not isinstance(dados[chave], str):
                raise ValueError(f"{chave} precisa ser data")
            dados[chave] = date.fromisoformat(dados[chave])
    duracao = dados.get("duracao_s", 0)
    if not isinstance(duracao, int | float) or isinstance(duracao, bool):
        raise ValueError("duracao_s precisa ser número")
    return dados


def _objeto(dados: dict):
    tipo = dados.get("tipo")
    dados = {k: v for k, v in dados.items() if k != "tipo"}
    if tipo == "abertura":
        d = _campos(dados, {"id", "em", "mes", "abertas", "tarefas"}, {"id", "em", "mes", "abertas", "tarefas"},
                    "abertura")
        if not isinstance(d["abertas"], list) or not isinstance(d["tarefas"], dict):
            raise ValueError("abertura: abertas é lista e tarefas é objeto")
        campos_p = set(Pendente.__dataclass_fields__)
        abertas = tuple(Pendente(**_campos(p, campos_p, campos_p, "pendente")) for p in d["abertas"])
        campos_h = set(Historico.__dataclass_fields__)
        tarefas = tuple(sorted((t, Historico(**_campos(h, campos_h, campos_h, "tarefa")))
                               for t, h in d["tarefas"].items()))
        return tipo, Abertura(d["id"], d["em"], d["mes"], abertas, tarefas)
    if tipo not in _TIPOS:
        raise ValueError(f"tipo desconhecido: {tipo!r}")
    obrigatorios = {f for f in _TIPOS[tipo].__dataclass_fields__ if f != "detalhe"}
    d = _campos(dados, obrigatorios, _CAMPOS[tipo], tipo)
    if tipo == "liquidacao" and d["resultado"] not in RESULTADOS:
        raise ValueError(f"resultado desconhecido: {d['resultado']!r}")
    return tipo, _TIPOS[tipo](**d)


@dataclass
class Mes:
    """A folha de um mês: o livro corrente, ou um mês arquivado. Lida e conferida inteira."""

    caminho: str
    abertura: Abertura | None = None
    reservas: dict[str, Reserva] = field(default_factory=dict)
    liquidacoes: dict[str, Liquidacao] = field(default_factory=dict)
    conciliacoes: dict[str, Conciliacao] = field(default_factory=dict)

    @classmethod
    def ler(cls, texto: str | None, caminho: str) -> Mes:
        folha = cls(caminho)
        for n, linha in enumerate((texto or "").splitlines(), start=1):
            if not linha.strip():
                continue
            try:
                dados = json.loads(linha)
                if not isinstance(dados, dict):
                    raise ValueError("a linha não é um objeto")
                tipo, objeto = _objeto(dados)
                folha._acrescentar(tipo, objeto)
            except (ValueError, TypeError, KeyError, InvalidOperation) as e:
                raise ErroCusto(f"{caminho}:{n}: linha ilegível no livro de custo ({e}); "
                                "sem o livro inteiro não há como saber o gasto") from e
        return folha

    @property
    def mes(self) -> str | None:
        return self.abertura.mes if self.abertura else None

    def _pendente(self, id_: str) -> Pendente | None:
        if self.abertura is None:
            return None
        return next((p for p in self.abertura.abertas if p.id == id_), None)

    def _acrescentar(self, tipo: str, objeto) -> None:
        if tipo == "abertura":
            if self.abertura is not None or self.reservas or self.liquidacoes:
                raise ValueError("a abertura é a primeira linha, e só uma")
            self.abertura = objeto
            return
        if self.abertura is None:
            raise ValueError("o livro começa pela abertura")
        if tipo == "reserva":
            if objeto.id in self.reservas or self._pendente(objeto.id) is not None:
                raise ValueError(f"reserva {objeto.id} repetida")
            if mes_de(objeto.em) != self.abertura.mes:
                raise ValueError(f"reserva {objeto.id} de outro mês que não o da abertura")
            self.reservas[objeto.id] = objeto
        elif tipo == "liquidacao":
            if objeto.id not in self.reservas and self._pendente(objeto.id) is None:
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
        if id_ in self.reservas:
            return self.reservas[id_].maximo_usd
        return self._pendente(id_).maximo_usd

    def pendentes(self) -> list[Pendente]:
        """Reservas sem liquidação: as que vieram de antes e as do mês."""
        trazidas = [p for p in self.abertura.abertas if self.aberta(p.id)] if self.abertura else []
        do_mes = [Pendente(r.id, self.mes, r.tarefa, r.maximo_usd) for r in self.reservas.values()
                  if self.aberta(r.id)]
        return trazidas + do_mes

    def historico(self, tarefa: str) -> Historico | None:
        """Início e gasto da tarefa até agora: o fechado dos meses anteriores, as reservas trazidas (pelo que
        foram liquidadas, ou pelo máximo enquanto abertas) e as reservas do mês."""
        antes = self.abertura.historico(tarefa) if self.abertura else None
        trazidas = [p for p in self.abertura.abertas if p.tarefa == tarefa] if self.abertura else []
        reservas = [r for r in self.reservas.values() if r.tarefa == tarefa]
        if antes is None and not reservas and not trazidas:
            return None
        datas = [r.tarefa_desde for r in reservas] + ([antes.desde] if antes else [])
        desde = min(datas) if datas else _inicio(trazidas[0].mes)
        gasto = (antes.gasto_usd if antes else Decimal(0))
        gasto += sum((self.gasto(p.id) for p in trazidas), Decimal(0))
        gasto += sum((self.gasto(r.id) for r in reservas), Decimal(0))
        return Historico(desde, gasto)

    def fechado(self, tarefa: str) -> Historico | None:
        """O histórico que a abertura do mês seguinte guarda: sem as reservas que continuam abertas, que vão
        junto em `abertas`."""
        historico = self.historico(tarefa)
        if historico is None:
            return None
        aberto = sum((p.maximo_usd for p in self.pendentes() if p.tarefa == tarefa), Decimal(0))
        return Historico(historico.desde, historico.gasto_usd - aberto)

    def tarefas(self) -> dict[str, Historico]:
        """O histórico fechado de cada tarefa já vista, para a abertura do mês seguinte."""
        nomes = {t for t, _ in self.abertura.tarefas} if self.abertura else set()
        nomes |= {p.tarefa for p in self.abertura.abertas} if self.abertura else set()
        nomes |= {r.tarefa for r in self.reservas.values()}
        return {t: self.fechado(t) for t in sorted(nomes)}


@dataclass(frozen=True)
class Gastos:
    tarefa: Decimal
    dia: Decimal
    mes: Decimal


def _somar(folha: Mes, tarefa: str, dia: date) -> Gastos:
    """Gasto da tarefa (desde o início dela), do dia e do mês da folha. As reservas que vieram de antes contam
    no mês corrente: abertas pelo máximo, fechadas pelo custo real."""
    historico = folha.historico(tarefa)
    do_dia = sum((folha.gasto(r.id) for r in folha.reservas.values() if r.em.date() == dia), Decimal(0))
    do_mes = sum((folha.gasto(r.id) for r in folha.reservas.values()), Decimal(0))
    if folha.abertura is not None:
        do_mes += sum((folha.gasto(p.id) for p in folha.abertura.abertas), Decimal(0))
    return Gastos(historico.gasto_usd if historico else Decimal(0), do_dia, do_mes)


def _novo_id() -> str:
    return uuid.uuid4().hex


class Livro:
    """O livro de custo num `Armazem`: um arquivo só, `custo/livro.jsonl`, e toda escrita condicional ao `sha`.

    Um arquivo só quer dizer uma versão só: reserva, liquidação e virada do mês disputam o mesmo `sha`, e nenhuma
    passa sem ver as outras."""

    def __init__(self, armazem: Armazem, *, novo_id: Callable[[], str] = _novo_id, corridas: int = CORRIDAS):
        self.armazem = armazem
        self._novo_id = novo_id
        self.corridas = corridas

    def _ler(self) -> tuple[str | None, str | None, Mes]:
        texto, versao = self.armazem.ler(ARQUIVO)
        return texto, versao, Mes.ler(texto, ARQUIVO)

    def folha(self) -> Mes:
        """O livro corrente."""
        return self._ler()[2]

    def mes(self, instante: datetime) -> Mes:
        """A folha do mês de `instante`: o livro corrente, se for o mês dele, ou o mês arquivado."""
        mes = mes_de(instante)
        corrente = self.folha()
        if corrente.mes == mes:
            return corrente
        texto, _ = self.armazem.ler(arquivo_do_mes(mes))
        return Mes.ler(texto, arquivo_do_mes(mes))

    def _virada(self, folha: Mes, mes: str, em: datetime) -> Abertura:
        """A abertura do mês novo: as reservas ainda abertas e o histórico de cada tarefa."""
        return Abertura(self._novo_id(), _utc(em), mes, tuple(folha.pendentes()), tuple(folha.tarefas().items()))

    def _no_mes(self, folha: Mes, em: datetime) -> Mes:
        """A folha como ficaria depois da virada para o mês de `em`, sem gravar nada (para somar)."""
        mes = mes_de(em)
        if folha.mes is None or folha.mes >= mes:
            return folha
        return Mes(ARQUIVO, self._virada(folha, mes, em))

    def gastos(self, tarefa: str, instante: datetime) -> Gastos:
        instante = _utc(instante)
        return _somar(self._no_mes(self.folha(), instante), tarefa, instante.date())

    def abertas(self, instante: datetime | None = None, tarefa: str | None = None) -> list[Pendente]:
        """Reservas sem liquidação, de qualquer mês."""
        return [p for p in self.folha().pendentes() if tarefa is None or p.tarefa == tarefa]

    # --- virada do mês -------------------------------------------------------------------------------

    def _virar(self, texto: str, versao: str | None, folha: Mes, em: datetime) -> None:
        """Arquiva a folha do mês que acabou e recomeça o livro com a abertura do mês de `em`.

        Primeiro a cópia em `custo/arquivo/AAAA-MM.jsonl`, depois o livro novo, condicional ao `sha` lido. Se
        outro processo gravou no livro entre as duas escritas, a segunda é recusada e a volta seguinte copia de
        novo, com o texto mais longo. A cópia só aceita texto que continua o que ela já tem."""
        destino = arquivo_do_mes(folha.mes)
        copia, versao_copia = self.armazem.ler(destino)
        if copia != texto:
            if copia is not None and not texto.startswith(copia):
                raise ErroCusto(f"{destino} já existe e não é o começo do livro de {folha.mes}: confira à mão")
            self.armazem.gravar(destino, texto, versao_copia, f"custo: arquivo de {folha.mes}")
        abertura = self._virada(folha, mes_de(em), em)
        self.armazem.gravar(ARQUIVO, _linha("abertura", abertura) + "\n", versao, f"custo: abertura de {abertura.mes}")

    def _preparar(self, texto: str | None, versao: str | None, folha: Mes, em: datetime) -> bool:
        """Garante que o livro existe e está no mês de `em`. Devolve True quando gravou e é preciso reler."""
        mes = mes_de(em)
        if folha.abertura is None and texto is not None:
            raise ErroCusto(f"{ARQUIVO} existe e está vazio: o livro foi truncado? Sem ele não há como saber o "
                            "gasto. Confira à mão; nenhuma chamada foi feita")
        if folha.abertura is None:
            abertura = Abertura(self._novo_id(), _utc(em), mes, (), ())
            self.armazem.gravar(ARQUIVO, _linha("abertura", abertura) + "\n", versao, f"custo: abertura de {mes}")
            return True
        if folha.mes > mes:
            raise ErroCusto(f"o livro já está em {folha.mes} e o relógio deste runner diz {mes}: o relógio está "
                            "atrasado. Nenhuma chamada foi feita")
        if folha.mes < mes:
            self._virar(texto, versao, folha, em)
            return True
        return False

    # --- reserva e liquidação ------------------------------------------------------------------------

    def reservar(self, tetos: Tetos, *, em: datetime, tarefa: str, papel: str, fornecedor: str, modelo: str,
                 tentativa: int, maximo: Decimal, sha: str) -> Reserva:
        """Confere os três tetos e grava a reserva, num passo só. Levanta `TetoAtingido` sem gravar nada."""
        if not maximo.is_finite() or maximo < 0:
            raise ErroCusto(f"custo máximo inválido: {maximo}")
        em = _utc(em)
        id_ = self._novo_id()
        for _ in range(self.corridas):
            texto, versao, folha = self._ler()
            if id_ in folha.reservas:  # uma escrita sem resposta tinha entrado
                return folha.reservas[id_]
            try:
                if self._preparar(texto, versao, folha, em):
                    continue
            except (VersaoDesatualizada, RespostaPerdida):
                continue  # outro processo gravou, ou a nossa escrita entrou: a volta seguinte relê
            self._conferir_tarefa(folha, tarefa, em)
            historico = folha.historico(tarefa)
            desde = historico.desde if historico else em.date()
            gastos = _somar(folha, tarefa, em.date())
            for nome, gasto, teto in (("tarefa " + tarefa, gastos.tarefa, tetos.tarefa),
                                      ("dia " + em.date().isoformat(), gastos.dia, tetos.dia),
                                      (f"mês {folha.mes}", gastos.mes, tetos.mes)):
                if gasto + maximo > teto:
                    raise TetoAtingido(f"{nome}: gasto US$ {gasto} + máximo da chamada US$ {maximo} "
                                       f"passa do teto de US$ {teto}")
            reserva = Reserva(id_, em, tarefa, desde, papel, fornecedor, modelo, tentativa, maximo, sha)
            try:
                self._acrescentar(texto, versao, _linha("reserva", reserva), f"custo: reserva {id_[:12]}")
                return reserva
            except (VersaoDesatualizada, RespostaPerdida):
                continue
        folha = self.folha()
        if id_ in folha.reservas:
            return folha.reservas[id_]
        raise ErroCusto(f"{ARQUIVO}: o livro mudou {self.corridas} vezes seguidas durante a reserva; "
                        "nenhuma chamada foi feita")

    def _conferir_tarefa(self, folha: Mes, tarefa: str, em: datetime) -> None:
        """Reserva aberta da tarefa, de qualquer mês, ou tarefa que começou antes do mês anterior: a tarefa vai
        para o responsável."""
        abertas = [p for p in folha.pendentes() if p.tarefa == tarefa]
        if abertas:
            p = abertas[0]
            raise PrecisaResponsavel(f"tarefa {tarefa}: a reserva {p.id} (de {p.mes}) está aberta. A chamada "
                                     "talvez tenha sido enviada; ela não é repetida às cegas. Feche a reserva à "
                                     "mão com o valor do console")
        historico = folha.historico(tarefa)
        if historico is not None and historico.desde < _inicio(_mes_anterior(mes_de(em))):
            raise PrecisaResponsavel(f"tarefa {tarefa}: começou em {historico.desde.isoformat()}, antes do mês "
                                     "anterior; uma tarefa não devia durar tanto")

    def liquidar(self, reserva: Reserva, *, em: datetime, resultado: str, custo: Decimal, uso: Uso | None = None,
                 duracao_s: float = 0.0, detalhe: str = "") -> Liquidacao:
        """Grava o custo da chamada no livro. A reserva pode ter vindo de um mês anterior; uma segunda
        liquidação é erro."""
        if resultado not in RESULTADOS:
            raise ErroCusto(f"resultado desconhecido: {resultado!r}")
        if not custo.is_finite() or custo < 0:
            raise ErroCusto(f"reserva {reserva.id}: custo inválido US$ {custo}")
        uso = uso or Uso(0, 0)
        liquidacao = Liquidacao(reserva.id, _utc(em), resultado, uso.entrada, uso.saida, uso.cache_leitura,
                                uso.cache_escrita, custo, duracao_s, detalhe)
        enviada = False
        for _ in range(self.corridas):
            texto, versao, folha = self._ler()
            if reserva.id in folha.liquidacoes:
                if enviada and folha.liquidacoes[reserva.id] == liquidacao:
                    return liquidacao  # uma escrita sem resposta tinha entrado
                raise ErroCusto(f"reserva {reserva.id}: segunda liquidação")
            if reserva.id not in folha.reservas and folha._pendente(reserva.id) is None:
                raise ErroCusto(f"reserva {reserva.id} não está aberta no livro")
            try:
                self._acrescentar(texto, versao, _linha("liquidacao", liquidacao),
                                  f"custo: liquidação {reserva.id[:12]}")
                return liquidacao
            except RespostaPerdida:
                enviada = True
            except VersaoDesatualizada:
                continue
        folha = self.folha()
        if enviada and folha.liquidacoes.get(reserva.id) == liquidacao:
            return liquidacao
        raise ErroCusto(f"{ARQUIVO}: o livro mudou {self.corridas} vezes seguidas durante a liquidação; "
                        f"a reserva {reserva.id} continua aberta e conta pelo máximo")

    def _acrescentar(self, texto: str | None, versao: str | None, linha: str, mensagem: str) -> None:
        base = texto or ""
        if base and not base.endswith("\n"):
            base += "\n"
        self.armazem.gravar(ARQUIVO, base + linha + "\n", versao, mensagem)
