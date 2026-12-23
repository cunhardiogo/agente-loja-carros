"""Conferência das vendas e entregas registradas com o quadro do Trello: lista só o que está diferente. Não altera nada."""
import re

from . import datas, db, trello
from .vendas_grupo import _carro

MAX_POR_SECAO = 12


def _placa(p: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (p or "").upper())


def _parecida(a: str, b: str) -> bool:
    """Placas que diferem em uma letra ou número: erro de digitação."""
    return len(a) == len(b) == 7 and sum(x != y for x, y in zip(a, b)) == 1


def _dia(iso: str | None) -> str:
    return f"{iso[8:10]}/{iso[5:7]}" if iso else "sem data"


def _diferencas_do_plano(acoes: list[dict], cards: list[dict], nomes: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    por = lambda secao, texto: out.setdefault(secao, []).append(texto)
    for a in acoes:
        v = a["venda"]
        quem = f"{_carro(v)} · {nomes.get(v.get('vendedor_id'), 'sem vendedor')}"
        if a.get("acao") == "perguntar":
            por("Venda sem placa, não achei o cartão", quem)
        elif a.get("acao") == "criar":
            quase = next((c["name"] for c in cards if _parecida(_placa(v.get("placa")), trello._placa(c["name"]) or "")), None)
            if quase:
                por("Placa diferente", f"{quem} — no Trello: {quase}")
            else:
                por("Venda sem cartão no Trello", quem)
        elif a.get("reabrir"):
            por("Entrega em dúvida", f"{quem} — consta entregue, mas o cartão está em Vendidos")
        elif a.get("entregue_no_trello"):
            por("Entrega em dúvida", f"{quem} — o cartão está em FINALIZADO, mas a entrega não foi registrada")
        else:
            m = a.get("mudar") or {}
            if "idList" in m:
                por("Cartão na lista errada", f"{quem} — está em \"{a['de']}\", deveria estar em \"{a['para']}\"")
            if "name" in m:
                por("Vendedor diferente", f"{a['card']['name']} — na venda: {nomes.get(v.get('vendedor_id'))}")
            if "due" in m:
                por("Data de entrega diferente", f"{quem} — na lista do grupo: {_dia(v.get('data_entrega_prevista'))}")
    return out


def _diferencas_dos_cartoes(vendas: list[dict], cards: list[dict], listas: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    por_placa: dict[str, list[dict]] = {}
    for c in cards:
        if trello._placa(c["name"]):
            por_placa.setdefault(trello._placa(c["name"]), []).append(c)
    for iguais in por_placa.values():
        if len(iguais) > 1:
            out.setdefault("Cartão repetido", []).append(" / ".join(f"{c['name']} ({listas.get(c['idList'])})" for c in iguais))
    ligados = set()
    for v in vendas:
        achados = [c for c in cards if c["id"] == v.get("trello_card_id")] or por_placa.get(_placa(v.get("placa")), [])
        ligados |= {c["id"] for c in achados}
        for c in achados:
            anos = re.findall(r"\b(?:19|20)\d{2}\b", c["name"].split("(")[0])
            if v.get("ano") and anos and str(v["ano"]) not in anos:
                out.setdefault("Ano diferente", []).append(f"{c['name']} — na venda: {v['ano']}")
            if v.get("revenda") and listas.get(c["idList"]) == trello.ESTOQUE:
                out.setdefault("Vendido para revenda e ainda no estoque", []).append(c["name"])
    sem_venda = [c["name"] for c in cards if listas.get(c["idList"]) == trello.VENDIDOS and c["id"] not in ligados]
    if sem_venda:
        out["Em Vendidos, sem venda registrada"] = sem_venda
    return out


def _entregas_incompletas(entregas: list[dict]) -> list[str]:
    linhas = []
    for e in entregas:
        falta = [nome for nome, ok in (("placa", e.get("placa") or e.get("venda_id")), ("dia", e.get("data_entrega")),
                                       ("horário", e.get("horario"))) if not ok]
        if falta:
            linhas.append(f"{e.get('veiculo') or 'carro'} · {e.get('vendedor_nome') or 'sem vendedor'} — falta {', '.join(falta)}")
    return linhas


def diferencas() -> dict[str, list[str]]:
    from .sheets import DESDE
    if not trello.configurado():
        raise RuntimeError("Trello não configurado")
    with trello._cliente() as c:
        acoes = trello.plano(c)
        cards, listas = trello.cartoes(c)
    nomes = {v["id"]: v["nome"] for v in db.select("vendedores", {"select": "id,nome"})}
    vendas = [v for v in db.select_all("vendas", {
        "select": "id,modelo,versao,ano,placa,revenda,trello_card_id,data_venda,reservado_em,created_at",
        "removido": "eq.false", "status_venda": "in.(completa,aguardando_resumo,reservado)"})
        if (v.get("data_venda") or (v.get("reservado_em") or "")[:10] or v["created_at"][:10]) >= DESDE]
    entregas = db.select_all("entregas", {"select": "veiculo,placa,data_entrega,horario,vendedor_nome,venda_id",
                                          "origem": "eq.grupo", "status": "eq.agendada", "removido": "eq.false"})
    out = _diferencas_do_plano(acoes, cards, nomes)
    out.update(_diferencas_dos_cartoes(vendas, cards, listas))
    incompletas = _entregas_incompletas(entregas)
    if incompletas:
        out["Entrega com dado faltando"] = incompletas
    return out


def texto() -> str:
    difs = diferencas()
    hoje = f"{datas.agora():%d/%m}"
    if not difs:
        return f"✅ *Conferência {hoje}:* vendas, entregas e Trello estão batendo."
    total = sum(len(v) for v in difs.values())
    partes = [f"🔎 *Conferência {hoje}* — {total} ponto(s) para ver"]
    for secao, linhas in difs.items():
        resto = len(linhas) - MAX_POR_SECAO
        partes.append(f"*{secao}* ({len(linhas)})\n" + "\n".join(f"• {x}" for x in linhas[:MAX_POR_SECAO])
                      + (f"\n… e mais {resto}" if resto > 0 else ""))
    return "\n\n".join(partes) + "\n\nNão alterei nada no Trello."
