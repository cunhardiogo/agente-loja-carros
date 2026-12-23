"""Modo só leitura (env SOMENTE_LEITURA, ligado por padrão): o agente lê grupos, Trello e planilhas e registra no
próprio banco, mas não altera nada fora dele. A trava fica nos clientes HTTP, por onde toda escrita passa."""
import httpx

from .config import settings


class SomenteLeitura(RuntimeError):
    """Escrita externa bloqueada pelo modo só leitura."""


def exigir_escrita(o_que: str) -> None:
    if settings.somente_leitura:
        raise SomenteLeitura(f"modo só leitura: {o_que} bloqueado")


def so_get(request: httpx.Request) -> None:
    """Gancho dos clientes do Trello e da planilha: só consulta passa."""
    if request.method not in ("GET", "HEAD"):
        exigir_escrita(f"{request.method} em {request.url.host}")
