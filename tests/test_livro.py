"""Livro de custo com reserva (ADR 0003, decisão 2): corrida, resposta perdida, liquidação, viradas e armazéns."""
import base64
import hashlib
import json
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from fabrica import chamada, custo, roteamento
from fabrica.chamada import ErroTransitorio, Pedido, PrecisaHumano, Resposta
from fabrica.custo import ARQUIVO, ErroCusto, Livro, Mes, PrecisaResponsavel, TetoAtingido, Tetos, Uso
from fabrica.estado import (ArmazemGitHub, ArmazemPasta, ErroEstado, RespostaPerdida, VersaoDesatualizada)
from fabrica.transporte import ErroRede, RespostaHttp
from tests.test_orquestrador import ClienteFalso

AGORA = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
TETOS = Tetos(Decimal(5), Decimal(20), Decimal(100))
GRANDE = Tetos(Decimal(1000), Decimal(1000), Decimal(1000))
ROTA = roteamento.carregar()


class ArmazemMemoria:
    """Escrita condicional em memória, com trava: o mesmo contrato do GitHub, para corridas de verdade."""

    def __init__(self):
        self.arquivos: dict[str, str] = {}
        self.trava = threading.Lock()
        self.escritas = 0

    @staticmethod
    def _versao(texto):
        return hashlib.sha256(texto.encode()).hexdigest()

    def ler(self, caminho):
        with self.trava:
            texto = self.arquivos.get(caminho)
        return (None, None) if texto is None else (texto, self._versao(texto))

    def gravar(self, caminho, conteudo, versao, mensagem):
        with self.trava:
            atual = self.arquivos.get(caminho)
            if (None if atual is None else self._versao(atual)) != versao:
                raise VersaoDesatualizada(caminho)
            self.arquivos[caminho] = conteudo
            self.escritas += 1

    def listar(self, pasta):
        with self.trava:
            return sorted(c for c in self.arquivos if c.startswith(pasta + "/"))


class ArmazemComGancho(ArmazemMemoria):
    """Roda `antes` (uma vez) logo antes da primeira escrita, e pode perder a resposta da escrita."""

    def __init__(self, antes=None, perder_resposta=0, perder_sem_gravar=0):
        super().__init__()
        self.antes = antes
        self.perder_resposta = perder_resposta  # grava e diz que a resposta se perdeu
        self.perder_sem_gravar = perder_sem_gravar  # não grava e diz que a resposta se perdeu

    def gravar(self, caminho, conteudo, versao, mensagem):
        if self.antes is not None:
            antes, self.antes = self.antes, None
            antes()
        if self.perder_sem_gravar:
            self.perder_sem_gravar -= 1
            raise RespostaPerdida("tempo limite")
        super().gravar(caminho, conteudo, versao, mensagem)
        if self.perder_resposta:
            self.perder_resposta -= 1
            raise RespostaPerdida("tempo limite")


class ArmazemMemoriaSobre:
    """O mesmo armazém em memória, sem os ganchos: para o gancho de um teste gravar sem se chamar de novo."""

    def __init__(self, base):
        self.base = base

    def ler(self, caminho):
        return ArmazemMemoria.ler(self.base, caminho)

    def gravar(self, caminho, conteudo, versao, mensagem):
        return ArmazemMemoria.gravar(self.base, caminho, conteudo, versao, mensagem)


def aquecer(livro, em=AGORA):
    """Uma reserva liquidada de outra tarefa: fecha o mês anterior, para o teste olhar só a escrita seguinte."""
    liquidar(livro, reservar(livro, tarefa="aquecimento", maximo="0", em=em), "0", em=em)


def reservar(livro, tarefa="t1", maximo="1", em=AGORA, tetos=TETOS):
    return livro.reservar(tetos, em=em, tarefa=tarefa, papel="planejador", fornecedor="anthropic",
                          modelo="opus-5-5", tentativa=1, maximo=Decimal(maximo), sha="abc")


def liquidar(livro, reserva, valor="0.5", em=AGORA, resultado="ok"):
    return livro.liquidar(reserva, em=em, resultado=resultado, custo=Decimal(valor))


class TestCorrida(unittest.TestCase):
    def test_escrita_recusada_reautoriza_com_o_gasto_novo(self):
        # Dois processos leem o mesmo livro; o segundo grava primeiro. O primeiro precisa somar de novo, e então
        # o teto do dia (5) não comporta os dois (3 + 3).
        armazem = ArmazemComGancho()
        aquecer(Livro(armazem))
        tetos = Tetos(Decimal(5), Decimal(5), Decimal(100))
        armazem.antes = lambda: reservar(Livro(armazem), tarefa="t2", maximo="3", tetos=tetos)
        with self.assertRaisesRegex(TetoAtingido, "dia"):
            reservar(Livro(armazem), tarefa="t1", maximo="3", tetos=tetos)
        self.assertEqual([r.tarefa for r in Livro(armazem).folha().reservas.values()], ["aquecimento", "t2"])

    def test_escrita_recusada_que_ainda_cabe_grava_na_segunda_volta(self):
        armazem = ArmazemComGancho()
        aquecer(Livro(armazem))
        armazem.antes = lambda: reservar(Livro(armazem), tarefa="t2", maximo="3")
        reservar(Livro(armazem), tarefa="t1", maximo="3")
        self.assertEqual(len(Livro(armazem).folha().reservas), 3)

    def test_muitas_reservas_simultaneas_nunca_passam_do_teto(self):
        armazem = ArmazemMemoria()
        aquecer(Livro(armazem))
        tetos = Tetos(Decimal(100), Decimal(10), Decimal(100))  # o do dia comporta 10 de 1
        resultados = []

        def tentar(n):
            try:
                reservar(Livro(armazem, corridas=200), tarefa=f"t{n}", maximo="1", tetos=tetos)
                resultados.append("ok")
            except TetoAtingido:
                resultados.append("teto")

        threads = [threading.Thread(target=tentar, args=(n,)) for n in range(30)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(resultados.count("ok"), 10)
        self.assertEqual(Livro(armazem).gastos("x", AGORA).dia, Decimal(10))

    def test_corridas_demais_param_sem_reservar(self):
        class SempreOutro(ArmazemMemoria):
            def gravar(self, caminho, conteudo, versao, mensagem):
                raise VersaoDesatualizada(caminho)

        armazem = SempreOutro()
        with self.assertRaisesRegex(ErroCusto, "mudou 3 vezes"):
            reservar(Livro(armazem, corridas=3))
        self.assertEqual(armazem.arquivos, {})


class TestRespostaPerdida(unittest.TestCase):
    def test_reserva_que_entrou_nao_e_gravada_de_novo(self):
        armazem = ArmazemComGancho()
        livro = Livro(armazem)
        aquecer(livro)
        antes = armazem.escritas
        armazem.perder_resposta = 1
        reserva = reservar(livro)
        self.assertEqual([r.tarefa for r in livro.folha().reservas.values()], ["aquecimento", "t1"])
        self.assertIn(reserva.id, livro.folha().reservas)
        self.assertEqual(armazem.escritas - antes, 1)

    def test_reserva_que_nao_entrou_e_gravada_de_novo(self):
        armazem = ArmazemComGancho()
        aquecer(Livro(armazem))
        armazem.perder_sem_gravar = 1
        reserva = reservar(Livro(armazem))
        self.assertIn(reserva.id, Livro(armazem).folha().reservas)

    def test_abertura_sem_resposta_nao_vira_duas(self):
        armazem = ArmazemComGancho(perder_resposta=1)  # a primeira escrita é a abertura do livro
        reservar(Livro(armazem))
        texto, _ = armazem.ler(ARQUIVO)
        self.assertEqual(texto.count('"abertura"'), 1)

    def test_liquidacao_que_entrou_nao_vira_liquidacao_dupla(self):
        armazem = ArmazemComGancho()
        livro = Livro(armazem)
        reserva = reservar(livro)
        armazem.perder_resposta = 1
        liquidar(livro, reserva)
        self.assertEqual(len(livro.folha().liquidacoes), 1)

    def test_resposta_perdida_na_ultima_volta_ainda_confere_o_livro(self):
        armazem = ArmazemComGancho()
        aquecer(Livro(armazem))
        armazem.perder_resposta = 1
        reserva = reservar(Livro(armazem, corridas=1))
        self.assertIn(reserva.id, Livro(armazem).folha().reservas)


class TestLiquidacao(unittest.TestCase):
    def setUp(self):
        self.livro = Livro(ArmazemMemoria())

    def texto(self):
        return self.livro.armazem.ler(ARQUIVO)[0]

    def test_reserva_aberta_conta_o_maximo_e_a_liquidada_o_real(self):
        r = reservar(self.livro, maximo="2")
        self.assertEqual(self.livro.gastos("t1", AGORA).tarefa, Decimal(2))
        liquidar(self.livro, r, "0.3")
        self.assertEqual(self.livro.gastos("t1", AGORA), custo.Gastos(Decimal("0.3"), Decimal("0.3"), Decimal("0.3")))

    def test_liquidacao_dupla_e_erro(self):
        r = reservar(self.livro)
        liquidar(self.livro, r)
        with self.assertRaisesRegex(ErroCusto, "segunda liquidação"):
            liquidar(self.livro, r, "0.1")

    def test_custo_negativo_e_erro(self):
        r = reservar(self.livro)
        with self.assertRaises(ErroCusto):
            liquidar(self.livro, r, "-0.01")
        with self.assertRaises(ErroCusto):
            reservar(self.livro, maximo="-1")
        with self.assertRaises(ErroCusto):
            custo.custo_real(ROTA.modelos["opus-5-5"], Uso(-1, 0))

    def test_linha_com_custo_negativo_no_arquivo_e_erro(self):
        r = reservar(self.livro)
        linha = json.dumps({"tipo": "liquidacao", "id": r.id, "em": AGORA.isoformat(), "resultado": "manual",
                            "entrada": 0, "saida": 0, "cache_leitura": 0, "cache_escrita": 0, "custo_usd": "-1",
                            "duracao_s": 0, "detalhe": ""})
        with self.assertRaisesRegex(ErroCusto, "negativo"):
            Mes.ler(self.texto() + linha + "\n", ARQUIVO)

    def test_linhas_que_nao_fecham_sao_erro(self):
        reservar(self.livro)
        texto = self.texto()
        abertura, reserva = (json.loads(x) for x in texto.splitlines())
        casos = {
            "tipo desconhecido": dict(reserva, tipo="ajuste"),
            "campo a mais": dict(reserva, extra=1),
            "campo faltando": {k: v for k, v in reserva.items() if k != "maximo_usd"},
            "sem fuso": dict(reserva, id="z", em="2026-11-20T15:00:00"),
            "de outro mês": dict(reserva, id="x", em="2026-10-20T15:00:00+00:00"),
            "custo como número": dict(reserva, id="y", maximo_usd=1.5),
            "segunda abertura": abertura,
        }
        for nome, linha in casos.items():
            with self.subTest(nome), self.assertRaises(ErroCusto):
                Mes.ler(texto + json.dumps(linha) + "\n", ARQUIVO)
        with self.assertRaisesRegex(ErroCusto, "repetida"):
            Mes.ler(texto + json.dumps(reserva) + "\n", ARQUIVO)
        with self.assertRaisesRegex(ErroCusto, "começa pela abertura"):
            Mes.ler(json.dumps(reserva) + "\n", ARQUIVO)
        liquidacao = {"tipo": "liquidacao", "id": "outra", "em": AGORA.isoformat(), "resultado": "ok", "entrada": 0,
                      "saida": 0, "cache_leitura": 0, "cache_escrita": 0, "custo_usd": "0", "duracao_s": 0}
        with self.assertRaisesRegex(ErroCusto, "sem reserva"):
            Mes.ler(texto + json.dumps(liquidacao) + "\n", ARQUIVO)

    def test_conciliacao_so_depois_de_incerto_e_troca_o_valor(self):
        r = reservar(self.livro, maximo="2")
        liquidar(self.livro, r, "2", resultado="incerto")
        texto = self.texto()
        conciliacao = json.dumps({"tipo": "conciliacao", "id": r.id, "em": AGORA.isoformat(), "custo_usd": "0.4",
                                  "detalhe": "valor do console"})
        folha = Mes.ler(texto + conciliacao + "\n", ARQUIVO)
        self.assertEqual(folha.gasto(r.id), Decimal("0.4"))
        with self.assertRaisesRegex(ErroCusto, "segunda conciliação"):
            Mes.ler(texto + conciliacao + "\n" + conciliacao + "\n", ARQUIVO)
        outra = reservar(self.livro, tarefa="t2")
        liquidar(self.livro, outra)
        with self.assertRaisesRegex(ErroCusto, "incerto"):
            Mes.ler(self.texto() + conciliacao.replace(r.id, outra.id) + "\n", ARQUIVO)

    def test_reserva_aberta_da_tarefa_vai_para_o_responsavel(self):
        reservar(self.livro, maximo="0.1")  # uma execução anterior parou depois de reservar
        with self.assertRaisesRegex(PrecisaResponsavel, "está aberta"):
            reservar(self.livro, maximo="0.1")
        reservar(self.livro, tarefa="t2", maximo="0.1")  # outra tarefa segue
        self.assertEqual(len(self.livro.abertas(AGORA, "t1")), 1)

    def test_fechar_a_mao_libera_a_tarefa(self):
        r = reservar(self.livro, maximo="0.1")
        liquidar(self.livro, r, "0.05", resultado="manual")
        reservar(self.livro, maximo="0.1")


class TestViradas(unittest.TestCase):
    """A troca de mês arquiva o livro e recomeça com uma abertura que leva o que ainda conta."""

    NOV = datetime(2026, 11, 30, 23, 59, 50, tzinfo=UTC)
    DEZ = datetime(2026, 12, 1, 0, 0, 10, tzinfo=UTC)
    JAN = datetime(2027, 1, 10, tzinfo=UTC)

    def setUp(self):
        self.armazem = ArmazemMemoria()
        self.livro = Livro(self.armazem)

    def test_virada_do_dia_zera_o_teto_do_dia_e_nao_o_da_tarefa(self):
        ontem = AGORA - timedelta(days=1)
        liquidar(self.livro, reservar(self.livro, tarefa="t1", maximo="4", em=ontem), "4", em=ontem)
        liquidar(self.livro, reservar(self.livro, tarefa="t2", maximo="15", em=ontem, tetos=GRANDE), "15", em=ontem)
        gastos = self.livro.gastos("t1", AGORA)
        self.assertEqual((gastos.tarefa, gastos.dia, gastos.mes), (Decimal(4), Decimal(0), Decimal(19)))
        with self.assertRaisesRegex(TetoAtingido, "tarefa"):
            reservar(self.livro, tarefa="t1", maximo="1.01")

    def test_virada_do_mes_arquiva_e_leva_a_tarefa(self):
        liquidar(self.livro, reservar(self.livro, maximo="4", em=self.NOV), "4", em=self.NOV)
        gastos = self.livro.gastos("t1", self.DEZ)
        self.assertEqual((gastos.tarefa, gastos.dia, gastos.mes), (Decimal(4), Decimal(0), Decimal(0)))
        with self.assertRaisesRegex(TetoAtingido, "tarefa"):
            reservar(self.livro, maximo="1.01", em=self.DEZ)
        r = reservar(self.livro, maximo="1", em=self.DEZ)
        self.assertEqual(r.tarefa_desde.isoformat(), "2026-11-30")
        self.assertEqual(self.livro.folha().mes, "2026-12")
        self.assertEqual(len(self.livro.mes(self.NOV).reservas), 1)  # novembro, arquivado
        self.assertIn("custo/arquivo/2026-11.jsonl", self.armazem.arquivos)

    def test_virada_de_janeiro(self):
        r = reservar(self.livro, em=datetime(2026, 12, 31, 23, 0, tzinfo=UTC))
        liquidar(self.livro, r, em=datetime(2027, 1, 1, 1, 0, tzinfo=UTC))
        self.assertEqual(self.livro.gastos("t1", datetime(2027, 1, 1, 2, 0, tzinfo=UTC)).tarefa, Decimal("0.5"))

    def test_execucao_atrasada_para_depois_da_virada(self):
        # A (relógio em 30/11) lê o livro de novembro e pausa; B (já em 1/12) vira o mês e reserva; a escrita de
        # A é recusada pelo sha, e na volta seguinte o livro já está em dezembro: A para.
        armazem = ArmazemComGancho()
        aquecer(Livro(armazem), em=datetime(2026, 11, 20, tzinfo=UTC))
        armazem.antes = lambda: reservar(Livro(armazem), maximo="3", em=self.DEZ)
        with self.assertRaisesRegex(ErroCusto, "relógio está atrasado"):
            reservar(Livro(armazem), tarefa="t9", maximo="3", em=self.NOV)
        self.assertEqual([r.tarefa for r in Livro(armazem).folha().reservas.values()], ["t1"])

    def test_reserva_de_novembro_conta_na_tarefa_em_dezembro(self):
        reservar(self.livro, maximo="3", em=self.NOV)  # fica aberta
        with self.assertRaises(PrecisaResponsavel):
            reservar(self.livro, maximo="3", em=self.DEZ)
        [pendente] = self.livro.abertas(self.DEZ, "t1")
        self.assertEqual(pendente.mes, "2026-11")
        liquidar(self.livro, self.livro.mes(self.NOV).reservas[pendente.id], "3", em=self.DEZ)
        with self.assertRaisesRegex(TetoAtingido, "tarefa t1"):
            reservar(self.livro, maximo="3", em=self.DEZ)

    def test_reserva_aberta_atravessa_meses_vazios(self):
        # Outubro com reserva aberta; novembro e dezembro sem nenhuma execução; janeiro.
        outubro = datetime(2026, 10, 20, tzinfo=UTC)
        reservar(self.livro, tarefa="velha", maximo="30", em=outubro, tetos=GRANDE)
        with self.assertRaisesRegex(PrecisaResponsavel, "de 2026-10"):
            reservar(self.livro, tarefa="velha", maximo="1", em=self.JAN, tetos=GRANDE)
        self.assertEqual(self.livro.gastos("outra", self.JAN).mes, Decimal(30))
        with self.assertRaisesRegex(TetoAtingido, "mês 2027-01"):
            reservar(self.livro, tarefa="nova", maximo="80", em=self.JAN,
                     tetos=Tetos(Decimal(1000), Decimal(1000), Decimal(100)))

    def test_reserva_atrasada_de_um_mes_sem_livro_nao_escapa(self):
        # Achado da 3ª rodada: com um arquivo por mês, novembro sem arquivo gravava depois de janeiro sem conflito.
        # Com o livro único, a escrita atrasada esbarra no sha da virada e para.
        armazem = ArmazemComGancho()
        aquecer(Livro(armazem), em=datetime(2026, 10, 20, tzinfo=UTC))
        armazem.antes = lambda: reservar(Livro(armazem), tarefa="nova", maximo="80", em=self.JAN,
                                         tetos=Tetos(Decimal(1000), Decimal(1000), Decimal(100)))
        with self.assertRaisesRegex(ErroCusto, "relógio está atrasado"):
            reservar(Livro(armazem), tarefa="velha", maximo="30", em=datetime(2026, 11, 15, tzinfo=UTC),
                     tetos=GRANDE)

    def test_tarefa_de_outubro_nao_parece_nova_depois(self):
        for dia, tarefa in ((datetime(2026, 10, 20, tzinfo=UTC), "t1"), (datetime(2026, 11, 20, tzinfo=UTC), "t2"),
                            (datetime(2026, 12, 20, tzinfo=UTC), "t3")):
            liquidar(self.livro, reservar(self.livro, tarefa=tarefa, maximo="4", em=dia), "4", em=dia)
        with self.assertRaisesRegex(PrecisaResponsavel, "começou em 2026-10-20"):
            reservar(self.livro, tarefa="t1", maximo="1", em=self.JAN)

    def test_tarefa_nao_e_esquecida_nem_depois_de_um_ano(self):
        # Achado da 3ª rodada: com o esquecimento em 12 meses, a tarefa recuperava o orçamento inteiro.
        inicio = datetime(2026, 1, 20, tzinfo=UTC)
        liquidar(self.livro, reservar(self.livro, maximo="4", em=inicio), "4", em=inicio)
        for n in range(1, 14):
            dia = datetime(2026 + (n // 12), n % 12 + 1, 5, tzinfo=UTC)
            liquidar(self.livro, reservar(self.livro, tarefa=f"x{n}", maximo="0", em=dia), "0", em=dia)
        with self.assertRaisesRegex(PrecisaResponsavel, "começou em 2026-01-20"):
            reservar(self.livro, maximo="4", em=datetime(2027, 3, 10, tzinfo=UTC))

    def test_liquidar_reserva_trazida_corrige_o_gasto_da_tarefa(self):
        # Reserva de 3 em novembro, liquidada por 4 em dezembro (acima do máximo): a tarefa conta 4, não 3.
        r = reservar(self.livro, maximo="3", em=self.NOV)
        reservar(self.livro, tarefa="outra", maximo="0", em=self.DEZ)  # vira o mês com a reserva aberta
        liquidar(self.livro, r, "4", em=self.DEZ, resultado="acima_do_maximo")
        self.assertEqual(self.livro.gastos("t1", self.DEZ).tarefa, Decimal(4))
        with self.assertRaisesRegex(TetoAtingido, "tarefa t1"):
            reservar(self.livro, maximo="1.01", em=self.DEZ)
        # E o contrário: liquidada por menos, o orçamento volta.
        r2 = reservar(self.livro, tarefa="t2", maximo="3", em=self.DEZ)
        reservar(self.livro, tarefa="outra2", maximo="0", em=self.JAN)
        liquidar(self.livro, r2, "1", em=self.JAN)
        self.assertEqual(self.livro.gastos("t2", self.JAN).tarefa, Decimal(1))

    def test_historico_atravessa_duas_viradas_sem_contar_duas_vezes(self):
        r = reservar(self.livro, maximo="3", em=self.NOV)
        reservar(self.livro, tarefa="x", maximo="0", em=self.DEZ)
        reservar(self.livro, tarefa="y", maximo="0", em=self.JAN)  # a reserva de novembro segue aberta
        self.assertEqual(self.livro.gastos("t1", self.JAN).tarefa, Decimal(3))
        liquidar(self.livro, r, "2", em=self.JAN)
        self.assertEqual(self.livro.gastos("t1", self.JAN).tarefa, Decimal(2))
        reservar(self.livro, tarefa="z", maximo="0", em=datetime(2027, 2, 2, tzinfo=UTC))
        self.assertEqual(self.livro.gastos("t1", datetime(2027, 2, 3, tzinfo=UTC)).tarefa, Decimal(2))

    def test_livro_vazio_nao_e_primeiro_uso(self):
        liquidar(self.livro, reservar(self.livro, maximo="4"), "4")
        self.armazem.arquivos[ARQUIVO] = "  \n"  # truncado
        with self.assertRaisesRegex(ErroCusto, "existe e está vazio"):
            reservar(self.livro, maximo="4")

    def test_reserva_fechada_a_mao_depois_da_virada_libera_a_tarefa(self):
        r = reservar(self.livro, tarefa="velha", maximo="1", em=datetime(2026, 10, 20, tzinfo=UTC))
        reservar(self.livro, tarefa="outra", maximo="1", em=datetime(2026, 11, 5, tzinfo=UTC))  # vira o mês
        liquidar(self.livro, r, "0.2", em=self.DEZ, resultado="manual")
        self.assertEqual([p.tarefa for p in self.livro.abertas()], ["outra"])

    def test_reserva_aberta_de_antes_conta_no_mes_corrente(self):
        reservar(self.livro, tarefa="velha", maximo="30", em=datetime(2026, 10, 31, 23, 0, tzinfo=UTC), tetos=GRANDE)
        self.assertEqual(self.livro.gastos("t1", AGORA).mes, Decimal(30))
        tetos = Tetos(Decimal(100), Decimal(100), Decimal(50))
        with self.assertRaisesRegex(TetoAtingido, "mês 2026-11"):
            reservar(self.livro, maximo="20.01", tetos=tetos)

    def test_teto_do_mes(self):
        for n in range(4):
            dia = AGORA - timedelta(days=n + 1)
            liquidar(self.livro, reservar(self.livro, tarefa=f"t{n}", maximo="19", em=dia, tetos=GRANDE), "19",
                     em=dia)
        tetos = Tetos(Decimal(5), Decimal(20), Decimal(80))
        with self.assertRaisesRegex(TetoAtingido, "mês"):
            reservar(self.livro, tarefa="nova", maximo="4.01", tetos=tetos)  # 76 + 4,01: cabe no dia, não em 80
        reservar(self.livro, tarefa="nova", maximo="4.01")  # o de 100 comporta

    def test_virada_interrompida_retoma_com_o_livro_inteiro(self):
        # A cópia do arquivo entrou, o livro novo não (outro processo gravou no meio): a volta seguinte copia de
        # novo, com o texto mais longo, e só então recomeça o livro.
        armazem = ArmazemComGancho()
        aquecer(Livro(armazem), em=self.NOV)
        original = armazem.gravar
        estado = {"feito": False}

        def gravar(caminho, conteudo, versao, mensagem):
            original(caminho, conteudo, versao, mensagem)
            if caminho.startswith("custo/arquivo/") and not estado["feito"]:
                estado["feito"] = True
                reservar(Livro(ArmazemMemoriaSobre(armazem)), tarefa="tardia", maximo="1",
                         em=datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC))

        armazem.gravar = gravar
        reservar(Livro(armazem), tarefa="nova", maximo="1", em=self.DEZ)
        copia, _ = armazem.ler("custo/arquivo/2026-11.jsonl")
        self.assertIn('"tardia"', copia)  # a reserva que entrou no meio está no arquivo
        self.assertEqual([p.tarefa for p in Livro(armazem).abertas()], ["tardia", "nova"])

    def test_copia_que_nao_e_o_comeco_do_livro_para(self):
        aquecer(self.livro, em=self.NOV)
        self.armazem.arquivos["custo/arquivo/2026-11.jsonl"] = "outra coisa\n"
        with self.assertRaisesRegex(ErroCusto, "confira à mão"):
            reservar(self.livro, em=self.DEZ)

    def test_instante_sem_fuso_e_erro(self):
        with self.assertRaises(ErroCusto):
            reservar(self.livro, em=datetime(2026, 11, 20, 15, 0))


class TestCacheDeEscrita(unittest.TestCase):
    def test_escrita_tem_preco_proprio_e_nao_infla_a_faixa(self):
        haiku = ROTA.modelos["haiku-5-5"]
        # 60 mil de entrada + 30 mil de escrita = 90 mil: ainda na base. Antes, a escrita contava dobrada como
        # entrada (60 + 60 = 120 mil) e levava a chamada à faixa longa.
        self.assertEqual(custo.custo_real(haiku, Uso(60_000, 0, 0, 30_000)), Decimal("0.012000"))  # 0,006 + 0,006

    def test_maximo_cobre_a_entrada_toda_escrita_em_cache(self):
        opus = ROTA.modelos["opus-5-5"]
        maximo = custo.custo_maximo(opus, 10_000, 1_000)
        self.assertGreaterEqual(maximo, custo.custo_real(opus, Uso(0, 1_000, 0, 10_000)))

    def test_fornecedor_sem_preco_de_escrita_nao_muda_o_maximo(self):
        sol = ROTA.modelos["gpt-6-2-sol"]
        self.assertEqual(custo.custo_maximo(sol, 250_000, 1), Decimal("0.500010"))  # 250 mil a 2, 1 a 10


class TestChamadaComLivro(unittest.TestCase):
    def setUp(self):
        self.armazem = ArmazemMemoria()
        self.livro = Livro(self.armazem)

    def chamar(self, cliente, tarefa="t1"):
        pedido = Pedido(tarefa=tarefa, papel="planejador", sha="s", tokens_entrada=10_000, max_saida=16_000,
                        conteudo="x")
        return chamada.chamar(pedido, ROTA, cliente, self.livro, TETOS, agora=lambda: AGORA,
                              dormir=lambda _: None, relogio=lambda: 0.0)

    def test_a_chamada_so_sai_depois_da_reserva_gravada(self):
        livro = self.livro

        class Conferente(ClienteFalso):
            def chamar(self, modelo, pedido, max_saida):
                abertas = livro.abertas(AGORA, "t1")
                assert len(abertas) == 1, "chamada sem reserva gravada"
                assert livro.mes(AGORA).reservas[abertas[0].id].modelo == modelo.chave
                return super().chamar(modelo, pedido, max_saida)

        self.chamar(Conferente({"fable-5-2": [Resposta({"ok": True}, Uso(1, 1))]}))
        self.assertEqual(self.livro.abertas(AGORA), [])

    def test_livro_fora_do_ar_nao_chama(self):
        class Fora(ArmazemMemoria):
            def ler(self, caminho):
                raise ErroEstado("HTTP 503")

        self.livro = Livro(Fora())
        cliente = ClienteFalso({"fable-5-2": [Resposta({"ok": True}, Uso(1, 1))]})
        with self.assertRaises(ErroEstado):
            self.chamar(cliente)
        self.assertEqual(cliente.chamadas, [])

    def test_retomada_com_reserva_aberta_precisa_humano_sem_chamar(self):
        reservar(self.livro, maximo="0.8")
        cliente = ClienteFalso({"fable-5-2": [Resposta({"ok": True}, Uso(1, 1))]})
        with self.assertRaises(PrecisaHumano) as erro:
            self.chamar(cliente)
        self.assertIn("está aberta", erro.exception.motivos[-1])
        self.assertEqual(cliente.chamadas, [])

    def test_resposta_sem_uso_conta_o_maximo(self):
        self.chamar(ClienteFalso({"fable-5-2": [Resposta({"ok": True}, None)]}))
        [liquidacao] = list(self.livro.mes(AGORA).liquidacoes.values())
        self.assertEqual((liquidacao.resultado, liquidacao.custo_usd), ("incerto", Decimal("0.800000")))
        self.assertIn("sem uso informado", liquidacao.detalhe)

    def test_rede_que_cai_depois_do_envio_conta_o_maximo(self):
        cliente = ClienteFalso({"fable-5-2": [ErroTransitorio("rede: conexão caiu"),
                                              Resposta({"ok": True}, Uso(1, 1))]})
        self.chamar(cliente)
        primeira = list(self.livro.mes(AGORA).liquidacoes.values())[0]
        self.assertEqual((primeira.resultado, primeira.custo_usd), ("incerto", Decimal("0.800000")))

    def test_liquidacao_que_falha_deixa_a_reserva_aberta(self):
        class LiquidacaoFora(ArmazemMemoria):
            def gravar(self, caminho, conteudo, versao, mensagem):
                if '"liquidacao"' in conteudo:
                    raise ErroEstado("HTTP 403")
                super().gravar(caminho, conteudo, versao, mensagem)

        self.livro = Livro(LiquidacaoFora())
        with self.assertRaises(ErroEstado):
            self.chamar(ClienteFalso({"fable-5-2": [Resposta({"ok": True}, Uso(1, 1))]}))
        self.assertEqual(len(self.livro.abertas(AGORA, "t1")), 1)  # conta pelo máximo até o responsável fechar


# --- armazéns ------------------------------------------------------------------------------------------


class TransporteGitHub:
    """Responde por (método, caminho sem a query), na ordem, e anota cada requisição."""

    def __init__(self, respostas):
        self.respostas = list(respostas)
        self.requisicoes = []

    def enviar(self, requisicao):
        self.requisicoes.append(requisicao)
        item = self.respostas.pop(0)
        if isinstance(item, Exception):
            raise item
        status, corpo = item
        texto = corpo if isinstance(corpo, str) else json.dumps(corpo)
        return RespostaHttp(status, {}, iter(texto.split("\n")))


def arquivo_github(texto, sha="abc123"):
    return {"type": "file", "sha": sha, "encoding": "base64", "size": len(texto.encode()),
            "content": base64.encodebytes(texto.encode()).decode()}


class GitHubFalso:
    """A API de conteúdo com estado: GET devolve o arquivo e o sha; PUT grava só com o sha atual (409/422)."""

    PREFIXO = "https://api.github.com/repos/dono/fabrica-estado/contents/"

    def __init__(self):
        self.arquivos: dict[str, bytes] = {}
        self.requisicoes = []

    @staticmethod
    def _sha(dados):
        return hashlib.sha1(b"blob %d\0" % len(dados) + dados).hexdigest()  # noqa: S324 (o sha do git)

    def enviar(self, requisicao):
        self.requisicoes.append(requisicao)
        caminho = requisicao.url.removeprefix(self.PREFIXO).split("?")[0]
        atual = self.arquivos.get(caminho)
        if requisicao.metodo == "GET" and "/" not in caminho:  # listagem da pasta
            nomes = [c.split("/", 1)[1] for c in self.arquivos if c.startswith(caminho + "/")]
            if not nomes:
                return RespostaHttp(404, {}, iter(['{"message": "Not Found"}']))
            corpo = [{"type": "file", "name": n, "path": f"{caminho}/{n}"} for n in nomes]
            return RespostaHttp(200, {}, iter([json.dumps(corpo)]))
        if requisicao.metodo == "GET":
            if atual is None:
                return RespostaHttp(404, {}, iter(['{"message": "Not Found"}']))
            corpo = {"type": "file", "sha": self._sha(atual), "encoding": "base64", "size": len(atual),
                     "content": base64.encodebytes(atual).decode()}
            return RespostaHttp(200, {}, iter(json.dumps(corpo).split("\n")))
        pedido = json.loads(requisicao.corpo)
        if atual is not None and "sha" not in pedido:
            return RespostaHttp(422, {}, iter([json.dumps({"message": "Invalid request. sha wasn't supplied."})]))
        if atual is not None and pedido["sha"] != self._sha(atual) or atual is None and "sha" in pedido:
            return RespostaHttp(409, {}, iter([json.dumps({"message": f"{caminho} does not match"})]))
        self.arquivos[caminho] = base64.b64decode(pedido["content"])
        return RespostaHttp(201 if atual is None else 200, {}, iter(["{}"]))


class TestArmazemGitHub(unittest.TestCase):
    def armazem(self, *respostas):
        t = TransporteGitHub(respostas)
        return ArmazemGitHub("dono/fabrica-estado", "tok-segredo", t), t

    def test_le_o_arquivo_e_o_sha(self):
        a, t = self.armazem((200, arquivo_github("linha\n")))
        self.assertEqual(a.ler("custo/2026-11.jsonl"), ("linha\n", "abc123"))
        r = t.requisicoes[0]
        self.assertEqual((r.metodo, r.url),
                         ("GET", "https://api.github.com/repos/dono/fabrica-estado/contents/custo/2026-11.jsonl?ref=main"))
        self.assertEqual(r.cabecalhos["accept"], "application/vnd.github.object+json")  # aceita acima de 1 MB
        self.assertEqual(r.cabecalhos["authorization"], "Bearer tok-segredo")

    def test_arquivo_que_nao_existe(self):
        a, _ = self.armazem((404, {"message": "Not Found"}))
        self.assertEqual(a.ler("custo/2026-11.jsonl"), (None, None))

    def test_arquivo_acima_de_1_mb_vem_pelo_blob(self):
        grande = {"type": "file", "sha": "s1", "encoding": "none", "size": 2_000_000, "content": ""}
        blob = {"sha": "s1", "encoding": "base64", "content": base64.b64encode(b"x\n").decode()}
        a, t = self.armazem((200, grande), (200, blob))
        self.assertEqual(a.ler("custo/2026-11.jsonl"), ("x\n", "s1"))
        self.assertTrue(t.requisicoes[1].url.endswith("/git/blobs/s1"))

    def test_grava_com_o_sha_lido(self):
        a, t = self.armazem((200, {"content": {}}))
        a.gravar("custo/2026-11.jsonl", "a\n", "abc123", "custo: reserva x")
        corpo = json.loads(t.requisicoes[0].corpo)
        self.assertEqual((t.requisicoes[0].metodo, corpo["sha"], corpo["branch"]), ("PUT", "abc123", "main"))
        self.assertEqual(base64.b64decode(corpo["content"]), b"a\n")

    def test_arquivo_novo_vai_sem_sha(self):
        a, t = self.armazem((201, {"content": {}}))
        a.gravar("custo/2026-11.jsonl", "a\n", None, "m")
        self.assertNotIn("sha", json.loads(t.requisicoes[0].corpo))

    def test_sha_desatualizado_e_corrida(self):
        # Resposta montada a partir da documentação (409 Conflict) e do texto que a API devolve; conferir com o
        # repositório de estado de verdade quando ele existir.
        conflito = {"message": "custo/2026-11.jsonl does not match abc123", "status": "409"}
        a, _ = self.armazem((409, conflito))
        with self.assertRaises(VersaoDesatualizada):
            a.gravar("custo/2026-11.jsonl", "a\n", "abc123", "m")
        criado_junto = {"message": "Invalid request.\n\n\"sha\" wasn't supplied.", "status": "422"}
        a, _ = self.armazem((422, criado_junto))
        with self.assertRaises(VersaoDesatualizada):
            a.gravar("custo/2026-11.jsonl", "a\n", None, "m")

    def test_outros_erros_nao_sao_corrida(self):
        a, _ = self.armazem((422, {"message": "Invalid request. content is not valid Base64"}))
        with self.assertRaises(ErroEstado) as erro:
            a.gravar("custo/2026-11.jsonl", "a\n", None, "m")
        self.assertNotIsInstance(erro.exception, (VersaoDesatualizada, RespostaPerdida))
        a, _ = self.armazem((403, {"message": "Resource not accessible by integration"}))
        with self.assertRaises(ErroEstado):
            a.gravar("custo/2026-11.jsonl", "a\n", None, "m")

    def test_escrita_sem_resposta_e_resposta_perdida(self):
        for item in (ErroRede("tempo limite"), (502, "<html>")):
            a, _ = self.armazem(item)
            with self.subTest(item), self.assertRaises(RespostaPerdida):
                a.gravar("custo/2026-11.jsonl", "a\n", "abc123", "m")

    def test_leitura_que_falha_para(self):
        for item in (ErroRede("caiu"), (500, "x"), (200, {"type": "dir"}), (200, {"type": "file", "sha": "s",
                                                                                     "encoding": "base64",
                                                                                     "content": "@@@", "size": 3})):
            a, _ = self.armazem(item)
            with self.subTest(item), self.assertRaises(ErroEstado):
                a.ler("custo/2026-11.jsonl")

    def test_token_nunca_aparece(self):
        a, _ = self.armazem()
        self.assertNotIn("tok-segredo", repr(a))

    def test_configuracao(self):
        with self.assertRaises(ErroEstado):
            ArmazemGitHub("sem-barra", "tok")
        with self.assertRaises(ErroEstado):
            ArmazemGitHub("dono/repo", " ")
        a = ArmazemGitHub.do_ambiente({"ORQ_ESTADO_REPO": "dono/fabrica-estado", "ORQ_ESTADO_TOKEN": "t",
                                       "ORQ_ESTADO_BRANCH": "livro"})
        self.assertEqual((a.repo, a.branch), ("dono/fabrica-estado", "livro"))

    def test_caminho_fora_do_formato_e_recusado(self):
        a, t = self.armazem()
        for caminho in ("../segredo.jsonl", "custo/2026-11.txt", "custo/../../x.jsonl", "/custo/a.jsonl"):
            with self.subTest(caminho), self.assertRaises(ErroEstado):
                a.ler(caminho)
        self.assertEqual(t.requisicoes, [])

    def test_livro_inteiro_pelo_github(self):
        # Reserva e liquidação contra um GitHub falso com estado: leitura, escrita com sha, recusa por sha.
        servidor = GitHubFalso()
        a = ArmazemGitHub("dono/fabrica-estado", "tok", servidor)
        livro = Livro(a)
        r = reservar(livro)
        liquidar(livro, r)
        self.assertEqual(set(servidor.arquivos), {"custo/livro.jsonl"})
        self.assertEqual(livro.gastos("t1", AGORA).tarefa, Decimal("0.5"))
        self.assertTrue(all(r.metodo in ("GET", "PUT") for r in servidor.requisicoes))
        self.assertTrue(all(r.cabecalhos["accept"] == "application/vnd.github.object+json"
                            for r in servidor.requisicoes if r.metodo == "GET" and ".jsonl" in r.url))

    def test_corrida_pelo_github_recusa_o_sha_velho(self):
        servidor = GitHubFalso()
        a = ArmazemGitHub("dono/fabrica-estado", "tok", servidor)
        aquecer(Livro(a))
        texto, sha = a.ler(ARQUIVO)
        a.gravar(ARQUIVO, texto + "\n", sha, "outro processo")
        with self.assertRaises(VersaoDesatualizada):
            a.gravar(ARQUIVO, texto, sha, "este processo")


class TestArmazemPasta(unittest.TestCase):
    def test_escrita_condicional(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = ArmazemPasta(Path(tmp))
            self.assertEqual(a.ler("custo/2026-11.jsonl"), (None, None))
            a.gravar("custo/2026-11.jsonl", "a\n", None, "m")
            texto, versao = a.ler("custo/2026-11.jsonl")
            with self.assertRaises(VersaoDesatualizada):
                a.gravar("custo/2026-11.jsonl", "b\n", None, "m")
            a.gravar("custo/2026-11.jsonl", texto + "b\n", versao, "m")
            with self.assertRaises(VersaoDesatualizada):
                a.gravar("custo/2026-11.jsonl", "c\n", versao, "m")
            self.assertEqual(a.ler("custo/2026-11.jsonl")[0], "a\nb\n")
            self.assertEqual(sorted(p.name for p in (Path(tmp) / "custo").iterdir()), ["2026-11.jsonl"])

    def test_caminho_fora_do_formato(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ErroEstado):
            ArmazemPasta(Path(tmp)).ler("../fora.jsonl")


if __name__ == "__main__":
    unittest.main()
