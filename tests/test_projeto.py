"""Leitura do `.fabrica/projeto.toml`: chave desconhecida é erro (revisão de 23/11/2026)."""
import tempfile
import unittest
from pathlib import Path

from fabrica.projeto import ErroProjeto, ler

BASE = 'nome = "exemplo"\nmodo = "desenvolvimento"\ncamada = "web-marketing"\n'


class TestProjeto(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.raiz = Path(self._tmp.name)
        (self.raiz / ".fabrica").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def ler(self, texto: str):
        (self.raiz / ".fabrica" / "projeto.toml").write_text(texto, encoding="utf-8")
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

    def test_classe_b_nao_se_declara(self):
        with self.assertRaisesRegex(ErroProjeto, r"'classes\.b'"):
            self.ler(BASE + '[classes]\nb = ["src/**"]\n')

    def test_sem_classes_continua_valido(self):
        p = self.ler(BASE)
        self.assertEqual((p.classe_a, p.classe_c), ((), ()))
