"""Desempenho por vendedor e por SDR num período (aba "Equipe" do painel e perguntas ao agente).
A visita conta na data em que foi marcada; a venda, no dia da venda. O que a equipe não informou sai como
"sem resultado" e fica fora das taxas, em vez de virar falta."""
import re
from collections import Counter
from datetime import date, timedelta

from . import datas, db
from .leads import _ascii

VEIO = ("compareceu", "negociando", "reservado", "vendido")
_SEM_RESULTADO = ("aguardando_retorno", "retorno", "confirmado", "remarcado")


_CORES = {"branco", "branca", "preto", "preta", "prata", "cinza", "vermelho", "vermelha", "azul", "verde", "bege", "marrom"}


def nome_do_carro(txt: str | None) -> str:
    """'Grande Vitara 2012' e 'Grand Vitara' → 'Vitara'; 'BYD Dolphin GS' → 'Dolphin'. Junta o mesmo modelo escrito
    de jeitos diferentes; marca, ano e cor não entram."""
    from .vendas_grupo import _MARCAS
    ps = [p for p in re.split(r"[^a-z0-9]+", _ascii(txt).replace("hr-v", "hrv").replace("cr-v", "crv")) if p]
    ps = [p for p in ps if not re.fullmatch(r"(19|20)\d\d", p) and p not in _CORES]
    uteis = [p for p in ps if p not in _MARCAS and p not in ("grand", "grande", "novo", "nova", "new")] or ps
    if not uteis:
        return "Não informado"
    return uteis[0].upper() if len(uteis[0]) <= 3 or uteis[0][0].isdigit() else uteis[0].capitalize()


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
            "sem_resultado": sem, "com_resposta_pct": _pct(len(passadas) - sem, len(passadas)),
            "comparecimento_pct": _pct(veio, veio + faltou) if confiavel else None,
            "conversao_pct": _pct(compraram, veio) if confiavel else None}


def _pct(a, b) -> float | None:
    return round(100 * a / b, 1) if b else None


def _vendas(vs: list[dict]) -> dict:
    from . import metricas as m
    com_valor = [v for v in vs if valor(v)]
    com_tabela = [v for v in com_valor if v.get("tabela_preco")]
    tabela = sum(v["tabela_preco"] for v in com_tabela)
    fat = sum(valor(v) for v in com_valor)
    financiadas = [v for v in vs if m.forma_pagamento(v) == "Financiado"]
    entrega = [(date.fromisoformat(v["data_entrega_real"]) - date.fromisoformat(v["data_venda"])).days
               for v in vs if v.get("data_entrega_real")]
    return {"vendas": len(vs), "faturamento": round(fat), "ticket_medio": round(fat / len(com_valor)) if com_valor else None,
            "vendas_sem_valor": len(vs) - len(com_valor),
            "desconto": round(sum(abaixo_da_tabela(v) for v in com_tabela)),
            "desconto_pct": _pct(sum(abaixo_da_tabela(v) for v in com_tabela), tabela),
            "financiadas": len(financiadas), "com_troca": sum(bool(v.get("troca_modelo") or v.get("troca_valor")) for v in vs),
            # retorno é a comissão do banco: só existe em venda financiada
            "financiadas_com_retorno": sum(bool(v.get("retorno")) for v in financiadas),
            "com_over": sum(bool(v.get("over_valor")) for v in vs), "over": round(sum(m._valor(v.get("over_valor")) for v in vs)),
            "dias_ate_entrega": m._med(entrega), "a_entregar": sum(v.get("status_entrega") != "entregue" for v in vs)}


def _grupos(marcadas, vendas, do_lead, da_venda, hoje) -> list[dict]:
    """Visitas e vendas lado a lado por canal ou por carro."""
    nomes = {do_lead(l) for l in marcadas} | {da_venda(v) for v in vendas}
    linhas = [{"nome": n, **_visitas([l for l in marcadas if do_lead(l) == n], hoje),
               **{k: x for k, x in _vendas([v for v in vendas if da_venda(v) == n]).items()
                  if k in ("vendas", "faturamento", "ticket_medio")}} for n in nomes]
    return sorted(linhas, key=lambda x: (-x["agendamentos"], -x["vendas"], x["nome"]))


def _semanas(vendas: list[dict], n: int = 12) -> list[dict]:
    """Vendas por semana (segunda a domingo), da primeira semana com venda até a atual."""
    hoje = date.fromisoformat(datas.hoje_iso())
    seg = hoje - timedelta(days=hoje.weekday())
    out = []
    for i in range(n - 1, -1, -1):
        a = seg - timedelta(days=7 * i)
        b = a + timedelta(days=6)
        vs = [v for v in vendas if a.isoformat() <= (v.get("data_venda") or "") <= b.isoformat()]
        if vs or out or not i:
            out.append({"inicio": a.isoformat(), "fim": b.isoformat(), "vendas": len(vs), "faturamento": round(sum(map(valor, vs)))})
    return out


def calcular(ini: str, fim: str, detalhe: bool = False) -> dict:
    """detalhe=True (só o painel pede) traz também a lista de visitas, a de vendas e o faturamento por semana."""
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
                           "avaliacoes": aval.get(nome, {}).get("avaliacoes", 0),
                           "avaliacoes_fechadas": aval.get(nome, {}).get("fechou", 0),
                           "minutos_ate_valor": aval.get(nome, {}).get("minutos_ate_valor")})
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
             "canais": dict(Counter(m.canal(l.get("canal")) for l in marcadas if sdr_do_lead[l["id"]] == chave).most_common()),
             "grupo": _visitas([l for l in marcadas if sdr_do_lead[l["id"]] == chave], hoje),
             "vendas_confirmadas": sum(1 for v in vendas if v.get("lead_id") and sdr_do_lead.get(v["lead_id"]) == chave)}
        sdrs.append(s)
    sdrs.sort(key=lambda s: (-s["vendas_confirmadas"], -s["declarou"]["agendamentos"], s["nome"]))

    cobrar = sorted((l for l in marcadas if l["status"] in _SEM_RESULTADO and dia_da_visita(l) < hoje), key=dia_da_visita)
    r = {
        "loja": {**_vendas(vendas), **_visitas(marcadas, hoje),
                 "vendas_de_agendamento": sum(1 for v in vendas if v.get("lead_id"))},
        "vendedores": vendedores, "sdrs": sdrs,
        "canais": _grupos(marcadas, vendas, lambda l: m.canal(l.get("canal")), lambda v: m.canal(v.get("portal_venda")), hoje),
        "carros": _grupos(marcadas, vendas, lambda l: nome_do_carro(l.get("veiculo")),
                          lambda v: nome_do_carro(f"{v.get('modelo') or ''} {v.get('versao') or ''}"), hoje),
        "sem_resultado": [{"dia": dia_da_visita(l), "cliente": l.get("cliente_nome"), "carro": l.get("veiculo"),
                           "vendedor": vendedor_do_lead(l), "sdr": nomes_sdr.get(sdr_do_lead[l["id"]], l.get("sdr"))}
                          for l in cobrar],
    }
    if detalhe:
        r["semanas"] = _semanas(todas)
        r["visitas"] = [{"id": l["id"], "dia": dia_da_visita(l), "horario": l.get("horario"), "cliente": l.get("cliente_nome"),
                         "carro": l.get("veiculo"), "vendedor": vendedor_do_lead(l), "sdr": nomes_sdr.get(sdr_do_lead[l["id"]], l.get("sdr")),
                         "canal": m.canal(l.get("canal")), "status": l["status"],
                         "sem_resultado": l["status"] in _SEM_RESULTADO and dia_da_visita(l) < hoje}
                        for l in sorted(marcadas, key=dia_da_visita, reverse=True)]
        r["vendas"] = [{"dia": v["data_venda"], "carro": f"{v.get('modelo') or '?'} {v.get('ano') or ''}".strip(),
                        "vendedor": vendedor_da_venda(v), "canal": m.canal(v.get("portal_venda")), "tabela": v.get("tabela_preco"),
                        "valor": valor(v) or None, "retorno": v.get("retorno"), "over": v.get("over_valor"),
                        "financiada": m.forma_pagamento(v) == "Financiado"}
                       for v in sorted(vendas, key=lambda v: v["data_venda"], reverse=True)]
    return r
