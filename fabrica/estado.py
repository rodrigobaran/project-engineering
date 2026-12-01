"""Onde o livro de custo é guardado: o repositório privado de estado (ADR 0003, decisão 2).

O livro precisa de uma escrita condicional: gravar só se o arquivo ainda for o que foi lido. Sem isso, duas
execuções leem o mesmo gasto, autorizam juntas e passam do teto. Este módulo dá essa escrita com dois armazéns:

- `ArmazemGitHub`: a API de conteúdo do GitHub. Cada leitura traz o `sha` do arquivo, e a escrita manda esse
  `sha` de volta. Se outro processo gravou antes, o GitHub recusa com 409 (o `sha` não confere) ou, quando os
  dois tentaram criar o arquivo, com 422 (falta o `sha`). As duas viram `VersaoDesatualizada`. É controle
  otimista de versão, não um mutex. Referência: https://docs.github.com/en/rest/repos/contents
- `ArmazemPasta`: uma pasta no disco, para uso local (o contrato) e para os testes. A versão é o sha256 do
  conteúdo. Serve a **um processo só**: entre conferir e gravar não há trava entre processos.

Quando a escrita não tem resposta (rede caiu, tempo limite, 5xx), não dá para saber se ela entrou: isso vira
`RespostaPerdida`, e quem grava relê o arquivo antes de tentar de novo.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from .transporte import ErroRede, RedirecionamentoRecusado, Requisicao, Transporte, TransporteUrllib

API = "https://api.github.com"
VARIAVEL_REPO = "ORQ_ESTADO_REPO"  # dono/nome do repositório de estado
VARIAVEL_TOKEN = "ORQ_ESTADO_TOKEN"  # noqa: S105 (o nome da variável, não o token)
VARIAVEL_BRANCH = "ORQ_ESTADO_BRANCH"
_REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
_CAMINHO = re.compile(r"[a-z0-9-]+(/[a-z0-9-]+)*\.jsonl")


class ErroEstado(Exception):
    """O armazém não respondeu como devia. Nada foi autorizado, e nenhuma chamada sai."""


class VersaoDesatualizada(ErroEstado):
    """Outro processo gravou depois da leitura. Quem grava relê e recomeça."""


class RespostaPerdida(ErroEstado):
    """A escrita foi enviada e a resposta não voltou: talvez tenha entrado. Quem grava relê antes de repetir."""


class Armazem(Protocol):
    def ler(self, caminho: str) -> tuple[str | None, str | None]:
        """(conteúdo, versão). Arquivo que não existe: (None, None)."""
        ...

    def gravar(self, caminho: str, conteudo: str, versao: str | None, mensagem: str) -> None:
        """Grava só se a versão atual for `versao` (None: o arquivo ainda não existe)."""
        ...

    def listar(self, pasta: str) -> list[str]:
        """Os caminhos dos arquivos `.jsonl` da pasta, em ordem. Pasta que não existe: lista vazia."""
        ...


def _conferir_caminho(caminho: str) -> str:
    if not _CAMINHO.fullmatch(caminho):
        raise ErroEstado(f"caminho fora do formato do livro: {caminho!r}")
    return caminho


class ArmazemPasta:
    """O livro numa pasta local. Um processo só: não há trava entre processos."""

    def __init__(self, pasta: Path):
        self.pasta = Path(pasta)

    def _arquivo(self, caminho: str) -> Path:
        return self.pasta / _conferir_caminho(caminho)

    def listar(self, pasta: str) -> list[str]:
        if not re.fullmatch(r"[a-z0-9-]+", pasta):
            raise ErroEstado(f"pasta fora do formato do livro: {pasta!r}")
        alvo = self.pasta / pasta
        if not alvo.is_dir():
            return []
        return sorted(f"{pasta}/{p.name}" for p in alvo.iterdir() if p.is_file() and _CAMINHO.fullmatch(
            f"{pasta}/{p.name}"))

    def ler(self, caminho: str) -> tuple[str | None, str | None]:
        arquivo = self._arquivo(caminho)
        if not arquivo.exists():
            return None, None
        dados = arquivo.read_bytes()
        return dados.decode("utf-8"), hashlib.sha256(dados).hexdigest()

    def gravar(self, caminho: str, conteudo: str, versao: str | None, mensagem: str) -> None:
        _, atual = self.ler(caminho)
        if atual != versao:
            raise VersaoDesatualizada(f"{caminho}: o arquivo mudou depois da leitura")
        arquivo = self._arquivo(caminho)
        arquivo.parent.mkdir(parents=True, exist_ok=True)
        temporario = arquivo.with_name(arquivo.name + ".tmp")
        try:
            with temporario.open("wb") as f:
                f.write(conteudo.encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporario, arquivo)
        finally:
            if temporario.exists():
                temporario.unlink()


class ArmazemGitHub:
    """O livro num repositório do GitHub, pela API de conteúdo, com o `sha` como versão."""

    def __init__(self, repo: str, token: str, transporte: Transporte | None = None, *, branch: str = "main",
                 url: str = API, tempo_limite_s: float = 30.0):
        if not _REPO.fullmatch(repo):
            raise ErroEstado(f"{VARIAVEL_REPO}: esperava dono/nome, veio {repo!r}")
        if not token.strip():
            raise ErroEstado(f"{VARIAVEL_TOKEN} ausente: sem o livro, nenhuma chamada é feita")
        self.repo = repo
        self._token = token.strip()
        self.branch = branch
        self.transporte = transporte or TransporteUrllib()
        self.url = url.rstrip("/")
        self.tempo_limite_s = tempo_limite_s

    def __repr__(self) -> str:  # nunca mostra o token
        return f"ArmazemGitHub({self.repo!r}, branch={self.branch!r})"

    @classmethod
    def do_ambiente(cls, ambiente: Mapping[str, str] | None = None,
                    transporte: Transporte | None = None) -> ArmazemGitHub:
        ambiente = os.environ if ambiente is None else ambiente
        return cls(ambiente.get(VARIAVEL_REPO, "").strip(), ambiente.get(VARIAVEL_TOKEN, ""), transporte,
                   branch=ambiente.get(VARIAVEL_BRANCH, "").strip() or "main")

    def _requisitar(self, metodo: str, caminho_api: str, corpo: dict | None = None,
                    aceitar: str = "application/vnd.github+json"):
        cabecalhos = {"authorization": f"Bearer {self._token}", "accept": aceitar,
                      "x-github-api-version": "2022-11-28", "user-agent": "fabrica-livro-de-custo"}
        dados = None
        if corpo is not None:
            cabecalhos["content-type"] = "application/json"
            dados = json.dumps(corpo).encode("utf-8")
        requisicao = Requisicao(f"{self.url}{caminho_api}", cabecalhos, dados, self.tempo_limite_s, metodo)
        resposta = self.transporte.enviar(requisicao)
        texto = resposta.corpo()
        try:
            json_resposta = json.loads(texto) if texto.strip() else {}
        except json.JSONDecodeError:
            json_resposta = None
        return resposta.status, json_resposta

    def _conteudo(self, caminho: str) -> str:
        return f"/repos/{self.repo}/contents/{urllib.parse.quote(_conferir_caminho(caminho))}"

    def ler(self, caminho: str) -> tuple[str | None, str | None]:
        ref = urllib.parse.quote(self.branch, safe="")
        try:
            # `object`: o único formato com sha que a API aceita para arquivo acima de 1 MB.
            status, dados = self._requisitar("GET", f"{self._conteudo(caminho)}?ref={ref}",
                                             aceitar="application/vnd.github.object+json")
            if status == 404:
                return None, None
            if status != 200 or not isinstance(dados, dict) or dados.get("type") != "file":
                raise ErroEstado(f"leitura de {caminho}: HTTP {status}")
            sha = dados.get("sha")
            if not isinstance(sha, str) or not sha:
                raise ErroEstado(f"leitura de {caminho}: resposta sem sha")
            bruto = dados.get("content") or ""
            if dados.get("encoding") != "base64" or (not bruto and dados.get("size")):
                # Acima de 1 MB a API de conteúdo não manda o texto; o blob, pelo sha, manda até 100 MB.
                status, dados = self._requisitar("GET", f"/repos/{self.repo}/git/blobs/{sha}")
                if status != 200 or not isinstance(dados, dict) or dados.get("encoding") != "base64":
                    raise ErroEstado(f"leitura do blob de {caminho}: HTTP {status}")
                bruto = dados.get("content") or ""
            texto = base64.b64decode(bruto.replace("\n", ""), validate=True).decode("utf-8")
        except (ErroRede, RedirecionamentoRecusado) as e:
            raise ErroEstado(f"leitura de {caminho}: {e}") from e
        except (ValueError, TypeError) as e:  # base64 ou UTF-8 inválidos
            raise ErroEstado(f"leitura de {caminho}: conteúdo ilegível ({e})") from e
        return texto, sha

    def listar(self, pasta: str) -> list[str]:
        if not re.fullmatch(r"[a-z0-9-]+", pasta):
            raise ErroEstado(f"pasta fora do formato do livro: {pasta!r}")
        ref = urllib.parse.quote(self.branch, safe="")
        try:
            status, dados = self._requisitar("GET", f"/repos/{self.repo}/contents/{pasta}?ref={ref}")
        except (ErroRede, RedirecionamentoRecusado) as e:
            raise ErroEstado(f"listagem de {pasta}: {e}") from e
        if status == 404:
            return []
        if status != 200 or not isinstance(dados, list):
            raise ErroEstado(f"listagem de {pasta}: HTTP {status}")
        caminhos = [f"{pasta}/{x.get('name')}" for x in dados if isinstance(x, dict) and x.get("type") == "file"]
        return sorted(c for c in caminhos if _CAMINHO.fullmatch(c))

    def gravar(self, caminho: str, conteudo: str, versao: str | None, mensagem: str) -> None:
        corpo = {"message": mensagem, "branch": self.branch,
                 "content": base64.b64encode(conteudo.encode("utf-8")).decode("ascii")}
        if versao is not None:
            corpo["sha"] = versao
        try:
            status, dados = self._requisitar("PUT", self._conteudo(caminho), corpo)
        except ErroRede as e:
            raise RespostaPerdida(f"escrita de {caminho}: {e}") from e
        except RedirecionamentoRecusado as e:
            raise ErroEstado(f"escrita de {caminho}: {e}") from e
        if status in (200, 201):
            return
        mensagem_api = str(dados.get("message", "")) if isinstance(dados, dict) else ""
        if status == 409 or (status == 422 and "sha" in mensagem_api.lower()):
            raise VersaoDesatualizada(f"{caminho}: HTTP {status}, outro processo gravou antes")
        if status >= 500:
            raise RespostaPerdida(f"escrita de {caminho}: HTTP {status}")
        raise ErroEstado(f"escrita de {caminho}: HTTP {status}: {mensagem_api[:200]}")
