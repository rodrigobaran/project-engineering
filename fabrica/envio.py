"""Termos proibidos antes do push: o que vai subir é conferido na máquina, antes de ficar público.

O check na CI chega tarde: num repositório público, o commit, a branch e o PR já estão visíveis quando ele
roda, e o histórico guarda até um arquivo criado e apagado dentro do mesmo PR. Aqui a conferência é feita
antes do `git push`, sobre exatamente o que vai subir:

- o nome de cada ref enviada (branch ou tag) e o objeto de cada tag anotada;
- cada commit novo inteiro: autor, committer e mensagem;
- o nome e o conteúdo de cada arquivo que algum desses commits cria ou muda, em cada versão, inclusive os
  que um commit seguinte apaga.

"Commit novo" é o que o remoto de destino ainda não tem: com o sha do remoto, `remoto..local`; numa ref nova,
tudo o que as refs daquele remoto não alcançam (um commit que só outro remoto conhece também sobe). Conteúdo
binário também é lido: um NUL no começo não esconde um termo depois dele.

A lista vem de um arquivo fora do repositório (`--lista`, ou `FABRICA_TERMOS_ARQUIVO`), ou da variável
`TERMOS_PROIBIDOS`. Arquivo de lista dentro do repositório é recusado: ele seria commitado junto. Sem lista,
o push é barrado (falha fechada). A saída segue a regra do log público, mesmo sendo local: lugar oculto e só o
número do termo, porque um agente pode copiar a saída para um log.

Uso:
- como gancho do git (`ganchos/pre-push`, com `git config core.hooksPath ganchos`): o git passa as refs pela
  entrada padrão, uma por linha: `<ref local> <sha local> <ref remota> <sha remoto>`;
- à mão, ou por um agente de nuvem sem gancho: `python -m fabrica pre-push --base origin/main` confere
  `origin/main..HEAD` e o nome da branch atual. Isso cobre `git push origin HEAD` e nada mais: tag, outra
  ref, outro nome de destino e `--mirror` só o gancho confere.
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


def _bytes(raiz: Path, *args: str) -> bytes:
    try:
        r = subprocess.run(["git", "-C", str(raiz), *args], capture_output=True, check=False)
    except OSError as e:
        raise git.ErroGit(f"o git não pôde ser executado: {e}") from e
    if r.returncode != 0:
        raise git.ErroGit(f"git {args[0]} falhou ({r.returncode})")
    return r.stdout


def commits_novos(raiz: Path, local: str, remoto: str | None, nome_remoto: str | None) -> list[str]:
    """Os commits que o push leva: os que o remoto de destino ainda não tem.

    Com o sha do remoto, `remoto..local`. Numa ref nova, tudo o que as refs **daquele** remoto não alcançam: um
    commit que só outro remoto (um privado, por exemplo) conhece também sobe, e precisa ser conferido. Push
    para um endereço sem remoto configurado confere a história inteira."""
    if remoto and set(remoto) != {"0"}:
        faixa = [f"{remoto}..{local}"]
    elif nome_remoto and _remoto_configurado(raiz, nome_remoto):
        faixa = [local, "--not", f"--remotes={nome_remoto}"]
    else:
        faixa = [local]
    saida = _bytes(raiz, "rev-list", *faixa, "--")
    return [linha.decode("ascii") for linha in saida.split() if linha]


def _remoto_configurado(raiz: Path, nome: str) -> bool:
    """O remoto existe, e as refs dele dizem o que o destino tem: o push vai para o mesmo endereço do fetch.
    Com `pushurl` diferente do `url`, as refs locais são do servidor do fetch, não do destino."""
    if nome.startswith("-") or "/" in nome or ":" in nome:
        return False
    if nome not in _bytes(raiz, "remote").decode("utf-8", "replace").split():
        return False
    urls = _bytes(raiz, "remote", "get-url", "--all", nome).split()
    envio = _bytes(raiz, "remote", "get-url", "--push", "--all", nome).split()
    return sorted(urls) == sorted(envio)


class _Leitor:
    """`git cat-file --batch` aberto, um objeto por vez: nada de carregar todas as versões na memória."""

    def __init__(self, raiz: Path):
        try:
            self._p = subprocess.Popen(["git", "-C", str(raiz), "cat-file", "--batch"], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as e:
            raise git.ErroGit(f"o git não pôde ser executado: {e}") from e

    def ler(self, sha: str) -> tuple[str, bytes]:
        """(tipo, conteúdo) do objeto."""
        self._p.stdin.write(f"{sha}\n".encode("ascii"))
        self._p.stdin.flush()
        cabecalho = self._p.stdout.readline().split()
        if len(cabecalho) != 3:
            raise git.ErroGit(f"git cat-file: objeto {sha} não encontrado")
        tamanho = int(cabecalho[2])
        dados = self._p.stdout.read(tamanho)
        self._p.stdout.read(1)  # a quebra de linha depois do conteúdo
        return cabecalho[1].decode("ascii"), dados

    def fechar(self) -> None:
        self._p.stdin.close()
        self._p.wait()


def _arquivos_do_commit(raiz: Path, commit: str) -> list[tuple[str, str | None]]:
    """(caminho, sha do blob) de cada arquivo que o commit cria ou muda, contra o primeiro pai (ou a raiz).
    Submódulo (modo 160000) volta sem blob: o commit dele não mora neste repositório; só o nome é conferido."""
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
        modo, blob, status = partes[1], partes[3].decode("ascii"), partes[4][:1]
        if status == b"D":
            continue
        nome = caminho.decode("utf-8", "surrogateescape")
        arquivos.append((nome, None if modo == b"160000" or set(blob) == {"0"} else blob))
    return arquivos


def _conferir_arvore(raiz: Path, arvore: str, leitor: _Leitor, lista: list[str]) -> list[Achado]:
    """Uma ref que aponta para uma árvore publica a árvore inteira: nomes e conteúdos."""
    achados = []
    for entrada in _bytes(raiz, "ls-tree", "-r", "-z", arvore).split(b"\0"):
        if not entrada:
            continue
        meta, _, caminho = entrada.partition(b"\t")
        modo, tipo, sha = meta.split()
        nome = caminho.decode("utf-8", "surrogateescape")
        achados += [Achado(nome, 0, a.termo) for a in termos.procurar(nome, nome, lista)]
        if tipo == b"blob" and modo != b"160000":
            _, conteudo = leitor.ler(sha.decode("ascii"))
            achados += termos.procurar(nome, _texto(conteudo), lista)
    return achados


def _texto(dados: bytes) -> str:
    """Todo conteúdo é lido como texto, binário inclusive: um NUL no começo não esconde um termo depois dele."""
    return dados.replace(b"\0", b"\n").decode("utf-8", errors="replace")


def conferir(raiz: Path, envios: list[tuple[str, str, str, str]], lista: list[str],
             nome_remoto: str | None = None) -> list[Achado]:
    """`envios`: (ref local, sha local, ref remota, sha remoto), como o git passa ao pre-push.

    Confere o nome de cada ref, o objeto de cada tag anotada (nome, mensagem, quem marcou), cada commit novo
    inteiro (autor, committer e mensagem) e o nome e o conteúdo de cada versão de cada arquivo que esses
    commits criam ou mudam."""
    achados: list[Achado] = []
    commits: list[str] = []
    leitor = _Leitor(raiz)
    try:
        for ref_local, sha_local, ref_remota, sha_remoto in envios:
            for nome in {ref_local, ref_remota}:
                achados += [Achado("nome da ref", 0, a.termo) for a in termos.procurar("ref", nome, lista)]
            if set(sha_local) == {"0"}:
                continue  # apagar uma ref remota não sobe conteúdo
            alvo = sha_local
            tipo, dados = leitor.ler(alvo)
            while tipo == "tag":  # tag anotada: o objeto da tag também sobe
                achados += termos.procurar(f"tag {alvo[:7]}", _texto(dados), lista)
                alvo = dados.split(b"\n", 1)[0].removeprefix(b"object ").decode("ascii")
                tipo, dados = leitor.ler(alvo)
            if tipo == "blob":  # `git push origin <blob>:refs/tags/x` publica o blob sozinho
                achados += termos.procurar(f"blob {alvo[:7]}", _texto(dados), lista)
                continue
            if tipo == "tree":
                achados += _conferir_arvore(raiz, alvo, leitor, lista)
                continue
            commits += [c for c in commits_novos(raiz, alvo, sha_remoto, nome_remoto) if c not in commits]
        vistos: set[str] = set()
        for commit in commits:
            _, objeto = leitor.ler(commit)
            achados += termos.procurar(f"commit {commit[:7]}", _texto(objeto), lista)
            for caminho, blob in _arquivos_do_commit(raiz, commit):
                achados += [Achado(caminho, 0, a.termo) for a in termos.procurar(caminho, caminho, lista)]
                if blob is None or blob in vistos:
                    continue
                vistos.add(blob)
                _, conteudo = leitor.ler(blob)
                achados += termos.procurar(caminho, _texto(conteudo), lista)
    finally:
        leitor.fechar()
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
    """O que `git push <remoto> HEAD` da branch atual leva, contando a partir de `base` (por exemplo,
    origin/main). Não cobre tag, outra ref, outro nome de destino nem `--mirror`: para isso, só o gancho."""
    if base.startswith("-"):
        raise git.ErroGit(f"ref base inválida: {base!r}")
    topo = git.rodar(raiz, "rev-parse", "HEAD").strip()
    raiz_base = git.rodar(raiz, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
    ramo = git.rodar(raiz, "rev-parse", "--abbrev-ref", "HEAD").strip()
    return [(f"refs/heads/{ramo}", topo, f"refs/heads/{ramo}", raiz_base)]
