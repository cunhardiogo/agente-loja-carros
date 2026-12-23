"""Fila de reprocessamento: mensagem que chegou mas não pôde ser tratada (IA fora, banco ou Trello com erro) é tentada
de novo com intervalos crescentes. Antes ela ficava só no arquivo e a repescagem a pulava por já estar lá.

Fica em webhook_amostras (evento='falha'), que já guarda payloads de webhook, então não precisa de tabela nova."""
import logging
import time

from . import db, ingest, uso_ia
from .arquivo import linha
from .config import settings
from .leitura import SomenteLeitura

log = logging.getLogger("agente")

TABELA, EVENTO = "webhook_amostras", "falha"
ESPERAS = (5 * 60, 20 * 60, 3600, 4 * 3600, 12 * 3600)  # depois da última, desiste e avisa o dono
POR_RODADA = 20

desistencias: list[str] = []  # descrições a avisar (saude.avisar_desistencias esvazia)


def executar(rotear, body: dict) -> tuple[dict, str | None]:
    """Roda o tratamento e devolve (resultado, erro). Pega também a falha da IA que o tratamento engoliu."""
    uso_ia.limpar_falha()
    try:
        res = rotear(body) or {}
    except SomenteLeitura as e:  # bloqueio de propósito, não é falha: não adianta tentar de novo
        log.info("%s", e)
        return {"bloqueado": str(e)}, None
    except Exception as e:
        log.exception("erro processando mensagem")
        return {"error": str(e)}, f"{type(e).__name__}: {e}"[:300]
    return res, (str(res["erro"]) if res.get("erro") else None) or uso_ia.falha()



def tratar(rotear, body: dict) -> dict:
    """Porta de entrada do webhook e da repescagem: trata e, se falhar, põe na fila."""
    res, erro = executar(rotear, body)
    if erro:
        try:
            registrar(body, erro)
        except Exception:
            log.exception("falha guardando mensagem na fila")
    return res


def registrar(body: dict, erro: str) -> bool:
    data = body.get("data") or {}
    key = data.get("key") or {}
    mid = key.get("id")
    if not mid or body.get("instance") != settings.evolution_instance:
        return False
    grupo = ingest.grupo_por_jid(key.get("remoteJid") or "")
    if not grupo or db.select(TABELA, {"select": "id", "evento": f"eq.{EVENTO}", "corpo->>mid": f"eq.{mid}", "limit": "1"}):
        return False
    row = linha(data, grupo.get("nome")) or {}
    db.insert(TABELA, {"evento": EVENTO, "corpo": {
        "mid": mid, "grupo": grupo.get("nome"), "trecho": (row.get("texto") or f"[{row.get('tipo') or 'mensagem'}]")[:120],
        "body": body, "tentativas": 0, "proxima": time.time() + ESPERAS[0], "erro": erro}})
    return True


def pendentes() -> list[dict]:
    return db.select_all(TABELA, {"select": "id,corpo", "evento": f"eq.{EVENTO}", "order": "id"})


def adiantar() -> None:
    """A IA voltou: tenta tudo já na próxima rodada, sem esperar o intervalo."""
    for r in pendentes():
        db.update(TABELA, {"corpo": {**r["corpo"], "proxima": 0}}, {"id": f"eq.{r['id']}"})


def tentar(rotear) -> dict:
    """Uma rodada, na ordem em que as mensagens chegaram."""
    agora = time.time()
    out = {"ok": 0, "falhou": 0, "desistiu": 0}
    for r in [x for x in pendentes() if x["corpo"].get("proxima", 0) <= agora][:POR_RODADA]:
        c = r["corpo"]
        if uso_ia.fora_do_ar():  # caiu no meio da rodada: não gasta as tentativas das outras
            break
        res, erro = executar(rotear, c["body"])
        filtro = {"id": f"eq.{r['id']}"}
        if not erro:
            # travada pela primeira tentativa: se virou evento, o reaper cuida; senão pode ter ficado pela metade
            if res.get("ignored") == "duplicada" and not ingest.ja_processada(c["mid"]):
                desistencias.append(f"{c['grupo']}: \"{c['trecho']}\" (pode ter sido registrada pela metade)")
                out["desistiu"] += 1
            else:
                out["ok"] += 1
            db.delete(TABELA, filtro)
            continue
        n = c.get("tentativas", 0) + 1
        if uso_ia.fora_do_ar():
            n -= 1
        if n >= len(ESPERAS):
            desistencias.append(f"{c['grupo']}: \"{c['trecho']}\"")
            db.delete(TABELA, filtro)
            out["desistiu"] += 1
            continue
        db.update(TABELA, {"corpo": {**c, "tentativas": n, "erro": erro, "proxima": agora + ESPERAS[n]}}, filtro)
        out["falhou"] += 1
    if any(out.values()):
        log.info("fila: %s", out)
    return out


# ===== recuperação única do que se perdeu antes de a fila existir =====
RECUPERAR_DIAS = 7
_TRAVA = {"preparacao": "prep_msgs", "recall": "recall_msgs"}  # nesses grupos a falha da IA apagava a trava: dá pra saber


def perdidas(mensagens: list[dict], tipo: str) -> list[dict]:
    """Mensagens do grupo sem trava = nunca foram tratadas. Edição e reação ficam de fora."""
    cands = [m for m in mensagens if (m.get("message") or {}) and not
             {"protocolMessage", "reactionMessage", "secretEncryptedMessage"} & set(m["message"])]
    ids = [m["key"]["id"] for m in cands]
    vistas: set[str] = set()
    for i in range(0, len(ids), 100):
        vistas |= {x["message_id"] for x in db.select(_TRAVA[tipo], {
            "select": "message_id", "message_id": f"in.({','.join(ids[i:i + 100])})"})}
    return [m for m in cands if m["key"]["id"] not in vistas]


def recuperar_antigas(rotear, ler) -> int:
    """Preparação e recall dos últimos dias. Vendas e conversas ficam fora: repetir ali pode duplicar registro.
    `ler(jid, desde_ts)` devolve as mensagens do grupo em ordem."""
    desde, n = time.time() - RECUPERAR_DIAS * 86400, 0
    for g in db.select("grupos", {"select": "jid,nome,tipo", "ativo": "eq.true", "tipo": f"in.({','.join(_TRAVA)})"}):
        for m in perdidas(ler(g["jid"], desde), g["tipo"]):
            if uso_ia.fora_do_ar():
                raise RuntimeError("IA fora do ar durante a recuperação")
            res = tratar(rotear, {"instance": settings.evolution_instance, "event": "messages.upsert", "data": m})
            n += not (res.get("ignored") or res.get("erro") or res.get("error"))
    return n
