"""Termos proibidos antes do push: o que vai subir é conferido na máquina, antes de ficar público.

O check na CI chega tarde: num repositório público, o commit, a branch e o PR já estão visíveis quando ele
roda, e o histórico guarda até um arquivo criado e apagado dentro do mesmo PR. Aqui a conferência é feita
antes do `git push`, sobre exatamente o que vai subir:

- o nome de cada ref enviada (branch ou tag) e o objeto de cada tag anotada;
- cada commit novo inteiro: autor, committer e mensagem;
- o nome e o conteúdo de cada arquivo que algum desses commits cria ou muda, em cada versão, inclusive os
  que um commit seguinte apaga.

"Commit novo" é o que o destino ainda não tem: com o sha que o servidor informou, `remoto..local`; numa ref
nova, a história inteira, porque as refs remotas guardadas na máquina podem ser velhas ou de outro servidor.
Conteúdo binário também é lido: um NUL no começo não esconde um termo depois dele. Substituições
(`git replace`) são ignoradas, como o push ignora.

A lista vem de um arquivo fora do repositório (`--lista`, ou `FABRICA_TERMOS_ARQUIVO`), ou da variável
`TERMOS_PROIBIDOS`. Arquivo de lista dentro do repositório é recusado: ele seria commitado junto. Sem lista,
o push é barrado (falha fechada). A saída segue a regra do log público, mesmo sendo local: lugar oculto e só o
número do termo, porque um agente pode copiar a saída para um log.

Uso:
- como gancho do git (`ganchos/pre-push`, com `git config core.hooksPath ganchos`): o git passa as refs pela
  entrada padrão, uma por linha: `<ref local> <sha local> <ref remota> <sha remoto>`;
- à mão, ou por um agente de nuvem sem gancho: `python -m fabrica pre-push --atual` confere a história
  inteira da branch atual e o nome dela, sem confiar em nenhuma ref remota guardada na máquina (ela pode ser
  velha ou de outro servidor). Isso cobre `git push origin HEAD` e nada mais: tag, outra ref, outro nome de
  destino e `--mirror` só o gancho confere.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from . import git, termos
from .termos import Achado, ErroTermos

VARIAVEL_ARQUIVO = "FABRICA_TERMOS_ARQUIVO"
VARIAVEL_SUBMODULO = "FABRICA_PERMITIR_SUBMODULO"  # 1: o responsável conferiu o submódulo à mão
# O push manda o objeto original, mesmo com `git replace`; a conferência precisa ler o mesmo objeto.
_SEM_SUBSTITUICAO = ("--no-replace-objects",)
_ZERO = "0" * 40


def carregar_lista(raiz: Path, arquivo: str | None, ambiente: dict | None = None) -> list[str]:
    ambiente = os.environ if ambiente is None else ambiente
    arquivo = arquivo or ambiente.get(VARIAVEL_ARQUIVO) or None
    if arquivo is None:
        return termos.carregar((ambiente.get(termos.VARIAVEL) or "").lstrip("\ufeff") or None)
    caminho = Path(arquivo).expanduser().resolve()
    repo = raiz.resolve()
    if caminho == repo or repo in caminho.parents:
        raise ErroTermos("a lista de termos está dentro do repositório e seria commitada: guarde-a fora dele")
    try:
        texto = caminho.read_text(encoding="utf-8-sig")  # o BOM do Bloco de Notas grudaria no primeiro termo
    except OSError as e:
        raise ErroTermos(f"não consegui ler a lista de termos ({type(e).__name__})") from e
    return termos.carregar(texto)


def _bytes(raiz: Path, *args: str) -> bytes:
    try:
        r = subprocess.run(["git", *_SEM_SUBSTITUICAO, "-C", str(raiz), *args], capture_output=True,
                           check=False)
    except OSError as e:
        raise git.ErroGit(f"o git não pôde ser executado: {e}") from e
    if r.returncode != 0:
        raise git.ErroGit(f"git {args[0]} falhou ({r.returncode})")
    return r.stdout


def commits_novos(raiz: Path, local: str, remoto: str | None) -> list[str]:
    """Os commits que o push leva.

    Com o sha do remoto (o git o recebe do próprio servidor, na negociação do push), `remoto..local`. Numa ref
    nova, a história inteira de `local`: as refs remotas guardadas na máquina podem ser velhas, ou de outro
    servidor (um `set-url` não as apaga), e um commit que elas alcançam não está, por isso, no destino."""
    faixa = [f"{remoto}..{local}"] if remoto and set(remoto) != {"0"} else [local]
    saida = _bytes(raiz, "rev-list", *faixa, "--")
    return [linha.decode("ascii") for linha in saida.split() if linha]


class _Leitor:
    """`git cat-file --batch` aberto, um objeto por vez: nada de carregar todas as versões na memória."""

    def __init__(self, raiz: Path):
        try:
            self._p = subprocess.Popen(["git", *_SEM_SUBSTITUICAO, "-C", str(raiz), "cat-file", "--batch"],
                                       stdin=subprocess.PIPE,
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
        fim = self._p.stdout.read(1)  # a quebra de linha depois do conteúdo
        if len(dados) != tamanho or fim != b"\n":  # o git morreu no meio: só um pedaço seria conferido
            raise git.ErroGit(f"git cat-file: leitura de {sha} cortada")
        return cabecalho[1].decode("ascii"), dados

    def fechar(self) -> None:
        self._p.stdin.close()
        if self._p.wait() != 0:
            raise git.ErroGit(f"git cat-file terminou com {self._p.returncode}")


def _arquivos_do_commit(raiz: Path, commit: str, permitir_submodulo: bool = False
                        ) -> list[tuple[str, str, str | None]]:
    """(caminho, sha do blob) de cada arquivo que o commit cria ou muda, contra o primeiro pai (ou a raiz).
    Submódulo (modo 160000) volta sem blob: o commit dele não mora neste repositório; só o nome é conferido."""
    # --ignore-submodules=none: com `submodule.<nome>.ignore=all`, a mudança do submódulo sumiria do diff.
    saida = _bytes(raiz, "diff-tree", "-r", "-z", "--root", "--no-commit-id", "--no-renames", "-m",
                   "--first-parent", "--ignore-submodules=none", commit)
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
        if modo == b"160000":
            # Com `push.recurseSubmodules`, o push leva os commits do submódulo junto, e eles não passam por aqui.
            if not permitir_submodulo:
                raise ErroTermos("o envio muda um submódulo, e os commits dele não são conferidos aqui (com "
                                 "push.recurseSubmodules eles subiriam junto). Confira o submódulo à mão e, só "
                                 f"então, suba com {VARIAVEL_SUBMODULO}=1")
            arquivos.append((_nome(caminho), _texto(caminho), None))  # o nome é conferido; o commit, não
            continue
        arquivos.append((_nome(caminho), _texto(caminho), None if set(blob) == {"0"} else blob))
    return arquivos


def _conferir_arvore(raiz: Path, arvore: str, leitor: _Leitor, lista: list[str]) -> list[Achado]:
    """Uma ref que aponta para uma árvore publica a árvore inteira: nomes e conteúdos."""
    achados = []
    for entrada in _bytes(raiz, "ls-tree", "-r", "-z", arvore).split(b"\0"):
        if not entrada:
            continue
        meta, _, caminho = entrada.partition(b"\t")
        modo, tipo, sha = meta.split()
        nome = _nome(caminho)
        achados += [Achado(nome, 0, a.termo) for a in _uma_vez(termos.procurar(nome, _texto(caminho), lista))]
        if tipo == b"blob" and modo != b"160000":
            _, conteudo = leitor.ler(sha.decode("ascii"))
            achados += _uma_vez(termos.procurar(nome, _texto(conteudo), lista))
    return achados


def _nome(bruto: bytes) -> str:
    """O nome para mostrar: cada parte do caminho em UTF-8, ou em cp1252 quando não é UTF-8 válido (nome herdado
    do Windows). Assim a ocultação da saída acha o termo em cada parte, com o acento no lugar."""
    partes = []
    for parte in bruto.split(b"/"):
        try:
            partes.append(parte.decode("utf-8"))
        except UnicodeDecodeError:
            partes.append(parte.decode("cp1252", errors="replace"))
    return "/".join(partes)


def _uma_vez(achados: list[Achado]) -> list[Achado]:
    """Um achado por termo e lugar: as leituras em UTF-8 e UTF-16 do mesmo conteúdo acham o mesmo termo."""
    vistos, unicos = set(), []
    for a in achados:
        if (a.onde, a.termo) not in vistos:
            vistos.add((a.onde, a.termo))
            unicos.append(a)
    return unicos


def _texto(dados: bytes) -> str:
    """Todo conteúdo é lido como texto, binário inclusive: um NUL no começo não esconde um termo depois dele.
    Também é lido como cp1252 (que cobre o ISO-8859-1 das letras acentuadas): um arquivo do Windows, ou um commit
    com `encoding ISO-8859-1`, tem o "ã" num byte só, que em UTF-8 viraria "�". Com NUL, o conteúdo também é
    lido como UTF-16 (LE e BE), onde cada letra vem com um NUL ao lado."""
    sem_nul = dados.replace(b"\0", b"\n")
    texto = sem_nul.decode("utf-8", errors="replace") + "\n" + sem_nul.decode("cp1252", errors="replace")
    if b"\0" in dados:
        for codificacao in ("utf-16-le", "utf-16-be"):
            for inicio in (0, 1):  # o texto pode começar num byte ímpar
                texto += "\n" + dados[inicio:].decode(codificacao, errors="replace")
    return texto


def conferir(raiz: Path, envios: list[tuple[str, str, str, str]], lista: list[str]) -> list[Achado]:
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
                lido = _texto(nome.encode("utf-8", "surrogateescape"))  # UTF-8 e cp1252, como os caminhos
                achados += [Achado("nome da ref", 0, a.termo) for a in _uma_vez(termos.procurar("ref", lido, lista))]
            if set(sha_local) == {"0"}:
                continue  # apagar uma ref remota não sobe conteúdo
            alvo = sha_local
            tipo, dados = leitor.ler(alvo)
            while tipo == "tag":  # tag anotada: o objeto da tag também sobe
                achados += _uma_vez(termos.procurar(f"tag {alvo[:7]}", _texto(dados), lista))
                alvo = dados.split(b"\n", 1)[0].removeprefix(b"object ").decode("ascii")
                tipo, dados = leitor.ler(alvo)
            if tipo == "blob":  # `git push origin <blob>:refs/tags/x` publica o blob sozinho
                achados += _uma_vez(termos.procurar(f"blob {alvo[:7]}", _texto(dados), lista))
                continue
            if tipo == "tree":
                achados += _conferir_arvore(raiz, alvo, leitor, lista)
                continue
            commits += [c for c in commits_novos(raiz, alvo, sha_remoto) if c not in commits]
        vistos: set[str] = set()
        for commit in commits:
            _, objeto = leitor.ler(commit)
            achados += _uma_vez(termos.procurar(f"commit {commit[:7]}", _texto(objeto), lista))
            permitir = os.environ.get(VARIAVEL_SUBMODULO) == "1"
            for caminho, nome_lido, blob in _arquivos_do_commit(raiz, commit, permitir):
                # O nome também é lido em UTF-8 e cp1252: um nome herdado do Windows tem o acento num byte só.
                achados += [Achado(caminho, 0, a.termo) for a in _uma_vez(termos.procurar(caminho, nome_lido, lista))]
                if blob is None or blob in vistos:
                    continue
                vistos.add(blob)
                _, conteudo = leitor.ler(blob)
                achados += _uma_vez(termos.procurar(caminho, _texto(conteudo), lista))
    except BaseException:
        leitor._p.kill()
        leitor._p.wait()
        raise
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


def envios_da_branch_atual(raiz: Path) -> list[tuple[str, str, str, str]]:
    """O que `git push <remoto> HEAD` pode levar, tratado como ref nova: a história inteira de HEAD, o nome da
    branch e toda tag que aponta para essa história (com `push.followTags`, o push leva as anotadas junto).
    Não cobre outra ref, outro nome de destino nem `--mirror`: para isso, só o gancho."""
    topo = git.rodar(raiz, "rev-parse", "HEAD").strip()
    ramo = git.rodar(raiz, "rev-parse", "--abbrev-ref", "HEAD").strip()
    envios = [(f"refs/heads/{ramo}", topo, f"refs/heads/{ramo}", _ZERO)]
    for linha in git.rodar(raiz, "for-each-ref", "--merged", topo, "--format=%(objectname) %(refname)",
                           "refs/tags/").splitlines():
        sha, _, ref = linha.partition(" ")
        if sha and ref:
            envios.append((ref, sha, ref, _ZERO))
    return envios
