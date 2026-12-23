"""Quadro ESTOQUE no Trello acompanha as vendas e entregas dos grupos:
venda avisada → "Vendidos / Para entregar" (com o vendedor no nome e a data de entrega no cartão),
entregue → "FINALIZADO", venda que caiu → volta para "Estoque SB!".
O cartão é achado pela placa no nome ("FASTBACK 2026 (TTD-9E46) - Carlos"). Só move para frente a partir
das listas esperadas — cartão em RECALL ou em lista fora do fluxo não é mexido."""
import logging
import re
from datetime import datetime

import httpx

from . import datas, db, leitura
from .config import settings
from .leads import _ascii

log = logging.getLogger("agente")
_API = "https://api.trello.com/1"

VENDIDOS, FINALIZADO, ESTOQUE = "vendidos / para entregar", "finalizado", "estoque sb!"
ANTES_DA_VENDA = {"estoque sb!", "carro em transito", "pintura", "mecanico", "preparacao / foto"}

sujo = {"v": True}


def configurado() -> bool:
    return bool(settings.trello_key and settings.trello_token and settings.trello_board)


def _cliente() -> httpx.Client:
    return httpx.Client(base_url=_API, params={"key": settings.trello_key, "token": settings.trello_token},
                        verify=settings.verify_ssl, timeout=30, event_hooks={"request": [leitura.so_get]})


def _placa(texto: str | None) -> str | None:
    # sem espaço entre letras e números: "WRV 2021" é modelo + ano, não placa
    m = re.search(r"\b([A-Za-z]{3})-?(\d[A-Za-z0-9]\d{2})\b", texto or "")
    return (m.group(1) + m.group(2)).upper() if m else None


def _due(venda: dict) -> str | None:
    """Data de entrega (da lista de entregas) no cartão, com horário quando houver."""
    d = venda.get("data_entrega_prevista")
    if not d:
        return None
    h = re.search(r"(\d{1,2})[:h](\d{2})?", venda.get("_horario") or "")
    hora, minuto = (int(h.group(1)), int(h.group(2) or 0)) if h else (9, 0)
    return datetime.fromisoformat(d).replace(hour=hora, minute=minuto, tzinfo=datas.TZ).isoformat()


_GENERICOS = {"fiat", "renault", "peugeot", "chevrolet", "volkswagen", "ford", "honda", "toyota", "hyundai", "nissan",
              "jeep", "citroen", "mitsubishi", "byd", "yamaha", "hatch", "sedan", "flex", "manual", "automatico",
              "griffe", "allure", "style", "exclusive", "ultra", "zen", "hybrid", "hibrido"}


def _por_modelo(v: dict, cards: list[dict], listas: dict, vendedor: str | None) -> dict | None:
    """Cartão sem placa no nome: casa pelo modelo (+ ano), preferindo o que tem o vendedor ou já está em
    Vendidos. Só devolve se sobrar exatamente um."""
    toks = {t for t in re.split(r"[^a-z0-9]+", _ascii(f"{v.get('modelo')} {v.get('versao')}"))
            if len(t) >= 3 and t not in _GENERICOS and not t.isdigit()}
    if not toks:
        return None
    cands = [cd for cd in cards if not _placa(cd["name"]) and toks & set(re.split(r"[^a-z0-9]+", _ascii(cd["name"])))]
    if v.get("ano"):
        com_ano = [cd for cd in cands if str(v["ano"]) in cd["name"]]
        cands = com_ano or cands
    for filtro in (lambda cd: vendedor and _ascii(vendedor) in _ascii(cd["name"]),
                   lambda cd: listas.get(cd["idList"]) == VENDIDOS):
        if len(cands) > 1:
            cands = [cd for cd in cands if filtro(cd)] or cands
    return cands[0] if len(cands) == 1 else None


_MARCA_DO_MODELO = {
    "kicks": "Nissan", "sentra": "Nissan", "versa": "Nissan", "onix": "Chevrolet", "cruze": "Chevrolet",
    "tracker": "Chevrolet", "fit": "Honda", "city": "Honda", "civic": "Honda", "hr-v": "Honda", "hrv": "Honda",
    "wr-v": "Honda", "wrv": "Honda", "jimny": "Suzuki", "xmax": "Yamaha", "mt-03": "Yamaha", "mt03": "Yamaha",
    "nmax": "Yamaha", "fastback": "Fiat", "pulse": "Fiat", "toro": "Fiat", "argo": "Fiat", "cronos": "Fiat",
    "palio": "Fiat", "mobi": "Fiat", "strada": "Fiat", "kwid": "Renault", "duster": "Renault", "2008": "Peugeot",
    "208": "Peugeot", "c3": "Citroen", "creta": "Hyundai", "hb20": "Hyundai", "hb20s": "Hyundai", "corolla": "Toyota",
    "yaris": "Toyota", "compass": "Jeep", "renegade": "Jeep", "commander": "Jeep", "outlander": "Mitsubishi",
    "pajero": "Mitsubishi", "nivus": "Volkswagen", "polo": "Volkswagen", "jetta": "Volkswagen", "gol": "Volkswagen",
    "countryman": "Mini", "dolphin": "BYD", "seal": "BYD", "king": "BYD", "ka": "Ford", "ecosport": "Ford",
}
_MARCAS = {"vw": "Volkswagen", "gwm": "GWM", "mit": "Mitsubishi", "chevy": "Chevrolet", "gm": "Chevrolet", "fiat": "Fiat", "renault": "Renault", "peugeot": "Peugeot", "chevrolet": "Chevrolet", "honda": "Honda",
           "toyota": "Toyota", "hyundai": "Hyundai", "nissan": "Nissan", "jeep": "Jeep", "citroen": "Citroen",
           "mitsubishi": "Mitsubishi", "byd": "BYD", "yamaha": "Yamaha", "volkswagen": "Volkswagen", "ford": "Ford",
           "mini": "Mini", "suzuki": "Suzuki", "kia": "Kia", "bmw": "BMW"}


def nome_cartao(v: dict, vendedor: str | None) -> str:
    """Padrão do quadro: 'Fiat Fastback 2026 (TTD-9E46) - Carlos'."""
    modelo, versao = (v.get("modelo") or "").strip(), (v.get("versao") or "").strip()
    marca = _MARCAS.get(_ascii(modelo).split()[0] if modelo else "")
    if marca and _ascii(modelo) in _MARCAS and versao:  # resumo com 'Modelo: FIAT / Versão: Fastback'
        modelo = versao
        if _ascii(modelo).split()[0] == _ascii(v.get("modelo") or "").strip():  # 'BYD / BYD DOLPHIN' → 'DOLPHIN'
            modelo = " ".join(modelo.split()[1:]) or modelo
    elif marca:
        modelo = " ".join(modelo.split()[1:]) or versao
    # tira o ano do texto do modelo, mas não o número que é o modelo (Peugeot 2008, 3008)
    anos = re.findall(r"\b(?:19|20)\d{2}\b", modelo)
    tirar = str(v["ano"]) if v.get("ano") else (anos[-1] if len(anos) > 1 or (anos and not re.search(r"(?i)peugeot", modelo)) else None)
    ano_nome = v.get("ano") or tirar
    if tirar:
        modelo = re.sub(rf"\b{tirar}\b", "", modelo, count=1)
    modelo = re.sub(r"\s+", " ", modelo).strip()
    primeira = _ascii(modelo).split()[0] if modelo else ""
    marca = marca or _MARCA_DO_MODELO.get(primeira)
    nome_modelo = " ".join(w.upper() if any(ch.isdigit() for ch in w) or _ascii(w) in {"byd", "gti", "xei"}
                           else w.capitalize() for w in modelo.split())
    placa = (v.get("placa") or "").replace("-", "").upper()
    nome = " ".join(x for x in (marca, nome_modelo, str(ano_nome or "")) if x)
    if len(placa) == 7:
        nome += f" ({placa[:3]}-{placa[3:]})"
    return f"{nome} - {vendedor}" if vendedor else nome


def plano(c: httpx.Client, so_vendas: set[str] | None = None) -> list[dict]:
    """O que precisa mudar no quadro (sem aplicar). so_vendas: só as que o dono acabou de mudar."""
    from .sheets import DESDE
    listas = {l["id"]: _ascii(l["name"]).strip() for l in c.get(f"/boards/{settings.trello_board}/lists").json()}
    por_nome = {v: k for k, v in listas.items()}
    cards = c.get(f"/boards/{settings.trello_board}/cards", params={"fields": "name,idList,due"}).json()
    por_placa = {}
    for card in cards:
        p = _placa(card["name"])
        if p:
            por_placa.setdefault(p, card)
    nomes = {v["id"]: v["nome"] for v in db.select("vendedores", {"select": "id,nome"})}
    horarios = {e["venda_id"]: e.get("horario") for e in db.select_all(
        "entregas", {"select": "venda_id,horario", "venda_id": "not.is.null", "removido": "eq.false"})}
    vendas = db.select_all("vendas", {"select": "*", "removido": "eq.false", "origem": "in.(grupo,planilha)",
                                      "status_venda": "in.(completa,aguardando_resumo,reservado,desistiu)"})
    acoes = []
    # venda que caiu não devolve ao estoque o carro que foi vendido de novo (ex.: reserva antiga do mesmo carro)
    vivas = [v for v in vendas if v["status_venda"] != "desistiu" and not v.get("revenda")]
    ocupados = {v["trello_card_id"] for v in vivas if v.get("trello_card_id")} | \
        {(v.get("placa") or "").replace("-", "").upper() for v in vivas if v.get("placa")}
    for v in vendas:
        if so_vendas is not None and v["id"] not in so_vendas:
            continue
        if v.get("revenda") or (v.get("data_venda") or (v.get("reservado_em") or "")[:10] or v["created_at"][:10]) < DESDE:
            continue
        card = next((cd for cd in cards if cd["id"] == v.get("trello_card_id")), None) or por_placa.get(
            (v.get("placa") or "").replace("-", "").upper()) or _por_modelo(v, cards, listas,
                                                                           nomes.get(v.get("vendedor_id")))
        if not card and not v.get("placa"):  # sem placa não dá pra saber qual carro: pergunta, não inventa cartão
            if v["status_venda"] != "desistiu" and not v.get("cartao_aviso_em"):
                acoes.append({"venda": v, "acao": "perguntar", "para": None})
            continue
        if not card:
            if v["status_venda"] != "desistiu" and por_nome.get(VENDIDOS):
                destino = FINALIZADO if v.get("status_entrega") == "entregue" else VENDIDOS
                novo = {"idList": por_nome.get(destino) or por_nome[VENDIDOS],
                        "name": nome_cartao(v, nomes.get(v.get("vendedor_id")))}
                due = _due({**v, "_horario": horarios.get(v["id"])}) if destino == VENDIDOS else None
                if due:
                    novo["due"] = due
                acoes.append({"venda": v, "acao": "criar", "criar": novo, "para": destino})
            continue
        lista = listas.get(card["idList"], "")
        if lista == FINALIZADO and v["status_venda"] != "desistiu" and v.get("status_entrega") != "entregue":
            acoes.append({"venda": v, "card": card, "de": lista, "mudar": {}, "para": lista, "entregue_no_trello": True})
            continue  # dono finalizou o cartão no Trello → a venda é dada como entregue
        destino = None
        if v["status_venda"] == "desistiu":
            if card["id"] in ocupados or _placa(card["name"]) in ocupados:
                continue
            destino = ESTOQUE if lista == VENDIDOS else None
        elif v.get("status_entrega") == "entregue":
            if lista == VENDIDOS and v.get("finalizado_pelo_agente_em"):
                # o agente já tinha finalizado e alguém tirou de lá: não foi entregue, reabre a venda
                acoes.append({"venda": v, "card": card, "de": lista, "mudar": {}, "para": lista, "reabrir": True})
                continue
            destino = FINALIZADO if lista in ANTES_DA_VENDA | {VENDIDOS} else None
        else:
            destino = VENDIDOS if lista in ANTES_DA_VENDA else None
        mudar = {}
        if destino and por_nome.get(destino):
            mudar["idList"] = por_nome[destino]
        vend = nomes.get(v.get("vendedor_id"))
        if vend and v["status_venda"] != "desistiu" and _ascii(vend) not in _ascii(card["name"]):
            base, _, fim = card["name"].rstrip().rpartition(" - ")
            outro = base and _ascii(fim) in {_ascii(n) for n in nomes.values()}  # trocou o vendedor: substitui
            mudar["name"] = f"{base if outro else card['name'].rstrip()} - {vend}"
        ativa = v["status_venda"] != "desistiu" and v.get("status_entrega") != "entregue"
        if ativa and listas.get(mudar.get("idList", card["idList"])) != FINALIZADO:
            due = _due({**v, "_horario": horarios.get(v["id"])})
            atual = card.get("due")
            if due and (not atual or datetime.fromisoformat(atual.replace("Z", "+00:00")) != datetime.fromisoformat(due)):
                mudar["due"] = due
        if mudar or v.get("trello_card_id") != card["id"]:
            acoes.append({"venda": v, "card": card, "de": lista, "mudar": mudar,
                          "para": listas.get(mudar.get("idList"), lista)})
    return acoes


def sincronizar(aplicar: bool = True, so_vendas: set[str] | None = None) -> list[dict]:
    if not configurado():
        return []
    with _cliente() as c:
        acoes = plano(c, so_vendas)
        if aplicar:
            for a in acoes:
                if a.get("acao") == "perguntar":
                    _perguntar_cartao(a["venda"], {x["id"]: x["nome"] for x in db.select("vendedores", {"select": "id,nome"})})
                    continue
                if a.get("acao") == "criar":
                    r = c.post("/cards", params=a["criar"])
                    r.raise_for_status()
                    card = r.json()
                    db.update("vendas", {"trello_card_id": card["id"]}, {"id": f"eq.{a['venda']['id']}"})
                    continue
                if a.get("reabrir"):
                    db.update("vendas", {"status_entrega": "pendente", "data_entrega_real": None,
                                         "finalizado_pelo_agente_em": None}, {"id": f"eq.{a['venda']['id']}"})
                    db.update("entregas", {"status": "agendada", "entregue_em": None},
                              {"venda_id": f"eq.{a['venda']['id']}", "status": "eq.entregue"})
                    continue
                if a.get("entregue_no_trello"):  # alguém finalizou à mão: se tirar de lá depois, reabre também
                    db.update("vendas", {"status_entrega": "entregue",
                                         "data_entrega_real": a["venda"].get("data_entrega_real") or datas.hoje_iso(),
                                         "finalizado_pelo_agente_em": datas.agora().isoformat()},
                              {"id": f"eq.{a['venda']['id']}"})
                    db.update("entregas", {"status": "entregue", "entregue_em": datas.agora().isoformat()},
                              {"venda_id": f"eq.{a['venda']['id']}", "status": "eq.agendada"})
                if a.get("mudar"):
                    c.put(f"/cards/{a['card']['id']}", params=a["mudar"]).raise_for_status()
                    if a["para"] == FINALIZADO:
                        db.update("vendas", {"finalizado_pelo_agente_em": datas.agora().isoformat()},
                                  {"id": f"eq.{a['venda']['id']}"})
                if a["venda"].get("trello_card_id") != a["card"]["id"]:
                    db.update("vendas", {"trello_card_id": a["card"]["id"]}, {"id": f"eq.{a['venda']['id']}"})
            sincronizar_checklists(c, so_vendas)
    return acoes


def descrever(acoes: list[dict]) -> list[str]:
    """O que foi feito no quadro, em uma frase por cartão."""
    out = []
    for a in acoes:
        nome = (a.get("card") or a.get("criar") or {}).get("name", "")
        if a.get("acao") == "criar":
            out.append(f"criei o cartão {nome} em {a['para']}")
        elif a.get("acao") == "perguntar":
            out.append("não achei o cartão desse carro, me manda a placa")
        elif a.get("entregue_no_trello"):
            out.append(f"{nome} está no {FINALIZADO}, então a venda ficou como entregue")
        elif a.get("mudar"):
            m = a["mudar"]
            feito = [x for x in (f"movi para {a['para']}" if "idList" in m else "", "mudei o nome" if "name" in m else "",
                                 "mudei o prazo" if "due" in m else "") if x]
            out.append(f"{m.get('name') or nome}: {', '.join(feito)}")
    return out


def _perguntar_cartao(v: dict, nomes: dict) -> None:
    from . import evolution
    from .config import settings
    carro = " ".join(str(x) for x in (v.get("modelo"), v.get("versao"), v.get("ano")) if x) or "carro"
    try:
        evolution.enviar_texto(settings.meu_numero,
                               f"🚗 Não achei no Trello o carro da venda *{carro}* ({nomes.get(v.get('vendedor_id'), 'sem vendedor')}). "
                               f"Me manda a placa (ex.: 'a placa da {carro} é ABC-1D23') que eu ligo ao cartão certo.")
    except Exception:
        log.exception("falha perguntando o cartão da venda")
        return
    db.update("vendas", {"cartao_aviso_em": datas.agora().isoformat()}, {"id": f"eq.{v['id']}"})


def itens_preparacao(obs: str | None) -> list[str]:
    """'Revisar, martelinho na lateral, polir e higienizar' → ['Revisar', 'Martelinho na lateral', 'Polir', 'Higienizar']."""
    partes = re.split(r"[,;\n]|\s+e\s+(?!(?:o|a|os|as)\s)|\.\s", (obs or "").replace("*", ""))
    itens = []
    for p in partes:
        p = p.strip(" .-")
        if len(p) >= 3 and p.lower() not in [i.lower() for i in itens]:
            itens.append(p[0].upper() + p[1:])
    return itens


def sincronizar_checklists(c: httpx.Client, so_vendas: set[str] | None = None) -> int:
    """O 'o que fazer' de cada entrega aberta vira o checklist 'Preparação para entrega' no cartão do carro.
    Item novo na lista do grupo é acrescentado; o que a equipe já marcou no Trello fica."""
    entregas = db.select_all("entregas", {"select": "id,venda_id,observacao,trello_checklist_id,checklist_itens",
                                          "status": "eq.agendada", "removido": "eq.false", "venda_id": "not.is.null"})
    cards = {v["id"]: v.get("trello_card_id") for v in db.select_all(
        "vendas", {"select": "id,trello_card_id", "trello_card_id": "not.is.null"})}
    n = 0
    for e in entregas:
        card = cards.get(e["venda_id"])
        itens = itens_preparacao(e.get("observacao"))
        if not card or not itens or (so_vendas is not None and e["venda_id"] not in so_vendas):
            continue
        ja = e.get("checklist_itens") or []
        novos = [i for i in itens if i not in ja]
        if not novos:
            continue
        chk = e.get("trello_checklist_id")
        if not chk:
            chk = c.post(f"/cards/{card}/checklists", params={"name": "Preparação para entrega"}).json()["id"]
        for item in novos:
            c.post(f"/checklists/{chk}/checkItems", params={"name": item}).raise_for_status()
        db.update("entregas", {"trello_checklist_id": chk, "checklist_itens": ja + novos}, {"id": f"eq.{e['id']}"})
        n += 1
    return n


# ===== usado pela preparação =====
def cartoes(c: httpx.Client) -> tuple[list[dict], dict]:
    cards = c.get(f"/boards/{settings.trello_board}/cards", params={"fields": "name,idList"}).json()
    listas = {l["id"]: _ascii(l["name"]).strip() for l in c.get(f"/boards/{settings.trello_board}/lists").json()}
    return cards, listas


def achar_cartao(texto: str | None, cards: list[dict], listas: dict, todas: bool = False) -> dict | None:
    """'208 azul', 'Civic 2014', 'RJR-0E26' → cartão do carro (fora do FINALIZADO, salvo todas=True).
    Só devolve se for único."""
    if not texto:
        return None
    vivos = cards if todas else [cd for cd in cards if listas.get(cd["idList"]) != FINALIZADO]
    p = _placa(texto)
    if p:
        achados = [cd for cd in vivos if _placa(cd["name"]) == p]
        if len(achados) == 1:
            return achados[0]
    a = _ascii(texto)
    toks = [t for t in re.split(r"[^a-z0-9]+", a)  # "c3", "x1": curtos com número também são modelo
            if (len(t) >= 3 or any(ch.isdigit() for ch in t)) and t not in _GENERICOS]
    ano = re.search(r"\b(19|20)\d{2}\b", texto)
    modelo = [t for t in toks if not re.fullmatch(r"(19|20)\d{2}", t)]
    if not modelo:
        return None
    cands = [cd for cd in vivos if all(re.search(r"\b" + re.escape(t) + r"\b", _ascii(cd["name"])) for t in modelo[:1])]
    if ano:
        cands = [cd for cd in cands if ano.group() in cd["name"]] or cands
    if len(cands) > 1:  # palavras extras ("azul", "branco", versão) desempatam
        melhor = max(sum(1 for t in modelo if t in _ascii(cd["name"])) for cd in cands)
        cands = [cd for cd in cands if sum(1 for t in modelo if t in _ascii(cd["name"])) == melhor]
    return cands[0] if len(cands) == 1 else None


def item_checklist(c: httpx.Client, card_id: str, texto: str, nome: str = "Preparação") -> str:
    lists = c.get(f"/cards/{card_id}/checklists").json()
    chk = next((x for x in lists if x["name"] == nome), None)
    chk_id = chk["id"] if chk else c.post(f"/cards/{card_id}/checklists", params={"name": nome}).json()["id"]
    return c.post(f"/checklists/{chk_id}/checkItems", params={"name": texto}).json()["id"]


def concluir_item(c: httpx.Client, card_id: str, item_id: str) -> None:
    c.put(f"/cards/{card_id}/checkItem/{item_id}", params={"state": "complete"}).raise_for_status()


def comentar(c: httpx.Client, card_id: str, texto: str) -> None:
    c.post(f"/cards/{card_id}/actions/comments", params={"text": texto}).raise_for_status()


def remover_item(c: httpx.Client, card_id: str, item_id: str) -> None:
    c.delete(f"/cards/{card_id}/checkItem/{item_id}").raise_for_status()


def renomear_item(c: httpx.Client, card_id: str, item_id: str, texto: str) -> None:
    c.put(f"/cards/{card_id}/checkItem/{item_id}", params={"name": texto}).raise_for_status()
