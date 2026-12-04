"""Leitura do `.fabrica/projeto.toml`, o único arquivo de `.fabrica/` que o projeto edita.

Chave desconhecida é erro, como no `roteamento.toml`. Um erro de digitação ignorado em silêncio muda a regra:
`[classe]` no lugar de `[classes]` deixava os caminhos de classe A do projeto vazios, e tudo caía para B.
"""
from __future__ import annotations

import difflib
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

MODOS = ("desenvolvimento", "manutencao")
ARQUIVO = Path(".fabrica") / "projeto.toml"
CHAVES = ("nome", "modo", "camada", "classes")
CHAVES_CLASSES = ("a", "b", "c")  # B é o padrão; `b` tira do C o que o produto publica ou usa (página .md)


class ErroProjeto(ValueError):
    pass


def _recusar_desconhecidas(dados: dict, validas: tuple[str, ...], onde: str) -> None:
    for chave in dados:
        if chave not in validas:
            parecida = difflib.get_close_matches(chave, validas, n=1)
            dica = f"; quis dizer '{parecida[0]}'?" if parecida else "."
            raise ErroProjeto(f"{ARQUIVO}: chave desconhecida '{onde}{chave}'{dica} "
                              f"Válidas: {', '.join(validas)}")


@dataclass(frozen=True)
class Projeto:
    nome: str
    modo: str
    camada: str
    classe_a: tuple[str, ...] = field(default_factory=tuple)
    classe_b: tuple[str, ...] = field(default_factory=tuple)
    classe_c: tuple[str, ...] = field(default_factory=tuple)


def ler(raiz: Path) -> Projeto:
    caminho = raiz / ARQUIVO
    if not caminho.is_file():
        raise ErroProjeto(f"{ARQUIVO} não existe em {raiz}")
    with caminho.open("rb") as f:
        dados = tomllib.load(f)
    _recusar_desconhecidas(dados, CHAVES, "")

    def texto(chave: str) -> str:
        valor = dados.get(chave)
        if not isinstance(valor, str) or not valor.strip():
            raise ErroProjeto(f"{ARQUIVO}: '{chave}' é obrigatório e precisa ser texto")
        return valor.strip()

    def lista(secao: dict, chave: str) -> tuple[str, ...]:
        valor = secao.get(chave, [])
        if not isinstance(valor, list) or not all(isinstance(v, str) and v for v in valor):
            raise ErroProjeto(f"{ARQUIVO}: 'classes.{chave}' precisa ser lista de padrões")
        return tuple(valor)

    modo = texto("modo")
    if modo not in MODOS:
        raise ErroProjeto(f"{ARQUIVO}: modo '{modo}' inválido; use {' ou '.join(MODOS)}")
    classes = dados.get("classes", {})
    if not isinstance(classes, dict):
        raise ErroProjeto(f"{ARQUIVO}: [classes] precisa ser uma tabela")
    _recusar_desconhecidas(classes, CHAVES_CLASSES, "classes.")
    return Projeto(
        nome=texto("nome"),
        modo=modo,
        camada=texto("camada"),
        classe_a=lista(classes, "a"),
        classe_b=lista(classes, "b"),
        classe_c=lista(classes, "c"),
    )
