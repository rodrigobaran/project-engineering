"""Termos proibidos: impede que nome de cliente ou de projeto privado chegue ao repositório público.

A lista não pode morar aqui, porque publicá-la já seria o vazamento. Ela chega pela variável de ambiente
`TERMOS_PROIBIDOS` (um secret do GitHub Actions), um termo por linha; linhas vazias e começadas por `#`
são ignoradas.

O log da CI de um repositório público é público. Por isso a saída mostra onde o termo apareceu e o
número dele na lista, nunca o termo nem o trecho. O lugar também passa por `ocultar`: quando o termo está
no caminho (no nome do arquivo ou numa pasta), a parte do caminho que o contém vira `[termo N]`, inclusive
nos achados de dentro do arquivo.

A comparação ignora maiúsculas e acentos: `Padaria São João` e `PADARIA SAO JOAO` são o mesmo termo.
"""
from __future__ import annotations

import json
import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from . import git

VARIAVEL = "TERMOS_PROIBIDOS"
MINIMO = 3


class ErroTermos(ValueError):
    pass


@dataclass(frozen=True)
class Achado:
    onde: str
    linha: int  # 0 quando o termo está no nome do arquivo
    termo: int  # posição do termo na lista, a partir de 1


def normalizar(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in decomposto if not unicodedata.combining(c)).casefold()


OCULTO = "[caminho com termo proibido]"
MENSAGEM_OCULTA = "[mensagem omitida: ela contém um termo proibido]"


def ocultar(onde: str, termos: list[str]) -> str:
    """O lugar de um achado sem nenhum termo da lista, para ir ao log público.

    Cada parte do caminho (entre barras) que contém um termo vira `[termo N]`. Se, depois disso, o que
    sobrou do texto original ainda tiver um termo (um termo com barra, que atravessa as partes), o lugar
    inteiro vira `OCULTO`. O que entra no lugar não depende do texto da lista, só dos números dos termos
    achados, que a linha do achado já mostra. Um termo que por acaso coincida com um desses textos fixos
    (`[termo 1]`, `OCULTO`) não é revelado: o texto sai igual qualquer que seja a lista.
    """
    partes = onde.split("/")
    sobra = []
    for i, parte in enumerate(partes):
        numeros = [n for n, termo in enumerate(termos, start=1) if termo in normalizar(parte)]
        if numeros:
            partes[i] = "[" + ", ".join(f"termo {n}" for n in numeros) + "]"
            sobra.append("\0")
        else:
            sobra.append(parte)
    restante = normalizar("/".join(sobra))
    if any(termo in restante for termo in termos):
        return OCULTO
    return "/".join(partes)


def ocultar_mensagem(texto: str, termos: list[str]) -> str:
    """Mensagem de erro para o log público: se tiver um termo, some inteira.

    Erro do git (com nome de branch ou intervalo), de leitura de arquivo ou do evento pode citar texto do PR.
    """
    normal = normalizar(texto)
    return MENSAGEM_OCULTA if any(termo in normal for termo in termos) else texto


def carregar(texto: str | None) -> list[str]:
    if texto is None or not texto.strip():
        raise ErroTermos(f"{VARIAVEL} ausente ou vazia: o check falha fechado. Cadastre o secret no repositório.")
    termos = []
    for linha in texto.splitlines():
        linha = linha.strip()
        if not linha or linha.startswith("#"):
            continue
        if len(normalizar(linha)) < MINIMO:
            raise ErroTermos(f"termo {len(termos) + 1} tem menos de {MINIMO} caracteres e casaria em quase tudo")
        termos.append(normalizar(linha))
    if not termos:
        raise ErroTermos(f"{VARIAVEL} não tem nenhum termo")
    return termos


def procurar(onde: str, texto: str, termos: list[str]) -> list[Achado]:
    achados = []
    for n, linha in enumerate(texto.splitlines(), start=1):
        normal = normalizar(linha)
        achados.extend(Achado(onde, n, i) for i, termo in enumerate(termos, start=1) if termo in normal)
    return achados


def _texto_do_arquivo(caminho: Path) -> str | None:
    dados = caminho.read_bytes()
    if b"\0" in dados[:8192]:
        return None  # binário
    return dados.decode("utf-8", errors="replace")


def conferir_arvore(raiz: Path, termos: list[str]) -> list[Achado]:
    achados = []
    for nome in git.rodar(raiz, "ls-files", "-z").split("\0"):
        if not nome:
            continue
        achados.extend(Achado(nome, 0, a.termo) for a in procurar(nome, nome, termos))
        caminho = raiz / nome
        if caminho.is_file() and not caminho.is_symlink():
            texto = _texto_do_arquivo(caminho)
            if texto is not None:
                achados.extend(procurar(nome, texto, termos))
    return achados


def conferir_commits(raiz: Path, intervalo: str, termos: list[str]) -> list[Achado]:
    achados = []
    saida = git.rodar(raiz, "log", "--format=%H%x1f%B%x1e", *git.revisoes(intervalo, raiz), "--")
    for bloco in saida.split("\x1e"):
        bloco = bloco.lstrip("\n")
        if not bloco:
            continue
        sha, _, mensagem = bloco.partition("\x1f")
        achados.extend(procurar(f"mensagem do commit {sha[:7]}", mensagem, termos))
    return achados


def conferir_evento(caminho: Path, termos: list[str]) -> list[Achado]:
    """Título e corpo do PR lidos do payload do evento (`$GITHUB_EVENT_PATH`).

    Ler do arquivo, e não de variável de ambiente, evita que o Actions repita o corpo inteiro do PR no
    cabeçalho do passo e mantém o texto do PR longe de qualquer interpolação em shell.
    """
    try:
        evento = json.loads(caminho.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ErroTermos(f"não consegui ler o evento em {caminho}: {e}") from e
    pr = evento.get("pull_request") or {}
    achados = []
    for campo in ("title", "body"):
        achados.extend(procurar(f"{campo} do PR", pr.get(campo) or "", termos))
    return achados


def conferir_variaveis(nomes: list[str], termos: list[str]) -> list[Achado]:
    achados = []
    for nome in nomes:
        achados.extend(procurar(f"${nome}", os.environ.get(nome, ""), termos))
    return achados
