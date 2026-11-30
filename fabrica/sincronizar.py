"""Leva o conteúdo compartilhado da fábrica para `.fabrica/` de um projeto e confere a deriva.

O conteúdo mora uma vez só, aqui. Cada projeto recebe uma cópia fixada numa versão.
`.fabrica/versao` guarda o SHA da fábrica e o sha256 de cada arquivo copiado; `conferir`
falha se alguém editar, apagar ou acrescentar arquivo em `.fabrica/` à mão.
Só `.fabrica/projeto.toml` é do projeto e fica fora da conferência.

Fim de linha não é deriva. No Windows, com `core.autocrlf`, a fábrica está em CRLF no disco e o git do
projeto guarda LF; a CI, no Linux, lê LF. Por isso a cópia sai em LF e o hash normaliza CRLF para LF, como no
espelho `en/`. Arquivo com byte nulo é binário e fica como está.

A sincronização escreve só dentro de `.fabrica/`: o nome da camada não pode ser caminho, e link simbólico em
`.fabrica/` ou no conteúdo da fábrica é erro. Um link em `.fabrica/` faria a cópia escrever onde ele aponta.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import projeto as proj

RAIZ_FABRICA = Path(__file__).resolve().parents[1]
PASTA = ".fabrica"
VERSAO = "versao"
EDITAVEIS = {"projeto.toml"}
NOME_DE_CAMADA = re.compile(r"[a-z0-9][a-z0-9-]*")


class ErroSincronizacao(RuntimeError):
    pass


@dataclass(frozen=True)
class Deriva:
    alterados: tuple[str, ...]
    faltando: tuple[str, ...]
    sobrando: tuple[str, ...]

    @property
    def limpa(self) -> bool:
        return not (self.alterados or self.faltando or self.sobrando)


def _normalizado(dados: bytes) -> bytes:
    """O conteúdo com fim de linha LF. Binário (com byte nulo) fica como está."""
    if b"\0" in dados:
        return dados
    return dados.replace(b"\r\n", b"\n")


def _sha256(caminho: Path) -> str:
    return hashlib.sha256(_normalizado(caminho.read_bytes())).hexdigest()


def _recusar_links(pasta: Path, onde: str) -> None:
    """Erro se `pasta`, ou qualquer coisa dentro dela, for link simbólico."""
    if pasta.is_symlink():
        raise ErroSincronizacao(f"{onde} é um link simbólico; a sincronização não segue links")
    if not pasta.exists():
        return
    for raiz, pastas, arquivos in os.walk(pasta, followlinks=False):
        for nome in pastas + arquivos:
            caminho = Path(raiz) / nome
            if caminho.is_symlink():
                rel = caminho.relative_to(pasta).as_posix()
                raise ErroSincronizacao(f"{onde}/{rel} é um link simbólico; a sincronização não segue links")


def sha_da_fabrica(fabrica: Path = RAIZ_FABRICA) -> str:
    r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=fabrica, capture_output=True, text=True)
    if r.returncode != 0:
        raise ErroSincronizacao("a fábrica precisa estar num repositório git com ao menos um commit")
    sujo = subprocess.run(["git", "status", "--porcelain"], cwd=fabrica, capture_output=True, text=True).stdout
    if sujo.strip():
        raise ErroSincronizacao("a fábrica tem mudanças não commitadas; sincronizar assim não é reproduzível")
    return r.stdout.strip()


def conteudo(camada: str, fabrica: Path = RAIZ_FABRICA) -> dict[str, Path]:
    """Mapa destino-relativo-a-.fabrica → arquivo de origem na fábrica."""
    disponiveis = sorted(p.stem for p in (fabrica / "camadas").glob("*.md"))
    if not NOME_DE_CAMADA.fullmatch(camada) or camada not in disponiveis:
        raise ErroSincronizacao(f"camada '{camada}' não existe; disponíveis: {', '.join(disponiveis)}")
    for pasta in ("camadas", "papeis", "padrao"):
        _recusar_links(fabrica / pasta, f"fábrica: {pasta}")
    mapa = {"camada.md": fabrica / "camadas" / f"{camada}.md"}
    for arquivo in sorted((fabrica / "papeis").rglob("*")):
        if arquivo.is_file():
            mapa[f"papeis/{arquivo.relative_to(fabrica / 'papeis').as_posix()}"] = arquivo
    for arquivo in sorted((fabrica / "padrao").glob("*.md")):
        mapa[f"padrao/{arquivo.name}"] = arquivo
    return mapa


def sincronizar(destino: Path, sha: str | None = None, fabrica: Path = RAIZ_FABRICA) -> list[str]:
    """Copia o conteúdo para `destino/.fabrica/` e reescreve o manifesto. Devolve os arquivos escritos."""
    p = proj.ler(destino)
    pasta = destino / PASTA
    _recusar_links(pasta, PASTA)
    mapa = conteudo(p.camada, fabrica)
    sha = sha or sha_da_fabrica(fabrica)

    # Remove o que a fábrica deixou de fornecer, preservando o que é do projeto.
    for existente in sorted(pasta.rglob("*"), reverse=True):
        rel = existente.relative_to(pasta).as_posix()
        if existente.is_file() and rel not in mapa and rel not in EDITAVEIS and rel != VERSAO:
            existente.unlink()
        elif existente.is_dir() and not any(existente.iterdir()):
            existente.rmdir()

    for rel, origem in mapa.items():
        alvo = pasta / rel
        alvo.parent.mkdir(parents=True, exist_ok=True)
        alvo.write_bytes(_normalizado(origem.read_bytes()))

    manifesto = {
        "fabrica": "rodrigobaran/project-engineering",
        "sha": sha,
        "camada": p.camada,
        "arquivos": {rel: _sha256(pasta / rel) for rel in sorted(mapa)},
    }
    (pasta / VERSAO).write_text(json.dumps(manifesto, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
                                newline="\n")
    return sorted(mapa)


def conferir(destino: Path) -> Deriva:
    pasta = destino / PASTA
    _recusar_links(pasta, PASTA)
    arquivo_versao = pasta / VERSAO
    if not arquivo_versao.is_file():
        raise ErroSincronizacao(f"{PASTA}/{VERSAO} não existe: rode a sincronização da fábrica")
    try:
        esperados: dict[str, str] = json.loads(arquivo_versao.read_text(encoding="utf-8"))["arquivos"]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        raise ErroSincronizacao(f"{PASTA}/{VERSAO} ilegível: {e}") from e

    presentes = {
        p.relative_to(pasta).as_posix()
        for p in pasta.rglob("*")
        if p.is_file() and p.relative_to(pasta).as_posix() not in EDITAVEIS | {VERSAO}
    }
    alterados = tuple(sorted(r for r in esperados if r in presentes and _sha256(pasta / r) != esperados[r]))
    faltando = tuple(sorted(set(esperados) - presentes))
    sobrando = tuple(sorted(presentes - set(esperados)))
    return Deriva(alterados, faltando, sobrando)
