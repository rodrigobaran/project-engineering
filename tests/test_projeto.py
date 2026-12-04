"""Leitura do `.fabrica/projeto.toml`: chave desconhecida é erro (revisão de 23/11/2026)."""
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from fabrica import sincronizar
from fabrica.__main__ import main
from fabrica.projeto import ErroProjeto, ler

BASE = 'nome = "exemplo"\nmodo = "desenvolvimento"\ncamada = "web-marketing"\n'


class TestProjeto(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.raiz = Path(self._tmp.name)
        (self.raiz / ".fabrica").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def escrever(self, texto: str) -> None:
        (self.raiz / ".fabrica" / "projeto.toml").write_text(texto, encoding="utf-8")

    def ler(self, texto: str):
        self.escrever(texto)
        return ler(self.raiz)

    def test_arquivo_valido(self):
        p = self.ler(BASE + '[classes]\na = ["src/pagamento/**"]\nc = ["docs/**"]\n')
        self.assertEqual((p.classe_a, p.classe_c), (("src/pagamento/**",), ("docs/**",)))

    def test_classe_no_singular_e_erro_com_sugestao(self):
        """O caso que motivou a regra: antes, os caminhos A ficavam vazios em silêncio."""
        with self.assertRaisesRegex(ErroProjeto, r"'classe'.*quis dizer 'classes'"):
            self.ler(BASE + '[classe]\na = ["src/pagamento/**"]\n')

    def test_chave_desconhecida_no_topo(self):
        with self.assertRaisesRegex(ErroProjeto, "chave desconhecida 'camda'"):
            self.ler(BASE + 'camda = "x"\n')

    def test_chave_desconhecida_em_classes(self):
        with self.assertRaisesRegex(ErroProjeto, r"'classes\.A'"):
            self.ler(BASE + '[classes]\nA = ["src/**"]\n')

    def test_classe_b_do_projeto(self):
        p = self.ler(BASE + '[classes]\nb = ["site/src/pages/**"]\n')
        self.assertEqual((p.classe_a, p.classe_b, p.classe_c), ((), ("site/src/pages/**",), ()))
        with self.assertRaisesRegex(ErroProjeto, r"'classes\.b'"):
            self.ler(BASE + '[classes]\nb = "site/src/pages/**"\n')  # texto, não lista

    def test_sem_classes_continua_valido(self):
        p = self.ler(BASE)
        self.assertEqual((p.classe_a, p.classe_b, p.classe_c), ((), (), ()))

    def test_casos_parecidos(self):
        casos = {
            "caixa no topo": BASE + 'Nome = "x"\n',
            "tabela aninhada desconhecida": BASE + '[classes.extra]\nx = ["a"]\n',
            "classes.a como tabela": BASE + '[classes.a]\nx = ["a"]\n',
            "classes.a como texto": BASE + '[classes]\na = "src/**"\n',
            "classes como lista": BASE + 'classes = ["src/**"]\n',
            "lista de tabelas": BASE + '[[classes]]\na = ["src/**"]\n',
        }
        for nome, texto in casos.items():
            with self.subTest(nome), self.assertRaises(ErroProjeto):
                self.ler(texto)

    def test_comando_classe_falha_com_codigo_2_antes_de_calcular(self):
        self.escrever(BASE + '[classe]\na = ["src/**"]\n')
        saida, erro = StringIO(), StringIO()
        with redirect_stdout(saida), redirect_stderr(erro):
            codigo = main(["classe", str(self.raiz), "--arquivos", "src/pagamento/x.py"])
        self.assertEqual(codigo, 2)
        self.assertIn("quis dizer 'classes'", erro.getvalue())
        self.assertNotIn("classe calculada", saida.getvalue())

    def test_sincronizar_recusa_antes_de_escrever(self):
        self.escrever(BASE + 'camda = "x"\n')
        antes = sorted(p.relative_to(self.raiz) for p in self.raiz.rglob("*"))
        with self.assertRaises(ErroProjeto):
            sincronizar.sincronizar(self.raiz, sha="0" * 40)
        self.assertEqual(sorted(p.relative_to(self.raiz) for p in self.raiz.rglob("*")), antes)
