import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
                           "papeis/imagem.png": b"\x89PNG\r\n\x1a\n",  # binário sem byte nulo
                           "papeis/cr.md": b"a\r\r\nb\r\n",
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
        pasta = self.proj / ".fabrica" / "papeis"
        self.assertEqual((pasta / "dado.bin").read_bytes(), b"\x00\r\n\x01")
        self.assertEqual((pasta / "imagem.png").read_bytes(), b"\x89PNG\r\n\x1a\n")
        (pasta / "imagem.png").write_bytes(b"\x89PNG\n\x1a\n")  # edição de binário não se esconde no fim de linha
        self.assertEqual(s.conferir(self.proj).alterados, ("papeis/imagem.png",))

    def test_normalizacao_idempotente(self):
        s.sincronizar(self.proj, sha=SHA, fabrica=self.fabrica)
        copia = self.proj / ".fabrica" / "papeis" / "cr.md"
        self.assertEqual(copia.read_bytes(), b"a\nb\n")
        self.assertEqual(s._normalizado(copia.read_bytes(), "cr.md"), copia.read_bytes())
        self.assertTrue(s.conferir(self.proj).limpa)

    def test_a_fabrica_real_tem_o_mesmo_hash_em_crlf_e_em_lf(self):
        pastas = [s.RAIZ_FABRICA / pasta for pasta in ("padrao", "papeis", "camadas")]
        for arquivo in sorted(p for pasta in pastas for p in pasta.rglob("*") if p.is_file()):
            with self.subTest(arquivo.name):
                self.assertIn(arquivo.suffix, s.TEXTO, "conteúdo da fábrica precisa ser texto conhecido")
                lf = arquivo.read_bytes().replace(b"\r\n", b"\n")
                crlf = lf.replace(b"\n", b"\r\n")
                self.assertEqual(s._normalizado(lf, arquivo.name), s._normalizado(crlf, arquivo.name))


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
        with self.assertRaisesRegex(s.ErroSincronizacao, "é um link"):
            s.sincronizar(self.proj, sha=SHA)
        self.assertEqual(fora.read_text(encoding="utf-8"), "intacto\n")

    def test_hard_link_para_fora_fica_intacto(self):
        s.sincronizar(self.proj, sha=SHA)
        alvo = self.proj / ".fabrica" / "camada.md"
        fora = self.proj.parent / f"{self.proj.name}-duro.md"
        fora.write_text("intacto\n", encoding="utf-8")
        self.addCleanup(fora.unlink)
        alvo.unlink()
        try:
            os.link(fora, alvo)
        except OSError as e:
            self.skipTest(f"este sistema não cria hard link aqui: {e}")
        s.sincronizar(self.proj, sha=SHA)
        self.assertEqual(fora.read_text(encoding="utf-8"), "intacto\n")
        self.assertNotEqual(alvo.read_text(encoding="utf-8"), "intacto\n")

    def juncao(self, link: Path, alvo: Path) -> None:
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(alvo)], capture_output=True, check=False)
        if r.returncode != 0:
            self.skipTest("não consegui criar a junction")
        self.addCleanup(lambda: os.path.lexists(link) and os.rmdir(link))  # remove a junction, não o alvo

    @unittest.skipUnless(os.name == "nt", "junction só existe no Windows")
    def test_fabrica_como_junction_para_pasta_irma_e_erro(self):
        """O caso que passava no Python 3.11: a junction aponta para dentro do próprio projeto."""
        irma = self.proj / "outra"
        irma.mkdir()
        (irma / "projeto.toml").write_text(self.toml.read_text(encoding="utf-8"), encoding="utf-8")
        (irma / "intacto.md").write_text("x\n", encoding="utf-8")
        shutil.rmtree(self.proj / ".fabrica")
        self.juncao(self.proj / ".fabrica", irma)
        with self.assertRaisesRegex(s.ErroSincronizacao, "é um link"):
            s.sincronizar(self.proj, sha=SHA)
        # Como no Python 3.11, sem Path.is_junction: a resolução do caminho tem de bastar.
        with mock.patch.object(Path, "is_junction", lambda _: False, create=True), \
                self.assertRaisesRegex(s.ErroSincronizacao, "é um link"):
            s.sincronizar(self.proj, sha=SHA)
        self.assertEqual(sorted(p.name for p in irma.iterdir()), ["intacto.md", "projeto.toml"])

    def test_temporario_nao_sobra_quando_a_troca_falha(self):
        alvo = self.proj / ".fabrica" / "x.md"
        with mock.patch.object(s.os, "replace", side_effect=OSError("negado")), self.assertRaises(OSError):
            s._escrever(alvo, b"x")
        self.assertEqual([p.name for p in (self.proj / ".fabrica").iterdir()], ["projeto.toml"])

    @unittest.skipUnless(os.name == "nt", "junction só existe no Windows")
    def test_junction_em_subpasta_e_erro(self):
        s.sincronizar(self.proj, sha=SHA)
        outra = self.proj.parent / f"{self.proj.name}-juncao"
        outra.mkdir()
        self.addCleanup(shutil.rmtree, outra)
        shutil.rmtree(self.proj / ".fabrica" / "papeis")
        self.juncao(self.proj / ".fabrica" / "papeis", outra)
        with self.assertRaisesRegex(s.ErroSincronizacao, "é um link"):
            s.sincronizar(self.proj, sha=SHA)
        self.assertEqual(list(outra.iterdir()), [])

    def test_pasta_fabrica_como_link_e_erro(self):
        outra = self.proj.parent / f"{self.proj.name}-outra"
        outra.mkdir()
        self.addCleanup(shutil.rmtree, outra)
        (outra / "projeto.toml").write_text(self.toml.read_text(encoding="utf-8"), encoding="utf-8")
        shutil.rmtree(self.proj / ".fabrica")
        self.link(self.proj / ".fabrica", outra)
        with self.assertRaisesRegex(s.ErroSincronizacao, "é um link"):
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
