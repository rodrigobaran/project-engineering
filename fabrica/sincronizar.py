"""Leva o conteúdo compartilhado da fábrica para `.fabrica/` de um projeto e confere a deriva.

O conteúdo mora uma vez só, aqui. Cada projeto recebe uma cópia fixada numa versão.
`.fabrica/versao` guarda o SHA da fábrica e o sha256 de cada arquivo copiado; `conferir`
falha se alguém editar, apagar ou acrescentar arquivo em `.fabrica/` à mão.
Só `.fabrica/projeto.toml` é do projeto e fica fora da conferência.

Fim de linha não é deriva. No Windows, com `core.autocrlf`, a fábrica está em CRLF no disco e o git do
projeto guarda LF; a CI, no Linux, lê LF. Por isso, nos arquivos de texto (`TEXTO`), a cópia sai em LF e o
hash é calculado sobre o texto em LF; trocar só o fim de linha à mão também não é deriva. A normalização é
idempotente (`\\r\\r\\n` vira `\\n` de uma vez). Arquivo de outra extensão é copiado e conferido byte a byte.

A sincronização escreve só dentro de `.fabrica/`:
- o nome da camada não pode ser caminho;
- link simbólico, junction ou qualquer entrada que resolva para fora de `.fabrica/` é erro, antes de escrever;
- cada arquivo é escrito num temporário e trocado pelo nome (`os.replace`), sem escrever através do arquivo
  que estava lá: um hard link para fora fica intacto.
Fora do alcance: alguém trocando pastas no disco enquanto a sincronização roda. O risco considerado é um
repositório com links prontos, não um processo concorrente na máquina de quem sincroniza.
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
TEXTO = {".md", ".json", ".toml", ".txt", ".yml", ".yaml"}
_FIM_DE_LINHA = re.compile(rb"\r+\n")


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


def _normalizado(dados: bytes, nome: str) -> bytes:
    """O conteúdo como é copiado e conferido: texto com fim de linha LF; o resto, byte a byte."""
    if Path(nome).suffix.lower() not in TEXTO:
        return dados
    return _FIM_DE_LINHA.sub(b"\n", dados)


def _sha256(caminho: Path) -> str:
    return hashlib.sha256(_normalizado(caminho.read_bytes(), caminho.name)).hexdigest()


def _e_link(caminho: Path) -> bool:
    eh_juncao = getattr(caminho, "is_junction", None)  # Python 3.12+; antes, a resolução abaixo pega
    return caminho.is_symlink() or bool(eh_juncao and eh_juncao())


def _recusar_links(pasta: Path, onde: str) -> None:
    """Erro se `pasta`, ou qualquer coisa dentro dela, for link ou junction.

    Cada caminho resolvido precisa ser exatamente o caminho esperado (a pasta pai resolvida mais o nome): uma
    junction que aponte para uma pasta irmã muda o caminho resolvido e é pega mesmo no Python 3.11, que não
    tem `Path.is_junction`.
    """
    esperado = pasta.parent.resolve() / pasta.name
    if _e_link(pasta) or (pasta.exists() and pasta.resolve() != esperado):
        raise ErroSincronizacao(f"{onde} é um link; a sincronização não segue links")
    if not pasta.exists():
        return
    for raiz, pastas, arquivos in os.walk(pasta, followlinks=False):
        for nome in pastas + arquivos:
            caminho = Path(raiz) / nome
            rel = caminho.relative_to(pasta)
            if _e_link(caminho) or caminho.resolve() != esperado / rel:
                raise ErroSincronizacao(f"{onde}/{rel.as_posix()} é um link; a sincronização não segue links")


def _escrever(alvo: Path, dados: bytes) -> None:
    """Escreve num temporário e troca pelo nome: nunca através do arquivo que estava lá (hard link)."""
    temporario = alvo.with_name(f".{alvo.name}.sincronizando")
    try:
        temporario.write_bytes(dados)
        os.replace(temporario, alvo)
    finally:
        if temporario.exists():
            temporario.unlink()


def sha_da_fabrica(fabrica: Path = RAIZ_FABRICA) -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=fabrica, capture_output=True, text=True)
        status = subprocess.run(["git", "status", "--porcelain"], cwd=fabrica, capture_output=True, text=True)
    except OSError as e:
        raise ErroSincronizacao(f"o git não pôde ser executado: {e}") from e
    if r.returncode != 0:
        raise ErroSincronizacao("a fábrica precisa estar num repositório git com ao menos um commit")
    if status.returncode != 0:  # índice corrompido, por exemplo: sem status, não há como saber se está limpa
        raise ErroSincronizacao(f"git status falhou ({status.returncode}) na fábrica: {status.stderr.strip()}")
    if status.stdout.strip():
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
        _escrever(alvo, _normalizado(origem.read_bytes(), origem.name))

    manifesto = {
        "fabrica": "rodrigobaran/project-engineering",
        "sha": sha,
        "camada": p.camada,
        "arquivos": {rel: _sha256(pasta / rel) for rel in sorted(mapa)},
    }
    _escrever(pasta / VERSAO, (json.dumps(manifesto, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    return sorted(mapa)


_SHA256 = re.compile(r"[0-9a-f]{64}")


def _conferir_manifesto(esperados) -> None:
    """O manifesto é um objeto de caminho relativo (com `/`, sem `..`) para sha256 em hexadecimal."""
    if not isinstance(esperados, dict):
        raise ErroSincronizacao(f"{PASTA}/{VERSAO} ilegível: 'arquivos' precisa ser um objeto")
    for rel, sha in esperados.items():
        partes = rel.split("/")
        if (not rel or rel.startswith("/") or "\\" in rel or ":" in rel
                or any(p in ("", ".", "..") for p in partes)):
            raise ErroSincronizacao(f"{PASTA}/{VERSAO}: caminho fora de {PASTA}/: {rel!r}")
        if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
            raise ErroSincronizacao(f"{PASTA}/{VERSAO}: sha256 inválido para {rel!r}")


def conferir(destino: Path) -> Deriva:
    pasta = destino / PASTA
    _recusar_links(pasta, PASTA)
    arquivo_versao = pasta / VERSAO
    if not arquivo_versao.is_file():
        raise ErroSincronizacao(f"{PASTA}/{VERSAO} não existe: rode a sincronização da fábrica")
    try:
        esperados: dict[str, str] = json.loads(arquivo_versao.read_text(encoding="utf-8"))["arquivos"]
    except (json.JSONDecodeError, KeyError, TypeError, UnicodeDecodeError) as e:
        raise ErroSincronizacao(f"{PASTA}/{VERSAO} ilegível: {e}") from e
    _conferir_manifesto(esperados)

    presentes = {
        p.relative_to(pasta).as_posix()
        for p in pasta.rglob("*")
        if p.is_file() and p.relative_to(pasta).as_posix() not in EDITAVEIS | {VERSAO}
    }
    alterados = tuple(sorted(r for r in esperados if r in presentes and _sha256(pasta / r) != esperados[r]))
    faltando = tuple(sorted(set(esperados) - presentes))
    sobrando = tuple(sorted(presentes - set(esperados)))
    return Deriva(alterados, faltando, sobrando)
