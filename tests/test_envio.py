"""Termos proibidos antes do push (fila PR 22): o que vai subir, conferido na máquina."""
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from fabrica import envio, git, termos
from fabrica.__main__ import main

TERMO = "Padaria Exemplo"
FABRICA = Path(__file__).resolve().parents[1]


def _ambiente(**extra):
    return {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "P",
            "GIT_AUTHOR_EMAIL": "p@exemplo.invalid", "GIT_COMMITTER_NAME": "P",
            "GIT_COMMITTER_EMAIL": "p@exemplo.invalid", **extra}


@unittest.skipUnless(shutil.which("git"), "git não está instalado")
class TestEnvio(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.raiz = Path(self.tmp.name) / "repo"
        self.raiz.mkdir()
        self.lista_arquivo = Path(self.tmp.name) / "lista.txt"
        self.lista_arquivo.write_text(TERMO + "\n", encoding="utf-8")
        self.lista = termos.carregar(TERMO)
        self.git("init", "-q", "-b", "main")
        self.escrever("README.md", "projeto\n")
        self.commit("base")
        self.base = self.sha("HEAD")
        self.git("remote", "add", "origin", "https://exemplo.invalid/publico.git")
        self.git("update-ref", "refs/remotes/origin/main", self.base)  # o que o remoto já tem
        self.git("checkout", "-q", "-b", "trabalho")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.raiz), *args], check=True, capture_output=True,
                              env=_ambiente()).stdout.decode()

    def sha(self, ref):
        return self.git("rev-parse", ref).strip()

    def escrever(self, nome, texto):
        caminho = self.raiz / nome
        caminho.parent.mkdir(parents=True, exist_ok=True)
        caminho.write_bytes(texto if isinstance(texto, bytes) else texto.encode("utf-8"))

    def commit(self, mensagem):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", mensagem)

    def conferir(self, ref="refs/heads/trabalho", remoto=None, sha=None):
        envios = [(ref, sha or self.sha("HEAD"), ref, remoto or "0" * 40)]
        return envio.conferir(self.raiz, envios, self.lista)

    def test_termo_no_conteudo_de_um_commit_novo(self):
        self.escrever("docs/cliente.md", f"proposta para a {TERMO}\n")
        self.commit("docs: proposta")
        [achado] = self.conferir()
        self.assertEqual((achado.onde, achado.linha, achado.termo), ("docs/cliente.md", 1, 1))

    def test_arquivo_criado_e_apagado_no_mesmo_envio_continua_no_historico(self):
        self.escrever("rascunho.txt", f"{TERMO}\n")
        self.commit("rascunho")
        (self.raiz / "rascunho.txt").unlink()
        self.commit("apaga o rascunho")
        self.assertEqual([a.onde for a in self.conferir()], ["rascunho.txt"])

    def test_termo_na_mensagem_no_nome_do_arquivo_e_na_branch(self):
        self.escrever("padaria exemplo.md", "x\n")
        self.commit(f"feat: pedido da {TERMO}")
        lugares = sorted(a.onde for a in self.conferir(ref="refs/heads/padaria-exemplo"))
        self.assertIn("padaria exemplo.md", lugares)
        self.assertTrue(any(x.startswith("commit ") for x in lugares))
        self.assertNotIn("nome da ref", lugares)  # hífen no lugar do espaço: a regra é a do termos.py
        lugares = [a.onde for a in self.conferir(ref="refs/heads/Padaria Exemplo")]
        self.assertIn("nome da ref", lugares)

    def test_o_que_o_servidor_ja_tem_nao_e_conferido_de_novo(self):
        self.escrever("velho.md", f"{TERMO}\n")
        self.commit("velho")
        velho = self.sha("HEAD")
        self.escrever("novo.md", "limpo\n")
        self.commit("novo")
        self.assertEqual(self.conferir(remoto=velho), [])  # o servidor informou que já tem o "velho"
        # Ref nova: as refs remotas guardadas na máquina não contam; a história inteira é conferida.
        self.git("update-ref", "refs/remotes/origin/trabalho", velho)
        self.assertEqual([a.onde for a in self.conferir()], ["velho.md"])

    def test_nul_no_comeco_nao_esconde_o_termo(self):
        self.escrever("imagem.bin", b"\0\1" + TERMO.encode())
        self.commit("imagem")
        self.assertEqual([a.onde for a in self.conferir()], ["imagem.bin"])

    def test_termo_no_nome_do_autor(self):
        self.git("add", "-A")
        subprocess.run(["git", "-C", str(self.raiz), "commit", "-q", "--allow-empty", "-m", "x"], check=True,
                       capture_output=True, env=_ambiente(GIT_AUTHOR_NAME=TERMO))
        self.assertTrue(any(a.onde.startswith("commit ") for a in self.conferir()))

    def test_tag_anotada_com_termo_na_mensagem(self):
        # A tag aponta para um commit que o remoto já tem; o objeto da tag é o que sobe.
        self.git("tag", "-a", "v1", "-m", f"versão da {TERMO}", self.base)
        achados = self.conferir(ref="refs/tags/v1", sha=self.sha("v1"))
        self.assertEqual([a.onde[:3] for a in achados], ["tag"])

    def test_git_replace_nao_engana(self):
        def guardar(dados):
            return subprocess.run(["git", "-C", str(self.raiz), "hash-object", "-w", "--stdin"], input=dados,
                                  capture_output=True, check=True).stdout.decode().strip()

        sujo, limpo = guardar(TERMO.encode()), guardar(b"limpo")
        self.git("replace", sujo, limpo)
        self.assertEqual([a.onde[:4] for a in self.conferir(ref="refs/tags/x", sha=sujo)], ["blob"])

    def test_envio_que_muda_submodulo_e_barrado(self):
        # Com push.recurseSubmodules, os commits do submódulo subiriam sem passar pela conferência.
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.base},sub")
        self.git("commit", "-q", "-m", "submódulo")
        with self.assertRaisesRegex(termos.ErroTermos, "submódulo"):
            self.conferir()
        with mock.patch.dict(os.environ, {envio.VARIAVEL_SUBMODULO: "1"}):
            self.assertEqual(self.conferir(), [])  # conferido à mão: o nome ainda é conferido, e passa
        self.git("config", "submodule.sub.ignore", "all")  # não esconde a mudança do diff
        with self.assertRaisesRegex(termos.ErroTermos, "submódulo"):
            self.conferir()

    def test_lista_com_bom(self):
        self.lista_arquivo.write_text(TERMO + "\n", encoding="utf-8-sig")
        lista = envio.carregar_lista(self.raiz, str(self.lista_arquivo), {})
        self.assertEqual(lista, self.lista)
        self.assertEqual(envio.carregar_lista(self.raiz, None, {termos.VARIAVEL: "\ufeff" + TERMO}), self.lista)

    def test_ref_com_nome_em_cp1252(self):
        lista = termos.carregar("Joãozinho")
        ref = "refs/heads/joãozinho".encode("cp1252").decode("utf-8", "surrogateescape")
        envios = [(ref, "0" * 40, ref, self.base)]
        self.assertEqual(len(envio.conferir(self.raiz, envios, lista)), 1)

    def test_apagar_branch_remota_so_confere_o_nome(self):
        envios = [("(delete)", "0" * 40, "refs/heads/velha", self.base)]
        self.assertEqual(envio.conferir(self.raiz, envios, self.lista), [])

    def test_entrada_do_gancho(self):
        linha = f"refs/heads/a {'1' * 40} refs/heads/a {'0' * 40}\n"
        self.assertEqual(envio.envios_da_entrada(linha), [("refs/heads/a", "1" * 40, "refs/heads/a", "0" * 40)])
        with self.assertRaises(termos.ErroTermos):
            envio.envios_da_entrada("uma linha só\n")

    # --- lista ------------------------------------------------------------------------------------

    def test_lista_dentro_do_repositorio_e_recusada(self):
        dentro = self.raiz / "lista.txt"
        dentro.write_text(TERMO + "\n", encoding="utf-8")
        with self.assertRaisesRegex(termos.ErroTermos, "dentro do repositório"):
            envio.carregar_lista(self.raiz, str(dentro), {})

    def test_sem_lista_falha_fechado(self):
        with self.assertRaises(termos.ErroTermos):
            envio.carregar_lista(self.raiz, None, {})

    def test_lista_pela_variavel_de_arquivo(self):
        lista = envio.carregar_lista(self.raiz, None, {envio.VARIAVEL_ARQUIVO: str(self.lista_arquivo)})
        self.assertEqual(lista, self.lista)

    # --- linha de comando -------------------------------------------------------------------------

    def rodar(self, *args):
        antes = os.getcwd()
        with redirect_stdout(StringIO()) as saida, redirect_stderr(StringIO()) as erro:
            os.chdir(self.raiz)
            try:
                codigo = main(["pre-push", *args])
            finally:
                os.chdir(antes)
        return codigo, saida.getvalue() + erro.getvalue()

    def test_linha_de_comando_barra_e_nao_mostra_o_termo(self):
        self.escrever(f"{TERMO}/plano.md", f"{TERMO}\n")
        self.commit(f"plano da {TERMO}")
        codigo, saida = self.rodar("--atual", "--lista", str(self.lista_arquivo))
        self.assertEqual(codigo, 1)
        self.assertIn("[termo 1]", saida)
        self.assertNotIn("padaria", saida.casefold())

    def test_linha_de_comando_limpa_passa(self):
        self.escrever("a.md", "limpo\n")
        self.commit("feat: a")
        codigo, saida = self.rodar("--atual", "--lista", str(self.lista_arquivo))
        self.assertEqual((codigo, "termos proibidos OK" in saida), (0, True))

    def test_modo_manual_nao_confia_em_ref_remota_velha(self):
        # origin/main aponta para um commit com termo (a ref ficou do servidor antigo): o modo manual confere
        # a história inteira, e o commit é achado.
        self.escrever("antigo.md", f"{TERMO}\n")
        self.commit("antigo")
        self.git("update-ref", "refs/remotes/origin/main", self.sha("HEAD"))
        self.escrever("b.md", "limpo\n")
        self.commit("feat: b")
        codigo, _ = self.rodar("--atual", "--lista", str(self.lista_arquivo))
        self.assertEqual(codigo, 1)

    def test_modo_manual_confere_as_tags_da_branch(self):
        # Com push.followTags, `git push origin HEAD` leva as tags anotadas da história junto.
        self.escrever("b.md", "limpo\n")
        self.commit("feat: b")
        self.git("tag", "-a", "v1", "-m", f"versão da {TERMO}")
        codigo, saida = self.rodar("--atual", "--lista", str(self.lista_arquivo))
        self.assertEqual(codigo, 1)
        self.assertIn("tag", saida)

    def test_utf16_nao_esconde_o_termo(self):
        for codificacao in ("utf-16", "utf-16-le", "utf-16-be"):
            with self.subTest(codificacao):
                self.assertTrue(termos.procurar("x", envio._texto(f"a {TERMO} b".encode(codificacao)), self.lista))
        self.escrever("planilha.txt", f"cliente: {TERMO}\n".encode("utf-16"))
        self.commit("planilha")
        self.assertEqual([a.onde for a in self.conferir()], ["planilha.txt"])

    def test_texto_em_cp1252_nao_esconde_termo_acentuado(self):
        lista = termos.carregar("Joãozinho")
        for codificacao in ("utf-8", "cp1252", "iso-8859-1"):
            with self.subTest(codificacao):
                self.assertTrue(termos.procurar("x", envio._texto("o Joãozinho pediu".encode(codificacao)), lista))
        self.escrever("antigo.txt", "pedido do Joãozinho\n".encode("cp1252"))
        self.commit("antigo")
        envios = [("refs/heads/trabalho", self.sha("HEAD"), "refs/heads/trabalho", "0" * 40)]
        self.assertEqual([a.onde for a in envio.conferir(self.raiz, envios, lista)], ["antigo.txt"])

    def test_nome_de_arquivo_em_cp1252(self):
        # O Windows não cria esse nome; o objeto é montado direto no índice, como viria de outro sistema.
        lista = termos.carregar("Joãozinho")
        blob = subprocess.run(["git", "-C", str(self.raiz), "hash-object", "-w", "--stdin"], input=b"limpo",
                              capture_output=True, check=True).stdout.decode().strip()
        indice = f"100644 {blob}\t".encode() + "pastá/".encode() + "joãozinho.txt".encode("cp1252") + b"\0"
        subprocess.run(["git", "-C", str(self.raiz), "update-index", "--add", "-z", "--index-info"], input=indice,
                       capture_output=True, check=True)
        self.git("commit", "-q", "-m", "nome antigo")
        envios = [("refs/heads/trabalho", self.sha("HEAD"), "refs/heads/trabalho", "0" * 40)]
        [achado] = envio.conferir(self.raiz, envios, lista)
        self.assertEqual(achado.onde, "pastá/joãozinho.txt")  # cada parte com o acento: a ocultação acha o termo
        self.assertNotIn("joao", termos.ocultar(achado.onde, lista).casefold())

    def test_entrada_do_gancho_e_utf8_mesmo_com_pagina_ansi(self):
        lista = Path(self.tmp.name) / "acento.txt"
        lista.write_text("Joãozinho\n", encoding="utf-8")  # em cp1252, o "ã" chegaria como "Ã£"
        ref = "refs/heads/joãozinho"
        linha = f"{ref} {self.sha('HEAD')} {ref} {'0' * 40}\n".encode()
        entrada = io.TextIOWrapper(io.BytesIO(linha), encoding="cp1252")
        with mock.patch.object(sys, "stdin", entrada):
            codigo, _ = self.rodar("--lista", str(lista))
        self.assertEqual(codigo, 1)

    def test_leitura_cortada_do_git_e_erro(self):
        leitor = envio._Leitor(self.raiz)
        try:
            leitor._p.stdout = io.BytesIO(b"abc blob 10\n12345")  # o processo morreu no meio do objeto
            with self.assertRaisesRegex(git.ErroGit, "cortada"):
                leitor.ler("abc")
        finally:
            leitor._p.kill()
            leitor._p.wait()

    def test_linha_de_comando_sem_lista_e_2(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(termos.VARIAVEL, None)
            os.environ.pop(envio.VARIAVEL_ARQUIVO, None)
            codigo, _ = self.rodar("--atual")
        self.assertEqual(codigo, 2)

    # --- o gancho de verdade ----------------------------------------------------------------------

    @unittest.skipUnless(shutil.which("sh") or os.name == "nt", "sem sh para rodar o gancho")
    def test_git_push_de_verdade_e_barrado_pelo_gancho(self):
        remoto = Path(self.tmp.name) / "remoto.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remoto)], check=True, capture_output=True, env=_ambiente())
        self.git("remote", "set-url", "origin", str(remoto))
        self.git("push", "-q", "origin", "main")
        self.git("config", "core.hooksPath", str(FABRICA / "ganchos").replace("\\", "/"))
        self.escrever("x.md", f"{TERMO}\n")
        self.commit("feat: x")
        env = _ambiente(FABRICA_TERMOS_ARQUIVO=str(self.lista_arquivo), PYTHONPATH=str(FABRICA))
        # O gancho chama python3 ou python; os dois precisam achar a fábrica pelo PYTHONPATH.
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
        r = subprocess.run(["git", "-C", str(self.raiz), "push", "origin", "trabalho"], capture_output=True, env=env)
        self.assertNotEqual(r.returncode, 0, r.stderr.decode(errors="replace"))
        self.assertIn(b"[termo 1]", r.stderr)
        self.assertNotIn(b"refs/heads/trabalho", subprocess.run(["git", "-C", str(remoto), "show-ref"],
                                                                capture_output=True).stdout)
        (self.raiz / "x.md").write_text("limpo\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--amend", "-m", "feat: x")
        r = subprocess.run(["git", "-C", str(self.raiz), "push", "origin", "trabalho"], capture_output=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr.decode(errors="replace"))


if __name__ == "__main__":
    unittest.main()
