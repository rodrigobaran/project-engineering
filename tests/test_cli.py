"""Código de saída uniforme da linha de comando: 0 passou, 1 achou problema, 2 não conseguiu conferir."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from fabrica import sincronizar
from fabrica.__main__ import main

PROJETO = 'nome = "exemplo"\nmodo = "manutencao"\ncamada = "web-marketing"\n'
SHA = "0" * 64


def rodar(*args: str) -> tuple[int, str, str]:
    with redirect_stdout(StringIO()) as saida, redirect_stderr(StringIO()) as erro:
        codigo = main(list(args))
    return codigo, saida.getvalue(), erro.getvalue()


class TestGitAusente(unittest.TestCase):
    def test_sem_git_e_2_com_motivo(self):
        sem_git = FileNotFoundError(2, "O sistema não pode encontrar o arquivo especificado")
        with mock.patch("subprocess.run", side_effect=sem_git):
            for args in (("autoria", ".", "--intervalo", "a..b", "--pessoa", "x@y"),
                         ("termos", ".", "--intervalo", "a..b")):
                with self.subTest(args[0]), mock.patch.dict("os.environ", {"TERMOS_PROIBIDOS": "sigiloso\n"}):
                    codigo, _, erro = rodar(*args)
                    self.assertEqual(codigo, 2)
                    self.assertIn("git", erro)
                    self.assertNotIn("Traceback", erro)

    def test_classe_com_base_sem_git_e_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".fabrica").mkdir()
            (Path(tmp) / ".fabrica" / "projeto.toml").write_text(PROJETO, encoding="utf-8")
            with mock.patch("subprocess.run", side_effect=FileNotFoundError(2, "sem git")):
                codigo, _, erro = rodar("classe", tmp, "--base", "origin/main")
        self.assertEqual(codigo, 2)
        self.assertIn("o git não pôde ser executado", erro)

    def test_git_status_que_falha_nao_passa_como_limpo(self):
        def rodar_git(comando, **_):
            codigo = 128 if "status" in comando else 0
            return mock.Mock(returncode=codigo, stdout="" if codigo else "abc\n", stderr="index corrompido")

        with mock.patch("subprocess.run", side_effect=rodar_git), \
                self.assertRaisesRegex(sincronizar.ErroSincronizacao, "git status falhou"):
            sincronizar.sha_da_fabrica()

    def test_sincronizar_sem_git_e_erro_de_sincronizacao(self):
        with mock.patch("subprocess.run", side_effect=FileNotFoundError(2, "sem git")), \
                self.assertRaisesRegex(sincronizar.ErroSincronizacao, "git"):
            sincronizar.sha_da_fabrica()


class TestManifesto(unittest.TestCase):
    def conferir(self, manifesto) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as tmp:
            pasta = Path(tmp) / ".fabrica"
            pasta.mkdir()
            texto = manifesto if isinstance(manifesto, str) else json.dumps(manifesto)
            (pasta / "versao").write_text(texto, encoding="utf-8")
            codigo, _, erro = rodar("conferir", tmp)
        return codigo, erro

    def test_manifesto_malformado_e_2(self):
        casos = {
            "arquivos como lista": {"arquivos": ["a.md"]},
            "raiz como lista": ["a.md"],
            "sha como número": {"arquivos": {"a.md": 1}},
            "sha curto": {"arquivos": {"a.md": "abc"}},
            "caminho com ..": {"arquivos": {"../../fora.md": SHA}},
            "caminho absoluto": {"arquivos": {"/etc/x": SHA}},
            "barra invertida": {"arquivos": {"a\\b.md": SHA}},
            "unidade do Windows": {"arquivos": {"C:x.md": SHA}},
            "não é JSON": "{",
        }
        for nome, manifesto in casos.items():
            with self.subTest(nome):
                codigo, erro = self.conferir(manifesto)
                self.assertEqual(codigo, 2, erro)
                self.assertNotIn("Traceback", erro)

    def test_manifesto_bom_e_deriva_e_1(self):
        codigo, _ = self.conferir({"arquivos": {"padrao/NUCLEO.md": SHA}})
        self.assertEqual(codigo, 1)  # o arquivo falta: é achado, não erro


class TestSaidaCp1252(unittest.TestCase):
    def test_caractere_fora_do_terminal_vira_interrogacao_e_nao_derruba(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".fabrica").mkdir()
            (Path(tmp) / ".fabrica" / "projeto.toml").write_text(PROJETO, encoding="utf-8")
            bruto = io.BytesIO()
            terminal = io.TextIOWrapper(bruto, encoding="cp1252", newline="\n")
            with mock.patch.object(sys, "stdout", terminal):
                codigo = main(["classe", tmp, "--arquivos", "docs/a→b.md"])
                terminal.flush()
        self.assertEqual(codigo, 0)  # documentação: classe C, nada acima da declarada
        self.assertIn(b"docs/a?b.md", bruto.getvalue())


class TestContrato(unittest.TestCase):
    def test_erro_de_disco_ou_inesperado_e_2_e_falha_da_api_e_1(self):
        from fabrica import chamada, contrato
        for erro, codigo in ((OSError("disco cheio"), 2), (RuntimeError("quebrou"), 2),
                             (chamada.ErroTransitorio("529"), 1), (chamada.ErroTransitorio("rede: caiu"), 2),
                             (chamada.PrecisaHumano("triagem", ["preço vencido"]), 2)):
            with self.subTest(erro), mock.patch.object(chamada, "chamar", side_effect=erro), \
                    redirect_stderr(StringIO()), redirect_stdout(StringIO()):
                self.assertEqual(contrato.anthropic({"ANTHROPIC_API_KEY": "k"}), codigo)

    def test_precisa_humano_depois_de_respostas_da_api_e_1(self):
        # Duas saídas fora do schema (ou recusas, ou 529) acabam em PrecisaHumano, mas a API respondeu: é falha
        # do contrato. Sem resposta nenhuma (preço vencido), continua 2.
        # Pela chamada inteira, com o transporte falso: o que importa é se houve resposta HTTP.
        from fabrica import contrato
        from fabrica.transporte import ErroRede, RespostaHttp

        respostas = Path(__file__).resolve().parent / "respostas" / "anthropic"

        def http(arquivo, status, **cabecalhos):
            linhas = (respostas / arquivo).read_text(encoding="utf-8").split("\n")
            return RespostaHttp(status, {k.replace("_", "-"): v for k, v in cabecalhos.items()}, iter(linhas))

        class Falso:
            def __init__(self, contagem, mensagem):
                self.contagem, self.mensagem = contagem, mensagem

            def enviar(self, requisicao):
                fabrica = self.contagem if requisicao.url.endswith("count_tokens") else self.mensagem
                return fabrica()

        def rede():
            raise ErroRede("caiu")

        def sobrecarga_no_stream():  # 200, e o stream traz overloaded_error: a API respondeu com erro
            sse = ('event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":40,'
                   '"output_tokens":1}}}\n\nevent: error\ndata: {"type":"error","error":{"type":"overloaded_error",'
                   '"message":"Overloaded"}}\n\n')
            return RespostaHttp(200, {}, iter(sse.split("\n")))

        def fora_do_schema():  # 200 com {"ok": "sim"}: o schema pede booleano
            sse = ('event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":40,'
                   '"output_tokens":1}}}\n\nevent: content_block_start\ndata: {"type":"content_block_start",'
                   '"index":0,"content_block":{"type":"text","text":""}}\n\nevent: content_block_delta\ndata: '
                   '{"type":"content_block_delta","index":0,"delta":{"type":"text_delta",'
                   '"text":"{\\"ok\\": \\"sim\\"}"}}'
                   '\n\nevent: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
                   '"usage":{"output_tokens":6}}\n\nevent: message_stop\ndata: {"type":"message_stop"}\n\n')
            return RespostaHttp(200, {}, iter(sse.split("\n")))

        casos = (
            ("529 na contagem", lambda: http("erro_529.json", 529, retry_after="61"), None, 1),
            ("500 na mensagem", lambda: http("contagem.json", 200),
             lambda: http("erro_529.json", 500, retry_after="61"), 1),
            ("rede", rede, rede, 2),
            ("contagem boa e rede caída na mensagem", lambda: http("contagem.json", 200), rede, 2),
            ("saída fora do schema", lambda: http("contagem.json", 200), fora_do_schema, 1),
            ("overloaded no stream", lambda: http("contagem.json", 200), sobrecarga_no_stream, 1),
        )
        for nome, contagem, mensagem, codigo in casos:
            with self.subTest(nome), redirect_stderr(StringIO()) as erro, redirect_stdout(StringIO()):
                self.assertEqual(contrato.anthropic({"ANTHROPIC_API_KEY": "k"}, Falso(contagem, mensagem)), codigo)
                self.assertIn("PrecisaHumano", erro.getvalue())

    def test_sem_chave_e_2(self):
        from fabrica import contrato
        with redirect_stderr(StringIO()) as erro:
            self.assertEqual(contrato.anthropic({}), 2)
        self.assertIn("não rodou", erro.getvalue())


class TestSaidaQueFalhaNoFim(unittest.TestCase):
    def test_disco_cheio_no_fim_e_2_sem_traceback(self):
        # A saída redirecionada guarda o texto num buffer; o erro de escrita só aparece no flush do fim.
        programa = (
            "import io, sys\n"
            "class Cheio(io.RawIOBase):\n"
            "    def writable(self): return True\n"
            "    def write(self, b): raise OSError(28, 'disco cheio')\n"
            "sys.stdout = io.TextIOWrapper(io.BufferedWriter(Cheio()), encoding='utf-8')\n"
            "from fabrica.__main__ import main\n"
            "raise SystemExit(main(['roteamento']))\n")
        r = subprocess.run([sys.executable, "-c", programa], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=Path(__file__).resolve().parent.parent, check=False,
                           env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(r.returncode, 2, r.stderr)  # não 120, o código do Python quando o flush final falha
        self.assertIn("erro: a saída (stdout) não pôde ser escrita", r.stderr)


class TestSurrogateIsolado(unittest.TestCase):
    def test_caminho_com_surrogate_isolado_e_2_sem_traceback(self):
        # No Windows, o argv pode trazer U+D800 sozinho; o surrogateescape não o aceita, e a mensagem de erro
        # derrubava o próprio tratamento de erro (traceback e 1).
        with redirect_stderr(StringIO()) as erro, redirect_stdout(StringIO()):
            self.assertEqual(main(["classe", "nao\ud800existe", "--arquivos", "a.md"]), 2)
        self.assertIn("erro:", erro.getvalue())
        self.assertNotIn("Traceback", erro.getvalue())


class TestHelpComDiscoCheio(unittest.TestCase):
    def test_help_com_disco_cheio_e_2(self):
        # O argparse sai sozinho no --help, antes do fim do main: o flush protegido vale também aí.
        programa = (
            "import io, sys\n"
            "class Cheio(io.RawIOBase):\n"
            "    def writable(self): return True\n"
            "    def write(self, b): raise OSError(28, 'disco cheio')\n"
            "sys.stdout = io.TextIOWrapper(io.BufferedWriter(Cheio()), encoding='utf-8')\n"
            "from fabrica.__main__ import main\n"
            "raise SystemExit(main(['--help']))\n")
        r = subprocess.run([sys.executable, "-c", programa], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=Path(__file__).resolve().parent.parent, check=False,
                           env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("erro: a saída (stdout) não pôde ser escrita", r.stderr)


class TestSaidaFechada(unittest.TestCase):
    def test_saida_fechada_e_2_sem_traceback(self):
        fechada = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        fechada.close()
        with mock.patch.object(sys, "stdout", fechada):
            self.assertEqual(main(["roteamento"]), 2)

    def test_stderr_fechado_e_2(self):
        fechado = StringIO()
        fechado.close()
        with mock.patch.object(sys, "stderr", fechado), redirect_stdout(StringIO()):
            self.assertEqual(main(["conferir", "nao-existe"]), 2)

    def test_ajuda_com_saida_fechada_e_2(self):
        fechada = StringIO()
        fechada.close()
        with mock.patch.object(sys, "stdout", fechada):
            self.assertEqual(main(["--help"]), 2)


class TestErroInesperado(unittest.TestCase):
    def test_erro_inesperado_e_2_e_nunca_1(self):
        with mock.patch("fabrica.__main__._roteamento", side_effect=RuntimeError("quebrou")):
            codigo, _, erro = rodar("roteamento")
        self.assertEqual(codigo, 2)
        self.assertIn("erro inesperado: RuntimeError", erro)
        self.assertIn("Traceback", erro)  # o detalhe fica, para quem for consertar


if __name__ == "__main__":
    unittest.main()
