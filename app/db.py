import json
import threading
import time

import httpx

from .config import settings

_base = settings.supabase_url.rstrip("/") + "/rest/v1"
_headers = {
    "apikey": settings.supabase_service_role,
    "Authorization": f"Bearer {settings.supabase_service_role}",
    "Content-Type": "application/json",
}
_client = httpx.Client(base_url=_base, headers=_headers, verify=settings.verify_ssl, timeout=30)


# Leituras completas repetidas a cada poucos minutos gastavam o tráfego do plano. A última resposta fica guardada até
# alguém gravar na tabela; o prazo cobre o que for mudado por fora do agente (SQL Editor do Supabase).
CACHE_SEGUNDOS = 1800
_CACHEAVEIS = {"leads", "vendas", "entregas", "avaliacoes", "agendamentos", "recalls", "pagamentos", "prep_tarefas", "veiculos"}
_cache: dict[tuple, tuple[float, str]] = {}
_versoes: dict[str, int] = {}
_trava = threading.Lock()


def versao(table: str) -> int:
    """Muda a cada gravação do agente na tabela."""
    return _versoes.get(table, 0)


def _gravou(table: str, tudo: bool = False) -> None:
    """tudo=True: apagar uma linha também mexe nas tabelas ligadas a ela (cascade / set null)."""
    with _trava:
        for t in (_CACHEAVEIS | {table}) if tudo else {table}:
            _versoes[t] = _versoes.get(t, 0) + 1
        for k in [k for k in _cache if tudo or k[0] == table or f"{table}(" in k[1]]:
            del _cache[k]


def _escrever(metodo: str, table: str, **kw) -> httpx.Response:
    try:
        return _client.request(metodo, f"/{table}", **kw)
    finally:  # mesmo com erro: a gravação pode ter acontecido
        _gravou(table, tudo=metodo == "DELETE")


def _esc(valor) -> str:
    """Escapa um valor para filtro PostgREST: envolve em aspas (neutraliza ,.:()*)
    e escapa \\ e " internos. Use via ilike()/eq_text() para evitar injeção de filtro."""
    return str(valor).replace("\\", "\\\\").replace('"', '\\"')


def ilike(valor: str) -> str:
    """Valor `ilike.*termo*` para usar DENTRO de or()/and() (termo entre aspas, wildcards fora)."""
    return f'ilike."*{_esc(valor)}*"'


def ilike_simples(valor: str) -> str:
    """Valor `ilike.*termo*` para filtro de coluna simples. Aqui o PostgREST trata aspas como parte do
    texto (com ilike() nada casava), e vírgula/parênteses não têm efeito — não precisa escapar."""
    return f"ilike.*{str(valor)}*"


def eq_text(valor) -> str:
    """Valor de filtro `eq."..."` seguro para texto vindo de usuário/extração."""
    return f'eq."{_esc(valor)}"'


def select(table: str, params: dict | None = None) -> list[dict]:
    r = _client.get(f"/{table}", params=params or {})
    r.raise_for_status()
    return r.json()


def select_all(table: str, params: dict | None = None, page: int = 1000) -> list[dict]:
    """Como select(), mas pagina via header Range até esgotar (PostgREST limita ~1000/req)."""
    base = dict(params or {})
    chave = (table, json.dumps(base, sort_keys=True, default=str))
    if table in _CACHEAVEIS:
        with _trava:
            guardado, antes = _cache.get(chave), _versoes.get(table, 0)
        if guardado and time.time() - guardado[0] < CACHE_SEGUNDOS:
            return json.loads(guardado[1])  # cópia nova: quem chamou pode alterar à vontade
    out: list[dict] = []
    offset = 0
    while True:
        r = _client.get(f"/{table}", params=base,
                        headers={"Range-Unit": "items", "Range": f"{offset}-{offset + page - 1}"})
        r.raise_for_status()
        batch = r.json()
        out.extend(batch)
        if len(batch) < page:
            break
        offset += page
    if table in _CACHEAVEIS:
        texto = json.dumps(out)
        with _trava:
            if _versoes.get(table, 0) == antes:  # ninguém gravou enquanto líamos
                if len(_cache) >= 200:
                    _cache.clear()
                _cache[chave] = (time.time(), texto)
    return out


def insert(table: str, data: dict) -> dict:
    r = _escrever("POST", table, json=data, headers={"Prefer": "return=representation"})
    r.raise_for_status()
    rows = r.json()
    return rows[0] if rows else {}


def insert_lock(table: str, data: dict) -> dict | None:
    """Insere; retorna None se violar unique (409). Usado como lock de idempotência:
    o INSERT do message_id é a trava antes de qualquer escrita de negócio."""
    r = _escrever("POST", table, json=data, headers={"Prefer": "return=representation"})
    if r.status_code == 409:
        return None
    r.raise_for_status()
    rows = r.json()
    return rows[0] if rows else {}


def update(table: str, data: dict, params: dict) -> list[dict]:
    r = _escrever("PATCH", table, json=data, params=params, headers={"Prefer": "return=representation"})
    r.raise_for_status()
    return r.json()


def delete(table: str, params: dict) -> None:
    r = _escrever("DELETE", table, params=params)
    r.raise_for_status()


def upsert(table: str, rows: list[dict], on_conflict: str) -> int:
    """Insere/atualiza em lote numa requisição (ON CONFLICT pela coluna on_conflict)."""
    if not rows:
        return 0
    r = _escrever("POST", table, params={"on_conflict": on_conflict}, json=rows,
                     headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
    r.raise_for_status()
    return len(rows)
