"""Papel de revisão derivado do autor e validade dos preços (revisão de 23/11/2026)."""
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, date, datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

from fabrica import chamada, roteamento
from fabrica.__main__ import main
from fabrica.chamada import Pedido, PrecisaHumano, Resposta
from fabrica.custo import Livro, Tetos, Uso
from fabrica.roteamento import ErroRoteamento, Tarefa, escolher, papel_de_revisao, precos_para_conferir
from tests.test_orquestrador import CONFERIDO, ClienteFalso

ROTA = roteamento.carregar()

CABECALHO = ('limite_contexto = 0.7\nespera_padrao_s = 5\nespera_maxima_s = 60\n'
             '[executores]\nanthropic = "claude-code"\nopenai = "codex"\n')
MODELOS = (f'[modelos.a]\nfornecedor = "anthropic"\nid = "a"\ncontexto = 100000\n'
           f'preco = {{ entrada = 1, saida = 2, {CONFERIDO} }}\n'
           f'[modelos.o]\nfornecedor = "openai"\nid = "o"\ncontexto = 100000\n'
           f'preco = {{ entrada = 1, saida = 2, {CONFERIDO} }}\n'
           f'[modelos.g]\nfornecedor = "google"\nid = "g"\ncontexto = 100000\n'
           f'preco = {{ entrada = 1, saida = 2, {CONFERIDO} }}\n')
REVISORES = ('[papeis.rev_a]\nrevisor = true\nrevisa = "pr"\npara_autores = ["anthropic"]\ncandidatos = ["g", "o"]\n'
             '[papeis.rev_o]\nrevisor = true\nrevisa = "pr"\npara_autores = ["openai", "google"]\n'
             'candidatos = ["a", "g"]\n')


def rota(papeis: str = REVISORES, modelos: str = MODELOS) -> roteamento.Roteamento:
    return roteamento.ler(CABECALHO + modelos + papeis)


class TestPapelDeRevisao(unittest.TestCase):
    def test_o_arquivo_real_deriva_o_papel_do_autor(self):
        self.assertEqual(papel_de_revisao(ROTA, "pr", "anthropic"), "revisor_de_claude")
        for autor in ("openai", "google", "xai"):
            with self.subTest(autor):
                self.assertEqual(papel_de_revisao(ROTA, "pr", autor), "revisor_de_outro")
                self.assertEqual(papel_de_revisao(ROTA, "seguranca", autor), "revisor_seguranca")
        self.assertEqual(papel_de_revisao(ROTA, "seguranca", "anthropic"), "revisor_seguranca")

    def test_papel_pedido_para_o_autor_errado_e_erro_que_aponta_o_certo(self):
        with self.assertRaisesRegex(ErroRoteamento, "o papel para esse autor é revisor_de_claude"):
            escolher(ROTA, "revisor_de_outro", Tarefa(1000, "anthropic"))
        with self.assertRaisesRegex(ErroRoteamento, "o papel para esse autor é revisor_de_outro"):
            escolher(ROTA, "revisor_de_claude", Tarefa(1000, "openai"))

    def test_autor_sem_papel_e_erro(self):
        with self.assertRaises(ErroRoteamento):
            papel_de_revisao(ROTA, "pr", "mistral")

    def test_arquivo_montado(self):
        r = rota()
        self.assertEqual(papel_de_revisao(r, "pr", "google"), "rev_o")
        self.assertEqual([m.chave for m in escolher(r, "rev_o", Tarefa(1000, "openai")).candidatos], ["a", "g"])

    def test_erros_de_arquivo(self):
        casos = {
            "revisor sem revisa": '[papeis.r]\nrevisor = true\npara_autores = ["anthropic", "openai"]\n'
                                  'candidatos = ["g"]\n',
            "revisa inválido": '[papeis.r]\nrevisor = true\nrevisa = "codigo"\n'
                               'para_autores = ["anthropic", "openai"]\ncandidatos = ["g"]\n',
            "sem para_autores": '[papeis.r]\nrevisor = true\nrevisa = "pr"\ncandidatos = ["g"]\n',
            "para_autores vazio": '[papeis.r]\nrevisor = true\nrevisa = "pr"\npara_autores = []\ncandidatos = ["g"]\n',
            "fornecedor desconhecido": '[papeis.r]\nrevisor = true\nrevisa = "pr"\n'
                                       'para_autores = ["anthropic", "openai", "mistral"]\ncandidatos = ["g"]\n',
            "fornecedor repetido": '[papeis.r]\nrevisor = true\nrevisa = "pr"\n'
                                   'para_autores = ["anthropic", "openai", "openai"]\ncandidatos = ["g"]\n',
            "revisa fora de revisor": '[papeis.r]\nrevisa = "pr"\ncandidatos = ["g"]\n',
            "dois papéis para o mesmo autor": REVISORES + '[papeis.r]\nrevisor = true\nrevisa = "pr"\n'
                                              'para_autores = ["anthropic"]\ncandidatos = ["o"]\n',
            "implementador sem revisor": '[papeis.r]\nrevisor = true\nrevisa = "pr"\n'
                                         'para_autores = ["anthropic"]\ncandidatos = ["g"]\n',
        }
        for nome, papeis in casos.items():
            with self.subTest(nome), self.assertRaises(ErroRoteamento):
                rota(papeis)

    def test_comando_mostra_que_o_papel_nao_vale_para_o_autor(self):
        saida = StringIO()
        with redirect_stdout(saida):
            self.assertEqual(main(["roteamento", "--autor", "openai"]), 0)
        self.assertIn("revisor_de_claude: não revisa PR de openai", saida.getvalue())


def modelo_com_preco(extra: str) -> str:
    return (f'[modelos.a]\nfornecedor = "anthropic"\nid = "a"\ncontexto = 100000\n'
            f'[modelos.a.preco]\nentrada = 1\nsaida = 2\n{extra}')


PAPEL = '[papeis.p]\ncandidatos = ["a"]\n'
VALIDO = 'fonte = "https://exemplo.invalid/precos"\nconferido_em = 2026-11-20\nvalido_ate = 2026-11-30\n'


class TestValidadeDosPrecos(unittest.TestCase):
    def test_erros_de_arquivo(self):
        casos = {
            "sem conferido_em": 'fonte = "https://exemplo.invalid/precos"\n',
            "sem fonte": "conferido_em = 2026-11-20\n",
            "fonte sem https": 'fonte = "http://exemplo.invalid/precos"\nconferido_em = 2026-11-20\n',
            "data com horário": 'fonte = "https://exemplo.invalid/precos"\nconferido_em = 2026-11-20T10:00:00\n',
            "data como texto": 'fonte = "https://exemplo.invalid/precos"\nconferido_em = "2026-11-20"\n',
            "validade antes da conferência": 'fonte = "https://exemplo.invalid/precos"\nconferido_em = 2026-11-20\n'
                                             'valido_ate = 2026-11-19\n',
        }
        for nome, extra in casos.items():
            with self.subTest(nome), self.assertRaises(ErroRoteamento):
                roteamento.ler(CABECALHO + modelo_com_preco(extra) + PAPEL)

    def test_preco_vencido_tira_o_modelo_da_fila_no_dia_seguinte(self):
        r = roteamento.ler(CABECALHO + modelo_com_preco(VALIDO) + PAPEL)
        ultimo_dia = escolher(r, "p", Tarefa(1000, hoje=date(2026, 11, 30)))
        self.assertEqual([m.chave for m in ultimo_dia.candidatos], ["a"])
        vencido = escolher(r, "p", Tarefa(1000, hoje=date(2026, 12, 1)))
        self.assertEqual(vencido.candidatos, ())
        self.assertIn("válido só até 2026-11-30", vencido.pulados[0][1])

    def test_a_chamada_usa_o_dia_dela_para_a_validade(self):
        r = roteamento.ler(CABECALHO + modelo_com_preco(VALIDO) + PAPEL)
        with tempfile.TemporaryDirectory() as tmp:
            livro = Livro(Path(tmp) / "custo.jsonl")
            pedido = Pedido(tarefa="t", papel="p", sha="s", tokens_entrada=1000, max_saida=100, conteudo="x")
            cliente = ClienteFalso({"a": [Resposta({"ok": True}, Uso(10, 10))]})
            depois = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
            with self.assertRaises(PrecisaHumano):
                chamada.chamar(pedido, r, cliente, livro, Tetos(Decimal(5), Decimal(20)), agora=lambda: depois,
                               dormir=lambda _: None, relogio=lambda: 0.0)
            self.assertEqual(cliente.chamadas, [])

    def test_avisos_de_preco(self):
        r = roteamento.ler(CABECALHO + modelo_com_preco(VALIDO) + PAPEL)
        self.assertEqual(precos_para_conferir(r, date(2026, 11, 30)), [])
        self.assertIn("válido só até", precos_para_conferir(r, date(2026, 12, 1))[0][1])
        antigo = roteamento.ler(CABECALHO + modelo_com_preco(
            'fonte = "https://exemplo.invalid/precos"\nconferido_em = 2026-11-20\n') + PAPEL)
        self.assertEqual(precos_para_conferir(antigo, date(2027, 2, 18)), [])  # 90 dias
        self.assertIn("há mais de 90 dias", precos_para_conferir(antigo, date(2027, 2, 19))[0][1])

    def test_o_arquivo_real_tem_fonte_e_data_em_todo_preco(self):
        for chave, m in ROTA.modelos.items():
            with self.subTest(chave):
                self.assertIsNotNone(m.preco)
                self.assertTrue(m.preco.fonte.startswith("https://"))
                self.assertIsNotNone(m.preco.conferido_em)
