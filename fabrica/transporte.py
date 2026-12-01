"""Transporte HTTP mínimo para os clientes dos fornecedores, só com a biblioteca padrão.

O cliente monta a `Requisicao` e lê a `RespostaHttp` linha a linha, o que serve para JSON e para streaming
(SSE). O transporte é trocável: nos testes, um transporte falso devolve respostas montadas a partir da
documentação do fornecedor, sem rede.

Uma falha de rede vira `ErroRede`. Ela pode acontecer depois de o pedido chegar ao fornecedor, então não dá
para saber se a chamada foi cobrada: o console do fornecedor é a fonte da verdade nesse caso.

Redirecionamento não é seguido. O `urlopen` padrão segue 301, 302 e 303 e leva junto todo cabeçalho que não
seja `content-*`, inclusive a chave da API, para o endereço que o servidor mandar. Aqui todo 3xx vira
`RedirecionamentoRecusado`, antes de o `Location` ser lido, e a chamada para sem trocar de modelo. A mensagem
não traz nada que o servidor mandou: nem o destino, nem o corpo.

Um 3xx do proxy no CONNECT não chega aqui como redirecionamento: o `http.client` fecha o túnel, e isso vira
`ErroRede`. Nada é seguido, e a chave não entra nos cabeçalhos do túnel.
"""
from __future__ import annotations

import http.client
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Protocol


class ErroRede(Exception):
    """A conexão não abriu, caiu no meio ou passou do tempo limite."""


class RedirecionamentoRecusado(Exception):
    """O servidor respondeu com um redirecionamento, que não é seguido: levaria a chave a outro endereço."""

    sem_cobranca = True  # a resposta foi o redirecionamento: nada foi gerado


@dataclass(frozen=True)
class Requisicao:
    url: str
    cabecalhos: Mapping[str, str]
    corpo: bytes | None
    tempo_limite_s: float  # entre um pedaço e outro da resposta, não para a resposta inteira
    metodo: str = "POST"

    def __repr__(self) -> str:  # nunca mostra cabeçalhos: um deles é a chave
        return f"Requisicao({self.metodo} {self.url!r}, {len(self.corpo or b'')} bytes)"


@dataclass
class RespostaHttp:
    status: int
    cabecalhos: Mapping[str, str]  # nomes em minúsculas
    linhas: Iterator[str]  # o corpo, linha a linha, sem o fim de linha

    def corpo(self) -> str:
        return "\n".join(self.linhas)


class Transporte(Protocol):
    def enviar(self, requisicao: Requisicao) -> RespostaHttp: ...


def _linhas(resposta) -> Iterator[str]:
    try:
        for bruta in resposta:
            yield bruta.decode("utf-8").rstrip("\r\n")
    except (OSError, http.client.HTTPException) as e:
        raise ErroRede(f"a resposta parou no meio: {type(e).__name__}: {e}") from e
    finally:
        resposta.close()


def _recusa(codigo: int) -> RedirecionamentoRecusado:
    return RedirecionamentoRecusado(
        f"HTTP {codigo}: redirecionamento não é seguido, porque levaria a chave da API junto")


class _SemRedirecionamento(urllib.request.HTTPRedirectHandler):
    """Recusa todo redirecionamento antes de ler o `Location`, que vem do servidor e pode trazer um token."""

    def _recusar(self, req, fp, code, msg, headers):
        fp.close()
        raise _recusa(code)

    http_error_301 = http_error_302 = http_error_303 = http_error_307 = http_error_308 = _recusar

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # não é chamado; fica por garantia
        fp.close()
        raise _recusa(code)


def abridor(*extras: urllib.request.BaseHandler) -> urllib.request.OpenerDirector:
    """O abridor padrão do `urllib` (proxy, HTTPS, erros), com o redirecionamento trocado pela recusa.

    `extras` serve aos testes, para pôr um HTTPS falso no lugar da rede. Um tratador de redirecionamento entre
    eles é recusado: por aqui não há como montar um transporte que siga redirecionamento."""
    for extra in extras:
        classe = extra if isinstance(extra, type) else type(extra)
        if issubclass(classe, urllib.request.HTTPRedirectHandler):
            raise ValueError("o transporte não aceita tratador de redirecionamento")
    return urllib.request.build_opener(_SemRedirecionamento, *extras)


class TransporteUrllib:
    """GET, POST e PUT com `urllib`. Respeita HTTPS_PROXY e os certificados do sistema, como o resto da
    biblioteca."""

    METODOS = ("GET", "POST", "PUT")

    def __init__(self, *extras: urllib.request.BaseHandler):
        self._abridor = abridor(*extras)

    def enviar(self, requisicao: Requisicao) -> RespostaHttp:
        if not requisicao.url.startswith("https://"):
            raise ValueError(f"só HTTPS: {requisicao.url!r}")
        if requisicao.metodo not in self.METODOS:
            raise ValueError(f"método não previsto: {requisicao.metodo!r}")
        pedido = urllib.request.Request(  # noqa: S310 (só https, conferido acima)
            requisicao.url, data=requisicao.corpo, headers=dict(requisicao.cabecalhos), method=requisicao.metodo)
        try:
            resposta = self._abridor.open(pedido, timeout=requisicao.tempo_limite_s)  # noqa: S310
        except urllib.error.HTTPError as e:  # 4xx e 5xx: o corpo traz o motivo
            resposta = e
        except (OSError, http.client.HTTPException) as e:  # URLError é OSError, e o tempo limite também
            raise ErroRede(f"{type(e).__name__}: {e}") from e
        if 300 <= resposta.status < 400:  # 300, 304 e os outros que o tratador não cobre
            resposta.close()
            raise _recusa(resposta.status)
        cabecalhos = {k.lower(): v for k, v in resposta.headers.items()}
        return RespostaHttp(resposta.status, cabecalhos, _linhas(resposta))
