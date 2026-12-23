"""Modo só leitura (env SOMENTE_LEITURA, ligado por padrão): por conta própria o agente lê grupos, Trello e planilhas e
registra no próprio banco, mas não altera nada fora dele. A trava fica nos clientes HTTP, por onde toda escrita passa.
A exceção é a ordem do dono: enquanto uma mensagem dele é atendida (ordem_do_dono), o que ele pediu pode ser feito."""
from contextlib import contextmanager
from contextvars import ContextVar

import httpx

from .config import settings


class SomenteLeitura(RuntimeError):
    """Escrita externa bloqueada pelo modo só leitura."""


class Ordem:
    def __init__(self):
        self.vendas: set[str] = set()   # vendas mexidas: o cartão delas acompanha no Trello
        self.pedidas: list[str] = []    # ações deste pedido que esperam o "ok" (um ok vale para todas)


# por contexto: a mensagem do dono roda na própria thread, sem liberar os grupos nem o agendador
_ordem: ContextVar[Ordem | None] = ContextVar("ordem_do_dono", default=None)


@contextmanager
def ordem_do_dono():
    o = Ordem()
    ficha = _ordem.set(o)
    try:
        yield o
    finally:
        _ordem.reset(ficha)


def ordem() -> Ordem | None:
    return _ordem.get()


def bloqueado() -> bool:
    return settings.somente_leitura and _ordem.get() is None


def exigir_escrita(o_que: str) -> None:
    if bloqueado():
        raise SomenteLeitura(f"modo só leitura: {o_que} bloqueado")


def so_get(request: httpx.Request) -> None:
    """Gancho dos clientes do Trello e da planilha: só consulta passa."""
    if request.method not in ("GET", "HEAD"):
        exigir_escrita(f"{request.method} em {request.url.host}")
