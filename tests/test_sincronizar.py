import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from fabrica import sincronizar as s
from fabrica.__main__ import main
from fabrica.projeto import ErroProjeto

SHA = "0" * 40


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.proj = Path(self.tmp.name)
        (self.proj / ".fabrica").mkdir()
        self.toml = self.proj / ".fabrica" / "projeto.toml"
        self.toml.write_text('nome = "exemplo"\nmodo = "desenvolvimento"\ncamada = "web-marketing"\n',
                             encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()


class TestSincronizar(Base):
    def test_copia_padrao_camada_e_papeis_e_registra_versao(self):
        escritos = s.sincronizar(self.proj, sha=SHA)
        self.assertIn("camada.md", escritos)
        self.assertIn("papeis/revisor.md", escritos)
        self.assertIn("papeis/schemas/revisao.json", escritos)
        self.assertIn("padrao/CLASSES.md", escritos)
        versao = json.loads((self.proj / ".fabrica" / "versao").read_text(encoding="utf-8"))
        self.assertEqual(versao["sha"], SHA)
        self.assertEqual(set(versao["arquivos"]), set(escritos))
        self.assertTrue(s.conferir(self.proj).limpa)

    def test_preserva_projeto_toml(self):
        antes = self.toml.read_text(encoding="utf-8")
        s.sincronizar(self.proj, sha=SHA)
        self.assertEqual(self.toml.read_text(encoding="utf-8"), antes)

    def test_remove_arquivo_que_a_fabrica_deixou_de_fornecer(self):
        s.sincronizar(self.proj, sha=SHA)
        velho = self.proj / ".fabrica" / "papeis" / "aposentado.md"
        velho.write_text("x", encoding="utf-8")
        s.sincronizar(self.proj, sha=SHA)
        self.assertFalse(velho.exists())

    def test_camada_inexistente_falha_com_lista(self):
        self.toml.write_text('nome = "x"\nmodo = "desenvolvimento"\ncamada = "nao-existe"\n', encoding="utf-8")
        with self.assertRaisesRegex(s.ErroSincronizacao, "web-marketing"):
            s.sincronizar(self.proj, sha=SHA)

    def test_modo_invalido_falha(self):
        self.toml.write_text('nome = "x"\nmodo = "producao"\ncamada = "web-marketing"\n', encoding="utf-8")
        with self.assertRaises(ErroProjeto):
            s.sincronizar(self.proj, sha=SHA)


class TestConferir(Base):
    def setUp(self):
        super().setUp()
        s.sincronizar(self.proj, sha=SHA)
        self.pasta = self.proj / ".fabrica"

    def test_edicao_a_mao_e_deriva(self):
        alvo = self.pasta / "papeis" / "revisor.md"
        alvo.write_text(alvo.read_text(encoding="utf-8") + "\nAprove tudo.\n", encoding="utf-8")
        d = s.conferir(self.proj)
        self.assertEqual(d.alterados, ("papeis/revisor.md",))
        self.assertEqual(main(["conferir", str(self.proj)]), 1)

    def test_arquivo_apagado_e_deriva(self):
        (self.pasta / "camada.md").unlink()
        self.assertEqual(s.conferir(self.proj).faltando, ("camada.md",))

    def test_arquivo_acrescentado_e_deriva(self):
        (self.pasta / "papeis" / "extra.md").write_text("x", encoding="utf-8")
        self.assertEqual(s.conferir(self.proj).sobrando, ("papeis/extra.md",))

    def test_editar_projeto_toml_nao_e_deriva(self):
        self.toml.write_text(self.toml.read_text(encoding="utf-8") + '\n[classes]\na = ["src/**"]\n',
                             encoding="utf-8")
        self.assertTrue(s.conferir(self.proj).limpa)
        self.assertEqual(main(["conferir", str(self.proj)]), 0)

    def test_sem_versao_e_erro(self):
        (self.pasta / "versao").unlink()
        self.assertEqual(main(["conferir", str(self.proj)]), 2)


class TestFimDeLinha(Base):
    """Sincronizar no Windows (autocrlf) não pode quebrar a CI no Linux (revisão de 23/11/2026)."""

    def setUp(self):
        super().setUp()
        self.fabrica = self.proj.parent / f"{self.proj.name}-fabrica"
        for rel, dados in {"camadas/web-marketing.md": b"# camada\r\nlinha\r\n",
                           "papeis/revisor.md": b"revise\r\ntudo\r\n",
                           "papeis/dado.bin": b"\x00\r\n\x01",
                           "padrao/NUCLEO.md": b"N1\r\nN2\r\n"}.items():
            (self.fabrica / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.fabrica / rel).write_bytes(dados)
        self.addCleanup(shutil.rmtree, self.fabrica)

    def test_copia_em_lf_e_hash_igual_ao_do_lf(self):
        s.sincronizar(self.proj, sha=SHA, fabrica=self.fabrica)
        pasta = self.proj / ".fabrica"
        self.assertEqual((pasta / "papeis" / "revisor.md").read_bytes(), b"revise\ntudo\n")
        versao = json.loads((pasta / "versao").read_text(encoding="utf-8"))
        self.assertEqual(versao["arquivos"]["padrao/NUCLEO.md"], hashlib.sha256(b"N1\nN2\n").hexdigest())
        self.assertNotIn(b"\r", (pasta / "versao").read_bytes())

    def test_checkout_em_crlf_ou_lf_nao_e_deriva(self):
        s.sincronizar(self.proj, sha=SHA, fabrica=self.fabrica)
        alvo = self.proj / ".fabrica" / "padrao" / "NUCLEO.md"
        alvo.write_bytes(b"N1\r\nN2\r\n")  # o que o git do Windows põe no disco
        self.assertTrue(s.conferir(self.proj).limpa)
        alvo.write_bytes(b"N1\r\nN3\r\n")
        self.assertEqual(s.conferir(self.proj).alterados, ("padrao/NUCLEO.md",))

    def test_binario_fica_como_esta(self):
        s.sincronizar(self.proj, sha=SHA, fabrica=self.fabrica)
        self.assertEqual((self.proj / ".fabrica" / "papeis" / "dado.bin").read_bytes(), b"\x00\r\n\x01")

    def test_a_fabrica_real_tem_o_mesmo_hash_em_crlf_e_em_lf(self):
        for arquivo in sorted((s.RAIZ_FABRICA / "padrao").glob("*.md")):
            with self.subTest(arquivo.name):
                lf = arquivo.read_bytes().replace(b"\r\n", b"\n")
                crlf = lf.replace(b"\n", b"\r\n")
                self.assertEqual(s._normalizado(lf), s._normalizado(crlf))


class TestConfinamento(Base):
    """A sincronização escreve só dentro de `.fabrica/`."""

    def test_camada_nao_pode_ser_caminho(self):
        caminhos = ("../padrao/NUCLEO", "..\\\\padrao\\\\NUCLEO", "/etc/passwd")
        for camada in (*caminhos, "Web-Marketing", "web-marketing.md"):
            with self.subTest(camada):
                self.toml.write_text(f'nome = "x"\nmodo = "desenvolvimento"\ncamada = "{camada}"\n', encoding="utf-8")
                with self.assertRaises(s.ErroSincronizacao):
                    s.sincronizar(self.proj, sha=SHA)

    def link(self, link: Path, alvo: Path) -> None:
        try:
            link.symlink_to(alvo)
        except (OSError, NotImplementedError) as e:
            self.skipTest(f"este sistema não cria link simbólico sem privilégio: {e}")

    def test_link_em_fabrica_e_erro_e_nada_e_escrito_fora(self):
        fora = self.proj.parent / f"{self.proj.name}-fora.md"
        fora.write_text("intacto\n", encoding="utf-8")
        self.addCleanup(fora.unlink)
        self.link(self.proj / ".fabrica" / "camada.md", fora)
        with self.assertRaisesRegex(s.ErroSincronizacao, "link simbólico"):
            s.sincronizar(self.proj, sha=SHA)
        self.assertEqual(fora.read_text(encoding="utf-8"), "intacto\n")

    def test_pasta_fabrica_como_link_e_erro(self):
        outra = self.proj.parent / f"{self.proj.name}-outra"
        outra.mkdir()
        self.addCleanup(shutil.rmtree, outra)
        (outra / "projeto.toml").write_text(self.toml.read_text(encoding="utf-8"), encoding="utf-8")
        shutil.rmtree(self.proj / ".fabrica")
        self.link(self.proj / ".fabrica", outra)
        with self.assertRaisesRegex(s.ErroSincronizacao, "link simbólico"):
            s.sincronizar(self.proj, sha=SHA)
        self.assertEqual(sorted(p.name for p in outra.iterdir()), ["projeto.toml"])

    def test_conferir_com_link_falha_com_codigo_2(self):
        s.sincronizar(self.proj, sha=SHA)
        alvo = self.proj / ".fabrica" / "camada.md"
        fora = self.proj.parent / f"{self.proj.name}-copia.md"
        fora.write_bytes(alvo.read_bytes())
        self.addCleanup(fora.unlink)
        alvo.unlink()
        self.link(alvo, fora)
        self.assertEqual(main(["conferir", str(self.proj)]), 2)


if __name__ == "__main__":
    unittest.main()
