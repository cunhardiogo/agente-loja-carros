"""Grupo ENTREGAS: a lista "🎁 Entregas" repostada é o quadro atual. Entrega nova entra, alterada é
atualizada e carro que SUMIU da lista foi entregue. Cada entrega é ligada à venda (vendedor + carro) e
a data da lista passa a ser a data de entrega da venda. Entrega sem data e venda sem entrega geram
cobrança aprovada pelo dono; entrega com data vencida ainda no quadro gera aviso."""
import logging
import re
from datetime import datetime, timedelta, timezone

from . import datas, db, evolution
from .config import settings
from .leads import _ascii, _data, _dt, _iso, _quando, _texto

log = logging.getLogger("agente")

SEM_DATA_DIAS = 1          # entrega sem data no quadro há 1 dia → cobra o vendedor
SEM_ENTREGA_DIAS = 1       # venda com resumo há 1 dia e fora do quadro → cobra o vendedor
PARCIAL = 0.5              # lista com menos da metade das entregas abertas = parcial (não dá baixa)
REABRIR_DIAS = 3           # carro "entregue" que volta à lista em até 3 dias é reaberto

STATUS_LABEL = {"agendada": "Agendada", "entregue": "Entregue"}
_ROTULO = re.compile(r"^(dia da entrega|horario|vendedor|veiculo|observacao|obs|loja)\s*[:;]")
_CAMPO = {"dia da entrega": "data", "horario": "horario", "vendedor": "vendedor", "veiculo": "veiculo",
          "observacao": "obs", "obs": "obs", "loja": "loja"}

sujo = {"v": True}


# ===== parsing =====
def eh_lista(texto: str) -> bool:
    a = _ascii(texto)
    return "entregas" in a and "dia da entrega" in a


def _data_entrega(valor: str | None, ref) -> str | None:
    a = _ascii(valor)
    if not a.strip() or "sem data" in a or "xx" in a:
        return None
    d = _data(valor, ref)
    return d.isoformat() if d else None


def parse_lista(texto: str, ref=None) -> list[dict]:
    """Uma entrega por bloco. Rótulos aceitam ':' ou ';' ("Horário ; 16:30")."""
    ref = ref or datas.hoje()
    blocos: list[dict] = []
    atual: dict | None = None
    ultimo = None
    for linha in texto.splitlines():
        limpa = linha.strip().strip("*")
        a = re.sub(r"^[^a-z0-9]+", "", _ascii(limpa)).strip()
        if not a or set(a) <= {"_", "-"}:
            continue
        if re.fullmatch(r"entregas\W*", a) or (a.startswith("entregas") and len(a) < 15):
            atual, ultimo = {}, None
            blocos.append(atual)
            continue
        m = _ROTULO.match(a)
        if m:
            if atual is None:
                atual = {}
                blocos.append(atual)
            campo = _CAMPO[m.group(1)]
            valor = re.split(r"[:;]", limpa, maxsplit=1)[1].strip(" *_") if re.search(r"[:;]", limpa) else ""
            atual[campo] = valor
            ultimo = campo
        elif atual is not None and ultimo == "obs":
            atual["obs"] = (atual.get("obs", "") + " " + limpa).strip()
    itens = []
    for b in blocos:
        if not (b.get("veiculo") or "").strip():
            continue
        itens.append({"veiculo": b["veiculo"].strip(), "placa": placa_do_texto(b["veiculo"]) or placa_do_texto(b.get("obs")), "vendedor_nome": (b.get("vendedor") or "").strip() or None,
                      "data_texto": (b.get("data") or "").strip() or None,
                      "data_entrega": _data_entrega(b.get("data"), ref),
                      "horario": (b.get("horario") or "").strip() or None,
                      "observacao": (b.get("obs") or "").strip().strip("*") or None,
                      "loja": (b.get("loja") or "").strip() or None})
    return itens


def placa_do_texto(texto: str | None) -> str | None:
    from .trello import _placa
    return _placa(texto)


def _so_placa(p: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (p or "").upper())


def chave_carro(veiculo: str | None) -> str:
    """Primeira palavra do carro, sem a marca: 'MT 03' → 'mt', 'Toyota Corolla Cross' → 'corolla', 'Kwid 1.0' → 'kwid'."""
    from .trello import _MARCAS
    toks = [t for t in re.split(r"[^a-z0-9]+", _ascii(veiculo)) if len(t) >= 2]
    if len(toks) > 1 and toks[0] in _MARCAS:
        toks = toks[1:]
    nome = [t for t in toks if not t.isdigit()]
    if toks and toks[0] in {"208", "2008", "308", "3008", "408"}:  # Peugeot: o modelo é o número
        return toks[0]
    return (nome or toks or [""])[0]


# ===== processamento =====
def _ultima_lista() -> datetime | None:
    r = db.select("entregas", {"select": "ultima_lista_em", "origem": "eq.grupo", "ultima_lista_em": "not.is.null",
                               "order": "ultima_lista_em.desc", "limit": "1"})
    return _dt(r[0]["ultima_lista_em"]) if r else None


def _abertas() -> list[dict]:
    return db.select_all("entregas", {"select": "*", "origem": "eq.grupo", "status": "eq.agendada",
                                      "removido": "eq.false"})


def _casar(item: dict, abertas: list[dict], vend_id: str | None) -> dict | None:
    chave, placa = chave_carro(item["veiculo"]), _so_placa(item.get("placa"))
    if placa:  # a placa decide: igual é o carro, diferente é outro carro do mesmo modelo
        iguais = [a for a in abertas if _so_placa(a.get("placa")) == placa]
        if iguais:
            return iguais[0]
        abertas = [a for a in abertas if not a.get("placa")]
    mesmas = [a for a in abertas if chave and chave_carro(a.get("veiculo")) == chave]
    do_vendedor = [a for a in mesmas if vend_id and a.get("vendedor_id") == vend_id]
    if do_vendedor:
        return do_vendedor[0]
    return mesmas[0] if len(mesmas) == 1 else None


def _venda_do_item(item: dict, vend_id: str | None) -> dict | None:
    from .vendas_grupo import nome_carro
    chave = chave_carro(item["veiculo"])
    if not chave:
        return None
    rows = db.select_all("vendas", {"select": "*", "removido": "eq.false",
                                    "status_venda": "in.(completa,aguardando_resumo)",
                                    "status_entrega": "neq.entregue", "order": "created_at.desc"})
    placa = _so_placa(item.get("placa"))
    if placa:
        iguais = [v for v in rows if _so_placa(v.get("placa")) == placa]
        if iguais:
            return iguais[0]
        rows = [v for v in rows if not v.get("placa")]
    cands = [v for v in rows if chave in _ascii(f"{v.get('modelo')} {v.get('versao')} {nome_carro(v)}")]
    if vend_id:  # vendedor conhecido: só a venda dele (o Yaris do Carlos não pode cair na venda do Yan)
        do_vendedor = [v for v in cands if v.get("vendedor_id") == vend_id]
        return do_vendedor[0] if len(do_vendedor) == 1 else None
    return cands[0] if len(cands) == 1 else None


def _reabrir(item: dict, vend_id: str | None, em: datetime) -> dict | None:
    """Carro dado como entregue que volta à lista em até 3 dias: era engano, reabre."""
    desde = _iso(em - timedelta(days=REABRIR_DIAS))
    rows = db.select_all("entregas", {"select": "*", "origem": "eq.grupo", "status": "eq.entregue",
                                      "removido": "eq.false", "entregue_em": f"gte.{desde}"})
    alvo = _casar(item, rows, vend_id)
    if not alvo:
        return None
    db.update("entregas", {"status": "agendada", "entregue_em": None}, {"id": f"eq.{alvo['id']}"})
    if alvo.get("venda_id"):
        db.update("vendas", {"status_entrega": "pendente", "data_entrega_real": None}, {"id": f"eq.{alvo['venda_id']}"})
    return {**alvo, "status": "agendada", "entregue_em": None}


def processar(data: dict, historico: bool = False) -> dict:
    from .vendas_grupo import vendedor_por_nome
    texto = _texto(data.get("message") or {})
    if texto and not eh_lista(texto) and not historico:
        return _pronto_no_grupo(texto)
    if not texto or not eh_lista(texto):
        return {"ignored": "nao_e_lista"}
    em = _quando(data)
    ultima = _ultima_lista()
    if ultima and em <= ultima:
        return {"ignored": "lista_antiga"}
    itens = parse_lista(texto, em.astimezone(datas.TZ).date())
    if not itens:
        return {"ignored": "lista_vazia"}
    abertas = _abertas()
    vistas: set[str] = set()
    novas = 0
    for it in itens:
        vend = vendedor_por_nome(it["vendedor_nome"])
        vend_id = vend["id"] if vend else None
        campos = {**it, "vendedor_id": vend_id, "ultima_lista_em": _iso(em)}
        existente = _casar(it, [a for a in abertas if a["id"] not in vistas], vend_id) or _reabrir(it, vend_id, em)
        if existente:
            vistas.add(existente["id"])
            campos["placa"] = it.get("placa") or existente.get("placa")
            campos["vezes_na_lista"] = (existente.get("vezes_na_lista") or 0) + 1
            if (existente.get("data_entrega") != it["data_entrega"]) and existente.get("cobranca_status") == "proposta" \
                    and existente.get("cobranca_motivo") == "sem_data" and it["data_entrega"]:
                campos["cobranca_status"] = "cancelada"
            db.update("entregas", campos, {"id": f"eq.{existente['id']}"})
            entrega = {**existente, **campos}
        else:
            entrega = db.insert("entregas", {**campos, "origem": "grupo", "status": "agendada", "vezes_na_lista": 1,
                                             "primeira_vez_em": _iso(em), "historico": historico})
            novas += 1
        _ligar_venda(entrega, it, vend_id)
    entregues = 0
    abertas_ids = {a["id"] for a in abertas}
    parcial = abertas_ids and len(vistas & abertas_ids) < PARCIAL * len(abertas_ids)
    if not parcial:
        for a in abertas:
            if a["id"] not in vistas:  # sumiu da lista de qualquer pessoa = entregue (decisão do dono)
                dar_baixa(a, em)
                entregues += 1
    sujo["v"] = True
    return {"lista": len(itens), "novas": novas, "entregues": entregues, "parcial": bool(parcial)}


def _ligar_venda(entrega: dict, item: dict, vend_id: str | None) -> None:
    venda = None
    if entrega.get("venda_id"):
        r = db.select("vendas", {"select": "*", "id": f"eq.{entrega['venda_id']}", "limit": "1"})
        venda = r[0] if r else None
    if venda is None:
        venda = _venda_do_item(item, vend_id)
        if venda:
            db.update("entregas", {"venda_id": venda["id"]}, {"id": f"eq.{entrega['id']}"})
    if venda:  # a data da LISTA é a data de entrega da venda (não a do resumo)
        db.update("vendas", {"data_entrega_prevista": item["data_entrega"], "data_entrega_texto": item["data_texto"]},
                  {"id": f"eq.{venda['id']}"})
        from . import vendas_grupo
        vendas_grupo.sujo["v"] = True


def marcar_pronto(card_id: str, c=None) -> int:
    """Carro pronto pra entregar (ou entregue): todos os itens dos checklists do cartão ficam ok,
    e as tarefas de preparação desse carro viram feitas."""
    from . import trello
    if not trello.configurado():
        return 0
    n = 0

    def _marcar(cli):
        nonlocal n
        for chk in cli.get(f"/cards/{card_id}/checklists").json():
            for item in chk.get("checkItems", []):
                if item["state"] != "complete":
                    trello.concluir_item(cli, card_id, item["id"])
                    n += 1
    if c is None:
        with trello._cliente() as cli:
            _marcar(cli)
    else:
        _marcar(c)
    db.update("prep_tarefas", {"status": "feito", "feito_em": _iso(datetime.now(timezone.utc))},
              {"card_id": f"eq.{card_id}", "status": "eq.pendente"})
    return n


def _pronto_no_grupo(texto: str) -> dict:
    """'Kwid pronto pra entrega', 'Fit ok' (no grupo de entregas): marca os checklists do cartão do carro."""
    from . import trello
    if not re.search(r"(?i)\bpront[oa]\b|\bok\b|liberad[oa]", texto) or not trello.configurado():
        return {"ignored": "conversa"}
    with trello._cliente() as c:
        cards, listas = trello.cartoes(c)
        vendidos = [cd for cd in cards if listas.get(cd["idList"]) == trello.VENDIDOS]
        card = trello.achar_cartao(texto, vendidos, listas)
        if not card:
            return {"ignored": "carro_nao_achado"}
        return {"pronto": card["name"], "itens": marcar_pronto(card["id"], c)}


def dar_baixa(entrega: dict, em: datetime) -> None:
    """Carro saiu do quadro = entregue (checklists do cartão ficam ok)."""
    db.update("entregas", {"status": "entregue", "entregue_em": _iso(em)}, {"id": f"eq.{entrega['id']}"})
    try:
        venda = db.select("vendas", {"select": "trello_card_id", "id": f"eq.{entrega.get('venda_id')}"}) \
            if entrega.get("venda_id") else []
        if venda and venda[0].get("trello_card_id"):
            marcar_pronto(venda[0]["trello_card_id"])
    except Exception:
        log.exception("falha marcando checklist da entrega")
    if entrega.get("venda_id"):
        db.update("vendas", {"status_entrega": "entregue",
                             "data_entrega_real": em.astimezone(datas.TZ).date().isoformat()},
                  {"id": f"eq.{entrega['venda_id']}"})
        from . import vendas_grupo
        vendas_grupo.sujo["v"] = True


# ===== prazos, avisos e cobrança =====
def codigo(e: dict) -> str:
    return e["id"][:4].upper()


def _carro(e: dict) -> str:
    return e.get("veiculo") or "carro"


def texto_cobranca(e: dict) -> str:
    return (f"Fala {e.get('vendedor_nome') or ''}! A entrega do {_carro(e)} está no quadro de entregas sem data "
            f"definida. Consegue combinar com o cliente e atualizar a lista no grupo de entregas? 🙏")


def _propor(e: dict, agora: datetime) -> bool:
    texto = texto_cobranca(e)
    cod = codigo(e)
    try:
        evolution.enviar_texto(settings.meu_numero,
                               f"📨 Entrega sem data — cobrança pro {e.get('vendedor_nome') or 'vendedor'} [#{cod}]\n"
                               f"{_carro(e)}\n\n\"{texto}\"\n\n"
                               f"Responda *ok {cod}* pra enviar · *não {cod}* pra descartar · "
                               f"ou *{cod}: texto novo* pra mandar outro texto.")
    except Exception:
        log.exception("falha propondo cobrança de entrega")
        return False
    cobrado = dict(e.get("cobrado") or {})
    cobrado["sem_data"] = True
    db.update("entregas", {"cobranca_status": "proposta", "cobranca_motivo": "sem_data", "cobranca_texto": texto,
                           "cobranca_proposta_em": _iso(agora), "cobrado": cobrado}, {"id": f"eq.{e['id']}"})
    return True


def _avisar_atraso(e: dict, agora: datetime) -> bool:
    try:
        evolution.enviar_texto(settings.meu_numero,
                               f"⚠️ Entrega atrasada [#{codigo(e)}]\n{_carro(e)} — {e.get('vendedor_nome') or '?'}\n"
                               f"Estava marcada pra {e['data_entrega'][8:10]}/{e['data_entrega'][5:7]}"
                               f"{' às ' + e['horario'] if e.get('horario') else ''} e continua no quadro de entregas.")
    except Exception:
        log.exception("falha avisando entrega atrasada")
        return False
    db.update("entregas", {"aviso_atraso_em": _iso(agora)}, {"id": f"eq.{e['id']}"})
    return True


def checar_prazos(agora: datetime | None = None) -> int:
    from . import vendas_grupo
    agora = agora or datetime.now(timezone.utc)
    hoje = agora.astimezone(datas.TZ).date().isoformat()
    n = 0
    for e in _abertas():
        if e.get("historico") or e.get("cobranca_status") == "proposta":
            continue
        if not e.get("data_entrega") and "sem_data" not in (e.get("cobrado") or {}) \
                and _dt(e.get("primeira_vez_em")) and agora >= _dt(e["primeira_vez_em"]) + timedelta(days=SEM_DATA_DIAS):
            n += _propor(e, agora)
        elif e.get("data_entrega") and e["data_entrega"] < hoje and not e.get("aviso_atraso_em"):
            n += _avisar_atraso(e, agora)
    # venda com resumo há 1 dia e fora do quadro de entregas
    ligadas = {e["venda_id"] for e in db.select_all("entregas", {"select": "venda_id", "venda_id": "not.is.null",
                                                                  "removido": "eq.false"})}
    vendas = db.select_all("vendas", {"select": "*", "status_venda": "eq.completa", "historico": "eq.false",
                                      "removido": "eq.false", "revenda": "eq.false", "status_entrega": "neq.entregue"})
    for v in vendas:
        if v["id"] in ligadas or v.get("cobranca_status") == "proposta" or "sem_entrega" in (v.get("cobrado") or {}):
            continue
        if v.get("resumo_em") and agora >= _dt(v["resumo_em"]) + timedelta(days=SEM_ENTREGA_DIAS):
            n += vendas_grupo._propor(v, "sem_entrega", agora)
    if n:
        sujo["v"] = True
    return n


def _enviar(e: dict, msg: str) -> str:
    atual = db.select("entregas", {"select": "*", "id": f"eq.{e['id']}", "limit": "1"})[0]
    if atual.get("data_entrega") or atual["status"] != "agendada" or atual.get("removido"):
        db.update("entregas", {"cobranca_status": "cancelada"}, {"id": f"eq.{e['id']}"})
        return f"A entrega do {_carro(atual)} já tem data (ou já saiu do quadro) — não enviei."
    v = db.select("vendedores", {"select": "telefone,nome", "id": f"eq.{atual.get('vendedor_id')}", "limit": "1"}) \
        if atual.get("vendedor_id") else []
    tel = v[0].get("telefone") if v else None
    if not tel:
        return "Não sei quem é o vendedor dessa entrega (ou não tenho o telefone dele) — não enviei."
    evolution.enviar_por_coletor(tel, msg)
    db.update("entregas", {"cobranca_status": "enviada", "cobranca_texto": msg,
                           "cobranca_enviada_em": _iso(datetime.now(timezone.utc))}, {"id": f"eq.{e['id']}"})
    sujo["v"] = True
    return f"✅ Cobrança enviada pro {v[0]['nome']}."


# ===== agenda da manhã =====
def agenda_do_dia_texto(dia: str | None = None) -> str:
    dia = dia or datas.hoje_iso()
    rows = db.select_all("entregas", {"select": "*", "origem": "in.(grupo,planilha)", "status": "eq.agendada",
                                      "removido": "eq.false", "data_entrega": f"eq.{dia}"})
    if not rows:
        return "🚗 *Entregas de hoje:* nenhuma"
    from .leads import _ordem_horario
    rows.sort(key=lambda e: _ordem_horario(e.get("horario")))
    linhas = [f"🚗 *Entregas de hoje ({len(rows)}):*"]
    for e in rows:
        linhas.append(f"🕐 *{e.get('horario') or 'sem horário'}* — {_carro(e)} · {e.get('vendedor_nome') or '?'}"
                      + (f"\n   🔧 {e['observacao']}" if e.get("observacao") else ""))
    return "\n".join(linhas)


# ===== véspera: lembrete pro vendedor e pro dono =====
def vespera_texto(dia: str | None = None, enviar_vendedores: bool = True) -> str:
    """Entregas de amanhã: cada vendedor recebe as dele (pela diogo4895) e o dono recebe a lista toda."""
    from .leads import _ordem_horario
    amanha = dia or (datas.hoje() + timedelta(days=1)).isoformat()
    rows = db.select_all("entregas", {"select": "*", "origem": "in.(grupo,planilha)", "status": "eq.agendada",
                                      "removido": "eq.false", "data_entrega": f"eq.{amanha}"})
    if not rows:
        return ""
    rows.sort(key=lambda e: _ordem_horario(e.get("horario")))
    dm = f"{amanha[8:10]}/{amanha[5:7]}"
    linha = lambda e: (f"🕐 *{e.get('horario') or 'sem horário'}* — {_carro(e)}"
                       + (f"\n   🔧 {e['observacao']}" if e.get("observacao") else ""))
    if enviar_vendedores:
        por_vend: dict[str, list] = {}
        for e in rows:
            if e.get("vendedor_id"):
                por_vend.setdefault(e["vendedor_id"], []).append(e)
        for vid, es in por_vend.items():
            v = db.select("vendedores", {"select": "nome,telefone", "id": f"eq.{vid}", "limit": "1"})
            if not v or not v[0].get("telefone"):
                continue
            try:
                evolution.enviar_por_coletor(v[0]["telefone"],
                                             f"Fala {v[0]['nome']}! Lembrete das suas entregas de amanhã ({dm}):\n\n"
                                             + "\n".join(linha(e) for e in es)
                                             + "\n\nDeixa o carro pronto e confirma o horário com o cliente 🙏")
            except Exception:
                log.exception("falha enviando lembrete de entrega ao vendedor")
    return (f"🚗 *Entregas de amanhã ({dm}) — {len(rows)}:*\n"
            + "\n".join(f"{linha(e)}\n   👤 {e.get('vendedor_nome') or '?'}" for e in rows))


# ===== pós-venda: mensagem ao cliente, aprovada pelo dono =====
POSVENDA_DIAS = 3


def texto_posvenda(v: dict) -> str:
    from .vendas_grupo import nome_carro
    nome = ((v.get("cliente_nome") or "").split() or [""])[0].title()
    texto = (f"Olá{' ' + nome if nome else ''}! Aqui é da Grupo SB 🚗 Tudo certo com o seu {nome_carro(v)}? "
             f"Qualquer coisa que precisar, estamos à disposição.")
    if settings.google_review_url:
        texto += f"\n\nSe puder, deixa uma avaliação pra gente no Google, ajuda muito: {settings.google_review_url}"
    return texto


def checar_posvenda(agora: datetime | None = None) -> int:
    agora = agora or datetime.now(timezone.utc)
    limite = (agora.astimezone(datas.TZ).date() - timedelta(days=POSVENDA_DIAS)).isoformat()
    rows = db.select_all("vendas", {"select": "*", "status_entrega": "eq.entregue", "historico": "eq.false",
                                    "removido": "eq.false", "revenda": "eq.false", "posvenda_status": "is.null",
                                    "data_entrega_real": f"lte.{limite}"})
    n = 0
    for v in rows:
        if not v.get("cliente_telefone") or (v.get("data_entrega_real") or "") < "2026-10-08":
            continue  # só entregas a partir do lançamento do pós-venda
        texto = texto_posvenda(v)
        cod = v["id"][:4].upper()
        try:
            evolution.enviar_texto(settings.meu_numero,
                                   f"💬 Pós-venda — mensagem pro cliente [#{cod}]\n{v.get('cliente_nome') or '?'} · "
                                   f"{v.get('modelo') or ''} {v.get('versao') or ''} · entregue em "
                                   f"{v['data_entrega_real'][8:10]}/{v['data_entrega_real'][5:7]}\n\n\"{texto}\"\n\n"
                                   f"Responda *ok {cod}* pra enviar · *não {cod}* pra descartar · "
                                   f"ou *{cod}: texto novo* pra mandar outro texto.")
        except Exception:
            log.exception("falha propondo pós-venda")
            continue
        db.update("vendas", {"posvenda_status": "proposta", "posvenda_texto": texto,
                             "posvenda_proposta_em": _iso(agora)}, {"id": f"eq.{v['id']}"})
        n += 1
    return n


def enviar_posvenda(v: dict, msg: str) -> str:
    """Sai pelo número do dono (diogo4895) — nada vai pra cliente ou vendedor pelo número da loja."""
    evolution.enviar_por_coletor(v["cliente_telefone"], msg)
    db.update("vendas", {"posvenda_status": "enviada", "posvenda_texto": msg,
                         "posvenda_enviada_em": _iso(datetime.now(timezone.utc))}, {"id": f"eq.{v['id']}"})
    return f"✅ Mensagem de pós-venda enviada pro {v.get('cliente_nome') or 'cliente'}."
