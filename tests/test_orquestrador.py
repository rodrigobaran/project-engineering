import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path

from fabrica import chamada, custo, roteamento
from fabrica.__main__ import main
from fabrica.chamada import ErroTransitorio, Pedido, PrecisaHumano, Recusa, Resposta, SaidaTruncada
from fabrica.custo import Livro, TetoAtingido, Tetos, Uso
from fabrica.estado import ArmazemPasta
from fabrica.roteamento import ErroRoteamento, Tarefa
from fabrica.transporte import RedirecionamentoRecusado

ROTA = roteamento.carregar()
AGORA = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
TETOS = Tetos(Decimal(5), Decimal(20))
SCHEMA = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
# A fonte e o dia que todo preço declara, para os arquivos montados nos testes.
CONFERIDO = 'fonte = "https://exemplo.invalid/precos", conferido_em = 2026-11-20'


def _rota(texto_papeis: str, modelos: str | None = None) -> roteamento.Roteamento:
    modelos = modelos if modelos is not None else f"""
[modelos.a]
fornecedor = "anthropic"
id = "a"
contexto = 1000
preco = {{ entrada = 1, saida = 2, {CONFERIDO} }}
"""
    return roteamento.ler("limite_contexto = 0.7\nespera_padrao_s = 5\nespera_maxima_s = 60\n"
                          "[executores]\nanthropic = \"claude-code\"\n" + modelos + texto_papeis)


class ClienteFalso:
    """Devolve, por modelo, as respostas ou exceções da fila, na ordem, e anota cada chamada.

    A contagem devolve `contagens[modelo]` (um número ou uma exceção) ou, sem valor, a estimativa do pedido."""

    def __init__(self, roteiro: dict[str, list], contagens: dict | None = None, sem_cliente: tuple[str, ...] = ()):
        self.roteiro = {k: list(v) for k, v in roteiro.items()}
        self.contagens = dict(contagens or {})
        self.sem_cliente = sem_cliente
        self.chamadas: list[tuple[str, int]] = []
        self.contados: list[str] = []

    def atende(self, modelo):
        return modelo.fornecedor not in self.sem_cliente

    def contar(self, modelo, pedido):
        self.contados.append(modelo.chave)
        valor = self.contagens.get(modelo.chave, pedido.tokens_entrada)
        if isinstance(valor, list):
            valor = valor.pop(0)
        if isinstance(valor, Exception):
            raise valor
        return valor

    def chamar(self, modelo, pedido, max_saida):
        self.chamadas.append((modelo.chave, max_saida))
        item = self.roteiro[modelo.chave].pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.livro = Livro(ArmazemPasta(Path(self.tmp.name)))
        self.arquivo = Path(self.tmp.name) / "custo" / "livro.jsonl"
        self.esperas: list[float] = []

    def pedido(self, papel="planejador", **kw):
        base = {"tarefa": "t1", "papel": papel, "sha": "abc123", "tokens_entrada": 10_000, "max_saida": 16_000,
                "conteudo": "prompt"}
        base.update(kw)
        return Pedido(**base)

    def chamar(self, pedido, cliente, rota=ROTA, tetos=TETOS):
        return chamada.chamar(pedido, rota, cliente, self.livro, tetos, agora=lambda: AGORA,
                              dormir=self.esperas.append, relogio=lambda: 0.0)

    def gasto_previo(self, valor: str, tarefa="t1", em=AGORA):
        grande = Tetos(Decimal(10**6), Decimal(10**6), Decimal(10**6))
        reserva = self.livro.reservar(grande, em=em, tarefa=tarefa, papel="planejador", fornecedor="anthropic",
                                      modelo="opus-5-5", tentativa=1, maximo=Decimal(valor), sha="sha")
        self.livro.liquidar(reserva, em=em, resultado="ok", custo=Decimal(valor))

    def mes(self):
        return self.livro.mes(AGORA)

    def resultados(self):
        """(modelo, resultado da liquidação) de cada reserva do mês, na ordem; sem liquidação, "aberta"."""
        mes = self.mes()
        return [(r.modelo, mes.liquidacoes[r.id].resultado if r.id in mes.liquidacoes else "aberta")
                for r in mes.reservas.values()]

    def liquidacoes(self):
        return list(self.mes().liquidacoes.values())


class TestArquivoDaFabrica(Base):
    def test_titulares_e_substitutos_batem_com_o_adr(self):
        esperado = {
            "triagem": ("haiku-5-5", "gemini-3-8-flash", "grok-4-3"),
            "planejador": ("fable-5-2", "opus-5-5", "grok-4-7"),
            "implementador_bc": ("sonnet-5-5", "gpt-6-2-sol", "humano"),
            "implementador_a": ("opus-5-5", "gpt-6-2-astra", "fable-5-2"),
            "revisor_de_claude": ("gemini-4-argon", "grok-4-7", "gpt-6-2-astra"),
            "revisor_de_outro": ("opus-5-5", "fable-5-2", "gemini-4-argon", "grok-4-7", "gpt-6-2-astra"),
            "revisor_seguranca": ("gemini-4-argon", "opus-5-5", "grok-4-7"),
        }
        self.assertEqual({nome: p.candidatos for nome, p in ROTA.papeis.items()}, esperado)

    def test_precos_conferidos_e_fable_marcado(self):
        # Partida dobrada: mudar um preço exige mudar o arquivo e este teste, citando a fonte no PR.
        esperado = {
            "haiku-5-5": ("0.10", "0.50", None), "sonnet-5-5": ("2.00", "10.00", "0.10"),
            "opus-5-5": ("4.00", "20.00", "0.20"), "fable-5-2": ("8.00", "40.00", "0.20"),
            "gemini-4-argon": ("4.00", "20.00", "0.20"), "gemini-3-8-flash": ("1.50", "7.50", "0.15"),
            "grok-4-7": ("2.00", "6.00", "0.50"), "grok-4-3": ("1.25", "2.50", "0.20"),
            "gpt-6-2-sol": ("2.00", "10.00", "0.10"), "gpt-6-2-astra": ("8.00", "40.00", "0.40"),
        }
        conferido = {k: (str(m.preco.entrada), str(m.preco.saida),
                         None if m.preco.cache_leitura is None else str(m.preco.cache_leitura))
                     for k, m in ROTA.modelos.items()}
        self.assertEqual(conferido, esperado)
        self.assertTrue(ROTA.modelos["fable-5-2"].sem_retencao_zero)
        self.assertEqual([k for k, m in ROTA.modelos.items() if m.sem_retencao_zero], ["fable-5-2"])

    def test_todo_candidato_tem_preco_e_contexto_conferidos(self):
        sem = [(nome, c) for nome, p in ROTA.papeis.items() for c in p.candidatos if c != "humano"
               and (ROTA.modelos[c].preco is None or ROTA.modelos[c].contexto is None)]
        self.assertEqual(sem, [])

    def test_papel_de_agente_tem_executor_pelo_fornecedor(self):
        self.assertEqual(ROTA.executor(ROTA.modelos["sonnet-5-5"]), "claude-code")
        self.assertEqual(ROTA.executor(ROTA.modelos["gpt-6-2-sol"]), "codex")


class TestLeitura(unittest.TestCase):
    def test_float_do_toml_vira_decimal_exato(self):
        r = _rota('[papeis.p]\ncandidatos = ["a"]\n', f"""
[modelos.a]
fornecedor = "x"
id = "a"
contexto = 10
preco = {{ entrada = 0.10, saida = 0.30, {CONFERIDO} }}
""")
        self.assertEqual(r.modelos["a"].preco.entrada + r.modelos["a"].preco.saida, Decimal("0.40"))

    def test_erros_de_arquivo_falham_fechado(self):
        casos = {
            "candidato inexistente": '[papeis.p]\ncandidatos = ["b"]\n',
            "humano no meio": '[papeis.p]\ncandidatos = ["a", "humano", "a"]\n',
            "humano titular": '[papeis.p]\ncandidatos = ["humano"]\n',
            "campo desconhecido": '[papeis.p]\ncandidatos = ["a"]\nprioridade = 1\n',
            "repetido": '[papeis.p]\ncandidatos = ["a", "a"]\n',
        }
        for nome, texto in casos.items():
            with self.subTest(nome), self.assertRaises(ErroRoteamento):
                _rota(texto)

    def test_preco_negativo_ou_nao_finito_e_erro(self):
        for valor in ("-1", "nan", "inf"):
            with self.subTest(valor), self.assertRaisesRegex(ErroRoteamento, "finito e não negativo"):
                _rota('[papeis.p]\ncandidatos = ["a"]\n', f'[modelos.a]\nfornecedor = "x"\nid = "a"\n'
                                                          f'preco = {{ entrada = {valor}, saida = 1, {CONFERIDO} }}\n')

    def test_agente_sem_executor_para_o_fornecedor_e_erro(self):
        with self.assertRaises(ErroRoteamento):
            _rota('[papeis.p]\nagente = true\ncandidatos = ["a"]\n',
                  '[modelos.a]\nfornecedor = "google"\nid = "a"\n')


class TestEscolha(unittest.TestCase):
    def chaves(self, papel, **kw):
        e = roteamento.escolher(ROTA, papel, Tarefa(**{"tokens_entrada": 1000, **kw}))
        return [m.chave for m in e.candidatos], dict(e.pulados), e.humano_no_fim

    def test_revisor_pula_o_fornecedor_do_autor(self):
        ok, pulados, _ = self.chaves("revisor_seguranca", fornecedor_autor="anthropic")
        self.assertEqual(ok, ["gemini-4-argon", "grok-4-7"])
        self.assertIn("mesmo fornecedor", pulados["opus-5-5"])
        ok, _, _ = self.chaves("revisor_seguranca", fornecedor_autor="google")
        self.assertEqual(ok, ["opus-5-5", "grok-4-7"])

    def test_revisor_sem_autor_conhecido_e_erro(self):
        with self.assertRaises(ErroRoteamento):
            self.chaves("revisor_de_claude")

    def test_dado_pessoal_de_cliente_tira_o_fable_de_todas_as_linhas(self):
        ok, pulados, _ = self.chaves("planejador", dado_pessoal_cliente=True)
        self.assertEqual(ok[0], "opus-5-5")
        self.assertIn("retenção", pulados["fable-5-2"])
        ok, _, _ = self.chaves("revisor_de_outro", fornecedor_autor="openai", dado_pessoal_cliente=True)
        self.assertNotIn("fable-5-2", ok)
        self.assertEqual(self.chaves("planejador")[0][0], "fable-5-2")

    def test_acima_de_70_por_cento_do_contexto_pula_o_modelo(self):
        ok, pulados, _ = self.chaves("planejador", tokens_entrada=360_000)
        self.assertEqual(ok, ["fable-5-2", "opus-5-5"])
        self.assertIn("70%", pulados["grok-4-7"])
        ok, _, _ = self.chaves("planejador", tokens_entrada=350_000)  # exatamente 70% ainda cabe
        self.assertIn("grok-4-7", ok)

    def test_contexto_da_openai_e_a_entrada_maxima(self):
        ok, _, _ = self.chaves("revisor_de_claude", fornecedor_autor="anthropic", tokens_entrada=645_400)
        self.assertIn("gpt-6-2-astra", ok)  # 70% de 922 mil
        ok, pulados, _ = self.chaves("revisor_de_claude", fornecedor_autor="anthropic", tokens_entrada=645_401)
        self.assertIn("70%", pulados["gpt-6-2-astra"])

    def test_sem_preco_nunca_e_chamado(self):
        modelos = '[modelos.a]\nfornecedor = "x"\nid = "a"\ncontexto = 10\n'
        e = roteamento.escolher(_rota('[papeis.p]\ncandidatos = ["a"]\n', modelos), "p", Tarefa(1))
        self.assertEqual(e.candidatos, ())
        self.assertIn("sem preço", dict(e.pulados)["a"])

    def test_triagem_tem_os_dois_substitutos(self):
        self.assertEqual(self.chaves("triagem")[0], ["haiku-5-5", "gemini-3-8-flash", "grok-4-3"])

    def test_humano_encerra_a_lista(self):
        ok, _, humano = self.chaves("implementador_bc")
        self.assertEqual(ok, ["sonnet-5-5", "gpt-6-2-sol"])
        self.assertTrue(humano)


class TestCusto(Base):
    def test_maximo_usa_a_saida_pedida_e_nao_a_esperada(self):
        opus = ROTA.modelos["opus-5-5"]
        # 10 mil de entrada a US$ 8 (a escrita de cache, o maior preço da entrada) + 16 mil de saída a US$ 20
        self.assertEqual(custo.custo_maximo(opus, 10_000, 16_000), Decimal("0.400000"))

    def test_saida_maxima_do_fable_sozinha_passa_do_teto_de_uma_tarefa(self):
        fable = ROTA.modelos["fable-5-2"]
        self.assertEqual(custo.custo_maximo(fable, 0, 128_000), Decimal("5.120000"))
        self.assertGreater(custo.custo_maximo(fable, 0, 128_000), TETOS.tarefa)

    def test_saida_pedida_acima_do_limite_do_modelo_e_cortada(self):
        argon = ROTA.modelos["gemini-4-argon"]
        self.assertEqual(custo.saida_efetiva(argon, 128_000), 65_536)

    def test_faixa_de_preco_pela_entrada(self):
        haiku = ROTA.modelos["haiku-5-5"]
        self.assertEqual(custo.custo_maximo(haiku, 100_000, 1), Decimal("0.020001"))  # base: escrita a 0,20
        self.assertEqual(custo.custo_maximo(haiku, 100_001, 1), Decimal("0.100004"))  # acima: escrita a 1,00

    def test_faixa_do_xai_vale_a_partir_de_200_mil(self):
        grok = ROTA.modelos["grok-4-7"]
        self.assertEqual(custo.custo_maximo(grok, 199_999, 1), Decimal("0.400004"))  # 2 e 6
        self.assertEqual(custo.custo_maximo(grok, 200_000, 1), Decimal("0.800012"))  # 4 e 12, a chamada toda
        self.assertEqual(custo.custo_maximo(ROTA.modelos["grok-4-3"], 200_000, 1), Decimal("0.500005"))

    def test_faixa_da_openai_acima_de_272_mil(self):
        sol = ROTA.modelos["gpt-6-2-sol"]
        self.assertEqual(custo.custo_maximo(sol, 272_000, 1_000), Decimal("0.554000"))  # 2 e 10
        self.assertEqual(custo.custo_maximo(sol, 272_001, 1_000), Decimal("1.103004"))  # 4 e 15
        astra = ROTA.modelos["gpt-6-2-astra"]
        self.assertEqual(custo.custo_maximo(astra, 272_001, 1_000), Decimal("4.412016"))  # 16 e 60

    def test_cache_conta_para_a_faixa_e_paga_como_entrada_acima_dela(self):
        grok = ROTA.modelos["grok-4-7"]
        # 160 mil de entrada somando o cache: base, cache a 0,50
        self.assertEqual(custo.custo_real(grok, Uso(100_000, 1_000, 60_000)), Decimal("0.236000"))
        # 210 mil somando o cache: faixa longa, e o cache paga 4 como a entrada
        self.assertEqual(custo.custo_real(grok, Uso(150_000, 1_000, 60_000)), Decimal("0.852000"))

    def test_custo_real_com_cache(self):
        opus = ROTA.modelos["opus-5-5"]
        self.assertEqual(custo.custo_real(opus, Uso(entrada=1_000, saida=2_000, cache_leitura=10_000)),
                         Decimal("0.046000"))  # 0,004 + 0,040 + 0,002

    def test_arredonda_para_cima(self):
        haiku = ROTA.modelos["haiku-5-5"]
        self.assertEqual(custo.custo_real(haiku, Uso(1, 0)), Decimal("0.000001"))

    def reservar(self, tarefa, maximo):
        return self.livro.reservar(TETOS, em=AGORA, tarefa=tarefa, papel="planejador", fornecedor="anthropic",
                                   modelo="opus-5-5", tentativa=1, maximo=Decimal(maximo), sha="sha")

    def test_teto_da_tarefa_e_do_dia(self):
        self.gasto_previo("4.60", tarefa="t1")
        self.gasto_previo("14.00", tarefa="t2")
        self.gasto_previo("50", tarefa="t3", em=AGORA - timedelta(days=1))  # ontem, em UTC: não conta no dia
        reserva = self.reservar("t1", "0.20")  # 4,60 + 0,20 cabe; a reserva aberta conta pelo máximo
        self.livro.liquidar(reserva, em=AGORA, resultado="ok", custo=Decimal("0.20"))
        with self.assertRaisesRegex(TetoAtingido, "tarefa t1"):
            self.reservar("t1", "0.21")
        self.reservar("t9", "1.20")  # 4,80 + 14 + 1,20 = 20
        with self.assertRaisesRegex(TetoAtingido, "dia"):
            self.reservar("t8", "0.000001")

    def test_linha_ilegivel_falha_fechado(self):
        self.gasto_previo("1")
        with self.arquivo.open("a", encoding="utf-8") as f:
            f.write("{nao e json\n")
        with self.assertRaises(custo.ErroCusto):
            self.livro.gastos("t1", AGORA)

    def test_registro_ida_e_volta(self):
        self.gasto_previo("0.123456")
        self.assertEqual(self.liquidacoes()[0].custo_usd, Decimal("0.123456"))
        linhas = [json.loads(x) for x in self.arquivo.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(x["tipo"], x.get("custo_usd"), x.get("maximo_usd")) for x in linhas],
                         [("abertura", None, None), ("reserva", None, "0.123456"), ("liquidacao", "0.123456", None)])

    def test_tetos_do_ambiente(self):
        t = Tetos.do_ambiente({"ORQ_TETO_TAREFA_USD": "5", "ORQ_TETO_DIA_USD": "20"})
        self.assertEqual(t, Tetos(Decimal(5), Decimal(20), Decimal(100)))  # o do mês, sem variável, é 100
        t = Tetos.do_ambiente({"ORQ_TETO_TAREFA_USD": "5", "ORQ_TETO_DIA_USD": "20", "ORQ_TETO_MES_USD": "50"})
        self.assertEqual(t.mes, Decimal(50))
        for amb in ({}, {"ORQ_TETO_TAREFA_USD": "5"}, {"ORQ_TETO_TAREFA_USD": "x", "ORQ_TETO_DIA_USD": "1"},
                    {"ORQ_TETO_TAREFA_USD": "0", "ORQ_TETO_DIA_USD": "1"},
                    {"ORQ_TETO_TAREFA_USD": "NaN", "ORQ_TETO_DIA_USD": "1"},
                    {"ORQ_TETO_TAREFA_USD": "5", "ORQ_TETO_DIA_USD": "1", "ORQ_TETO_MES_USD": "-1"}):
            with self.subTest(amb), self.assertRaises(custo.ErroCusto):
                Tetos.do_ambiente(amb)


class TestChamada(Base):
    def ok(self, saida=None):
        return Resposta({"ok": True} if saida is None else saida, Uso(1_000, 500))

    def test_sucesso_registra_custo_real(self):
        cliente = ClienteFalso({"fable-5-2": [self.ok()]})
        r = self.chamar(self.pedido(), cliente)
        self.assertEqual(r.modelo.chave, "fable-5-2")
        self.assertEqual(r.custo_usd, Decimal("0.028000"))  # 1000 x 8 + 500 x 40, por milhão
        self.assertEqual(self.resultados(), [("fable-5-2", "ok")])
        self.assertEqual(self.mes().reservas[self.liquidacoes()[0].id].maximo_usd, Decimal("0.800000"))

    def test_teto_barra_antes_de_chamar_e_nao_troca_para_um_mais_barato(self):
        self.gasto_previo("4.50")
        cliente = ClienteFalso({"fable-5-2": [self.ok()], "opus-5-5": [self.ok()]})
        with self.assertRaises(TetoAtingido):
            self.chamar(self.pedido(), cliente)  # máximo do Fable: 0,16 + 0,64 = 0,80
        self.assertEqual(cliente.chamadas, [])
        self.assertEqual(self.resultados(), [("opus-5-5", "ok")])  # só o gasto prévio: nada foi reservado

    def test_redirecionamento_para_sem_tentar_de_novo_nem_trocar(self):
        cliente = ClienteFalso({"fable-5-2": [RedirecionamentoRecusado("HTTP 302"), self.ok()],
                                "opus-5-5": [self.ok()]})
        with self.assertRaises(RedirecionamentoRecusado):
            self.chamar(self.pedido(), cliente)
        self.assertEqual([m for m, _ in cliente.chamadas], ["fable-5-2"])
        self.assertEqual(self.resultados(), [("fable-5-2", "erro")])  # redirecionamento: nada foi gerado
        self.assertEqual(self.liquidacoes()[0].custo_usd, 0)

    def test_redirecionamento_na_contagem_para_antes_de_gerar(self):
        cliente = ClienteFalso({"fable-5-2": [self.ok()], "opus-5-5": [self.ok()]},
                               contagens={"fable-5-2": RedirecionamentoRecusado("HTTP 302")})
        with self.assertRaises(RedirecionamentoRecusado):
            self.chamar(self.pedido(), cliente)
        self.assertEqual((cliente.contados, cliente.chamadas), (["fable-5-2"], []))
        self.assertEqual(self.resultados(), [])  # a contagem não reserva

    def test_429_espera_o_retry_after_e_tenta_de_novo(self):
        cliente = ClienteFalso({"fable-5-2": [ErroTransitorio("429", retry_after=3, incerto=False), self.ok()]})
        self.chamar(self.pedido(), cliente)
        self.assertEqual(self.esperas, [3.0])
        self.assertEqual(self.resultados(), [("fable-5-2", "transitorio"), ("fable-5-2", "ok")])
        self.assertEqual(self.liquidacoes()[0].custo_usd, 0)  # o 429 chegou antes de gerar: não foi cobrado

    def test_sem_retry_after_usa_a_espera_padrao(self):
        cliente = ClienteFalso({"fable-5-2": [ErroTransitorio("503", incerto=False), self.ok()]})
        self.chamar(self.pedido(), cliente)
        self.assertEqual(self.esperas, [5.0])

    def test_segunda_falha_passa_ao_substituto_e_registra_a_troca(self):
        cliente = ClienteFalso({"fable-5-2": [ErroTransitorio("529", incerto=False)] * 2, "opus-5-5": [self.ok()]})
        r = self.chamar(self.pedido(), cliente)
        self.assertEqual(r.modelo.chave, "opus-5-5")
        self.assertEqual(self.resultados(), [("fable-5-2", "transitorio"), ("fable-5-2", "transitorio"),
                                             ("opus-5-5", "ok")])
        self.assertEqual(r.motivos, ("fable-5-2: erro transitório: 529",))

    def test_retry_after_longo_vai_direto_ao_substituto(self):
        cliente = ClienteFalso({"fable-5-2": [ErroTransitorio("429", retry_after=3600, incerto=False)],
                                "opus-5-5": [self.ok()]})
        r = self.chamar(self.pedido(), cliente)
        self.assertEqual(r.modelo.chave, "opus-5-5")
        self.assertEqual(self.esperas, [])
        self.assertEqual(cliente.chamadas[0][0], "fable-5-2")
        self.assertEqual(len(cliente.chamadas), 2)

    def test_recusa_cobrada_entra_no_gasto(self):
        cliente = ClienteFalso({"fable-5-2": [Recusa("cyber", Uso(1_000, 0)), self.ok()]})
        self.chamar(self.pedido(), cliente)
        recusa = self.liquidacoes()[0]
        self.assertEqual((recusa.resultado, recusa.custo_usd), ("recusa", Decimal("0.008000")))

    def test_recusa_sem_uso_conta_o_maximo(self):
        cliente = ClienteFalso({"fable-5-2": [Recusa("cyber"), self.ok()]})
        self.chamar(self.pedido(), cliente)
        recusa = self.liquidacoes()[0]
        self.assertEqual((recusa.resultado, recusa.custo_usd), ("incerto", Decimal("0.800000")))

    def test_saida_fora_do_schema_nunca_e_consertada(self):
        ruim = Resposta({"ok": "sim"}, Uso(1_000, 500))
        cliente = ClienteFalso({"fable-5-2": [ruim, ruim], "opus-5-5": [self.ok()]})
        r = self.chamar(self.pedido(schema=SCHEMA), cliente)
        self.assertEqual((r.modelo.chave, r.saida), ("opus-5-5", {"ok": True}))
        invalidas = [x for x in self.liquidacoes() if x.resultado == "saida_invalida"]
        self.assertEqual(len(invalidas), 2)
        self.assertTrue(all(x.custo_usd > 0 for x in invalidas))  # a saída ruim também foi paga

    def test_erro_definitivo_para_sem_trocar(self):
        cliente = ClienteFalso({"fable-5-2": [PermissionError("401: chave inválida")], "opus-5-5": [self.ok()]})
        with self.assertRaises(PermissionError):
            self.chamar(self.pedido(), cliente)
        self.assertEqual([c[0] for c in cliente.chamadas], ["fable-5-2"])
        # Erro inesperado: o pedido pode ter chegado ao fornecedor, então conta o máximo.
        self.assertEqual(self.resultados(), [("fable-5-2", "incerto")])
        self.assertEqual(self.liquidacoes()[0].custo_usd, Decimal("0.800000"))
        self.assertIn("erro: PermissionError", self.liquidacoes()[0].detalhe)

    def test_ninguem_atende_precisa_humano_com_o_motivo_de_cada_um(self):
        modelos = ('[modelos.a]\nfornecedor = "anthropic"\nid = "a"\ncontexto = 100000\n'
                   f'preco = {{ entrada = 1, saida = 2, {CONFERIDO} }}\n'
                   '[modelos.b]\nfornecedor = "google"\nid = "b"\ncontexto = 100000\n')
        rota = _rota('[papeis.p]\ncandidatos = ["a", "b"]\n', modelos)
        cliente = ClienteFalso({"a": [ErroTransitorio("529", incerto=False)] * 2})
        with self.assertRaises(PrecisaHumano) as ctx:
            self.chamar(self.pedido("p"), cliente, rota=rota)
        motivos = " | ".join(ctx.exception.motivos)
        self.assertIn("b: sem preço", motivos)
        self.assertIn("a: erro transitório", motivos)

    def test_triagem_passa_pelos_tres_antes_do_humano(self):
        falha = [ErroTransitorio("529", incerto=False)] * 2
        cliente = ClienteFalso({"haiku-5-5": list(falha), "gemini-3-8-flash": list(falha),
                                "grok-4-3": [ErroTransitorio("503", incerto=False), self.ok()]})
        r = self.chamar(self.pedido("triagem", max_saida=1_000), cliente)
        self.assertEqual(r.modelo.chave, "grok-4-3")
        self.assertEqual([m.split(":")[0] for m in r.motivos], ["haiku-5-5", "gemini-3-8-flash"])

    def test_custo_real_acima_do_maximo_para_tudo(self):
        enorme = Resposta({"ok": True}, Uso(100_000, 500))  # declarou 10 mil de entrada; veio 100 mil
        cliente = ClienteFalso({"fable-5-2": [enorme], "opus-5-5": [self.ok()]})
        with self.assertRaisesRegex(custo.ErroCusto, "acima do máximo"):
            self.chamar(self.pedido(), cliente)
        self.assertEqual(len(cliente.chamadas), 1)
        ultimo = self.liquidacoes()[-1]
        self.assertEqual((ultimo.resultado, ultimo.custo_usd), ("acima_do_maximo", Decimal("0.820000")))

    def test_fornecedor_sem_cliente_e_pulado_com_o_motivo(self):
        cliente = ClienteFalso({"grok-4-7": [self.ok()]}, sem_cliente=("anthropic",))
        r = self.chamar(self.pedido(), cliente)
        self.assertEqual(r.modelo.chave, "grok-4-7")
        self.assertEqual(cliente.contados, ["grok-4-7"])
        cliente = ClienteFalso({}, sem_cliente=("google", "xai", "openai"))
        with self.assertRaises(PrecisaHumano) as ctx:
            self.chamar(self.pedido("revisor_de_claude", fornecedor_autor="anthropic"), cliente)
        self.assertIn("gemini-4-argon: sem cliente para o fornecedor google", ctx.exception.motivos)
        self.assertEqual(self.resultados()[1:], [])  # ninguém foi chamado

    def test_contagem_do_fornecedor_decide_o_limite_do_contexto(self):
        # A estimativa (10 mil) cabia; a contagem do Fable (800 mil) passa de 70% de 1 milhão.
        cliente = ClienteFalso({"opus-5-5": [self.ok()]}, contagens={"fable-5-2": 800_000})
        r = self.chamar(self.pedido(), cliente)
        self.assertEqual(r.modelo.chave, "opus-5-5")
        self.assertIn("800000 tokens pela contagem do fornecedor", r.motivos[0])
        self.assertEqual(self.resultados(), [("opus-5-5", "ok")])  # o Fable nem reservou
        self.assertEqual(cliente.chamadas, [("opus-5-5", 16_000)])

    def test_contagem_do_fornecedor_entra_no_custo_maximo(self):
        self.gasto_previo("3.60")
        # Com a estimativa: 0,16 + 0,64 = 0,80 caberia. Com a contagem: 1,60 + 0,64 = 2,24 passa de 5.
        cliente = ClienteFalso({"fable-5-2": [self.ok()]}, contagens={"fable-5-2": 100_000})
        with self.assertRaises(TetoAtingido):
            self.chamar(self.pedido(), cliente)
        self.assertEqual(cliente.chamadas, [])

    def test_conta_uma_vez_por_modelo_e_erro_na_contagem_e_transitorio(self):
        cliente = ClienteFalso({"fable-5-2": [ErroTransitorio("529", incerto=False), self.ok()]})
        self.chamar(self.pedido(), cliente)
        self.assertEqual(cliente.contados, ["fable-5-2"])
        cliente = ClienteFalso({"fable-5-2": [self.ok()]}, contagens={"fable-5-2": [ErroTransitorio("529"), 1_000]})
        self.chamar(self.pedido(tarefa="t2"), cliente)
        self.assertEqual(cliente.contados, ["fable-5-2", "fable-5-2"])
        self.assertEqual(len(cliente.chamadas), 1)

    def test_resposta_que_parou_no_meio_conta_o_maximo(self):
        # O uso que chegou (1000 e 200) não é o que foi cobrado: o resto da resposta se perdeu.
        parcial = ErroTransitorio("overloaded no meio", uso=Uso(1_000, 200))
        cliente = ClienteFalso({"fable-5-2": [parcial, self.ok()]})
        self.chamar(self.pedido(), cliente)
        incerta = self.liquidacoes()[0]
        self.assertEqual((incerta.resultado, incerta.custo_usd), ("incerto", Decimal("0.800000")))
        self.assertEqual((incerta.entrada, incerta.saida), (1_000, 200))
        self.assertIn("transitorio: overloaded no meio; uso parcial", incerta.detalhe)

    def test_saida_truncada_para_tudo_e_cobra(self):
        cliente = ClienteFalso({"fable-5-2": [SaidaTruncada("max_tokens", Uso(1_000, 16_000))],
                                "opus-5-5": [self.ok()]})
        with self.assertRaises(SaidaTruncada):
            self.chamar(self.pedido(), cliente)
        self.assertEqual(cliente.chamadas, [("fable-5-2", 16_000)])
        ultimo = self.liquidacoes()[-1]
        self.assertEqual((ultimo.resultado, ultimo.custo_usd), ("truncada", Decimal("0.648000")))

    def test_papel_de_agente_nao_e_chamada_direta(self):
        with self.assertRaises(ErroRoteamento):
            self.chamar(self.pedido("implementador_a"), ClienteFalso({}))

    def test_cada_linha_do_livro_tem_os_campos_do_adr(self):
        self.chamar(self.pedido(), ClienteFalso({"fable-5-2": [self.ok()]}))
        abertura, reserva, liquidacao = [json.loads(x) for x in self.arquivo.read_text(encoding="utf-8").splitlines()]
        self.assertEqual((abertura["tipo"], abertura["mes"]), ("abertura", "2026-11"))
        self.assertEqual(set(reserva), {"tipo", "id", "em", "tarefa", "tarefa_desde", "papel", "fornecedor", "modelo",
                                        "tentativa", "maximo_usd", "sha"})
        self.assertEqual(set(liquidacao), {"tipo", "id", "em", "resultado", "entrada", "saida", "cache_leitura",
                                           "cache_escrita", "custo_usd", "duracao_s", "detalhe"})
        self.assertEqual(reserva["id"], liquidacao["id"])
        self.assertEqual(date.fromisoformat(reserva["em"][:10]), AGORA.date())


class TestLinhaDeComando(unittest.TestCase):
    def test_roteamento_mostra_ordem_e_motivos(self):
        saida = StringIO()
        with redirect_stdout(saida):
            self.assertEqual(main(["roteamento", "--dado-pessoal"]), 0)
        texto = saida.getvalue()
        self.assertIn("planejador: opus-5-5 -> grok-4-7", texto)
        self.assertIn("pulado fable-5-2: exige retenção", texto)
        self.assertIn("implementador_bc: sonnet-5-5 (claude-code) -> gpt-6-2-sol (codex) -> humano", texto)


if __name__ == "__main__":
    unittest.main()
