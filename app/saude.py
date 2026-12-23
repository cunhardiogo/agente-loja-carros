"""Saúde do agente: repescagem de mensagens que não chegaram pelo webhook e avisos ao dono quando algo para (IA,
WhatsApp, webhook, leitura dos grupos ou mensagem que não deu pra processar)."""
import logging
import time
from datetime import timedelta

import httpx

from . import datas, db, evolution, fila, flags, llm, uso_ia
from .config import settings
from .leads import _dt, _iso

log = logging.getLogger("agente")

REPESCA_HORAS = 2
REPESCA_MAX_HORAS = 15 * 24   # agente ou banco parado muito tempo: volta até aqui
SILENCIO_HORAS = 4            # nenhuma mensagem em nenhum grupo, em horário de loja
_INICIO = datas.agora()
_estado = {"conexao_ruim": 0, "banco_ruim": 0, "repesca_em": 0.0, "grupos_ruins": {}, "atrasos": 0}
_repassadas: set[str] = set()  # já entregues por esta repescagem (reação e edição não vão pro arquivo e voltavam sempre)
_COMUNS = {"conversation", "extendedTextMessage", "imageMessage"}

# problema aberto → {"desde", "avisado"}. O código (sem detalhe) sai no /health, que o vigia do GitHub confere.
_abertos: dict[str, dict] = {}


def problemas() -> list[str]:
    """'silencio' fica de fora: num feriado é normal, e o vigia mandaria e-mail à toa."""
    return sorted(set(_abertos) - {"silencio"})


def _abrir(codigo: str, texto: str, repetir_h: float = 6) -> None:
    p = _abertos.setdefault(codigo, {"desde": time.time(), "avisado": 0.0})
    if time.time() - p["avisado"] > repetir_h * 3600 and _avisar(texto):
        p["avisado"] = time.time()  # aviso que não saiu é tentado de novo na próxima checagem


def _fechar(codigo: str, texto: str | None = None) -> bool:
    p = _abertos.pop(codigo, None)
    if p and p["avisado"] and texto:
        _avisar(texto)
    return bool(p)


def _cliente() -> httpx.Client:
    return httpx.Client(base_url=settings.evolution_url.rstrip("/"), headers={"apikey": settings.evolution_apikey},
                        verify=settings.verify_ssl, timeout=60)


def mensagens_desde(c: httpx.Client, jid: str, desde_ts: float) -> list[dict]:
    out, page = [], 1
    while True:
        r = c.post(f"/chat/findMessages/{settings.evolution_instance}",
                   json={"where": {"key": {"remoteJid": jid}}, "limit": 100, "page": page})
        r.raise_for_status()
        d = r.json()["messages"]
        out += [m for m in d["records"] if int(m["messageTimestamp"]) >= desde_ts]
        if page >= d.get("pages", 1) or any(int(m["messageTimestamp"]) < desde_ts for m in d["records"]):
            return sorted(out, key=lambda m: int(m["messageTimestamp"]))
        page += 1


def _janela_repesca() -> float:
    """Normalmente 2 h. Se o agente ficou parado, volta até a última repescagem que deu certo."""
    try:
        ultima = _estado["repesca_em"] or float(flags.valor("repesca_em") or 0)
    except (TypeError, ValueError):
        ultima = 0
    if not ultima:  # sem marco: volta até a última mensagem guardada antes de o agente subir
        r = db.select("mensagens", {"select": "em", "em": f"lt.{_iso(_INICIO)}", "order": "em.desc", "limit": "1"})
        ultima = _dt(r[0]["em"]).timestamp() if r else 0
    paradas = (time.time() - ultima) / 3600 + 0.5 if ultima else 0
    return min(max(REPESCA_HORAS, paradas), REPESCA_MAX_HORAS)


def repescar(rotear, horas: float | None = None, forcar: bool = False) -> int:
    """Passa pelo roteamento normal toda mensagem das últimas horas que ainda não está no arquivo. A que chegou e
    falhou não é daqui: fica na fila (app/fila.py)."""
    automatica = horas is None
    desde = datas.agora() - timedelta(hours=_janela_repesca() if automatica else horas)
    vistas = {r["message_id"] for r in db.select_all("mensagens", {"select": "message_id", "em": f"gte.{_iso(desde)}"})}
    n = atrasadas = 0
    ruins = _estado["grupos_ruins"]
    with _cliente() as c:
        for g in db.select("grupos", {"select": "jid,nome", "ativo": "eq.true"}):
            try:
                ms = mensagens_desde(c, g["jid"], desde.timestamp())
                ruins.pop(g["nome"], None)
            except Exception:
                log.exception("repescagem: falha lendo %s", g["nome"])
                ruins[g["nome"]] = ruins.get(g["nome"], 0) + 1
                continue
            for m in ms:
                mid = m["key"]["id"]
                if (mid in vistas or mid in _repassadas) and not forcar:
                    continue
                try:
                    res = rotear({"instance": settings.evolution_instance, "event": "messages.upsert", "data": m}) or {}
                    if not res.get("error"):
                        _repassadas.add(mid)
                    n += 1
                    atrasadas += bool(_COMUNS & set(m.get("message") or {})) and time.time() - int(m["messageTimestamp"]) > 180
                except Exception:
                    log.exception("repescagem: falha processando %s", m["key"]["id"])
    if len(_repassadas) > 20000:
        _repassadas.clear()
    if n:
        log.info("repescagem: %s mensagens recuperadas", n)
    if automatica:
        _depois_da_repesca(atrasadas)
    return n


def _depois_da_repesca(atrasadas: int) -> None:
    parados = sorted(nome for nome, vezes in _estado["grupos_ruins"].items() if vezes >= 2)
    if parados:
        _abrir("grupos", "⚠️ Não estou conseguindo ler: " + ", ".join(parados)
               + ". O que for postado aí não está sendo registrado.")
    else:
        _fechar("grupos", "✅ Voltei a ler todos os grupos.")
    if not _estado["grupos_ruins"]:  # só avança o marco se leu tudo
        _estado["repesca_em"] = time.time()
        try:
            flags.definir("repesca_em", valor=str(time.time()))
        except Exception:
            log.exception("falha gravando o marco da repescagem")
    # webhook ligado mas as mensagens só chegam pela repescagem, várias rodadas seguidas
    _estado["atrasos"] = _estado["atrasos"] + 1 if atrasadas else 0


def checar_conexao() -> None:
    """WhatsApp de captura desconectado = nenhum grupo é lido. Avisa o dono (pelo número do assistente)."""
    try:
        with _cliente() as c:
            estado = c.get(f"/instance/connectionState/{settings.evolution_instance}").json()["instance"]["state"]
    except Exception:
        estado = "erro"
    if estado == "open":
        _estado["conexao_ruim"] = 0
        _fechar("whatsapp", "✅ O WhatsApp de captura (4895) reconectou. Já estou recuperando as mensagens que ficaram para trás.")
        return
    _estado["conexao_ruim"] += 1
    if _estado["conexao_ruim"] >= 2:
        _abrir("whatsapp", "⚠️ O WhatsApp de captura (4895) está DESCONECTADO — nenhum grupo está sendo lido. "
                           "Precisa ler o QR de novo em evo.agenteintel.com.br/manager.", repetir_h=2)


def banco_sem_pagamento(e: Exception) -> bool:
    return isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 402


def checar_banco() -> None:
    """Sem o banco nada é registrado nem respondido, e a fila também mora nele: quem recupera depois é a repescagem."""
    try:
        db.select("grupos", {"select": "jid", "limit": "1"})
    except Exception as e:
        _estado["banco_ruim"] += 1
        if banco_sem_pagamento(e):
            _abrir("banco", "⚠️ O banco do agente (Supabase) está BLOQUEADO por limite do plano ou pagamento. Não estou "
                            "registrando nada dos grupos nem consigo responder perguntas. Resolva em supabase.com/dashboard, "
                            "em Billing/Usage. Quando voltar, recupero as mensagens paradas (até 15 dias).", repetir_h=12)
        elif _estado["banco_ruim"] >= 2:
            _abrir("banco", f"⚠️ O banco do agente (Supabase) não está respondendo ({type(e).__name__}). Não estou "
                            "registrando nada dos grupos nem consigo responder perguntas.")
        return
    _estado["banco_ruim"] = 0
    _fechar("banco", "✅ O banco voltou. Estou recuperando as mensagens que ficaram paradas.")


def checar_webhook() -> None:
    """Sem webhook o agente só lê pela repescagem, com até 10 minutos de atraso."""
    with _cliente() as c:
        r = c.get(f"/webhook/find/{settings.evolution_instance}")
        r.raise_for_status()
        w = r.json() or {}
    ok = w.get("enabled") and (w.get("url") or "").rstrip("/").endswith("/webhook/evolution") \
        and "MESSAGES_UPSERT" in (w.get("events") or [])
    if ok and _estado["atrasos"] < 3:
        _fechar("webhook", "✅ O webhook voltou: as mensagens estão chegando na hora.")
        return
    _abrir("webhook", "⚠️ O webhook da diogo4895 " + ("está ligado, mas as mensagens não estão chegando por ele"
                                                       if ok else "está desligado")
           + ". Continuo lendo os grupos, com até 10 minutos de atraso.", repetir_h=24)


def checar_silencio() -> None:
    """Conectado, sem erro, e mesmo assim nada chega: pode ser sessão travada do WhatsApp."""
    agora = datas.agora()
    if agora.weekday() == 6 or not 9 + SILENCIO_HORAS <= agora.hour < 19:
        return
    r = db.select("mensagens", {"select": "em", "order": "em.desc", "limit": "1"})
    horas = (agora - _dt(r[0]["em"])).total_seconds() / 3600 if r else 999
    if horas < SILENCIO_HORAS:
        _fechar("silencio", "✅ Voltaram a chegar mensagens dos grupos.")
        return
    _abrir("silencio", f"⚠️ Não chega mensagem de NENHUM grupo há {int(horas)} h. Se a loja está funcionando hoje, "
                       "o WhatsApp de captura (4895) pode ter travado.", repetir_h=24)


def checar_ia() -> None:
    """IA parada = o agente não lê formulário, foto nem comprovante, e não responde. Qualquer motivo conta."""
    if llm._client is None:
        _abrir("ia", "⚠️ O agente está SEM IA configurada (nenhuma chave no servidor).")
        return
    try:
        llm._client.chat.completions.create(model=settings.modelo_extracao, max_tokens=1,
                                            messages=[{"role": "user", "content": "ok"}])
    except Exception:
        log.warning("teste da IA falhou: %s", uso_ia.situacao()["motivo"])
    if uso_ia.fora_do_ar():
        nome, onde = ("O Claude", "platform.claude.com") if settings.usa_claude else ("A OpenAI", "platform.openai.com")
        _abrir("ia", f"⚠️ {nome} parou: {uso_ia.situacao()['motivo']}. O agente não está lendo formulários, fotos e "
                     f"comprovantes. As mensagens estão guardadas e serão processadas quando voltar. Painel: {onde}")
    elif not uso_ia.situacao()["seguidas"]:
        if _fechar("ia", "✅ A IA voltou. Estou processando as mensagens que ficaram paradas."):
            fila.adiantar()
        _checar_modelo_de_consulta()


def _checar_modelo_de_consulta() -> None:
    """As perguntas do dono usam outro modelo: ele pode falhar com a leitura dos grupos funcionando."""
    try:
        llm._client.chat.completions.create(model=settings.modelo_consulta, max_tokens=16,
                                            messages=[{"role": "user", "content": "Responda apenas: ok"}])
        _fechar("ia_consulta", "✅ Voltei a conseguir responder suas perguntas.")
    except Exception as e:
        s = uso_ia.situacao()
        uso_ia._anotar(None)  # a leitura dos grupos está boa: não pausa a fila
        if s["definitiva"] or getattr(e, "status_code", None) == 400:
            _abrir("ia_consulta", f"⚠️ Leio os grupos normalmente, mas não consigo responder suas perguntas: o modelo "
                                  f"{settings.modelo_consulta} recusou ({s['motivo'] or 'pedido inválido'}).")


def avisar_desistencias() -> None:
    """Mensagens que não deu pra processar depois de todas as tentativas, juntas num aviso só."""
    if not fila.desistencias:
        return
    itens = list(fila.desistencias)
    texto = f"⚠️ Não consegui processar {len(itens)} mensagem(ns), mesmo tentando de novo. Confira à mão:\n" \
            + "\n".join(f"• {i}" for i in itens[:15]) + (f"\n… e mais {len(itens) - 15}" if len(itens) > 15 else "")
    if _avisar(texto):
        del fila.desistencias[:len(itens)]


def recuperar_antigas(rotear) -> None:
    """Uma vez só: o que a IA deixou de ler antes de existir a fila."""
    if flags.valor("recuperacao_fila") or uso_ia.fora_do_ar() or uso_ia.situacao()["seguidas"]:
        return
    with _cliente() as c:
        n = fila.recuperar_antigas(rotear, lambda jid, desde: mensagens_desde(c, jid, desde))
    flags.definir("recuperacao_fila", valor=datas.agora().isoformat())
    if n:
        _avisar(f"♻️ Recuperei {n} mensagem(ns) de preparação e recall dos últimos {fila.RECUPERAR_DIAS} dias que "
                "tinham ficado sem leitura.")


def _avisar(texto: str) -> bool:
    try:
        evolution.enviar_texto(settings.meu_numero, texto)
        return True
    except Exception:
        log.exception("falha avisando o dono")
        return False
