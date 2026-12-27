import hmac
import logging
import os
import re

from collections import deque
from datetime import timedelta
from uuid import UUID

from fastapi import BackgroundTasks, FastAPI, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import (acoes, arquivo, equipe, sdrs_grupo, uso_ia, avaliacoes_grupo, flags, saude, fila, conferencia, recall_grupo, cobranca_dia, cobrancas, confirmacao, consulta, entregas_grupo, fotos_grupo, preparacao_grupo, trello, datas, db, evolution, ingest, leads, leitura, media, meta_ads, planilha, plano, sheets,
               supervisor, vendas_grupo)
from .config import settings

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # em INFO ele grava a URL inteira, com a chave e o token do Trello
log = logging.getLogger("agente")

app = FastAPI(title="Agente Loja de Carros — Grupo SB")


def _token_ok(token: str) -> bool:
    """Comparação em tempo constante (evita timing attack) do token de cron/dashboard."""
    return bool(settings.dashboard_token) and hmac.compare_digest(token or "", settings.dashboard_token)


def _nome_liberado(nome: str) -> bool:
    nomes = {leads._ascii(n).strip() for n in (flags.valor("acesso_painel") or "").split(",")} - {""}
    return leads._ascii(nome).strip() in nomes


def _autorizado(token: str, authorization: str | None) -> bool:
    """Aceita o token via header Authorization: Bearer (preferido, não vaza em log)
    ou via query string (fallback legado). No header vale também um dos nomes que o dono liberou
    (config_flags 'acesso_painel'); o /cron segue só com o token."""
    if authorization and authorization.lower().startswith("bearer "):
        senha = authorization[7:].strip()
        if _token_ok(senha) or _nome_liberado(senha):
            return True
    return _token_ok(token)


_rate = {"min": 0, "n": 0}


def _rate_limit_ok(limite: int = 300) -> bool:
    """Limita o webhook a `limite` req/min por processo (defesa simples contra flood)."""
    minuto = int(_time.time() // 60)
    if minuto != _rate["min"]:
        _rate["min"], _rate["n"] = minuto, 0
    _rate["n"] += 1
    return _rate["n"] <= limite


import threading
import time as _time
_ult_lembrete = {"t": 0.0}
_ult_planilha = {"t": 0.0}
_ult_controle = {"t": 0.0}
_ult_trello = {"t": 0.0}
_ult_saude: dict[str, float] = {}
PLACAS_INTERVALO = 2 * 24 * 3600  # cartões sem placa: procura no Autocerto a cada 2 dias
_lojasb_ok = {"v": True}
_tick_lock = threading.Lock()

# envios automáticos pausados enquanto os processos de cada grupo são remontados
GRUPO_GERENCIA = "120363408838873964@g.us"
RELATORIOS_ATIVOS = {"planejamento", "agenda", "vespera_entregas", "preparacao_grupo", "recall_grupo", "agendados_dia_seguinte"}  # fechamento e semanal pausados
RADAR_ATIVO = False       # alertas do supervisor e aviso de queda do número do agente
LEMBRETES_ATIVOS = False


def _tick() -> None:
    # serializa: o loop interno e um GET /health podem disparar juntos
    if not _tick_lock.acquire(blocking=False):
        return
    try:
        _tick_inner()
    finally:
        _tick_lock.release()


def _checar_saude() -> None:
    agora_t = _time.time()
    ia_ruim = uso_ia.situacao()["seguidas"] > 0  # com a IA falhando, confere de 5 em 5 min pra avisar e retomar logo
    for chave, intervalo, fn in (("banco", 300, saude.checar_banco), ("conexao", 300, saude.checar_conexao), ("ia", 300 if ia_ruim else 1800, saude.checar_ia),
                                 ("repesca", 600, lambda: saude.repescar(_handle_event)),
                                 ("webhook", 1800, saude.checar_webhook), ("silencio", 1800, saude.checar_silencio),
                                 ("fila", 120, lambda: fila.tentar(_rotear_evento)),
                                 ("desistencias", 1800, saude.avisar_desistencias), ("uso_ia", 300, uso_ia.gravar)):
        if agora_t - _ult_saude.get(chave, 0.0) > intervalo:
            _ult_saude[chave] = agora_t
            try:
                fn()
            except Exception:
                log.exception("erro na checagem de saúde %s", chave)


_ult_conferencia = {"t": 0.0, "falhas": 0}


def _checar_conferencia() -> None:
    """Uma vez por dia, no fim da tarde: compara as vendas registradas com o Trello e manda só pro dono."""
    now = datas.agora()
    if not "18:30" <= now.strftime("%H:%M") <= "20:59" or not flags.ativo("relatorio_conferencia") \
            or _time.time() - _ult_conferencia["t"] < 600:
        return
    hoje = now.date().isoformat()
    if not _reservar_envio("conferencia", hoje):
        return
    _ult_conferencia["t"] = _time.time()
    try:
        evolution.enviar_texto(settings.meu_numero, conferencia.texto())
        _ult_conferencia["falhas"] = 0
    except Exception:
        log.exception("erro na conferência diária")
        db.delete("relatorios_enviados", {"tipo": "eq.conferencia", "data": f"eq.{hoje}"})  # tenta de novo em 10 min
        _ult_conferencia["falhas"] += 1
        if _ult_conferencia["falhas"] == 3:
            evolution.notificar_dono("⚠️ Não consegui fazer a conferência das vendas com o Trello hoje.")


_ult_cobranca_dia = {"t": 0.0}


def _checar_cobranca_dia() -> None:
    """De segunda a sábado, no fim do dia: o que a equipe deixou sem resposta vai só pro dono, que decide se cobra."""
    now = datas.agora()
    if now.weekday() == 6 or not "18:45" <= now.strftime("%H:%M") <= "20:59" or not flags.ativo("relatorio_cobranca_dia") \
            or _time.time() - _ult_cobranca_dia["t"] < 600:
        return
    hoje = now.date().isoformat()
    if not _reservar_envio("cobranca_dia", hoje):
        return
    _ult_cobranca_dia["t"] = _time.time()
    try:
        cobranca_dia.avisar_dono()
    except Exception:
        log.exception("erro na lista do fim do dia")
        db.delete("relatorios_enviados", {"tipo": "eq.cobranca_dia", "data": f"eq.{hoje}"})  # tenta de novo em 10 min


def _tick_leitura() -> None:
    """Modo só leitura: recupera mensagens, confere a saúde e lê Trello e planilha. Só fala com o dono; nenhuma
    escrita fora do banco do agente."""
    _checar_saude()  # primeiro: com o banco fora, o resto falha e o aviso precisa sair mesmo assim
    for fn in (_reaper_eventos, _checar_conferencia, _checar_cobranca_dia, _disparar_lembretes):  # lembrete: foi o dono que pediu, e só vai pra ele
        try:
            fn()
        except Exception:
            log.exception("erro em %s", fn.__name__)
    for ult, intervalo, fn in ((_ult_trello, 180, preparacao_grupo.sincronizar_trello), (_ult_planilha, 600, planilha.sincronizar)):
        if _time.time() - ult["t"] > intervalo:
            ult["t"] = _time.time()
            try:
                fn()
            except Exception:
                log.exception("erro lendo (modo só leitura)")


def _tick_inner() -> None:
    if _time.time() - _ult_lembrete["t"] <= 55:
        return
    _ult_lembrete["t"] = _time.time()
    if settings.somente_leitura:
        _tick_leitura()
        return
    _checar_saude()  # primeiro: com o banco fora, o resto falha e o aviso precisa sair mesmo assim
    if LEMBRETES_ATIVOS:
        _disparar_lembretes()
    _reaper_eventos()
    if RADAR_ATIVO:
        _radar()
        _checar_lojasb()
    _checar_relatorios()
    _checar_conferencia()
    _checar_cobranca_dia()
    # (automação que o dono liga/desliga por mensagem, função) — ligar_vendas das avaliações roda sempre
    for flag, fn in (("cobranca_leads", leads.checar_prazos), ("cobranca_vendas", vendas_grupo.checar_prazos),
                     (None, lambda: avaliacoes_grupo.checar(avisar=flags.ativo("aviso_avaliacao"))),
                     ("aviso_recall", recall_grupo.checar), ("recados_preparacao", preparacao_grupo.checar_paradas),
                     ("posvenda", entregas_grupo.checar_posvenda), ("cobranca_entregas", entregas_grupo.checar_prazos),
                     ("descricao_vendas", vendas_grupo.atualizar_descricao)):
        if flag and not flags.ativo(flag):
            continue
        try:
            fn()
        except Exception:
            log.exception("erro na automação %s", flag or "avaliacoes")
    mudou = leads.sujo["v"] or vendas_grupo.sujo["v"] or entregas_grupo.sujo["v"] or avaliacoes_grupo.sujo["v"] \
        or recall_grupo.sujo["v"]
    if mudou or _time.time() - _ult_controle["t"] > 120:  # edições da equipe ~2 min
        _ult_controle["t"] = _time.time()
        leads.sujo["v"] = vendas_grupo.sujo["v"] = entregas_grupo.sujo["v"] = avaliacoes_grupo.sujo["v"] = False
        recall_grupo.sujo["v"] = False
        try:
            sheets.sincronizar_tudo()
        except Exception:
            leads.sujo["v"] = vendas_grupo.sujo["v"] = entregas_grupo.sujo["v"] = True
            log.exception("erro escrevendo planilha de controle")
    agora_t = _time.time()
    try:
        ultimo = float(flags.valor("placas_autocerto_em") or 0)
        if agora_t - ultimo > PLACAS_INTERVALO:
            flags.definir("placas_autocerto_em", valor=str(agora_t))
            fotos_grupo.completar_placas()
    except Exception:
        log.exception("erro completando placas pelo Autocerto")
    if _time.time() - _ult_trello["t"] > 180:  # quadro ESTOQUE do Trello a cada ~3 min
        _ult_trello["t"] = _time.time()
        try:
            trello.sincronizar()
        except Exception:
            log.exception("erro sincronizando Trello")
        try:
            recall_grupo.sincronizar_trello()  # cartão de recall no FINALIZADO = recall resolvido
        except Exception:
            log.exception("erro fechando recalls pelo Trello")
        try:
            fotos_grupo.trocas_para_transito()  # carro de troca → cartão em "Carro em trânsito"
        except Exception:
            log.exception("erro criando cartões de troca")
        try:
            preparacao_grupo.sincronizar_trello()  # item marcado no checklist do Trello = tarefa feita
        except Exception:
            log.exception("erro trazendo baixas da preparação do Trello")
    if _time.time() - _ult_planilha["t"] > 600:  # sync da planilha a cada ~10 min
        _ult_planilha["t"] = _time.time()
        try:
            planilha.sincronizar()
        except Exception:
            log.exception("erro sync planilha no loop")


def _loop_agendador() -> None:
    """Always-on (VPS): dispara lembretes/relatórios sozinho, sem depender de ping externo."""
    while True:
        _time.sleep(60)
        try:
            _tick()
        except Exception:
            log.exception("erro no loop agendador")


@app.on_event("startup")
def _start_bg() -> None:
    if not settings.webhook_token:
        log.warning("⚠️ WEBHOOK_TOKEN vazio: o endpoint /webhook/evolution aceita qualquer "
                    "POST. Configure WEBHOOK_TOKEN e mande o header Authorization no webhook "
                    "do Evolution para fechar essa porta.")
    threading.Thread(target=_loop_agendador, daemon=True).start()
    threading.Thread(target=_recuperar_antigas, daemon=True).start()


def _recuperar_antigas() -> None:
    """Fora do ciclo normal, porque pode demorar. Espera a primeira checagem da IA; se falhar, tenta em 1 h."""
    _time.sleep(180)
    while True:
        try:
            saude.recuperar_antigas(_rotear_evento)
            if flags.valor("recuperacao_fila"):
                return
        except Exception:
            log.exception("erro recuperando mensagens antigas")
        _time.sleep(3600)


def _checar_lojasb() -> None:
    if not settings.evolution_assist_instance:
        return
    try:
        st = evolution.estado(settings.evolution_assist_instance, settings.evolution_assist_apikey)
    except Exception:
        return
    ok = (st == "open")
    if _lojasb_ok["v"] and not ok:  # caiu
        for n in evolution.numeros_alerta():
            try:
                evolution.enviar_por_coletor(n, f"🚨 ALERTA: o agente ({settings.evolution_assist_instance}) DESCONECTOU do WhatsApp. "
                                             "Reconecte em evo.agenteintel.com.br/manager — sem isso ele não envia relatórios nem lembretes.")
            except Exception:
                log.exception("erro alertando queda lojasb")
    elif ok and not _lojasb_ok["v"]:  # voltou
        for n in evolution.numeros_alerta():
            try:
                evolution.enviar_por_coletor(n, f"✅ Agente ({settings.evolution_assist_instance}) reconectado. Tudo normal.")
            except Exception:
                pass
    _lojasb_ok["v"] = ok


_reaper_tent: dict[str, tuple[int, float]] = {}  # evento → (tentativas, próxima)


def _reaper_eventos() -> int:
    """Retoma eventos travados em 'processando' há >10min (app caiu no meio ou a IA falhou). Com a IA fora do ar espera;
    falhando por outro motivo, tenta com intervalos crescentes e só então marca 'erro' e avisa o dono."""
    if uso_ia.fora_do_ar():
        return 0
    limite = (datas.agora() - timedelta(minutes=10)).isoformat()
    travados = db.select("eventos_brutos", {
        "select": "id,grupo_id,mensagem_original", "status": "eq.processando",
        "created_at": f"lte.{limite}", "order": "created_at", "limit": "100"})
    n = 0
    for ev in [e for e in travados if _reaper_tent.get(e["id"], (0, 0))[1] <= _time.time()][:20]:
        try:
            ingest.reprocessar(ev)
            _reaper_tent.pop(ev["id"], None)
            n += 1
        except Exception:
            log.exception("reaper: falha reprocessando %s", ev.get("id"))
            if uso_ia.fora_do_ar():
                break
            vezes = _reaper_tent.get(ev["id"], (0, 0))[0] + 1
            if vezes < 4:
                _reaper_tent[ev["id"]] = (vezes, _time.time() + fila.ESPERAS[vezes])
                continue
            _reaper_tent.pop(ev["id"], None)
            db.update("eventos_brutos", {"status": "erro"}, {"id": f"eq.{ev['id']}"})
            fila.desistencias.append(f"\"{(ev.get('mensagem_original') or '')[:120]}\"")
    return n


_ult_radar = {"t": 0.0}


def _radar() -> None:
    """Supervisor proativo. A cada ~10min reavalia as regras e manda CRÍTICOS na hora.
    Nas janelas 10:30 e 16:30 manda o digest completo dos alertas abertos (1x por slot)."""
    if _time.time() - _ult_radar["t"] <= 600:
        return
    _ult_radar["t"] = _time.time()
    now = datas.agora()
    hhmm = now.strftime("%H:%M")
    hoje = now.date().isoformat()
    slot = "radar_manha" if "10:30" <= hhmm <= "11:29" else ("radar_tarde" if "16:30" <= hhmm <= "17:29" else None)
    try:
        if slot and not _ja_enviado(slot, hoje):
            supervisor.disparar_radar(forcar=True)   # digest completo
            _marcar_enviado(slot, hoje)
        else:
            supervisor.disparar_radar(forcar=False)  # só crítico novo fura na hora
    except Exception:
        log.exception("erro no radar")


def _disparar_lembretes() -> int:
    agora = datas.agora().isoformat()
    rows = db.select("lembretes", {"select": "id,numero,texto", "enviado": "eq.false",
                                   "quando": f"lte.{agora}"})
    n = 0
    for r in rows:
        try:
            evolution.enviar_texto(r["numero"], "⏰ Lembrete: " + r["texto"])
            db.update("lembretes", {"enviado": True}, {"id": f"eq.{r['id']}"})
            n += 1
        except Exception:
            log.exception("erro enviando lembrete")
    return n


def _ja_enviado(tipo: str, data: str) -> bool:
    return bool(db.select("relatorios_enviados", {"select": "tipo", "tipo": f"eq.{tipo}",
                                                  "data": f"eq.{data}", "limit": "1"}))


def _marcar_enviado(tipo: str, data: str) -> None:
    try:
        db.insert("relatorios_enviados", {"tipo": tipo, "data": data})
    except Exception:
        pass


def _reservar_envio(tipo: str, data: str) -> bool:
    """Trava atômica: insere o marcador (PK tipo+data) ANTES de enviar. Se já existe
    (outra execução pegou), o INSERT falha e devolvemos False → não duplica relatório."""
    try:
        db.insert("relatorios_enviados", {"tipo": tipo, "data": data})
        return True
    except Exception:
        return False


def _jobs_relatorio(dow: int, hhmm: str) -> list:
    """Relatórios elegíveis AGORA. Cada um tem uma JANELA [inicio, fim]: fora dela
    não dispara (evita mandar a agenda da manhã às 23h quando o app ficou fora)."""
    # (tipo, fn, dias_da_semana, inicio, fim)
    JANELAS = [
        ("planejamento", _planejamento_semana_texto, {0}, "08:00", "11:59"),
        ("vespera_entregas", entregas_grupo.vespera_texto, {0, 1, 2, 3, 4, 5, 6}, "17:00", "20:59"),
        ("agenda", _agenda_manha_texto, {0, 1, 2, 3, 4, 5}, "09:00", "11:59"),
        ("preparacao_grupo", preparacao_grupo.resumo_grupo, {0, 1, 2, 3, 4, 5, 6}, "08:00", "10:59"),
        ("recall_grupo", recall_grupo.resumo_grupo, {0, 1, 2, 3, 4, 5, 6}, "08:00", "10:59"),
        ("agendados_dia_seguinte", leads.agenda_amanha_texto, {0, 1, 2, 3, 4, 5, 6}, "18:00", "20:59"),
        ("fechamento", _resumo_diario_texto, {0, 1, 2, 3, 4}, "18:00", "21:59"),
        ("fechamento", _resumo_diario_texto, {5}, "15:00", "21:59"),
        ("semanal", _resumo_semanal_texto, {6}, "18:00", "21:59"),
    ]
    return [(tipo, fn) for tipo, fn, dias, ini, fim in JANELAS
            if tipo in RELATORIOS_ATIVOS and flags.ativo(f"relatorio_{tipo}") and dow in dias and ini <= hhmm <= fim]


_SO_DONO = {"agenda", "planejamento", "vespera_entregas"}  # relatórios que vão só pro MEU_NUMERO (os demais vão pra todos)


def _checar_relatorios() -> None:
    """Dispara os relatórios na janela certa (independente do GitHub Actions)."""
    now = datas.agora()
    hhmm = now.strftime("%H:%M")
    dow = now.weekday()  # 0=segunda ... 6=domingo
    hoje = now.date().isoformat()
    for tipo, fn in _jobs_relatorio(dow, hhmm):
        if not _reservar_envio(tipo, hoje):  # reserva ANTES de enviar (anti-duplicado)
            continue
        texto = None
        try:
            try:
                planilha.sincronizar()
            except Exception:
                pass
            texto = fn()
            if not texto:  # nada a avisar hoje (ex: sem entregas amanhã)
                continue
            # Meta Ads anexado ao fechamento (dia) e ao semanal (7d)
            if tipo in ("fechamento", "semanal"):
                try:
                    texto += _meta_ads_linha("hoje" if tipo == "fechamento" else "semana")
                except Exception:
                    log.exception("erro anexando meta ads")
            # análise da IA anexada ao fechamento (diário) e ao semanal
            try:
                if tipo == "fechamento":
                    ins = supervisor.gerar_insight("diario")
                    if ins:
                        texto += f"\n\n🧠 *Leitura do dia:*\n{ins}"
                elif tipo == "semanal":
                    ins = supervisor.gerar_insight("semanal")
                    if ins:
                        texto += f"\n\n🧠 *Leitura da semana:*\n{ins}"
            except Exception:
                log.exception("erro anexando insight")
            if tipo == "preparacao_grupo":  # postado no grupo, pelo número do dono
                evolution.enviar_por_coletor(preparacao_grupo.GRUPO, texto)
            elif tipo == "recall_grupo":
                evolution.enviar_por_coletor(recall_grupo.GRUPO, texto)
            elif tipo == "agendados_dia_seguinte":  # grupo da Gerência, pelo número do dono
                evolution.enviar_por_coletor(GRUPO_GERENCIA, texto)
            elif tipo in _SO_DONO:
                evolution.enviar_texto(settings.meu_numero, texto)
            else:
                evolution.enviar_relatorio(texto)
        except Exception:
            log.exception("erro enviando relatório %s", tipo)
            if texto is None:  # falhou montando: tenta de novo. Falhou enviando: não repete (a véspera já
                # mandou pros vendedores ao montar — repetir era mandar a mesma mensagem a cada minuto)
                db.delete("relatorios_enviados", {"tipo": f"eq.{tipo}", "data": f"eq.{hoje}"})


@app.api_route("/", methods=["GET", "HEAD"])
@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    try:
        _tick()  # mesmo ciclo do loop interno (compartilham o throttle de 60s)
    except Exception:
        log.exception("erro no check periódico")
    # problemas: só o código (banco, ia, ia_consulta, whatsapp, webhook, grupos), porque o endereço é aberto
    return {"ok": True, "agora": datas.agora().strftime("%Y-%m-%d %H:%M:%S %Z"), "problemas": saude.problemas()}


@app.post("/webhook/evolution")
async def webhook(request: Request, background: BackgroundTasks):
    # auth opcional por Bearer (só checa se WEBHOOK_TOKEN estiver configurado)
    if settings.webhook_token:
        auth = request.headers.get("authorization", "")
        if not hmac.compare_digest(auth, f"Bearer {settings.webhook_token}"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not _rate_limit_ok():
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    body = await request.json()
    # responde na hora; o trabalho pesado (mídia/IA/banco) roda em background num
    # threadpool. A idempotência por message_id protege contra o retry do Evolution.
    background.add_task(_handle_event, body)
    return {"ok": True}


def _handle_event(body: dict) -> dict:
    return fila.tratar(_rotear_evento, body)


def _edicao_normalizada(body: dict) -> dict | None:
    """Evento messages.edited da Evolution → mesmo formato da edição que já tratamos
    (protocolMessage com a chave da mensagem original + editedMessage)."""
    data = body.get("data") or {}
    try:
        if db.select("webhook_amostras", {"select": "id", "evento": "eq.messages.edited", "limit": "20"}).__len__() < 20:
            db.insert("webhook_amostras", {"evento": "messages.edited", "corpo": body})  # amostras p/ conferir o formato
    except Exception:
        log.exception("falha guardando amostra de edição")
    msg = data.get("message") or {}
    pm = msg.get("protocolMessage") or {}
    if pm.get("editedMessage"):
        return data
    editado = (msg.get("editedMessage") or {}).get("message") or pm.get("editedMessage") or data.get("editedMessage") \
        or ({k: v for k, v in msg.items() if k != "messageContextInfo"} if msg else None)
    key = data.get("key") or {}
    original = pm.get("key") or data.get("originalKey") or key
    if not editado or not original.get("id"):
        return None
    return {**data, "key": {**key, "id": f"{key.get('id')}-ed"},
            "message": {"protocolMessage": {"key": original, "type": 14, "editedMessage": editado}}}


def _rotear_evento(body: dict) -> dict:
    sec = ((body.get("data") or {}).get("message") or {}).get("secretEncryptedMessage")
    if sec and sec.get("secretEncType") == 2 and body.get("instance") == settings.evolution_instance:
        # edição criptografada nos grupos/conversas monitorados: decifra e trata como edição normal
        from . import edicoes
        norm = edicoes.como_edicao(body["data"])
        if norm:
            body = {**body, "data": norm}
        else:
            try:  # guarda o caso que falhou pra conferir o formato (no máximo 30)
                if len(db.select("webhook_amostras", {"select": "id", "evento": "eq.edicao_nao_decifrada",
                                                      "limit": "30"})) < 30:
                    db.insert("webhook_amostras", {"evento": "edicao_nao_decifrada", "corpo": body})
            except Exception:
                log.exception("falha guardando amostra")
    if (body.get("event") or "").lower().replace("_", ".") == "messages.edited":
        norm = _edicao_normalizada(body)
        if norm is None:
            return {"ignored": "edicao_sem_conteudo"}
        body = {**body, "event": "messages.upsert", "data": norm}
    instancia = body.get("instance")
    data = body.get("data") or {}
    key = data.get("key") or {}
    jid = key.get("remoteJid", "")
    message_id = key.get("id")
    from_me = bool(key.get("fromMe"))

    eh_assistente = bool(settings.evolution_assist_instance) and instancia == settings.evolution_assist_instance
    apikey = settings.evolution_assist_apikey if eh_assistente else settings.evolution_apikey

    if not eh_assistente and (body.get("event") or "").lower().replace("_", ".") in ("messages.upsert", ""):
        monitorado = ingest.grupo_por_jid(jid)
        if monitorado:  # arquivo pra busca do dono — antes de qualquer tratamento
            equipe.aprender(data, monitorado)  # antes do arquivo, pra mensagem já sair com o nome certo
            row = arquivo.arquivar(data, monitorado.get("nome"))
            if row and jid == sdrs_grupo.GRUPO:  # relatório de produtividade das SDRs
                sdrs_grupo.processar(row)
            if monitorado.get("tipo") == "arquivo":  # grupo só guardado (ex.: Gerência), sem extração
                return {"arquivado": message_id}

    # grupo de agendamento: formulário/resposta/nota viram lead (sem IA de extração nem mídia)
    if jid.endswith("@g.us") and not eh_assistente:
        grupo = ingest.grupo_por_jid(jid)
        if grupo and grupo.get("tipo") == "agendamentos":
            return leads.processar(data)
        if grupo and grupo.get("tipo") == "vendas":
            return vendas_grupo.processar(data, instancia, apikey)
        if grupo and grupo.get("tipo") == "entregas":
            return entregas_grupo.processar(data)
        if grupo and grupo.get("tipo") == "preparacao":
            return preparacao_grupo.processar(data, instancia, apikey)
        if grupo and grupo.get("tipo") == "estoque":  # grupo Fotos
            return fotos_grupo.processar(data, instancia, apikey)
        if grupo and grupo.get("tipo") == "avaliacoes":
            return avaliacoes_grupo.processar(data)
        if grupo and grupo.get("tipo") == "recall":
            return recall_grupo.processar(data)

    # antes de ler mídia (IA paga): só segue o que o agente usa — grupo/conversa monitorada ou DM do dono/gerente
    if jid.endswith("@g.us"):
        if eh_assistente or not ingest.grupo_por_jid(jid):
            return {"ignored": "grupo_nao_monitorado", "jid": jid}
    else:
        num = (key.get("senderPn") or key.get("remoteJidAlt") or jid).split("@")[0] if jid.endswith("@lid") \
            else jid.split("@")[0]
        monitorada = not eh_assistente and ingest.grupo_por_jid(jid)
        consulta_ok = (eh_assistente or not settings.evolution_assist_instance) and not from_me \
            and (num == settings.meu_numero or num in flags.operacionais())
        if not monitorada and not consulta_ok:
            return {"ignored": "dm_nao_autorizado"}

    # texto direto OU transcrição de áudio OU leitura de imagem
    texto = media.conteudo_texto(instancia, apikey, data)
    if not texto:
        return {"ignored": "sem_conteudo"}

    # conversa privada monitorada (cadastrada em grupos com o jid do contato):
    # o coletor ingere as duas pontas, como se fosse um grupo
    if not jid.endswith("@g.us") and not eh_assistente:
        conversa = ingest.grupo_por_jid(jid)
        if conversa:
            return _ingerir(conversa, message_id,
                            settings.meu_numero if from_me else jid.split("@")[0],
                            data.get("pushName"), texto)

    # DM no número assistente -> consulta do dono (Fase 3)
    if not jid.endswith("@g.us"):
        if from_me:
            return {"ignored": "dm_propria"}  # evita reprocessar a resposta do bot
        numero = jid.split("@")[0]
        if jid.endswith("@lid"):  # contato que chega pelo lid: o número de verdade vem junto na chave
            numero = (key.get("senderPn") or key.get("remoteJidAlt") or jid).split("@")[0]
        pelo_assistente = eh_assistente or not settings.evolution_assist_instance
        if settings.meu_numero and numero == settings.meu_numero and pelo_assistente:
            if message_id in _respondidas:  # o Evolution reenvia o webhook: a mesma ordem não pode valer duas vezes
                return {"ignored": "duplicada", "message_id": message_id}
            _respondidas.append(message_id)
            autorizada = not settings.somente_leitura or _mensagem_confirmada(instancia, apikey, key, data, numero)
            return _consulta(texto, numero, autorizada=autorizada)
        operacional = flags.operacionais().get(numero)
        if operacional and pelo_assistente:  # gerente com acesso operacional
            return _consulta(texto, numero, papel="operacional", nome=operacional)
        return {"ignored": "dm_nao_autorizado"}

    # Grupos só são ingeridos pelo coletor, nunca pelo assistente
    if eh_assistente:
        return {"ignored": "grupo_no_assistente"}

    grupo = ingest.grupo_por_jid(jid)
    if not grupo:
        return {"ignored": "grupo_nao_monitorado", "jid": jid}

    return _ingerir(grupo, message_id, key.get("participant"), data.get("pushName"), texto)


def _ingerir(grupo: dict, message_id: str | None, remetente: str | None,
             remetente_nome: str | None, texto: str) -> dict:
    if ingest.ja_processada(message_id):
        return {"ignored": "duplicada", "message_id": message_id}

    res = ingest.processar(
        grupo=grupo,
        message_id=message_id,
        remetente=remetente,
        remetente_nome=remetente_nome,
        texto=texto,
        timestamp_msg=None,
    )
    log.info("evento %s", res)
    return res


_respondidas: deque[str | None] = deque(maxlen=500)


def _mensagem_confirmada(instancia: str, apikey: str, key: dict, data: dict, numero: str) -> bool:
    """Ordem de alteração só vale se o servidor do WhatsApp confirmar que esta mensagem, com este conteúdo, veio do dono.
    Sem isso, quem soubesse o endereço do webhook poderia mandar no agente."""
    for espera in (0, 1, 3):  # o webhook pode chegar antes de a mensagem ser gravada
        _time.sleep(espera)
        try:
            m = evolution.mensagem_guardada(instancia, apikey, key.get("id") or "")
        except Exception:
            log.exception("falha conferindo a mensagem do dono")
            continue
        if not m:
            continue
        k = m["key"]
        numeros = {str(k.get(c) or "").split("@")[0].split(":")[0] for c in ("remoteJid", "remoteJidAlt", "senderPn")
                   if str(k.get(c) or "").endswith("@s.whatsapp.net")}
        return not k.get("fromMe") and numeros == {numero} \
            and media.mesmo_conteudo(m.get("message") or {}, data.get("message") or {})
    return False


def _consulta(pergunta: str, numero: str, papel: str = "dono", nome: str = "Diogo", autorizada: bool = False):
    if papel == "dono" and autorizada:
        with leitura.ordem_do_dono() as ordem:
            return _atender(pergunta, numero, papel, nome, ordem)
    return _atender(pergunta, numero, papel, nome, None)


def _levar_ao_trello(ordem) -> str:
    """No modo só leitura não há sincronização de fundo: o cartão da venda que o dono mudou é atualizado na hora."""
    if not (ordem and ordem.vendas and settings.somente_leitura and trello.configurado()):
        return ""
    try:
        feitas = trello.descrever(trello.sincronizar(so_vendas=ordem.vendas))
        return "\n\n📋 Trello: " + "; ".join(feitas) if feitas else ""
    except Exception:
        log.exception("falha levando a alteração do dono ao Trello")
        return "\n\n⚠️ Registrei no sistema, mas o cartão do Trello não atualizou. Confere lá."


def _atender(pergunta: str, numero: str, papel: str, nome: str, ordem):
    try:
        resposta = acoes.tentar_confirmar(pergunta, numero)
        if resposta is None and papel == "dono":  # aprovar cobrança é só do dono
            resposta = cobranca_dia.tentar_resolver(pergunta)
        if resposta is None and papel == "dono":
            resposta = cobrancas.tentar_resolver(pergunta)
        if resposta is None and papel == "dono":
            resposta = confirmacao.tentar_resolver(pergunta)
        if resposta is None:
            historico = consulta.carregar_historico(numero)
            resposta = consulta.responder(pergunta, historico, numero, papel=papel, nome=nome)
        resposta += _levar_ao_trello(ordem)
    except Exception as e:
        log.exception("erro na consulta")
        resposta = ("Não consigo responder: o banco do agente (Supabase) está bloqueado por limite do plano ou pagamento. "
                    "Precisa resolver em supabase.com/dashboard." if saude.banco_sem_pagamento(e)
                    else "Tive um problema ao consultar agora. Pode tentar de novo?")
    consulta.salvar_conversa(numero, "user", pergunta)
    consulta.salvar_conversa(numero, "assistant", resposta)
    try:
        evolution.enviar_texto(numero, resposta)
    except Exception:
        log.exception("erro enviando resposta")
    return {"consulta": pergunta, "respondido": True}


# ===== Dashboard (servido pela própria Render) =====
def _meta_ads_linha(periodo: str) -> str:
    if not meta_ads.configurado():
        return ""
    r = meta_ads.resumo(periodo)
    if r.get("erro"):
        return ""
    rotulo = {"hoje": "hoje", "ontem": "ontem", "semana": "7d", "mes": "mês", "30d": "30d"}.get(periodo, periodo)
    cpl = f" · CPL {_brl(r['custo_por_lead'])}" if r.get("custo_por_lead") else ""
    ro = meta_ads.roas("mes")
    roas_txt = f" · ROAS {ro['roas']}x" if not ro.get("erro") and ro.get("roas") is not None else ""
    return (f"\n\n📲 *Meta Ads ({rotulo}):* {_brl(r['gasto'])} gasto · {r['leads']} leads · "
            f"{r['conversas']} conversas{cpl}{roas_txt}")


def _ultimo_insight() -> str:
    rows = db.select("insights", {"select": "conteudo", "periodo": "eq.diario",
                                  "order": "data.desc", "limit": "1"})
    return rows[0]["conteudo"] if rows else ""


def _funil() -> dict:
    ag = consulta.resumo_agendamentos("mes")
    vendidos = consulta.vendidos("mes")["quantidade"]
    mes = datas.hoje_iso()[:7]  # entregues DO MÊS (antes contava a história toda)
    vl = consulta.lista_vendas("tudo")
    entregues = sum(1 for x in vl.get("vendas", [])
                    if x.get("status_entrega") == "entregue" and (x.get("data_entrega_real") or "")[:7] == mes)
    return {"agendados": ag["total"], "compareceram": ag["compareceram"],
            "vendidos": vendidos, "entregues": entregues}


_metrics_cache = {"t": 0.0, "v": None}


def _metrics() -> dict:
    # cache curto: o dashboard atualiza a cada 60s e isto faz dezenas de queries
    if _metrics_cache["v"] is not None and _time.time() - _metrics_cache["t"] < 45:
        return _metrics_cache["v"]
    v = _metrics_calc()
    _metrics_cache.update(t=_time.time(), v=v)
    return v


def _metrics_calc() -> dict:
    a_receber = consulta.pendencias("pagamento")
    a_entregar = consulta.pendencias("entrega")
    pendentes = confirmacao.pendentes_itens()
    return {
        "vendidos_mes": consulta.vendidos("mes"),
        "reservados_mes": consulta.reservados("mes"),
        "vendas_mes": consulta.resumo_vendas("mes"),
        "ranking": consulta.ranking_vendedores("mes")["ranking"],
        "a_receber": {"quantidade": a_receber["quantidade"], "valor": a_receber["valor_total_a_receber"],
                      "itens": a_receber["itens"]},
        "a_entregar": {"quantidade": a_entregar["quantidade"], "itens": a_entregar["itens"]},
        "estoque": consulta.listar_carros("a_anunciar"),
        "agendamentos": consulta.resumo_agendamentos("mes"),
        "entregas": consulta.entregas_agendadas("mes"),
        "avaliacoes": consulta.listar_avaliacoes("mes"),
        "vendas_lista": consulta.lista_vendas("tudo"),
        "canais": consulta.vendas_por_canal("mes"),
        "conversao": consulta.conversao("mes"),
        "margem": consulta.margem_avaliacoes("mes"),
        "pendentes_confirmacao": len(pendentes),
        # Fase 3 — supervisor no painel
        "radar": supervisor.abertos(),
        "insight": _ultimo_insight(),
        "pendentes_itens": pendentes,
        "notas": supervisor.listar_notas()["notas"],
        "ligar_hoje": consulta.lista_ligar_hoje()["itens"],
        "funil": _funil(),
        # Fase 4 — metas, giro, recalls, Meta Ads
        "metas": consulta.progresso_metas(),
        "giro": consulta.giro_estoque(),
        "recalls": consulta.listar_recalls(),
        "meta_ads": meta_ads.resumo("semana") if meta_ads.configurado() else None,
        "meta_roas": meta_ads.roas("mes") if meta_ads.configurado() else None,
    }


@app.get("/api/metrics")
def api_metrics(token: str = "", authorization: str = Header(None)):
    if not _autorizado(token, authorization):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    return _metrics()


@app.get("/api/metricas")
def api_metricas(periodo: str = "mes", inicio: str | None = None, fim: str | None = None, setores: str = "",
                 token: str = "", authorization: str = Header(None)):
    """Todas as métricas por setor num período (mes, semana, hoje, ontem, mes_passado, 30d, ano, AAAA-MM ou inicio/fim)."""
    if not _autorizado(token, authorization):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    from . import metricas
    return metricas.em_cache(periodo, inicio, fim, [s for s in setores.split(",") if s] or None)


@app.get("/api/meta_ads")
def api_meta_ads(periodo: str = "semana", token: str = "", authorization: str = Header(None)):
    if not _autorizado(token, authorization):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    if not meta_ads.configurado():
        return {"resumo": None, "roas": None}
    return {"resumo": meta_ads.resumo(periodo), "roas": meta_ads.roas(periodo),
            "campanhas": meta_ads.campanhas(periodo).get("campanhas", [])}


@app.post("/api/eventos/{evento_id}/confirmar")
def api_confirmar(evento_id: str, token: str = "", authorization: str = Header(None)):
    if not _autorizado(token, authorization):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    return confirmacao.confirmar_id(evento_id)


@app.post("/api/eventos/{evento_id}/descartar")
def api_descartar(evento_id: str, token: str = "", authorization: str = Header(None)):
    if not _autorizado(token, authorization):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    return confirmacao.descartar_id(evento_id)


@app.post("/api/visitas/{lead_id}/resultado")
def api_resultado_visita(lead_id: UUID, status: str, data: str = "", token: str = "", authorization: str = Header(None)):
    if not _autorizado(token, authorization):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    r = acoes.resultado_visita(str(lead_id), status, data or None)
    return JSONResponse(r, status_code=400 if r.get("erro") else 200)


@app.get("/api/plano")
def api_plano(mes: str = "", token: str = "", authorization: str = Header(None)):
    if not _autorizado(token, authorization):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    if mes and not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", mes):
        return JSONResponse({"erro": "mês inválido"}, status_code=400)
    return plano.calcular(mes or None)


@app.post("/api/plano/falhas/decidir")
def api_plano_decidir(chave: str, decisao: str, token: str = "", authorization: str = Header(None)):
    if not _autorizado(token, authorization):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    r = plano.decidir(chave, decisao)
    return JSONResponse(r, status_code=400 if r.get("erro") else 200)


@app.post("/api/plano/falhas")
def api_plano_lancar(vendedor: UUID, tipo: str, dia: str, obs: str = "", token: str = "", authorization: str = Header(None)):
    if not _autorizado(token, authorization):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    r = plano.lancar(str(vendedor), tipo, dia, obs)
    return JSONResponse(r, status_code=400 if r.get("erro") else 200)


@app.post("/api/alertas/resolver")
def api_resolver_alerta(titulo: str = "", token: str = "", authorization: str = Header(None)):
    if not _autorizado(token, authorization):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    return supervisor.resolver_alerta(titulo)


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard():
    caminho = os.path.join(os.path.dirname(__file__), "static", "dashboard.html")
    with open(caminho, encoding="utf-8") as f:
        return HTMLResponse(f.read())


# ===== Relatórios diários (disparados por agendador externo) =====
def _brl(x) -> str:
    return f"R$ {(x or 0):,.0f}".replace(",", ".")


def _dm(s: str | None) -> str:
    return f"{s[8:10]}/{s[5:7]}" if s and len(s) >= 10 else ""


def _carro(v: dict) -> str:
    return " ".join(x for x in (v.get("modelo"), v.get("versao")) if x) or "carro"


def _buckets(ags: list) -> dict:
    from collections import Counter

    def b(s):
        s = (s or "").lower()
        if "vendido" in s:
            return "Vendidos"
        if "reserv" in s:
            return "Reservados"
        if "realizado" in s or "comparec" in s:
            return "Compareceram"
        if "cancel" in s or "falt" in s or "veio" in s:
            return "Cancelados/faltas"
        if "agendad" in s:
            return "Agendados"
        return "Outros"

    c = Counter(b(a.get("status")) for a in ags)
    ordem = ["Vendidos", "Reservados", "Compareceram", "Agendados", "Cancelados/faltas", "Outros"]
    return {k: c[k] for k in ordem if c.get(k)}


def _reservado_carro(it: dict) -> str:
    partes = [p.strip() for p in (it.get("observacoes") or "").split("·")]
    return partes[2] if len(partes) > 2 and partes[2] else (it.get("cliente_nome") or "—")


def _agenda_manha_texto() -> str:
    hoje = datas.hoje_iso()
    try:  # traz as edições da equipe na planilha de controle antes de listar
        sheets.sincronizar_tudo()
    except Exception:
        log.exception("erro lendo planilha de controle antes da agenda")

    nomes = {v["id"]: v["nome"] for v in db.select("vendedores", {"select": "id,nome"})}
    reservas = db.select_all("vendas", {"select": "modelo,versao,placa,vendedor_id", "status_venda": "eq.reservado",
                                        "removido": "eq.false"})
    res_txt = str(len(reservas))
    if reservas:
        res_txt += " (" + ", ".join(f"{vendas_grupo.nome_carro(r)} – {nomes.get(r.get('vendedor_id'), '?')}"
                                    for r in reservas) + ")"

    linhas = [
        f"☀️ *Bom dia! Agenda de hoje* ({datas.hoje().strftime('%d/%m')})",
        "\n" + entregas_grupo.agenda_do_dia_texto(hoje),
        f"\n🅿️ Reservados aguardando: {res_txt}",
    ]
    linhas.append("\n" + leads.agenda_do_dia_texto(hoje))
    for extra in (recall_grupo.agenda_texto(hoje), preparacao_grupo.agenda_texto()):
        if extra:
            linhas.append("\n" + extra)
    return "\n".join(linhas)


def _resumo_diario_texto() -> str:
    hoje = datas.hoje_iso()
    vh = consulta.vendidos("hoje")
    vm = consulta.vendidos("mes")
    fat = consulta.resumo_vendas("mes")
    receber = consulta.pendencias("pagamento")
    ag = consulta.resumo_agendamentos("hoje")
    res = consulta.reservados("mes")

    nomes = {v["id"]: v["nome"] for v in db.select("vendedores", {"select": "id,nome"})}
    vendas = db.select_all("vendas", {"select": "cliente_nome,modelo,versao,valor_venda,vendedor_id,"
                                  "data_venda,status_entrega,data_entrega_real"})
    vendas_hoje = [v for v in vendas if (v.get("data_venda") or "")[:10] == hoje]
    feitas = [v for v in vendas if v.get("status_entrega") == "entregue" and (v.get("data_entrega_real") or "")[:10] == hoje]
    pendentes = [v for v in vendas if v.get("status_entrega") != "entregue"]

    L = [
        f"📊 *Fechamento de hoje* ({datas.hoje().strftime('%d/%m')})",
        f"🏆 Vendidos hoje: {vh['quantidade']} · no mês: {vm['quantidade']}",
        f"💵 Faturamento do mês: {_brl(fat['valor_total'])} · 📉 a receber {_brl(receber['valor_total_a_receber'])}",
    ]
    if vendas_hoje:
        L.append("🚗 *Vendas de hoje:*")
        for v in vendas_hoje:
            L.append(f"- {_carro(v)} {_brl(v.get('valor_venda'))} ({nomes.get(v.get('vendedor_id'), '—')})")

    feitas_txt = f"{len(feitas)} feita" + ("s" if len(feitas) != 1 else "")
    if feitas:
        feitas_txt += " (" + ", ".join(_carro(v) for v in feitas) + ")"
    L.append(f"📦 Entregas: {feitas_txt} · {len(pendentes)} pendentes")

    L.append(f"📅 Agendamentos hoje: {ag['total']} · comparecimento {ag['taxa_comparecimento']}% (✅ {ag['compareceram']} · ❌ {ag['faltaram']})")
    L.append(f"🅿️ Reservados: {res['quantidade']}")

    av = consulta.listar_avaliacoes("hoje")
    if av["quantidade"]:
        L.append("🔍 Avaliações: " + ", ".join(f"{a.get('modelo', '')} {_brl(a.get('valor_avaliacao'))}" for a in av["avaliacoes"]))

    if receber["itens"]:
        top = max(receber["itens"], key=lambda x: x["a_receber"])
        L.append(f"💸 Maior pendência: {top['cliente_nome']} {_brl(top['a_receber'])}")

    am = consulta.listar_agendamentos("amanha")["agendamentos"]
    if am:
        L.append(f"🔜 Amanhã: {len(am)} agendamento(s)")
    return "\n".join(L)


@app.api_route("/cron/sync-planilha", methods=["GET", "POST"])
def cron_sync_planilha(token: str = ""):
    if not _token_ok(token):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    try:
        return planilha.sincronizar()
    except Exception as e:
        log.exception("erro sync planilha")
        return JSONResponse({"erro": str(e)}, status_code=500)


def _resumo_semanal_texto() -> str:
    from datetime import timedelta
    hoje = datas.hoje()
    ini = hoje - timedelta(days=hoje.weekday())
    periodo = f"{ini.strftime('%d/%m')} a {hoje.strftime('%d/%m')}"

    vend = consulta.vendidos("semana")
    fat = consulta.resumo_vendas("semana")
    ranking = consulta.ranking_vendedores("semana")["ranking"]
    receber = consulta.pendencias("pagamento")
    ag = consulta.resumo_agendamentos("semana")
    res = consulta.reservados("mes")
    vlist = consulta.lista_vendas("tudo")
    estoque = consulta.listar_carros("a_anunciar")

    ags = consulta.listar_agendamentos("semana")["agendamentos"]
    entregas = consulta.entregas_agendadas("semana")["entregas"]
    conv = consulta.conversao("semana")

    L = [
        f"📈 *Resumo da semana* ({periodo})",
        f"🏆 Vendidos: {vend['quantidade']} · 💵 {_brl(fat['valor_total'])} · 📉 a receber {_brl(receber['valor_total_a_receber'])}",
    ]
    if ranking:
        L.append("🥇 " + " · ".join(f"{r['vendedor']} {r['quantidade']}" for r in ranking[:5]))

    tot = len(ags)
    bk = _buckets(ags)
    pct = lambda n: f"{round(n / tot * 100)}%" if tot else "0%"
    L.append(f"\n📅 *Agendamentos: {tot}* · comparecimento {ag['taxa_comparecimento']}% · conversão {conv['taxa_conversao']}%")
    if tot:
        L.append("   " + " · ".join(f"{k} {v} ({pct(v)})" for k, v in bk.items()))

    if entregas:
        L.append("\n🚗 *Entregas agendadas:*")
        for e in entregas:
            L.append(f"- {e.get('veiculo', '—')} ({_dm(e.get('data_entrega'))}, {(e.get('horario') or '')[:5]}, {e.get('vendedor', '')})")

    if receber["itens"]:
        L.append(f"\n💰 *A receber ({_brl(receber['valor_total_a_receber'])}):*")
        for it in receber["itens"]:
            L.append(f"- {it['cliente_nome']} – {it.get('veiculo', '')}: {_brl(it['a_receber'])}")

    focos = []
    if res["quantidade"]:
        focos.append(f"resolver {res['quantidade']} reservado(s)")
    if vlist["a_entregar"]:
        focos.append(f"entregar {vlist['a_entregar']} carro(s)")
    if estoque["quantidade"]:
        focos.append(f"anunciar {estoque['quantidade']} carro(s)")
    if ag["total"] < 5 or ag["taxa_comparecimento"] < 60:
        focos.append("melhorar captação/comparecimento")
    if focos:
        L.append("\n🎯 *Focos:* " + " · ".join(focos))
    return "\n".join(L)


def _planejamento_semana_texto() -> str:
    from datetime import datetime as _dt, timedelta
    hoje = datas.hoje()
    ini = hoje - timedelta(days=hoje.weekday())
    fim = ini + timedelta(days=6)
    ags = db.select_all("leads", {"select": "data_agendada", "removido": "eq.false",
                                  "and": f"(data_agendada.gte.{ini.isoformat()},data_agendada.lte.{fim.isoformat()})"})
    entregas = consulta.entregas_agendadas("semana")["entregas"]
    abertas = db.select_all("entregas", {"select": "data_entrega", "origem": "in.(grupo,planilha)",
                                         "status": "eq.agendada", "removido": "eq.false"})
    reservas = db.select_all("vendas", {"select": "id", "status_venda": "eq.reservado", "removido": "eq.false"})
    receber = consulta.a_receber_vendas("tudo")
    try:
        from . import autocerto
        parados = [i for i in autocerto.estoque() if (i.get("dias_no_estoque") or 0) > 90]
    except Exception:
        parados = []

    from collections import Counter
    abrev = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]
    cont = Counter(_dt.fromisoformat(a["data_agendada"]).weekday() for a in ags)
    pordia = " · ".join(f"{abrev[d]} {cont[d]}" for d in range(7) if cont[d])

    L = [f"🗓️ *Planejamento da semana* ({ini.strftime('%d/%m')} a {fim.strftime('%d/%m')})",
         f"📅 {len(ags)} agendamentos" + (f" — {pordia}" if pordia else "")]
    if entregas:
        L.append(f"🚗 {len(entregas)} entregas: " + ", ".join(
            f"{(e.get('veiculo') or '')[:18]} ({_dm(e.get('data_entrega'))})" for e in entregas[:8]))
    tarefas = []
    if abertas:
        sem_data = sum(1 for e in abertas if not e.get("data_entrega"))
        tarefas.append(f"entregar {len(abertas)} carro(s) do quadro" + (f" ({sem_data} sem data)" if sem_data else ""))
    if reservas:
        tarefas.append(f"resolver {len(reservas)} reserva(s)")
    if receber.get("total_a_receber"):
        tarefas.append(f"receber {_brl(receber['total_a_receber'])} (banco {_brl(receber['financiamento_banco'])} · "
                       f"à vista {_brl(receber['a_vista'])})")
    if parados:
        tarefas.append(f"girar {len(parados)} carro(s) parados há +90 dias "
                       f"({_brl(sum(i.get('preco') or 0 for i in parados))})")
    if tarefas:
        L.append("🎯 *Pra fazer:*\n" + "\n".join(f"• {t}" for t in tarefas))
    return "\n".join(L)


@app.api_route("/cron/planejamento-semana", methods=["GET", "POST"])
def cron_planejamento(token: str = ""):
    if not _token_ok(token):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    try:
        planilha.sincronizar()
    except Exception:
        log.exception("erro sync planilha no planejamento")
    texto = _planejamento_semana_texto()
    evolution.enviar_relatorio(texto)
    return {"enviado": True, "planejamento": texto}


@app.api_route("/cron/resumo-semanal", methods=["GET", "POST"])
def cron_semanal(token: str = ""):
    if not _token_ok(token):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    try:
        planilha.sincronizar()
    except Exception:
        log.exception("erro sync planilha no semanal")
    texto = _resumo_semanal_texto()
    evolution.enviar_relatorio(texto)
    return {"enviado": True, "resumo": texto}


@app.api_route("/cron/lembretes", methods=["GET", "POST"])
def cron_lembretes(token: str = ""):
    if not _token_ok(token):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    return {"enviados": _disparar_lembretes()}


@app.api_route("/cron/agenda-manha", methods=["GET", "POST"])
def cron_agenda(token: str = ""):
    if not _token_ok(token):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    try:
        planilha.sincronizar()
    except Exception:
        log.exception("erro sync planilha na agenda")
    texto = _agenda_manha_texto()
    evolution.enviar_relatorio(texto)
    return {"enviado": True, "agenda": texto}


@app.api_route("/cron/resumo-diario", methods=["GET", "POST"])
def cron_resumo(token: str = ""):
    if not _token_ok(token):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    try:
        planilha.sincronizar()  # garante planilha fresca antes do fechamento
    except Exception:
        log.exception("erro sync planilha no resumo")
    texto = _resumo_diario_texto()
    evolution.enviar_relatorio(texto)
    return {"enviado": True, "resumo": texto}
