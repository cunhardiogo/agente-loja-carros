"""Quanto cada parte do agente gasta de IA: conta chamadas e tokens por dia, origem (módulo.função) e modelo.
Fica em memória e vai pra tabela uso_ia a cada poucos minutos (somando ao que já estava lá)."""
import inspect
import logging
import threading
from collections import defaultdict

from . import datas, db

log = logging.getLogger("agente")

PRECO = {"gpt-4.1": (2.0, 8.0), "gpt-4.1-mini": (0.4, 1.6), "gpt-4.1-nano": (0.1, 0.4),
         "claude-haiku-5-5": (0.1, 0.5), "claude-opus-5-6": (4.0, 20.0)}  # US$ por 1M tokens
_lock = threading.Lock()
_delta: dict = defaultdict(lambda: [0, 0, 0])


# ===== saúde da IA: a última falha da thread (qual mensagem falhou) e as falhas seguidas do serviço =====
_da_thread = threading.local()
_servico = {"seguidas": 0, "motivo": None, "definitiva": False}


def limpar_falha() -> None:
    _da_thread.falha = None


def falha() -> str | None:
    return getattr(_da_thread, "falha", None)


def motivo(e: Exception) -> tuple[str, bool] | None:
    """(motivo em português, só volta se alguém agir). None = o serviço respondeu; o problema é daquela mensagem."""
    status, texto = getattr(e, "status_code", None), str(e).lower()
    if "insufficient_quota" in texto or "credit balance" in texto or "billing" in texto:
        return "sem crédito", True
    if status in (401, 403):
        return "chave recusada (inválida, bloqueada ou trocada)", True
    if status == 404:
        return "modelo não encontrado", True
    if status == 429:
        return "limite de uso atingido", False
    if (status or 0) >= 500 or "connection" in type(e).__name__.lower() or "timeout" in type(e).__name__.lower():
        return "serviço fora do ar", False
    return None


def fora_do_ar() -> bool:
    return _servico["definitiva"] or _servico["seguidas"] >= 3


def situacao() -> dict:
    return dict(_servico)


def _anotar(e: Exception | None, texto: bool = True) -> None:
    """texto=False: áudio, que vai pela OpenAI e não diz nada sobre a IA principal."""
    if e is None:
        if texto:
            _servico.update(seguidas=0, motivo=None, definitiva=False)
        return
    _da_thread.falha = f"IA: {type(e).__name__}"
    m = motivo(e)
    if texto and m:
        _servico.update(seguidas=_servico["seguidas"] + 1, motivo=m[0], definitiva=m[1])


def _origem() -> str:
    f = inspect.currentframe()
    while f:
        mod = f.f_globals.get("__name__", "")
        if mod.startswith("app.") and mod != __name__:
            return f"{mod[4:]}.{f.f_code.co_name}"
        f = f.f_back
    return "?"


def medir(client) -> None:
    """Envolve client.chat.completions.create pra registrar o uso."""
    if client is None:
        return
    original = client.chat.completions.create

    def wrapper(*a, **k):
        try:
            resp = original(*a, **k)
        except Exception as e:
            _anotar(e)
            raise
        _anotar(None)
        try:
            u = getattr(resp, "usage", None)
            with _lock:
                d = _delta[(datas.hoje_iso(), _origem(), k.get("model") or "?")]
                d[0] += 1
                d[1] += getattr(u, "prompt_tokens", 0) or 0
                d[2] += getattr(u, "completion_tokens", 0) or 0
        except Exception:
            pass
        return resp

    client.chat.completions.create = wrapper
    if not hasattr(client, "audio"):
        return
    original_audio = client.audio.transcriptions.create

    def audio(*a, **k):
        try:
            resp = original_audio(*a, **k)
        except Exception as e:
            _anotar(e, texto=False)
            raise
        with _lock:
            _delta[(datas.hoje_iso(), _origem(), k.get("model") or "whisper-1")][0] += 1
        return resp

    client.audio.transcriptions.create = audio


def gravar() -> None:
    with _lock:
        pend = dict(_delta)
        _delta.clear()
    if not pend:
        return
    try:
        atuais = {(r["dia"], r["origem"], r["modelo"]): r for r in db.select_all(
            "uso_ia", {"select": "*", "dia": f"in.({','.join(sorted({k[0] for k in pend}))})"})}
        rows = []
        for (dia, origem, modelo), (n, tin, tout) in pend.items():
            a = atuais.get((dia, origem, modelo)) or {}
            rows.append({"dia": dia, "origem": origem, "modelo": modelo, "chamadas": (a.get("chamadas") or 0) + n,
                         "tokens_in": (a.get("tokens_in") or 0) + tin, "tokens_out": (a.get("tokens_out") or 0) + tout})
        db.upsert("uso_ia", rows, on_conflict="dia,origem,modelo")
    except Exception:
        log.exception("falha gravando uso de IA")
        with _lock:
            for k, (n, tin, tout) in pend.items():
                d = _delta[k]
                d[0] += n
                d[1] += tin
                d[2] += tout


def custo(modelo: str, tin: int, tout: int, chamadas: int = 0) -> float:
    if modelo.startswith("whisper"):
        return chamadas * 0.006  # ~1 min por áudio (US$ 0,006/min)
    pi, po = PRECO.get(modelo, (2.0, 8.0))
    return tin / 1e6 * pi + tout / 1e6 * po


def resumo(dias: int = 7) -> dict:
    """Gasto por dia e por origem (US$ estimado pela tabela de preço)."""
    from datetime import timedelta
    desde = (datas.hoje() - timedelta(days=dias - 1)).isoformat()
    rows = db.select_all("uso_ia", {"select": "*", "dia": f"gte.{desde}"})
    por_dia: dict = defaultdict(float)
    por_origem: dict = defaultdict(lambda: [0, 0.0])
    for r in rows:
        c = custo(r["modelo"], r["tokens_in"], r["tokens_out"], r["chamadas"])
        por_dia[r["dia"]] += c
        por_origem[f"{r['origem']} ({r['modelo']})"][0] += r["chamadas"]
        por_origem[f"{r['origem']} ({r['modelo']})"][1] += c
    return {"por_dia_usd": {d: round(v, 3) for d, v in sorted(por_dia.items())},
            "por_origem": sorted(([o, n, round(c, 3)] for o, (n, c) in por_origem.items()), key=lambda x: -x[2])}
