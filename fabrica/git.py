"""Chamadas ao git usadas pelos checks. Saída sempre em texto, sem cor e sem diff externo."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

_SHA_NULO = re.compile(r"0{40}|0{64}")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class ErroGit(RuntimeError):
    pass


def rodar(raiz: Path, *args: str) -> str:
    comando = ["git", "-C", str(raiz), "-c", "color.ui=never", "-c", "log.showSignature=false", *args]
    try:
        r = subprocess.run(comando, capture_output=True, text=True, encoding="utf-8", errors="surrogateescape",
                           check=False)
    except OSError as e:  # git fora do PATH, ou sem permissão para rodar
        raise ErroGit(f"o git não pôde ser executado: {e}") from e
    if r.returncode != 0:
        raise ErroGit(f"git {args[0]} falhou ({r.returncode}): {r.stderr.strip()}")
    return r.stdout


def objetos(raiz: Path, shas: list[str]) -> dict[str, bytes]:
    """O conteúdo cru de cada objeto (`git cat-file --batch`), sem recodificação nem tradução de fim de linha."""
    if not shas:
        return {}
    comando = ["git", "-C", str(raiz), "cat-file", "--batch"]
    try:
        r = subprocess.run(comando, input="".join(f"{s}\n" for s in shas).encode("ascii"), capture_output=True,
                           check=False)
    except OSError as e:
        raise ErroGit(f"o git não pôde ser executado: {e}") from e
    if r.returncode != 0:
        raise ErroGit(f"git cat-file falhou ({r.returncode})")
    saida, i, lidos = r.stdout, 0, {}
    for sha in shas:
        fim = saida.index(b"\n", i)
        cabecalho = saida[i:fim].split()
        if len(cabecalho) != 3 or cabecalho[0].decode("ascii", "replace") != sha:
            raise ErroGit(f"git cat-file: saída inesperada para {sha}")
        tamanho = int(cabecalho[2])
        lidos[sha] = saida[fim + 1:fim + 1 + tamanho]
        i = fim + 1 + tamanho + 1
    return lidos


def _sem_git(comando: list[str], **opcoes) -> subprocess.CompletedProcess:
    """`subprocess.run` com o git fora do PATH virando ErroGit, como em `rodar`: código 2 com motivo."""
    try:
        return subprocess.run(comando, capture_output=True, check=False, **opcoes)
    except OSError as e:
        raise ErroGit(f"o git não pôde ser executado: {e}") from e


def existe_commit(raiz: Path, revisao: str) -> bool:
    r = _sem_git(["git", "-C", str(raiz), "cat-file", "-e", f"{revisao}^{{commit}}"])
    return r.returncode == 0


def _um_commit(raiz: Path, revisao: str, papel: str) -> str:
    """O SHA de um commit só. Uma expressão do git (`HEAD^!`, `^x`, `a...b`) que seleciona outra coisa é erro: no
    lugar do topo, ela cortaria os ancestrais da conferência. A mensagem cita a revisão, para ser legível; o
    comando `termos` oculta a mensagem inteira quando ela tem um termo proibido."""
    r = _sem_git(["git", "-C", str(raiz), "rev-parse", "--verify", "--quiet", "--end-of-options",
                  f"{revisao}^{{commit}}"], text=True)
    sha = r.stdout.strip()
    if r.returncode != 0 or not _SHA.fullmatch(sha):
        raise ErroGit(f"o {papel} do intervalo ({revisao!r}) não é um commit deste repositório")
    return sha


def revisoes(intervalo: str, raiz: Path | None = None) -> list[str]:
    """Converte `BASE..HEAD` em argumentos de `git rev-list`/`git log`.

    No push que cria uma branch, o GitHub manda BASE = 000...0; nesse caso vale todo o histórico de HEAD.
    Num push forçado, BASE é o SHA de um commit que saiu do histórico e não vem no checkout. Com `raiz`, um
    SHA que não existe ali também vale como todo o histórico de HEAD: o check confere mais, nunca menos.
    Uma base por nome (`origin/mian`) que não existe continua erro: é digitação, não push forçado.
    Com `raiz`, a base e o topo viram SHAs de um commit só, e o resultado só tem SHAs.
    """
    if intervalo.startswith("-"):
        raise ErroGit(f"intervalo inválido: {intervalo!r}")
    base, sep, topo = intervalo.partition("..")
    if not sep or not base or not topo or topo.startswith((".", "-")):  # `-x` viraria opção do git
        raise ErroGit(f"intervalo precisa ser BASE..HEAD: {intervalo!r}")
    if raiz is not None:
        topo = _um_commit(raiz, topo, "topo")
    if _SHA_NULO.fullmatch(base):
        return [topo]
    if raiz is not None and _SHA.fullmatch(base) and not existe_commit(raiz, base):
        # Num clone raso, a base também "não existe", mas o histórico de HEAD está cortado: alargar
        # conferiria menos commits, não mais. Aí o certo é falhar e pedir o histórico inteiro.
        if rodar(raiz, "rev-parse", "--is-shallow-repository").strip() == "true":
            raise ErroGit(f"a base {base} não está neste clone raso; faça o checkout com fetch-depth: 0")
        # Só a base, que é um SHA: o topo pode ser o nome de uma branch, e o nome pode ter um termo proibido.
        print(f"aviso: a base {base} não existe neste repositório (push forçado?); "
              "conferindo todo o histórico do topo", file=sys.stderr)
        return [topo]
    if raiz is not None:
        base = _um_commit(raiz, base, "base")
    return [f"{base}..{topo}"]
