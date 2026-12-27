"""Plano de ganhos dos vendedores: comissão, bônus, pontos de comportamento e prêmio do trimestre.
O agente só aponta a falha com a prova; ela só tira ponto depois que o dono confirma no painel."""
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from . import datas, db
from .desempenho import VEIO, dia_da_visita
from .leads import _dt, _iso
from .vendas_grupo import _valor

INICIO = "2027-01-01"   # antes disso nada vale ponto: a equipe ainda não tinha sido avisada
OFICIAL = "2027-02"     # até aqui os pontos aparecem, mas não cortam o bônus (mês de teste)
COMISSAO_TABELA, COMISSAO_DESCONTO, PARTE_ACIMA = 1000, 700, 0.5
NIVEIS = ((8, "Bronze", 0), (10, "Prata", 900), (12, "Ouro", 1400), (15, "Diamante", 2400))  # carros, nome, bônus total
PREMIO_TRIMESTRE = 1500 + 800
MIN_CLIENTES, MIN_ENTREGAS, MIN_PONTOS = 60, 24, 80
RESUMO_MIN = 30
PONTOS = {"leve": 3, "media": 10, "grave": 35, "gravissima": 100}
TIPOS = {
    "lista": ("leve", "Não postou a lista até 9h30"), "carros": ("leve", "Não postou os carros até 10h"),
    "aviso": ("leve", "Não avisou se o cliente veio"), "autocerto": ("leve", "Não finalizou no AutoCerto"),
    "resumo": ("leve", "Resumo de venda atrasado"), "sem_gerente": ("leve", "Liberou o cliente sem chamar gerente ou sócio"),
    "atraso": ("media", "Chegou depois das 9h20"), "debito": ("media", "Esqueceu débito"),
    "checklist": ("media", "Recebeu troca sem checklist"),
    "desconto": ("grave", "Desconto sem aprovação"), "destratar": ("grave", "Destratou cliente"),
    "conta_pessoal": ("gravissima", "Recebeu na conta pessoal"), "mentir": ("gravissima", "Mentiu sobre venda"),
    "desviar": ("gravissima", "Desviou cliente"),
}
_DESFECHO = {*VEIO, "nao_veio", "cancelado", "remarcado"}


def _br(n: float) -> str:
    return f"R$ {n:,.0f}".replace(",", ".")


def _dm(d: str) -> str:
    return f"{d[8:10]}/{d[5:7]}"


# ===== contas =====
def preco(v: dict) -> float | None:
    return v.get("valor_venda") or v.get("valor_total")


def abaixo(v: dict) -> float:
    """Quanto saiu abaixo da tabela; o desconto escrito vale quando o preço está igual ou falta."""
    d = v.get("desconto")
    escrito = (d if isinstance(d, (int, float)) else _valor(str(d))) if d is not None else None
    dif = v["tabela_preco"] - preco(v) if v.get("tabela_preco") and preco(v) else 0
    return max(dif, escrito or 0, 0)


def comissao(v: dict) -> float | None:
    """None = falta tabela ou valor no resumo."""
    if abaixo(v):
        return COMISSAO_DESCONTO
    if not (v.get("tabela_preco") and preco(v)):
        return None
    acima = _valor(v.get("over_valor")) or preco(v) - v["tabela_preco"]
    return COMISSAO_TABELA + acima * PARTE_ACIMA


def nivel(entregues: int) -> dict:
    atual = next((n for n in reversed(NIVEIS) if entregues >= n[0]), None)
    prox = next((n for n in NIVEIS if entregues < n[0]), None)
    return {"nivel": atual[1] if atual else None, "bonus_cheio": atual[2] if atual else 0,
            "proximo": prox[1] if prox else None, "faltam": prox[0] - entregues if prox else 0}


def _semana(dia: str) -> str:
    d = date.fromisoformat(dia)
    return (d - timedelta(days=d.weekday())).isoformat()


def _gravidades(falhas: list[dict]) -> list[str]:
    """Dois atrasos ou mais na mesma semana viram uma grave só, no lugar das médias."""
    out, atrasos = [], defaultdict(int)
    for f in falhas:
        if f["tipo"] == "atraso":
            atrasos[_semana(f["dia"])] += 1
        else:
            out.append(TIPOS[f["tipo"]][0])
    return out + ["grave" if n > 1 else "media" for n in atrasos.values()]


def pontos(falhas: list[dict]) -> int:
    return max(0, 100 - sum(PONTOS[g] for g in _gravidades(falhas)))


def fatia(pts: int) -> float:
    return 1 if pts >= 90 else 0.5 if pts >= 70 else 0


# ===== o que o agente percebe sozinho =====
def _prazo_resumo(aviso: datetime) -> datetime:
    """30 min; venda avisada com a loja fechada conta a partir das 9h do próximo dia de loja."""
    l = aviso.astimezone(datas.TZ)
    fecha = 15 if l.weekday() == 5 else 18
    if l.weekday() != 6 and 9 <= l.hour < fecha:
        return l + timedelta(minutes=RESUMO_MIN)
    dia = l if l.hour < 9 and l.weekday() != 6 else l + timedelta(days=1)
    if dia.weekday() == 6:
        dia += timedelta(days=1)
    return dia.replace(hour=9, minute=RESUMO_MIN, second=0, microsecond=0)


def _contesta_ate(dia: str) -> str:
    d = date.fromisoformat(dia) + timedelta(days=1)
    return (d + timedelta(days=1) if d.weekday() == 6 else d).isoformat()


def detectar(vendas: list[dict], leads: list[dict], eventos: list[dict], ini: str, fim: str) -> list[dict]:
    from .vendas_grupo import _carro
    hoje, agora = datas.hoje_iso(), datetime.now(timezone.utc)
    achados = []

    def por(chave, vend, tipo, dia, prova):
        if vend and ini <= dia <= fim:
            achados.append({"chave": chave, "vendedor_id": vend, "tipo": tipo, "dia": dia, "prova": prova})

    avisos = defaultdict(list)
    for e in eventos:
        if e.get("status") in _DESFECHO and e.get("em"):
            avisos[e["lead_id"]].append(_dt(e["em"]).astimezone(datas.TZ).date().isoformat())
    for l in leads:
        dia = dia_da_visita(l)
        # vendido e cancelado já têm outra prova; o que o dono marcou na Agenda não conta como aviso do vendedor
        if not dia or dia >= hoje or l["status"] in ("vendido", "cancelado") or any(a <= dia for a in avisos[l["id"]]):
            continue
        tarde = min(avisos[l["id"]], default=None)
        por(f"aviso:{l['id']}:{dia}", l.get("vendedor_id"), "aviso", dia,
            f"{l.get('cliente_nome') or 'Cliente'}, {l.get('veiculo') or 'carro não informado'}, visita em {_dm(dia)}: "
            + (f"só avisou em {_dm(tarde)}" if tarde else "ninguém respondeu a ficha no grupo"))
    for v in vendas:
        carro = _carro(v)
        if v.get("aviso_em"):
            aviso, prazo = _dt(v["aviso_em"]), _prazo_resumo(_dt(v["aviso_em"]))
            resumo = _dt(v["resumo_em"]) if v.get("resumo_em") else None
            if (resumo or agora) > prazo:
                f = lambda d: f"{d.astimezone(datas.TZ):%d/%m às %H:%M}"
                por(f"resumo:{v['id']}", v.get("vendedor_id"), "resumo", aviso.astimezone(datas.TZ).date().isoformat(),
                    f"{carro}: venda avisada {f(aviso)}, prazo {f(prazo)}, " + (f"resumo {f(resumo)}" if resumo else "ainda sem resumo"))
        if abaixo(v) and v.get("data_venda"):
            escrito = "" if v.get("desconto") else ", e o campo de desconto veio vazio"
            por(f"desconto:{v['id']}", v.get("vendedor_id"), "desconto", v["data_venda"],
                f"{carro}: {_br(abaixo(v))} abaixo da tabela{escrito}. Alguém aprovou?")
    return achados


# ===== dados =====
def _mes(mes: str | None) -> tuple[str, str, str]:
    a = date.fromisoformat(f"{mes or datas.hoje_iso()[:7]}-01")
    prox = (a + timedelta(days=32)).replace(day=1)
    return a.isoformat()[:7], a.isoformat(), (prox - timedelta(days=1)).isoformat()


def _trimestre(mes: str) -> tuple[str, str]:
    ano, m = int(mes[:4]), int(mes[5:7])
    q = (m - 1) // 3 * 3 + 1
    return f"{ano}-{q:02d}-01", _mes(f"{ano}-{q + 2:02d}")[2]


def _ler() -> dict:
    vendas = db.select_all("vendas", {"select": "*", "removido": "eq.false", "origem": "in.(grupo,planilha)"})
    return {"equipe": db.select("vendedores", {"select": "id,nome,funcao,ativo"}),
            "vendas": [v for v in vendas if v["status_venda"] in ("completa", "aguardando_resumo") and not v.get("revenda")],
            "leads": db.select_all("leads", {"select": "id,status,tipo,vendedor_id,data_agendada,nova_data,recebido_em,cliente_nome,veiculo",
                                             "removido": "eq.false", "tipo": "eq.visita"}),
            "eventos": db.select_all("lead_eventos", {"select": "lead_id,em,status"})}


def _entrega(v: dict) -> str:
    return (v.get("data_entrega_real") or "")[:10] if v.get("status_entrega") == "entregue" else ""


def calcular(mes: str | None = None) -> dict:
    mes, ini, fim = _mes(mes)
    qini, qfim = _trimestre(mes)
    d = _ler()
    # a semana das indicações pode começar no mês anterior ao do trimestre
    seg = date.fromisoformat(_semana(min(datas.hoje_iso(), fim))) - timedelta(days=7)
    desde = min(qini, seg.isoformat())
    gravadas = [f for f in db.select_all("falhas", {"select": "*", "dia": f"gte.{desde}"}) if f["dia"] <= qfim]
    valem = [f for f in gravadas if f["status"] == "confirmada" and f["dia"] >= INICIO]
    decididas = {f["chave"] for f in gravadas if f["status"] != "pendente"}
    achadas = [f for f in detectar(d["vendas"], d["leads"], d["eventos"], min(ini, seg.isoformat()), fim) if f["chave"] not in decididas]
    vistos = {f["chave"] for f in achadas}
    achadas += [f for f in gravadas if f["status"] == "pendente" and f["chave"] not in vistos]
    nomes = {p["id"]: p["nome"] for p in d["equipe"]}
    com_entrega = {v.get("vendedor_id") for v in d["vendas"] if ini <= _entrega(v) <= fim}
    ids = [p["id"] for p in d["equipe"] if (p["funcao"] == "vendedor" and p.get("ativo")) or p["id"] in com_entrega]
    corta = mes >= OFICIAL
    from .vendas_grupo import _carro

    vendedores, trimestre, sem_conta = [], [], []
    meses_q = [m for m in (_mes(qini[:7])[0], _mes(f"{qini[:5]}{int(qini[5:7]) + 1:02d}")[0], qfim[:7])
               if INICIO[:7] <= m <= datas.hoje_iso()[:7]]
    for i in ids:
        dele = [v for v in d["vendas"] if v.get("vendedor_id") == i]
        entregues = [v for v in dele if ini <= _entrega(v) <= fim]
        valores = [(v, comissao(v)) for v in entregues]
        sem_conta += [f"{_carro(v)} ({nomes[i]})" for v, c in valores if c is None]
        esperando = [comissao(v) or 0 for v in dele if v.get("status_entrega") != "entregue" and (v.get("data_venda") or "9") <= fim]
        falhas = [f for f in valem if f["vendedor_id"] == i]
        pts = pontos([f for f in falhas if f["dia"][:7] == mes]) if mes >= INICIO[:7] else None
        n = nivel(len(entregues))
        na_regra = n["bonus_cheio"] * (fatia(pts) if pts is not None else 1)
        vendedores.append({
            "id": i, "nome": nomes[i], "entregues": len(entregues), **n, "pontos": pts,
            "comissao": round(sum(c or 0 for _, c in valores)), "comissao_a_entregar": round(sum(esperando)), "a_entregar": len(esperando),
            "bonus_na_regra": na_regra, "bonus": na_regra if corta else n["bonus_cheio"],
            "carros": [{"carro": _carro(v), "dia": _entrega(v), "tabela": v.get("tabela_preco"), "valor": preco(v),
                        "comissao": None if c is None else round(c)} for v, c in valores]})
        vieram = [l for l in d["leads"] if l.get("vendedor_id") == i and l["status"] in VEIO and qini <= (dia_da_visita(l) or "") <= qfim]
        ent_q = sum(qini <= _entrega(v) <= qfim for v in dele)
        media = round(sum(pontos([f for f in falhas if f["dia"][:7] == m]) for m in meses_q) / len(meses_q)) if meses_q else None
        falta = ([f"{MIN_CLIENTES - len(vieram)} clientes"] if len(vieram) < MIN_CLIENTES else []) \
            + ([f"{MIN_ENTREGAS - ent_q} entregas"] if ent_q < MIN_ENTREGAS else []) \
            + (["pontos"] if media is None or media < MIN_PONTOS else [])
        # entregou mais do que o número de clientes registrados = registro incompleto, não 100% de conversão
        trimestre.append({"nome": nomes[i], "clientes": len(vieram), "entregues": ent_q, "pontos_media": media, "falta": falta,
                          "conversao_pct": round(100 * ent_q / len(vieram), 1) if vieram and ent_q <= len(vieram) else None})
    vendedores.sort(key=lambda p: (-p["entregues"], -p["comissao"], p["nome"]))
    trimestre.sort(key=lambda p: (-(p["conversao_pct"] or 0), p["nome"]))
    clientes, ent = sum(t["clientes"] for t in trimestre), sum(t["entregues"] for t in trimestre)

    def linha(f):
        g, txt = TIPOS[f["tipo"]]
        return {"id": f.get("id"), "chave": f["chave"], "vendedor": nomes.get(f["vendedor_id"], "?"), "tipo": f["tipo"], "falha": txt,
                "gravidade": g, "pontos": PONTOS[g], "dia": f["dia"], "prova": f.get("prova"), "status": f.get("status"),
                "vale": f["dia"] >= INICIO, "contesta_ate": _contesta_ate(f["dia"])}

    fecha = (seg + timedelta(days=6)).isoformat()
    na_semana = lambda f, i: f["vendedor_id"] == i and seg.isoformat() <= f["dia"] <= fecha
    indicacoes = []
    for p in vendedores:
        gs = _gravidades([f for f in valem if na_semana(f, p["id"])])
        indicacoes.append({"nome": p["nome"], "falhas": len(gs), "entra": all(g == "leve" for g in gs) and len(gs) <= 1,
                           "a_confirmar": sum(na_semana(f, p["id"]) and f["dia"] >= INICIO for f in achadas)})
    com, bon = sum(p["comissao"] for p in vendedores), sum(p["bonus"] for p in vendedores)
    carros = sum(p["entregues"] for p in vendedores)
    ordem = lambda f: (f["dia"], f["vendedor"])
    return {
        "mes": mes, "fase": "oficial" if corta else "teste" if mes >= INICIO[:7] else "antes", "vendedores": vendedores,
        "a_confirmar": sorted([linha(f) for f in achadas if ini <= f["dia"] <= fim], key=lambda f: (f["pontos"], *ordem(f)), reverse=True),
        "decididas": sorted([linha(f) for f in gravadas if ini <= f["dia"] <= fim and f["status"] != "pendente"], key=ordem, reverse=True),
        "indicacoes": {"inicio": seg.isoformat(), "fim": fecha, "vale": seg.isoformat() >= INICIO, "vendedores": indicacoes},
        "trimestre": {"inicio": qini, "fim": qfim, "vendedores": trimestre,
                      "media_pct": round(100 * ent / clientes, 1) if clientes and ent <= clientes else None},
        "custo": {"comissao": com, "bonus": bon, "retido": sum(p["bonus_cheio"] - p["bonus"] for p in vendedores),
                  "reserva_premio": round(PREMIO_TRIMESTRE / 3), "total": round(com + bon + PREMIO_TRIMESTRE / 3), "entregues": carros,
                  "por_carro": round((com + bon + PREMIO_TRIMESTRE / 3) / carros) if carros else None},
        "sem_conta": sem_conta, "tipos": [{"tipo": t, "texto": txt, "pontos": PONTOS[g]} for t, (g, txt) in TIPOS.items()]}


# ===== decisões do dono =====
def _gravar(f: dict, status: str) -> dict:
    db.upsert("falhas", [{**{k: f[k] for k in ("chave", "vendedor_id", "tipo", "dia", "prova")}, "status": status,
                          "decidido_em": _iso(datetime.now(timezone.utc))}], on_conflict="chave")
    return {"ok": True}


def decidir(chave: str, decisao: str) -> dict:
    """confirmar | cancelar | rever (volta para a fila; a lançada à mão é cancelada)."""
    status = {"confirmar": "confirmada", "cancelar": "cancelada", "rever": "pendente"}.get(decisao)
    if not status:
        return {"erro": "decisão inválida"}
    f = next(iter(db.select("falhas", {"select": "*", "chave": f"eq.{chave}", "limit": "1"})), None)
    if not f:
        d = _ler()
        f = next((x for x in detectar(d["vendas"], d["leads"], d["eventos"], INICIO, datas.hoje_iso()) if x["chave"] == chave), None)
    if not f:
        return {"erro": "essa falha não aparece mais; atualize a página"}
    if f["dia"] < INICIO:
        return {"erro": f"os pontos só valem a partir de {_dm(INICIO)}"}
    return _gravar(f, "cancelada" if decisao == "rever" and chave.startswith("manual:") else status)


def lancar(vendedor_id: str, tipo: str, dia: str, obs: str = "") -> dict:
    if tipo not in TIPOS:
        return {"erro": "escolha a falha"}
    try:
        dia = date.fromisoformat(dia).isoformat()
    except ValueError:
        return {"erro": "escolha o dia"}
    if not INICIO <= dia <= datas.hoje_iso():
        return {"erro": f"o dia precisa ser de {_dm(INICIO)}/{INICIO[:4]} até hoje"}
    if not db.select("vendedores", {"select": "id", "id": f"eq.{vendedor_id}", "limit": "1"}):
        return {"erro": "vendedor não encontrado"}
    return _gravar({"chave": f"manual:{uuid.uuid4()}", "vendedor_id": vendedor_id, "tipo": tipo, "dia": dia,
                    "prova": obs.strip()[:300] or "Lançada pelo gerente"}, "confirmada")
