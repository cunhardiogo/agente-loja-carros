"""Desempenho por vendedor e por SDR num período (aba "Equipe" do painel e perguntas ao agente).
A visita conta na data em que foi marcada; a venda, no dia da venda. O que a equipe não informou sai como
"sem resultado" e fica fora das taxas, em vez de virar falta."""
from collections import Counter

from . import datas, db
from .leads import _ascii

VEIO = ("compareceu", "negociando", "reservado", "vendido")
_SEM_RESULTADO = ("aguardando_retorno", "retorno", "confirmado", "remarcado")


def valor(v: dict) -> float:
    return v.get("valor_total") or v.get("valor_venda") or 0


def abaixo_da_tabela(v: dict) -> float | None:
    """Tabela menos o vendido (negativo = vendeu acima). Sem tabela, vale o desconto escrito no resumo."""
    from .vendas_grupo import _valor
    if v.get("tabela_preco") and valor(v):
        return v["tabela_preco"] - valor(v)
    d = v.get("desconto")
    return d if isinstance(d, (int, float)) or d is None else _valor(str(d))


def dia_da_visita(l: dict) -> str | None:
    """Dia remarcado, dia da ficha ou, sem data nenhuma, o dia em que a ficha chegou."""
    from .metricas import _dia
    return (l.get("nova_data") if l["status"] == "remarcado" else None) or l.get("data_agendada") or _dia(l.get("recebido_em"))


def _visitas(leads: list[dict], hoje: str) -> dict:
    """Situação das visitas: quem veio, quem faltou e o que já passou da data sem ninguém dizer."""
    passadas = [l for l in leads if (dia_da_visita(l) or "9999") < hoje]
    veio = sum(l["status"] in VEIO for l in leads)
    faltou = sum(l["status"] == "nao_veio" for l in leads)
    compraram = sum(l["status"] == "vendido" for l in leads)
    sem = sum(l["status"] in _SEM_RESULTADO for l in passadas)
    confiavel = veio + faltou >= sem  # com a maioria sem resposta, 1 de 21 viraria "100%"
    return {"agendamentos": len(leads), "vieram": veio, "nao_vieram": faltou,
            "cancelados": sum(l["status"] == "cancelado" for l in leads), "compraram": compraram,
            "sem_resultado": sem,
            "comparecimento_pct": _pct(veio, veio + faltou) if confiavel else None,
            "conversao_pct": _pct(compraram, veio) if confiavel else None}


def _pct(a, b) -> float | None:
    return round(100 * a / b, 1) if b else None


def _vendas(vs: list[dict]) -> dict:
    com_valor = [v for v in vs if valor(v)]
    com_tabela = [v for v in com_valor if v.get("tabela_preco")]
    tabela = sum(v["tabela_preco"] for v in com_tabela)
    fat = sum(valor(v) for v in com_valor)
    return {"vendas": len(vs), "faturamento": round(fat), "ticket_medio": round(fat / len(com_valor)) if com_valor else None,
            "vendas_sem_valor": len(vs) - len(com_valor),
            "desconto": round(sum(abaixo_da_tabela(v) for v in com_tabela)),
            "desconto_pct": _pct(sum(abaixo_da_tabela(v) for v in com_tabela), tabela)}


def calcular(ini: str, fim: str) -> dict:
    from . import metricas as m
    hoje = datas.hoje_iso()
    equipe = db.select("vendedores", {"select": "id,nome,funcao,ativo"})
    nomes = {p["id"]: p["nome"] for p in equipe}
    todas = [v for v in m._vendas() if v["status_venda"] in ("completa", "aguardando_resumo") and not v.get("revenda")]
    vendas = [v for v in todas if m._no(v.get("data_venda"), ini, fim)]
    leads = db.select_all("leads", {"select": "*", "removido": "eq.false"})
    marcadas = [l for l in leads if l.get("tipo") == "visita" and m._no(dia_da_visita(l), ini, fim)]
    aval = m.avaliacoes(ini, fim)["por_vendedor"]

    vendedor_do_lead = lambda l: nomes.get(l.get("vendedor_id")) or (l.get("vendedor_nome") or "Sem vendedor").strip().title()
    vendedor_da_venda = lambda v: nomes.get(v.get("vendedor_id")) or "Sem vendedor"
    vistos = {vendedor_do_lead(l) for l in marcadas} | {vendedor_da_venda(v) for v in vendas}
    vendedores = []
    for nome in sorted({p["nome"] for p in equipe if p["funcao"] == "vendedor" and p.get("ativo")} | vistos):
        vendedores.append({"nome": nome, **_vendas([v for v in vendas if vendedor_da_venda(v) == nome]),
                           **_visitas([l for l in marcadas if vendedor_do_lead(l) == nome], hoje),
                           "avaliacoes": aval.get(nome, {}).get("avaliacoes", 0)})
    vendedores.sort(key=lambda p: (-p["vendas"], -p["faturamento"], -p["agendamentos"]))

    # SDR: o que ela declarou no relatório do dia ao lado do que dá pra conferir no grupo
    rel = db.select_all("sdr_produtividade", {"select": "*", "data": f"gte.{ini}", "and": f"(data.lte.{fim})"})
    sdr_do_lead = {l["id"]: _ascii(l.get("sdr")).strip() for l in leads}
    nomes_sdr = {_ascii(p["nome"]): p["nome"] for p in equipe if p["funcao"] == "sdr" and p.get("ativo")}
    for n in [r["sdr"] for r in rel] + [l["sdr"].strip() for l in marcadas if l.get("sdr")]:
        nomes_sdr.setdefault(_ascii(n), n)
    sdrs = []
    for chave, nome in nomes_sdr.items():
        meus = [r for r in rel if _ascii(r["sdr"]) == chave]
        soma = lambda c: sum(r.get(c) or 0 for r in meus)
        s = {"nome": nome, "relatorios": len(meus), "leads": soma("leads"),
             "declarou": {c: soma(c) for c in ("agendamentos", "visitas", "negociacao", "vendas")},
             "agendamento_pct": _pct(soma("agendamentos"), soma("leads")),
             "fichas": sum(1 for l in leads if sdr_do_lead[l["id"]] == chave and m._no(l.get("recebido_em"), ini, fim)),
             "grupo": _visitas([l for l in marcadas if sdr_do_lead[l["id"]] == chave], hoje),
             "vendas_confirmadas": sum(1 for v in vendas if v.get("lead_id") and sdr_do_lead.get(v["lead_id"]) == chave)}
        sdrs.append(s)
    sdrs.sort(key=lambda s: (-s["vendas_confirmadas"], -s["declarou"]["agendamentos"], s["nome"]))

    cobrar = sorted((l for l in marcadas if l["status"] in _SEM_RESULTADO and dia_da_visita(l) < hoje), key=dia_da_visita)
    return {
        "loja": {**_vendas(vendas), **_visitas(marcadas, hoje),
                 "vendas_de_agendamento": sum(1 for v in vendas if v.get("lead_id"))},
        "vendedores": vendedores, "sdrs": sdrs,
        "canais": {"vendas": dict(Counter(m.canal(v.get("portal_venda")) for v in vendas).most_common()),
                   "agendamentos": dict(Counter(m.canal(l.get("canal")) for l in marcadas).most_common())},
        "sem_resultado": [{"dia": dia_da_visita(l), "cliente": l.get("cliente_nome"), "carro": l.get("veiculo"),
                           "vendedor": vendedor_do_lead(l), "sdr": nomes_sdr.get(sdr_do_lead[l["id"]], l.get("sdr"))}
                          for l in cobrar],
    }
