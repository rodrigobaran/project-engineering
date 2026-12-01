"""Termos proibidos antes do push: o que vai subir é conferido na máquina, antes de ficar público.

O check na CI chega tarde: num repositório público, o commit, a branch e o PR já estão visíveis quando ele
roda, e o histórico guarda até um arquivo criado e apagado dentro do mesmo PR. Aqui a conferência é feita
antes do `git push`, sobre exatamente o que vai subir:

- o nome de cada ref enviada (a branch);
- a mensagem de cada commit novo;
- o nome e o conteúdo de cada arquivo que algum desses commits cria ou muda, em cada versão, inclusive os
  que um commit seguinte apaga.

"Commit novo" é o que o remoto ainda não tem: com o sha do remoto, `remoto..local`; numa branch nova,
tudo o que nenhuma ref remota conhecida alcança.

A lista vem de um arquivo fora do repositório (`--lista`, ou `FABRICA_TERMOS_ARQUIVO`), ou da variável
`TERMOS_PROIBIDOS`. Arquivo de lista dentro do repositório é recusado: ele seria commitado junto. Sem lista,
o push é barrado (falha fechada). A saída segue a regra do log público, mesmo sendo local: lugar oculto e só o
número do termo, porque um agente pode copiar a saída para um log.

Uso:
- como gancho do git (`ganchos/pre-push`, com `git config core.hooksPath ganchos`): o git passa as refs pela
  entrada padrão, uma por linha: `<ref local> <sha local> <ref remota> <sha remoto>`;
- à mão, ou por um agente de nuvem sem gancho: `python -m fabrica pre-push --base origin/main` confere
  `origin/main..HEAD` e o nome da branch atual.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from . import git, termos
from .termos import Achado, ErroTermos

VARIAVEL_ARQUIVO = "FABRICA_TERMOS_ARQUIVO"
_ZERO = "0" * 40


def carregar_lista(raiz: Path, arquivo: str | None, ambiente: dict | None = None) -> list[str]:
    ambiente = os.environ if ambiente is None else ambiente
    arquivo = arquivo or ambiente.get(VARIAVEL_ARQUIVO) or None
    if arquivo is None:
        return termos.carregar(ambiente.get(termos.VARIAVEL))
    caminho = Path(arquivo).expanduser().resolve()
    repo = raiz.resolve()
    if caminho == repo or repo in caminho.parents:
        raise ErroTermos("a lista de termos está dentro do repositório e seria commitada: guarde-a fora dele")
    try:
        texto = caminho.read_text(encoding="utf-8")
    except OSError as e:
        raise ErroTermos(f"não consegui ler a lista de termos ({type(e).__name__})") from e
    return termos.carregar(texto)


def _bytes(raiz: Path, *args: str, entrada: bytes | None = None) -> bytes:
    try:
        r = subprocess.run(["git", "-C", str(raiz), *args], input=entrada, capture_output=True, check=False)
    except OSError as e:
        raise git.ErroGit(f"o git não pôde ser executado: {e}") from e
    if r.returncode != 0:
        raise git.ErroGit(f"git {args[0]} falhou ({r.returncode})")
    return r.stdout


def commits_novos(raiz: Path, local: str, remoto: str | None) -> list[str]:
    """Os commits que o push leva: os que o remoto ainda não tem."""
    novo = not remoto or remoto == _ZERO  # branch nova: o que nenhuma ref remota conhecida alcança
    faixa = [local, "--not", "--remotes"] if novo else [f"{remoto}..{local}"]
    saida = _bytes(raiz, "rev-list", *faixa, "--")
    return [linha.decode("ascii") for linha in saida.split() if linha]


def _objetos(raiz: Path, shas: list[str]) -> dict[str, bytes]:
    if not shas:
        return {}
    saida = _bytes(raiz, "cat-file", "--batch", entrada="".join(f"{s}\n" for s in shas).encode("ascii"))
    lidos, i = {}, 0
    for sha in shas:
        fim = saida.index(b"\n", i)
        cabecalho = saida[i:fim].split()
        if len(cabecalho) != 3 or cabecalho[0].decode("ascii", "replace") != sha:
            raise git.ErroGit(f"git cat-file: saída inesperada para {sha}")
        tamanho = int(cabecalho[2])
        lidos[sha] = saida[fim + 1:fim + 1 + tamanho]
        i = fim + 1 + tamanho + 1
    return lidos


def _arquivos_do_commit(raiz: Path, commit: str) -> list[tuple[str, str]]:
    """(caminho, sha do blob) de cada arquivo que o commit cria ou muda; contra o primeiro pai, ou a raiz."""
    saida = _bytes(raiz, "diff-tree", "-r", "-z", "--root", "--no-commit-id", "--no-renames", "-m",
                   "--first-parent", commit)
    campos = saida.split(b"\0")
    arquivos, i = [], 0
    while i + 1 < len(campos):
        meta, caminho = campos[i], campos[i + 1]
        i += 2
        partes = meta.split()
        if len(partes) < 5 or not partes[0].startswith(b":"):
            raise git.ErroGit("git diff-tree: saída inesperada")
        blob, status = partes[3].decode("ascii"), partes[4][:1]
        if status != b"D" and set(blob) != {"0"}:
            arquivos.append((caminho.decode("utf-8", "surrogateescape"), blob))
    return arquivos


def _texto(dados: bytes) -> str | None:
    if b"\0" in dados[:8192]:
        return None  # binário
    return dados.decode("utf-8", errors="replace")


def conferir(raiz: Path, envios: list[tuple[str, str, str, str]], lista: list[str]) -> list[Achado]:
    """`envios`: (ref local, sha local, ref remota, sha remoto), como o git passa ao pre-push."""
    achados: list[Achado] = []
    commits: list[str] = []
    for ref_local, sha_local, ref_remota, sha_remoto in envios:
        for nome in {ref_local, ref_remota}:
            achados += [Achado("nome da branch", 0, a.termo) for a in termos.procurar("ref", nome, lista)]
        if set(sha_local) == {"0"}:
            continue  # apagar uma branch remota não sobe conteúdo
        commits += [c for c in commits_novos(raiz, sha_local, sha_remoto) if c not in commits]
    mensagens = _objetos(raiz, commits)
    blobs: dict[str, list[str]] = {}
    for commit in commits:
        _, _, mensagem = mensagens[commit].partition(b"\n\n")
        achados += termos.procurar(f"mensagem do commit {commit[:7]}", mensagem.decode("utf-8", "replace"), lista)
        for caminho, blob in _arquivos_do_commit(raiz, commit):
            achados += [Achado(caminho, 0, a.termo) for a in termos.procurar(caminho, caminho, lista)]
            blobs.setdefault(blob, []).append(caminho)
    conteudos = _objetos(raiz, list(blobs))
    for blob, caminhos in blobs.items():
        texto = _texto(conteudos[blob])
        if texto is not None:
            achados += termos.procurar(caminhos[0], texto, lista)
    return achados


def envios_da_entrada(texto: str) -> list[tuple[str, str, str, str]]:
    envios = []
    for linha in texto.splitlines():
        if not linha.strip():
            continue
        partes = linha.split()
        if len(partes) != 4:
            raise ErroTermos("entrada do pre-push inesperada: esperava 4 campos por linha")
        envios.append((partes[0], partes[1], partes[2], partes[3]))
    return envios


def envios_da_base(raiz: Path, base: str) -> list[tuple[str, str, str, str]]:
    """O que `git push` da branch atual levaria, contando a partir de `base` (por exemplo, origin/main)."""
    if base.startswith("-"):
        raise git.ErroGit(f"ref base inválida: {base!r}")
    topo = git.rodar(raiz, "rev-parse", "HEAD").strip()
    raiz_base = git.rodar(raiz, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
    ramo = git.rodar(raiz, "rev-parse", "--abbrev-ref", "HEAD").strip()
    return [(f"refs/heads/{ramo}", topo, f"refs/heads/{ramo}", raiz_base)]
