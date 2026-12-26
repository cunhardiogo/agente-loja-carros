import json
import re
import logging
from datetime import datetime, timedelta

from . import datas, db, leitura, llm
from .config import settings
from .ingest import resolver_pessoa

log = logging.getLogger("agente")
_client = llm._client  # mesmo cliente (e mesmo medidor de uso) da extração

_ctx = {"numero": None, "papel": "dono", "nome": "Diogo"}  # quem está conversando

# acesso operacional (gerente): consulta tudo e corrige a operação; isto fica só com o dono
SO_DONO = {"apagar", "desfazer", "automacao", "enviar_mensagem", "definir_meta", "resolver_alerta", "anotar",
           "resolver_nota", "listar_notas", "criar_lembrete", "listar_lembretes", "listar_pendencias"}


# ===== helpers =====
def _range(periodo: str | None):
    hoje = datas.hoje()
    p = (periodo or "mes").lower()
    if p == "hoje":
        return hoje.isoformat(), hoje.isoformat()
    if p == "ontem":
        d = (hoje - timedelta(days=1)).isoformat()
        return d, d
    if p == "semana":
        ini = hoje - timedelta(days=hoje.weekday())
        return ini.isoformat(), hoje.isoformat()
    if p == "mes":
        return hoje.replace(day=1).isoformat(), hoje.isoformat()
    return None, None  # tudo


def _resolve(periodo, data_inicio=None, data_fim=None):
    """Usa datas explícitas (ISO) se vierem; senão cai no período nomeado."""
    if data_inicio or data_fim:
        return (data_inicio or "1900-01-01"), (data_fim or "2999-12-31")
    return _range(periodo)


def _num(txt) -> float:
    """Extrai o primeiro número de um texto tipo 'R$ 2.000' ou '5'."""
    import re
    if txt is None:
        return 0.0
    m = re.findall(r"\d[\d.]*", str(txt).replace(",", "."))
    if not m:
        return 0.0
    try:
        return float(m[0].replace(".", "")) if len(m[0].replace(".", "")) > 0 else 0.0
    except ValueError:
        return 0.0


def _dentro(valor_data: str | None, ini: str | None, fim: str | None) -> bool:
    if ini is None:
        return True
    if not valor_data:
        return False
    d = valor_data[:10]
    return ini <= d <= fim


def _nome_vendedor(vid, cache):
    if not vid:
        return "—"
    return cache.get(vid, "—")


# ===== ferramentas de consulta =====
def resumo_vendas(periodo: str = "mes", vendedor: str | None = None,
                  data_inicio: str | None = None, data_fim: str | None = None) -> dict:
    ini, fim = _resolve(periodo, data_inicio, data_fim)
    vid = None
    if vendedor:
        v = resolver_pessoa(vendedor, "vendedor")
        vid = v["id"] if v else None
        if vendedor and not vid:
            return {"erro": f"Vendedor '{vendedor}' não encontrado no cadastro."}
    rows = _vendas_validas("valor_venda,data_venda,vendedor_id,over_valor")
    rows = [r for r in rows if _dentro(r.get("data_venda"), ini, fim) and (not vid or r.get("vendedor_id") == vid)]
    total = sum((r.get("valor_venda") or 0) for r in rows)
    over = sum(_num(r.get("over_valor")) for r in rows)
    n = len(rows)
    return {
        "periodo": periodo, "vendedor": vendedor or "todos",
        "quantidade": n, "valor_total": total, "over_total": over,
        "ticket_medio": round(total / n, 2) if n else 0,
    }


def ranking_vendedores(periodo: str = "mes", data_inicio: str | None = None, data_fim: str | None = None) -> dict:
    ini, fim = _resolve(periodo, data_inicio, data_fim)
    nomes = {v["id"]: v["nome"] for v in db.select("vendedores", {"select": "id,nome"})}
    rows = [r for r in _vendas_validas("valor_venda,data_venda,vendedor_id") if _dentro(r.get("data_venda"), ini, fim)]
    agg: dict = {}
    for r in rows:
        vid = r.get("vendedor_id")
        a = agg.setdefault(vid, {"vendedor": _nome_vendedor(vid, nomes), "quantidade": 0, "valor_total": 0})
        a["quantidade"] += 1
        a["valor_total"] += r.get("valor_venda") or 0
    ranking = sorted(agg.values(), key=lambda x: x["valor_total"], reverse=True)
    return {"periodo": periodo, "ranking": ranking}


def listar_carros(status: str = "anunciado") -> dict:
    rows = db.select("veiculos", {
        "select": "marca,modelo,ano,cor,preco_anuncio",
        "status": f"eq.{status}",
        "order": "preco_anuncio.desc.nullslast",
        "limit": "40",
    })
    return {"status": status, "quantidade": len(rows), "carros": rows}


def pendencias(tipo: str) -> dict:
    if tipo == "pagamento":
        rows = db.select_all("vendas", {
            "select": "cliente_nome,valor_venda,valor_total,valor_entrada,valor_financiado,troca_valor,"
                      "status_pagamento,status_entrega,modelo,versao",
            "order": "data_venda.asc.nullsfirst",
        })
        itens, total = [], 0
        for r in rows:
            # entregue ou marcado pago = quitado, não entra no a receber
            if r.get("status_entrega") == "entregue" or r.get("status_pagamento") == "pago":
                continue
            base = r.get("valor_total") or r.get("valor_venda") or 0
            saldo = base - (r.get("valor_entrada") or 0)  # já pago em conta abate
            if saldo <= 0:
                continue
            total += saldo
            itens.append({
                "cliente_nome": r.get("cliente_nome"),
                "veiculo": " ".join(x for x in (r.get("modelo"), r.get("versao")) if x),
                "valor_vendido": base, "ja_pago": r.get("valor_entrada") or 0,
                "financiado": r.get("valor_financiado") or 0, "troca": r.get("troca_valor") or 0,
                "a_receber": saldo,
            })
        return {"tipo": "pagamento", "quantidade": len(itens), "valor_total_a_receber": total, "itens": itens}
    rows = db.select_all("vendas", {
        "select": "cliente_nome,valor_venda,data_entrega_prevista,observacoes",
        "status_entrega": "eq.pendente",
        "order": "data_entrega_prevista.asc.nullsfirst",
    })
    return {"tipo": "entrega", "quantidade": len(rows), "itens": rows}


def resumo_agendamentos(periodo: str = "semana", compareceu: bool | None = None,
                        data_inicio: str | None = None, data_fim: str | None = None) -> dict:
    ini, fim = _resolve(periodo, data_inicio, data_fim)
    rows = db.select_all("agendamentos", {"select": "cliente_nome,data_agendada,compareceu"})
    rows = [r for r in rows if _dentro(r.get("data_agendada"), ini, fim)]
    total = len(rows)
    vieram = sum(1 for r in rows if r.get("compareceu") is True)
    faltaram = sum(1 for r in rows if r.get("compareceu") is False)
    sem_info = sum(1 for r in rows if r.get("compareceu") is None)
    if compareceu is not None:
        rows = [r for r in rows if r.get("compareceu") is compareceu]
    return {
        "periodo": periodo, "total": total, "compareceram": vieram,
        "faltaram": faltaram, "sem_info": sem_info,
        "taxa_comparecimento": round(vieram / total * 100, 1) if total else 0,
        "itens": rows,
    }


def _range_ag(periodo: str | None):
    import calendar
    hoje = datas.hoje()
    p = (periodo or "hoje").lower()
    if p == "hoje":
        return hoje.isoformat(), hoje.isoformat()
    if p == "amanha":
        d = (hoje + timedelta(days=1)).isoformat()
        return d, d
    if p == "semana":
        ini = hoje - timedelta(days=hoje.weekday())
        return ini.isoformat(), (ini + timedelta(days=6)).isoformat()
    if p == "mes":
        ult = hoje.replace(day=calendar.monthrange(hoje.year, hoje.month)[1])
        return hoje.replace(day=1).isoformat(), ult.isoformat()
    return None, None


def listar_agendamentos(periodo: str = "hoje") -> dict:
    """Lista detalhada de agendamentos (cliente, horário, vendedor, status) num período."""
    ini, fim = _range_ag(periodo)
    nomes = {v["id"]: v["nome"] for v in db.select("vendedores", {"select": "id,nome"})}
    rows = db.select_all("agendamentos", {"select": "cliente_nome,data_agendada,vendedor_id,resultado,compareceu",
                                      "origem": "eq.planilha"})
    rows = [r for r in rows if _dentro(r.get("data_agendada"), ini, fim)]
    rows.sort(key=lambda r: r.get("data_agendada") or "")
    itens = []
    for r in rows:
        d = r.get("data_agendada") or ""
        hora = d[11:16] if len(d) >= 16 and d[11:16] != "00:00" else ""
        comp = {True: "compareceu", False: "faltou"}.get(r.get("compareceu"), "")
        itens.append({"cliente": r.get("cliente_nome"), "data": d[:10], "hora": hora,
                      "vendedor": nomes.get(r.get("vendedor_id"), "—"),
                      "status": r.get("resultado") or comp})
    return {"periodo": periodo, "quantidade": len(itens), "agendamentos": itens}


def vendidos(periodo: str = "mes", data_inicio: str | None = None, data_fim: str | None = None) -> dict:
    """Quantos carros VENDIDOS no período, segundo o grupo de vendas (conta no aviso; resumo é pendência)."""
    ini, fim = _resolve(periodo, data_inicio, data_fim)
    nomes = {v["id"]: v["nome"] for v in db.select("vendedores", {"select": "id,nome"})}
    rows = [r for r in _vendas_validas("modelo,versao,placa,data_venda,vendedor_id,status_venda,cliente_nome")
            if _dentro(r.get("data_venda"), ini, fim)]
    itens = [{"carro": " ".join(x for x in (r.get("modelo"), r.get("versao"), r.get("placa")) if x),
              "vendedor": nomes.get(r.get("vendedor_id")), "data": r.get("data_venda"),
              "cliente": r.get("cliente_nome"), "resumo": r["status_venda"] == "completa"} for r in rows]
    return {"periodo": periodo, "quantidade": len(rows), "itens": itens}


def _vendas_validas(select: str, incluir_revenda: bool = False) -> list[dict]:
    """Vendas que contam: não removidas, nem reserva, nem desistência (revenda só quando pedida)."""
    params = {"select": select, "removido": "eq.false", "status_venda": "in.(completa,aguardando_resumo)"}
    if not incluir_revenda:
        params["revenda"] = "eq.false"
    return db.select_all("vendas", params)


def vendas_pendentes() -> dict:
    """Vendas do grupo com algo pendente: sem resumo, resumo incompleto, reserva em aberto."""
    from .vendas_grupo import codigo, prazo_resumo
    from .leads import _dt
    nomes = {v["id"]: v["nome"] for v in db.select("vendedores", {"select": "id,nome"})}
    rows = db.select_all("vendas", {"select": "*", "removido": "eq.false", "origem": "eq.grupo",
                                    "status_venda": "in.(aguardando_resumo,completa,reservado)"})
    carro = lambda r: " ".join(x for x in (r.get("modelo"), r.get("versao"), r.get("placa")) if x)
    return {
        "sem_resumo": [{"codigo": codigo(r), "carro": carro(r), "vendedor": nomes.get(r.get("vendedor_id")),
                        "avisada_em": _fmt_local(r.get("aviso_em")),
                        "prazo": prazo_resumo(_dt(r["aviso_em"])).strftime("%d/%m %H:%M") if r.get("aviso_em") else None}
                       for r in rows if r["status_venda"] == "aguardando_resumo"],
        "resumo_incompleto": [{"codigo": codigo(r), "carro": carro(r), "vendedor": nomes.get(r.get("vendedor_id")),
                               "faltando": r.get("pendencias")}
                              for r in rows if r["status_venda"] == "completa" and r.get("pendencias")],
        "reservas": [{"codigo": codigo(r), "carro": carro(r), "vendedor": nomes.get(r.get("vendedor_id")),
                      "desde": _fmt_local(r.get("reservado_em"))} for r in rows if r["status_venda"] == "reservado"],
    }


def a_receber_vendas(periodo: str = "tudo", data_inicio: str | None = None, data_fim: str | None = None) -> dict:
    """Quanto falta receber das vendas do grupo (outubro/2026 em diante): total − troca − comprovantes.
    Separa o que ainda vem do banco (financiado) do que falta do cliente."""
    from .sheets import DESDE
    ini, fim = _resolve(periodo, data_inicio, data_fim)
    nomes = {v["id"]: v["nome"] for v in db.select("vendedores", {"select": "id,nome"})}
    rows = [r for r in _vendas_validas("*") if (r.get("data_venda") or "") >= DESDE
            and _dentro(r.get("data_venda"), ini, fim)]
    itens, sem_valor = [], []
    for r in rows:
        carro = " ".join(x for x in (r.get("modelo"), r.get("versao"), r.get("placa")) if x)
        total = r.get("valor_total") or r.get("valor_venda")
        if not total:
            sem_valor.append(carro)
            continue
        troca = r.get("troca_valor") or 0
        pago = r.get("valor_pago") or 0
        falta = round(max(total - troca - pago, 0), 2)
        if falta <= 0:
            continue
        financ = min(r.get("valor_financiado") or 0, falta)
        itens.append({"carro": carro, "cliente": r.get("cliente_nome"), "vendedor": nomes.get(r.get("vendedor_id")),
                      "revenda": r.get("revenda"), "total": total, "troca": troca, "ja_pago_comprovado": pago,
                      "falta": falta, "falta_financiamento": financ, "falta_a_vista": round(falta - financ, 2)})
    itens.sort(key=lambda x: -x["falta"])
    return {"total_a_receber": round(sum(i["falta"] for i in itens), 2),
            "financiamento_banco": round(sum(i["falta_financiamento"] for i in itens), 2),
            "a_vista": round(sum(i["falta_a_vista"] for i in itens), 2),
            "vendas": itens, "vendas_sem_valor_no_resumo": sem_valor,
            "observacao": "Pago = só o que tem comprovante no grupo de vendas. Troca abate do total. "
                          "Consórcio conta como à vista (carta de crédito paga à vista)."}


def marcar_venda_caiu(termo: str) -> dict:
    """Venda que caiu: sai da contagem, do ranking e da descrição do grupo."""
    t = db.ilike(termo)
    rows = db.select("vendas", {"select": "id,modelo,versao,placa,cliente_nome,status_venda", "removido": "eq.false",
                                "status_venda": "in.(completa,aguardando_resumo,reservado)",
                                "or": f"(modelo.{t},versao.{t},placa.{t},cliente_nome.{t})"})
    if len(rows) != 1:
        return {"erro": "nenhuma venda encontrada" if not rows else "mais de uma venda encontrada, especifique",
                "encontradas": [" ".join(x for x in (r.get("modelo"), r.get("versao"), r.get("placa")) if x) for r in rows]}
    from . import acoes, vendas_grupo
    acoes._alterar("vendas", {**rows[0], "status_venda": rows[0].get("status_venda")}, {"status_venda": "desistiu"},
                   f"venda caiu: {rows[0].get('modelo') or ''} {rows[0].get('cliente_nome') or ''}".strip())
    vendas_grupo.sujo["v"] = True
    return {"ok": True, "venda": " ".join(x for x in (rows[0].get("modelo"), rows[0].get("versao"), rows[0].get("placa")) if x)}


def buscar_venda(termo: str) -> dict:
    """Uma venda por carro, placa ou cliente, com pagamentos (comprovantes) e documentos recebidos."""
    from .leads import _ascii
    nomes = {v["id"]: v["nome"] for v in db.select("vendedores", {"select": "id,nome"})}
    palavras = [p for p in re.split(r"[^a-z0-9]+", _ascii(termo).replace("-", "")) if len(p) >= 2
                and p not in {"do", "da", "de", "dos", "das", "que", "venda", "vendeu", "carro", "resumo"}]
    todas = db.select_all("vendas", {"select": "*", "removido": "eq.false", "order": "created_at.desc"})

    def campos(r):
        return _ascii(" ".join(str(r.get(k) or "") for k in ("modelo", "versao", "ano", "placa", "cliente_nome"))
                      + " " + nomes.get(r.get("vendedor_id"), "")).replace("-", "")
    rows = [r for r in todas if palavras and all(p in campos(r) for p in palavras)]
    if not rows and palavras:  # nenhuma com tudo: as que batem com mais palavras (placa sozinha já resolve)
        pontos = [(sum(p in campos(r) for p in palavras), r) for r in todas]
        melhor = max((n for n, _ in pontos), default=0)
        rows = [r for n, r in pontos if melhor and n == melhor]
    rows = rows[:8]
    out = []
    for r in rows:
        pags = db.select("pagamentos", {"select": "valor,pago_em,tipo,banco,id_transacao", "venda_id": f"eq.{r['id']}"})
        out.append({k: r.get(k) for k in ("modelo", "versao", "ano", "cor", "placa", "status_venda", "data_venda",
                                          "tabela_preco", "valor_venda", "desconto", "over_valor", "valor_total",
                                          "banco", "valor_financiado", "valor_pix", "troca_modelo", "troca_valor",
                                          "cliente_nome", "cliente_telefone", "portal_venda",
                                          "data_entrega_prevista", "data_entrega_texto", "valor_pago",
                                          "status_pagamento", "docs", "pendencias", "observacoes")}
                   | {"vendedor": nomes.get(r.get("vendedor_id")), "pagamentos": pags})
    return {"encontradas": len(out), "vendas": out}


def _range_futuro(periodo: str | None):
    import calendar
    hoje = datas.hoje()
    p = (periodo or "mes").lower()
    if p == "hoje":
        return hoje.isoformat(), hoje.isoformat()
    if p == "semana":
        return hoje.isoformat(), (hoje + timedelta(days=7)).isoformat()
    if p == "mes":
        ult = hoje.replace(day=calendar.monthrange(hoje.year, hoje.month)[1])
        return hoje.isoformat(), ult.isoformat()
    return hoje.isoformat(), (hoje + timedelta(days=365)).isoformat()


def reservados(periodo: str = "mes") -> dict:
    """Quantos carros RESERVADOS no período, segundo a planilha (Status=Reservado)."""
    ini, fim = _range(periodo)
    rows = db.select_all("agendamentos", {"select": "cliente_nome,data_agendada,resultado,observacoes",
                                      "origem": "eq.planilha"})
    rows = [r for r in rows if (r.get("resultado") or "").strip().lower().startswith("reservad")
            and _dentro(r.get("data_agendada"), ini, fim)]
    return {"periodo": periodo, "quantidade": len(rows), "itens": rows}


def entregas_agendadas(periodo: str = "mes", data: str | None = None) -> dict:
    """Quadro do grupo de entregas: o que ainda não foi entregue (com data no período) e as sem data.
    periodo: hoje, amanha, semana, mes; ou data (AAAA-MM-DD ou dd/mm) para um dia específico."""
    hoje = datas.hoje()
    if data:
        from .leads import _data
        d = _data(data, hoje) if "/" in data else datetime.fromisoformat(data[:10]).date()
        ini = fim = d.isoformat()
    elif (periodo or "").lower() in ("amanha", "amanhã"):
        ini = fim = (hoje + timedelta(days=1)).isoformat()
    else:
        ini, fim = _range_futuro(periodo)  # entregas são futuras: olha pra frente
    rows = db.select_all("entregas", {
        "select": "veiculo,data_entrega,data_texto,horario,vendedor_nome,observacao,status",
        "origem": "in.(grupo,planilha)", "status": "eq.agendada", "removido": "eq.false",
        "order": "data_entrega.asc.nullslast",
    })
    com_data = [r for r in rows if r.get("data_entrega") and _dentro(r["data_entrega"], ini, fim)]
    atrasadas = [r for r in rows if r.get("data_entrega") and r["data_entrega"] < datas.hoje_iso()]
    sem_data = [r for r in rows if not r.get("data_entrega")]
    return {"de": ini, "ate": fim, "hoje_e": hoje.isoformat(), "quantidade": len(com_data), "entregas": com_data,
            "atrasadas_ainda_no_quadro": atrasadas, "sem_data": sem_data}


def lista_vendas(periodo: str = "tudo") -> dict:
    """Lista as vendas com status de entrega/pagamento (controle do que falta entregar)."""
    ini, fim = _range(periodo)
    rows = db.select_all("vendas", {
        "select": "cliente_nome,modelo,versao,placa,valor_venda,data_venda,"
                  "status_entrega,status_pagamento,data_entrega_prevista,data_entrega_real",
        "order": "data_venda.desc.nullslast",
    })
    if ini:
        rows = [r for r in rows if _dentro(r.get("data_venda"), ini, fim)]
    a_entregar = sum(1 for r in rows if r.get("status_entrega") != "entregue")
    return {"quantidade": len(rows), "a_entregar": a_entregar, "vendas": rows}


def listar_avaliacoes(periodo: str = "mes") -> dict:
    ini, fim = _range(periodo)
    rows = db.select_all("avaliacoes", {
        "select": "modelo,versao,ano,km,placa,fipe,valor_pretendido,valor_avaliacao,valor_texto,valor_por,status,"
                  "carro_interesse,obs,avaliado_em",
        "origem": "eq.grupo", "status": "neq.removida", "order": "avaliado_em.desc",
    })
    rows = [r for r in rows if _dentro(_fmt_data_sp(r["avaliado_em"]) if r.get("avaliado_em") else None, ini, fim)]
    return {"periodo": periodo, "quantidade": len(rows), "avaliacoes": rows}


def _matches_venda(rows, cliente, veiculo):
    """Casa por cliente E veículo (cada um opcional). Diferente do match antigo (OR
    no primeiro hit), retorna TODAS as vendas que batem — pra exigir unicidade."""
    from .leads import _ascii
    c = _ascii(cliente or "").strip()
    v = _ascii(veiculo or "").strip().replace("-", "")
    out = []
    for r in rows:
        nome = _ascii(r.get("cliente_nome") or "")
        carro = _ascii(f"{r.get('modelo') or ''} {r.get('versao') or ''} {r.get('ano') or ''} "
                       f"{r.get('placa') or ''}").replace("-", "")
        if (c or v) and (c in nome if c else True) and (all(p in carro for p in v.split()) if v else True):
            out.append(r)
    return out


def _venda_unica(rows, cliente, veiculo, descricao):
    """Devolve (venda, None) se única; (None, msg_erro) se nenhuma ou ambígua."""
    m = _matches_venda(rows, cliente, veiculo)
    termo = " ".join(x for x in (cliente, veiculo) if x)
    if not m:
        return None, {"erro": f"não achei {descricao} com '{termo}'"}
    if len(m) > 1:
        nomes = ", ".join(f"{x.get('cliente_nome') or '?'} ({x.get('modelo') or '?'})" for x in m[:6])
        return None, {"erro": f"achei {len(m)} {descricao}s com '{termo}': {nomes}. "
                              "Diga cliente E carro pra eu não mexer na errada."}
    return m[0], None


def marcar_entregue(veiculos: list[str] | None = None, entregue: bool = True, cliente: str | None = None,
                    veiculo: str | None = None) -> dict:
    """Entregue (ou não entregue, entregue=False) de um ou mais carros — sempre pede o ok do dono mostrando quais."""
    from . import acoes, vendas_grupo
    termos = list(veiculos or []) + [x for x in (veiculo, cliente) if x and not veiculos]
    if not termos:
        return {"erro": "qual carro?"}
    nomes = {v["id"]: v["nome"] for v in db.select("vendedores", {"select": "id,nome"})}
    vendas = [r for r in db.select_all("vendas", {"select": "*", "removido": "eq.false",
                                                  "status_venda": "in.(completa,aguardando_resumo)"})
              if (r.get("status_entrega") != "entregue") == entregue]
    achadas = []
    for t in termos:
        cands = [r for r in vendas if acoes._bate(t, r.get("modelo"), r.get("versao"), r.get("ano"), r.get("placa"),
                                                  r.get("cliente_nome"), nomes.get(r.get("vendedor_id")))]
        if len(cands) != 1:
            situacao = "a entregar" if entregue else "já entregue"
            return {"erro": f"'{t}': " + ("não achei venda " + situacao if not cands else
                                         f"{len(cands)} vendas batem: " + "; ".join(
                                             f"{vendas_grupo._carro(r)} ({nomes.get(r.get('vendedor_id'), '?')})"
                                             for r in cands[:5]))}
        achadas.append(cands[0])
    lista = "; ".join(f"{vendas_grupo._carro(r)} ({nomes.get(r.get('vendedor_id'), '?')})" for r in achadas)
    return acoes._pedir("entregue", {"ids": [r["id"] for r in achadas], "entregue": entregue},
                        f"marcar como {'ENTREGUE' if entregue else 'NÃO entregue (volta pra Vendidos)'}: {lista}")


def aplicar_entregue(ids: list[str], entregue: bool) -> None:
    from . import acoes, entregas_grupo, trello, vendas_grupo
    for vid in ids:
        r = db.select("vendas", {"select": "*", "id": f"eq.{vid}"})[0]
        if entregue:
            upd = {"status_entrega": "entregue", "data_entrega_real": datas.hoje_iso(),
                   "finalizado_pelo_agente_em": None}  # senão o Trello desfaz a baixa de carro que já tinha voltado
            db.update("entregas", {"status": "entregue", "entregue_em": datas.agora().isoformat()},
                      {"venda_id": f"eq.{vid}", "status": "eq.agendada"})
        else:
            upd = {"status_entrega": "pendente", "data_entrega_real": None, "finalizado_pelo_agente_em": None}
            db.update("entregas", {"status": "agendada", "entregue_em": None},
                      {"venda_id": f"eq.{vid}", "status": "eq.entregue"})
            if r.get("trello_card_id") and trello.configurado():
                with trello._cliente() as c:
                    _, listas = trello.cartoes(c)
                    vend = next(k for k, v in listas.items() if v == trello.VENDIDOS)
                    c.put(f"/cards/{r['trello_card_id']}", params={"idList": vend, "pos": "top"}).raise_for_status()
        acoes._alterar("vendas", r, upd, f"{'entregue' if entregue else 'NÃO entregue'}: {vendas_grupo._carro(r)}")
    vendas_grupo.sujo["v"] = entregas_grupo.sujo["v"] = True

def marcar_pago(cliente: str | None = None, veiculo: str | None = None) -> dict:
    rows = [r for r in db.select_all("vendas", {"select": "id,cliente_nome,modelo,versao,status_pagamento"})
            if r.get("status_pagamento") != "pago"]
    r, err = _venda_unica(rows, cliente, veiculo, "venda a receber")
    if err:
        return err
    db.update("vendas", {"status_pagamento": "pago"}, {"id": f"eq.{r['id']}"})
    return {"ok": True, "pago": f"{r['cliente_nome']} — {r.get('modelo','')}".strip()}


def marcar_anunciado(veiculo: str) -> dict:
    rows = [r for r in db.select_all("veiculos", {"select": "id,marca,modelo,versao,status"})
            if r.get("status") == "a_anunciar"]
    m = [r for r in rows if _match_carro(r, veiculo)]
    if not m:
        return {"erro": f"não achei carro a anunciar com '{veiculo}'"}
    if len(m) > 1:
        nomes = ", ".join(f"{x.get('marca','')} {x.get('modelo','')}".strip() for x in m[:6])
        return {"erro": f"achei {len(m)} carros com '{veiculo}': {nomes}. Seja mais específico."}
    db.update("veiculos", {"status": "anunciado"}, {"id": f"eq.{m[0]['id']}"})
    return {"ok": True, "anunciado": f"{m[0].get('marca','')} {m[0].get('modelo','')}".strip()}


def _match_carro(r, termo):
    t = (termo or "").strip().lower()
    alvo = f"{r.get('marca','') or ''} {r.get('modelo','') or ''} {r.get('versao','') or ''}".lower()
    return bool(t) and t in alvo


def atualizar_venda(cliente: str | None = None, veiculo: str | None = None, **campos) -> dict:
    """Edita uma venda existente. Localiza por cliente E/OU veículo (exige unicidade)."""
    rows = db.select_all("vendas", {"select": "*", "removido": "eq.false"})
    r, err = _venda_unica(rows, cliente, veiculo, "venda")
    if err:
        return err
    permitidos = {"portal_venda", "valor_venda", "valor_total", "over_valor", "desconto", "retorno", "troca_modelo",
                  "troca_placa", "revenda", "forma_pagamento", "banco", "valor_financiado",
                  "valor_entrada", "troca_valor", "status_pagamento", "status_entrega",
                  "data_venda", "data_entrega_prevista", "cliente_nome", "observacoes",
                  "marca", "modelo", "versao", "ano", "cor", "km", "placa"}
    set_ = {k: v for k, v in campos.items() if k in permitidos and v is not None}
    if campos.get("vendedor"):
        vend = resolver_pessoa(campos["vendedor"], "vendedor")
        if vend:
            set_["vendedor_id"] = vend["id"]
    if not set_:
        return {"erro": "não entendi o que mudar"}
    from . import acoes, vendas_grupo
    if "placa" in set_:
        set_["placa"] = vendas_grupo.placa_norm(set_["placa"]) or set_["placa"]
    novo = {**r, **set_}
    set_["pendencias"] = vendas_grupo.pendencias_venda(novo)
    acoes._alterar("vendas", r, set_, f"corrigir venda {vendas_grupo._carro(r)}: {', '.join(k for k in set_ if k != 'pendencias')}")
    vendas_grupo.recalcular(r["id"])
    vendas_grupo.sujo["v"] = True  # planilha e descrição do grupo refletem a correção
    return {"ok": True, "venda": f"{r['cliente_nome']} — {r.get('modelo','')}".strip(), "alterado": set_}


def criar_lembrete(texto: str, quando: str) -> dict:
    """Cria um lembrete. 'quando' em ISO (YYYY-MM-DD ou YYYY-MM-DDTHH:MM) no horário local."""
    numero = _ctx.get("numero") or settings.meu_numero
    q = (quando or "").strip()
    if not q:
        return {"erro": "diga quando devo lembrar"}
    if len(q) == 10:  # só data → assume 09:00
        q += "T09:00:00"
    if "T" in q and len(q) <= 19:  # sem fuso → assume São Paulo
        q += "-03:00"
    db.insert("lembretes", {"numero": numero, "texto": texto, "quando": q})
    return {"ok": True, "lembrete": texto, "quando": quando}


def _fmt_local(iso: str | None) -> str:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(datas.TZ).strftime("%d/%m %H:%M")
    except Exception:
        return iso or ""


def listar_lembretes() -> dict:
    numero = _ctx.get("numero") or settings.meu_numero
    rows = db.select("lembretes", {"select": "texto,quando", "numero": f"eq.{numero}",
                                   "enviado": "eq.false", "order": "quando.asc"})
    itens = [{"texto": r["texto"], "quando": _fmt_local(r.get("quando"))} for r in rows]
    return {"quantidade": len(itens), "lembretes": itens}


def atualizar_carro(veiculo: str, preco_anuncio: float | None = None, status: str | None = None,
                    cor: str | None = None, km: int | None = None, ano: int | None = None) -> dict:
    """Edita um carro do estoque (preço, status, cor, km, ano). Localiza por marca/modelo/versão."""
    rows = db.select_all("veiculos", {"select": "id,marca,modelo,versao"})
    m = [r for r in rows if _match_carro(r, veiculo)]
    if not m:
        return {"erro": f"não achei carro com '{veiculo}'"}
    if len(m) > 1:
        nomes = ", ".join(f"{x.get('marca','')} {x.get('modelo','')} {x.get('versao','') or ''}".strip() for x in m[:6])
        return {"erro": f"achei {len(m)} carros com '{veiculo}': {nomes}. Seja mais específico (com versão/ano)."}
    r = m[0]
    set_ = {k: v for k, v in {"preco_anuncio": preco_anuncio, "status": status, "cor": cor,
                              "km": km, "ano": ano}.items() if v is not None}
    if not set_:
        return {"erro": "não entendi o que mudar"}
    db.update("veiculos", set_, {"id": f"eq.{r['id']}"})
    return {"ok": True, "carro": f"{r.get('marca','')} {r.get('modelo','')}".strip(), "alterado": set_}


def vendas_por_canal(periodo: str = "mes", data_inicio: str | None = None, data_fim: str | None = None) -> dict:
    ini, fim = _resolve(periodo, data_inicio, data_fim)
    rows = [r for r in db.select_all("vendas", {"select": "portal_venda,valor_venda,data_venda"})
            if _dentro(r.get("data_venda"), ini, fim)]
    agg: dict = {}
    for r in rows:
        from .metricas import canal as _canal
        canal = _canal(r.get("portal_venda"))
        a = agg.setdefault(canal, {"canal": canal, "quantidade": 0, "valor_total": 0})
        a["quantidade"] += 1
        a["valor_total"] += r.get("valor_venda") or 0
    return {"periodo": periodo, "canais": sorted(agg.values(), key=lambda x: x["valor_total"], reverse=True)}


def margem_avaliacoes(periodo: str = "mes", data_inicio: str | None = None, data_fim: str | None = None) -> dict:
    ini, fim = _resolve(periodo, data_inicio, data_fim)
    rows = [r for r in db.select_all("avaliacoes", {"select": "modelo,fipe,valor_avaliacao,valor_pretendido,avaliado_em",
                                                    "origem": "eq.grupo", "status": "neq.removida"})
            if r.get("avaliado_em") and _dentro(_fmt_data_sp(r["avaliado_em"]), ini, fim)]
    itens, difs = [], []
    for r in rows:
        fipe, aval, pret = r.get("fipe"), r.get("valor_avaliacao"), r.get("valor_pretendido")
        abaixo = (fipe - aval) if (fipe and aval) else None
        if abaixo is not None:
            difs.append(abaixo)
        itens.append({"modelo": r.get("modelo"), "fipe": fipe, "avaliado": aval,
                      "cliente_pediu": pret, "abaixo_da_fipe": abaixo})
    return {"periodo": periodo, "quantidade": len(itens),
            "media_abaixo_da_fipe": round(sum(difs) / len(difs)) if difs else 0, "itens": itens}


def conversao(periodo: str = "mes", data_inicio: str | None = None, data_fim: str | None = None) -> dict:
    """Taxa de conversão: dos agendamentos da planilha no período, quantos viraram VENDIDO."""
    ini, fim = _resolve(periodo, data_inicio, data_fim)
    rows = [r for r in db.select_all("agendamentos", {"select": "resultado,data_agendada", "origem": "eq.planilha"})
            if _dentro(r.get("data_agendada"), ini, fim)]
    total = len(rows)
    vendidos_n = sum(1 for r in rows if (r.get("resultado") or "").strip().lower() == "vendido")
    return {"periodo": periodo, "agendamentos": total, "vendidos": vendidos_n,
            "taxa_conversao": round(vendidos_n / total * 100, 1) if total else 0}


def historico_cliente(nome: str) -> dict:
    n = (nome or "").strip()
    if not n:
        return {"erro": "diga o nome do cliente"}
    ag = db.select_all("agendamentos", {"select": "cliente_nome,data_agendada,resultado,observacoes",
                                    "cliente_nome": db.ilike_simples(n), "origem": "eq.planilha"})
    vd = db.select_all("vendas", {"select": "cliente_nome,modelo,versao,valor_venda,data_venda,"
                              "status_entrega,status_pagamento,portal_venda", "cliente_nome": db.ilike_simples(n)})
    return {"cliente": n, "agendamentos": ag, "vendas": vd,
            "encontrou": bool(ag or vd)}


def listar_pendencias() -> dict:
    from . import confirmacao
    return {"texto": confirmacao.listar_pendencias()}


def radar() -> dict:
    from . import supervisor
    return {"texto": supervisor.radar_texto()}


def resolver_alerta(termo: str) -> dict:
    from . import supervisor
    return supervisor.resolver_alerta(termo)


def anotar(texto: str) -> dict:
    from . import supervisor
    return supervisor.anotar(texto, _ctx.get("numero"))


def listar_notas() -> dict:
    from . import supervisor
    return supervisor.listar_notas()


def resolver_nota(termo: str) -> dict:
    from . import supervisor
    return supervisor.resolver_nota(termo)


def giro_estoque() -> dict:
    """Tempo que os carros estão parados no estoque (a anunciar/anunciado/reservado)."""
    rows = db.select_all("veiculos", {"select": "marca,modelo,versao,status,created_at,data_anuncio",
                                      "status": "in.(a_anunciar,anunciado,reservado)"})
    hoje = datas.agora()

    def idade(r):
        base = r.get("data_anuncio") or r.get("created_at")
        if not base:
            return None
        try:
            dt = datetime.fromisoformat(base.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=hoje.tzinfo)
        return (hoje - dt).days

    faixas = {"0-15": 0, "16-30": 0, "31-60": 0, "60+": 0}
    itens = []
    for r in rows:
        d = idade(r)
        if d is None:
            continue
        k = "0-15" if d <= 15 else "16-30" if d <= 30 else "31-60" if d <= 60 else "60+"
        faixas[k] += 1
        itens.append({"carro": " ".join(x for x in (r.get("marca"), r.get("modelo"), r.get("versao")) if x),
                      "dias": d, "status": r.get("status")})
    itens.sort(key=lambda x: x["dias"], reverse=True)
    dias = [i["dias"] for i in itens]
    return {"em_estoque": len(itens), "tempo_medio_dias": round(sum(dias) / len(dias)) if dias else 0,
            "faixas": faixas, "mais_parados": itens[:10]}


def margem_estoque(periodo: str = "mes") -> dict:
    """Margem real (valor de venda − custo) das vendas ligadas a um carro do estoque."""
    ini, fim = _resolve(periodo)
    vendas = [v for v in db.select_all("vendas", {"select": "valor_venda,data_venda,veiculo_id"})
              if _dentro(v.get("data_venda"), ini, fim)]
    custos = {x["id"]: x.get("preco_custo")
              for x in db.select_all("veiculos", {"select": "id,preco_custo"})}
    total = com_custo = 0
    for v in vendas:
        custo = custos.get(v.get("veiculo_id"))
        if custo and v.get("valor_venda"):
            total += v["valor_venda"] - custo
            com_custo += 1
    return {"periodo": periodo, "vendas": len(vendas), "com_custo_conhecido": com_custo,
            "margem_total": round(total), "margem_media": round(total / com_custo) if com_custo else 0}


def definir_meta(meta_vendas: int | None = None, meta_faturamento: float | None = None,
                 vendedor: str | None = None, mes: str | None = None) -> dict:
    """Define/atualiza a meta do mês (da loja ou de um vendedor)."""
    mref = (mes or datas.hoje_iso())[:7] + "-01"
    escopo = "vendedor" if vendedor else "loja"
    vid = None
    if vendedor:
        v = resolver_pessoa(vendedor, "vendedor")
        if not v:
            return {"erro": f"vendedor '{vendedor}' não encontrado"}
        vid = v["id"]
    filtro = {"select": "id", "escopo": f"eq.{escopo}", "mes": f"eq.{mref}", "limit": "1",
              "vendedor_id": f"eq.{vid}" if vid else "is.null"}
    dados = {"escopo": escopo, "vendedor_id": vid, "mes": mref,
             "meta_vendas": meta_vendas, "meta_faturamento": meta_faturamento}
    existe = db.select("metas", filtro)
    if existe:
        db.update("metas", dados, {"id": f"eq.{existe[0]['id']}"})
    else:
        db.insert("metas", dados)
    return {"ok": True, "escopo": escopo, "vendedor": vendedor, "mes": mref,
            "meta_vendas": meta_vendas, "meta_faturamento": meta_faturamento}


def progresso_metas(mes: str | None = None) -> dict:
    """Quanto já foi realizado das metas do mês (loja e vendedores)."""
    mref = (mes or datas.hoje_iso())[:7] + "-01"
    metas = db.select_all("metas", {"select": "escopo,vendedor_id,meta_vendas,meta_faturamento",
                                    "mes": f"eq.{mref}"})
    if not metas:
        return {"mes": mref, "metas": [], "aviso": "nenhuma meta definida — use definir_meta"}
    fat = resumo_vendas("mes").get("valor_total", 0)
    vdd = vendidos("mes")["quantidade"]
    rank = {r["vendedor"]: r for r in ranking_vendedores("mes")["ranking"]}
    nomes = {v["id"]: v["nome"] for v in db.select("vendedores", {"select": "id,nome"})}

    def pct(real, meta):
        return round(real / meta * 100) if meta else None

    out = []
    for m in metas:
        if m["escopo"] == "loja":
            out.append({"escopo": "loja", "meta_vendas": m.get("meta_vendas"), "vendas": vdd,
                        "pct_vendas": pct(vdd, m.get("meta_vendas")),
                        "meta_faturamento": m.get("meta_faturamento"), "faturamento": fat,
                        "pct_faturamento": pct(fat, m.get("meta_faturamento"))})
        else:
            nome = nomes.get(m["vendedor_id"], "—")
            r = rank.get(nome, {})
            out.append({"escopo": "vendedor", "vendedor": nome,
                        "meta_vendas": m.get("meta_vendas"), "vendas": r.get("quantidade", 0),
                        "pct_vendas": pct(r.get("quantidade", 0), m.get("meta_vendas")),
                        "meta_faturamento": m.get("meta_faturamento"), "faturamento": r.get("valor_total", 0),
                        "pct_faturamento": pct(r.get("valor_total", 0), m.get("meta_faturamento"))})
    return {"mes": mref, "metas": out}


def listar_recalls() -> dict:
    from .recall_grupo import garantia_ate
    rows = db.select_all("recalls", {"select": "veiculo,placa,motivo,status,aberto_em,agendado_para,data_saida,observacao",
                                     "origem": "eq.grupo", "status": "in.(aberto,agendado,na_loja)",
                                     "order": "aberto_em.desc"})
    for r in rows:
        g = garantia_ate(r)
        r["garantia_ate"] = g.isoformat() if g else None
    return {"quantidade": len(rows), "recalls": rows}


def meta_ads_resumo(periodo: str = "semana") -> dict:
    from . import meta_ads
    return meta_ads.resumo(periodo)


def meta_ads_roas(periodo: str = "mes") -> dict:
    from . import meta_ads
    return meta_ads.roas(periodo)


def _dias_desde(iso: str | None):
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    ag = datas.agora()
    if d.tzinfo is None:
        d = d.replace(tzinfo=ag.tzinfo)
    return (ag - d).days


def lista_ligar_hoje() -> dict:
    """Quem precisa de contato HOJE (assistido — só informa, não liga sozinho):
    faltas de ontem, reservas paradas, entregas atrasadas e a-receber envelhecendo.
    Cada item traz o telefone pra facilitar o contato."""
    hoje = datas.hoje()
    ontem = (hoje - timedelta(days=1)).isoformat()
    itens = []

    ags = db.select_all("agendamentos", {"select": "cliente_nome,telefone,data_agendada,compareceu,resultado",
                                         "origem": "eq.planilha"})
    for a in ags:
        dia = (a.get("data_agendada") or "")[:10]
        res = (a.get("resultado") or "").strip().lower()
        if a.get("compareceu") is False and dia == ontem:
            itens.append({"prioridade": 1, "cliente": a.get("cliente_nome"), "telefone": a.get("telefone"),
                          "motivo": "faltou ontem", "acao": "remarcar visita"})
        elif res.startswith("reservad"):
            d = _dias_desde(a.get("data_agendada"))
            if d is not None and d >= 5:
                itens.append({"prioridade": 2, "cliente": a.get("cliente_nome"), "telefone": a.get("telefone"),
                              "motivo": f"reservou há {d}d e não fechou", "acao": "cobrar decisão"})

    vendas = db.select_all("vendas", {"select": "cliente_nome,cliente_telefone,modelo,versao,created_at,"
                                      "data_entrega_prevista,valor_total,valor_venda,valor_entrada,"
                                      "status_pagamento,status_entrega"})
    for v in vendas:
        carro = " ".join(x for x in (v.get("modelo"), v.get("versao")) if x)
        if v.get("status_entrega") == "pendente" and v.get("data_entrega_prevista") and \
                v["data_entrega_prevista"][:10] < hoje.isoformat():
            itens.append({"prioridade": 1, "cliente": v.get("cliente_nome"), "telefone": v.get("cliente_telefone"),
                          "motivo": f"entrega do {carro} atrasada", "acao": "remarcar entrega"})
        elif v.get("status_pagamento") != "pago" and v.get("status_entrega") != "entregue":
            saldo = (v.get("valor_total") or v.get("valor_venda") or 0) - (v.get("valor_entrada") or 0)
            d = _dias_desde(v.get("created_at"))
            if saldo > 0 and d is not None and d >= 7:
                itens.append({"prioridade": 3, "cliente": v.get("cliente_nome"), "telefone": v.get("cliente_telefone"),
                              "motivo": f"falta R$ {saldo:.0f} do {carro} ({d}d)", "acao": "cobrar pagamento"})

    itens.sort(key=lambda x: x["prioridade"])
    return {"quantidade": len(itens), "itens": itens}


def mensagem_cobranca(cliente: str | None = None, veiculo: str | None = None) -> dict:
    """Monta uma mensagem pronta de cobrança pro cliente (assistido: você revisa e encaminha)."""
    rows = []
    for v in db.select_all("vendas", {"select": "cliente_nome,modelo,versao,valor_total,valor_venda,"
                                      "valor_entrada,status_pagamento,status_entrega"}):
        if v.get("status_pagamento") == "pago" or v.get("status_entrega") == "entregue":
            continue
        saldo = (v.get("valor_total") or v.get("valor_venda") or 0) - (v.get("valor_entrada") or 0)
        if saldo > 0:
            v["_saldo"] = saldo
            rows.append(v)
    r, err = _venda_unica(rows, cliente, veiculo, "venda a receber")
    if err:
        return err
    nome = (r.get("cliente_nome") or "").split()[0] or "tudo bem"
    carro = " ".join(x for x in (r.get("modelo"), r.get("versao")) if x) or "seu carro"
    saldo = r["_saldo"]
    saldo_fmt = f"{saldo:,.0f}".replace(",", ".")  # formata só o número (não o texto)
    msg = (f"Oi {nome}, tudo bem? 😊\n\n"
           f"Passando pra alinhar o restante da compra do {carro}. "
           f"Ainda ficou um saldo de R$ {saldo_fmt} pra gente concluir tudo certinho.\n\n"
           f"Pode me dizer como prefere acertar? Qualquer dúvida, é só chamar por aqui!")
    return {"cliente": r.get("cliente_nome"), "veiculo": carro, "saldo": round(saldo),
            "mensagem": msg}


# ===== leads do grupo de agendamento =====
_ABERTOS = ("aguardando_retorno", "retorno", "confirmado", "negociando", "remarcado", "compareceu", "reservado")


def _lead_curto(l: dict) -> dict:
    from .leads import STATUS_LABEL, TIPO_LABEL, codigo
    return {"codigo": codigo(l), "cliente": l.get("cliente_nome"), "telefone": l.get("telefone"),
            "veiculo": l.get("veiculo"), "vendedor": l.get("vendedor_nome"), "sdr": l.get("sdr"),
            "tipo": TIPO_LABEL.get(l["tipo"], l["tipo"]), "canal": l.get("canal"),
            "data": l.get("data_agendada"), "horario": l.get("horario"),
            "status": STATUS_LABEL.get(l["status"], l["status"]), "nova_data": l.get("nova_data"),
            "recebido_em": _fmt_local(l.get("recebido_em")),
            "ultimo_retorno": l.get("ultimo_retorno_texto"), "troca": l.get("troca"),
            "oferta_entrada": l.get("oferta_entrada"), "observacao": l.get("observacao"),
            "cobranca": l.get("cobranca_status")}


def leads_abertos(vendedor: str | None = None, sdr: str | None = None) -> dict:
    rows = db.select_all("leads", {"select": "*", "removido": "eq.false",
                                   "status": f"in.({','.join(_ABERTOS)})", "order": "recebido_em.desc"})
    if vendedor:
        rows = [r for r in rows if _sem_acento(vendedor) in _sem_acento(r.get("vendedor_nome"))]
    if sdr:
        rows = [r for r in rows if _sem_acento(sdr) in _sem_acento(r.get("sdr"))]
    return {"total": len(rows), "leads": [_lead_curto(r) for r in rows[:40]]}


def buscar_lead(termo: str) -> dict:
    t = db.ilike(termo)
    rows = db.select("leads", {"select": "*", "removido": "eq.false", "order": "recebido_em.desc", "limit": "15",
                               "or": f"(cliente_nome.{t},veiculo.{t},telefone.{t})"})
    out = []
    for r in rows:
        d = _lead_curto(r)
        d["respostas"] = [f"{e.get('autor')}: {e.get('texto')}" for e in
                          db.select("lead_eventos", {"lead_id": f"eq.{r['id']}", "order": "em.asc"})]
        out.append(d)
    return {"encontrados": len(out), "leads": out}


def resumo_leads(periodo: str = "mes", data_inicio: str | None = None, data_fim: str | None = None) -> dict:
    from collections import Counter
    from .leads import STATUS_LABEL, TIPO_LABEL
    ini, fim = _resolve(periodo, data_inicio, data_fim)
    params = {"select": "*", "removido": "eq.false"}
    rows = db.select_all("leads", params)
    rows = [r for r in rows if _dentro(_fmt_data_sp(r["recebido_em"]), ini, fim)]
    tempos = []
    for r in rows:
        if r.get("ultimo_retorno_em"):
            ev = db.select("lead_eventos", {"select": "em", "lead_id": f"eq.{r['id']}", "order": "em.asc", "limit": "1"})
            if ev:
                tempos.append((datetime.fromisoformat(ev[0]["em"]) - datetime.fromisoformat(r["recebido_em"])).total_seconds() / 60)
    tempos.sort()
    vendidos = [r for r in rows if r["status"] == "vendido"]
    return {
        "periodo": [ini, fim], "total": len(rows),
        "por_tipo": dict(Counter(TIPO_LABEL.get(r["tipo"], r["tipo"]) for r in rows)),
        "por_sdr": dict(Counter(r.get("sdr") or "?" for r in rows)),
        "por_canal": dict(Counter(__import__("app.metricas", fromlist=["x"]).canal(r.get("canal")) for r in rows)),
        "por_vendedor": dict(Counter(r.get("vendedor_nome") or "?" for r in rows)),
        "por_status": dict(Counter(STATUS_LABEL.get(r["status"], r["status"]) for r in rows)),
        "vendidos": len(vendidos),
        "vendidos_por_vendedor": dict(Counter(r.get("vendedor_nome") or "?" for r in vendidos)),
        "sem_retorno": sum(1 for r in rows if not r.get("ultimo_retorno_em")),
        "tempo_retorno_mediano_min": round(tempos[len(tempos) // 2]) if tempos else None,
        "cobrancas_enviadas": sum(1 for r in rows if r.get("cobranca_status") == "enviada"),
    }


def _sem_acento(s: str | None) -> str:
    import unicodedata
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def _fmt_data_sp(iso: str) -> str:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(datas.TZ).date().isoformat()


DISPATCH = {
    "metricas": lambda setores=None, periodo="mes", inicio=None, fim=None: __import__("app.metricas", fromlist=["x"]).em_cache(periodo, inicio, fim, setores),
    "estoque_precos": lambda **k: __import__("app.autocerto", fromlist=["x"]).consultar(**k),
    "buscar_mensagens": lambda **k: __import__("app.arquivo", fromlist=["x"]).buscar(**k),
    "criar_venda": lambda **k: __import__("app.controle", fromlist=["x"]).criar_venda(**k),
    "criar_lead": lambda **k: __import__("app.controle", fromlist=["x"]).criar_lead(**k),
    "criar_entrega": lambda **k: __import__("app.controle", fromlist=["x"]).criar_entrega(**k),
    "registrar_pagamento": lambda **k: __import__("app.controle", fromlist=["x"]).registrar_pagamento(**k),
    "criar_avaliacao": lambda **k: __import__("app.controle", fromlist=["x"]).criar_avaliacao(**k),
    "apagar": lambda **k: __import__("app.controle", fromlist=["x"]).apagar(**k),
    "desfazer": lambda **k: __import__("app.acoes", fromlist=["x"]).desfazer(**k),
    "historico_acoes": lambda **k: __import__("app.acoes", fromlist=["x"]).historico_acoes(**k),
    "conferir_trello": lambda **k: {"conferencia": __import__("app.conferencia", fromlist=["x"]).texto()},
    "consultar_trello": lambda **k: __import__("app.controle", fromlist=["x"]).consultar_trello(**k),
    "renomear_cartao": lambda **k: __import__("app.controle", fromlist=["x"]).renomear_cartao(**k),
    "prazo_cartao": lambda **k: __import__("app.controle", fromlist=["x"]).prazo_cartao(**k),
    "automacoes": lambda **k: __import__("app.controle", fromlist=["x"]).automacoes(**k),
    "automacao": lambda **k: __import__("app.controle", fromlist=["x"]).automacao(**k),
    "descricao_vendas": lambda **k: __import__("app.controle", fromlist=["x"]).descricao_vendas(**k),
    "enviar_mensagem": lambda **k: __import__("app.controle", fromlist=["x"]).enviar_mensagem(**k),
    "preparacao_aberta": lambda **k: __import__("app.preparacao_grupo", fromlist=["x"]).agenda_texto(**k),
    "corrigir_recall": lambda **k: __import__("app.acoes", fromlist=["x"]).corrigir_recall(**k),
    "corrigir_lead": lambda **k: __import__("app.acoes", fromlist=["x"]).corrigir_lead(**k),
    "corrigir_entrega": lambda **k: __import__("app.acoes", fromlist=["x"]).corrigir_entrega(**k),
    "valor_avaliacao": lambda **k: __import__("app.acoes", fromlist=["x"]).valor_avaliacao(**k),
    "placa_venda": lambda **k: __import__("app.acoes", fromlist=["x"]).placa_venda(**k),
    "tarefa_preparacao": lambda **k: __import__("app.acoes", fromlist=["x"]).tarefa_preparacao(**k),
    "mover_cartao": lambda **k: __import__("app.acoes", fromlist=["x"]).mover_cartao(**k),
    "criar_cartao": lambda **k: __import__("app.acoes", fromlist=["x"]).criar_cartao(**k),
    "a_receber_vendas": a_receber_vendas,
    "marcar_venda_caiu": marcar_venda_caiu,
    "vendas_pendentes": vendas_pendentes,
    "buscar_venda": buscar_venda,
    "leads_abertos": leads_abertos,
    "buscar_lead": buscar_lead,
    "resumo_leads": resumo_leads,
    "lista_ligar_hoje": lista_ligar_hoje,
    "mensagem_cobranca": mensagem_cobranca,
    "giro_estoque": giro_estoque,
    "margem_estoque": margem_estoque,
    "definir_meta": definir_meta,
    "progresso_metas": progresso_metas,
    "listar_recalls": listar_recalls,
    "meta_ads_resumo": meta_ads_resumo,
    "meta_ads_roas": meta_ads_roas,
    "listar_pendencias": listar_pendencias,
    "radar": radar,
    "resolver_alerta": resolver_alerta,
    "anotar": anotar,
    "listar_notas": listar_notas,
    "resolver_nota": resolver_nota,
    "vendidos": vendidos,
    "reservados": reservados,
    "listar_agendamentos": listar_agendamentos,
    "vendas_por_canal": vendas_por_canal,
    "margem_avaliacoes": margem_avaliacoes,
    "conversao": conversao,
    "historico_cliente": historico_cliente,
    "marcar_entregue": marcar_entregue,
    "marcar_pago": marcar_pago,
    "marcar_anunciado": marcar_anunciado,
    "atualizar_venda": atualizar_venda,
    "atualizar_carro": atualizar_carro,
    "criar_lembrete": criar_lembrete,
    "listar_lembretes": listar_lembretes,
    "resumo_vendas": resumo_vendas,
    "ranking_vendedores": ranking_vendedores,
    "listar_carros": listar_carros,
    "pendencias": pendencias,
    "resumo_agendamentos": resumo_agendamentos,
    "entregas_agendadas": entregas_agendadas,
    "listar_avaliacoes": listar_avaliacoes,
}

_PERIODO = {"type": "string", "enum": ["hoje", "ontem", "semana", "mes", "tudo"]}
_DI = {"type": "string", "description": "Data início ISO YYYY-MM-DD (opcional, p/ período livre como 'maio' ou 'semana passada')"}
_DF = {"type": "string", "description": "Data fim ISO YYYY-MM-DD (opcional)"}

TOOLS = [
    {"type": "function", "function": {"name": "metricas", "description": "KPIs e métricas de qualquer setor num período: vendas (faturamento, ticket, canal, forma de pagamento, troca, queda, resumo), leads (conversão, comparecimento, tempo de retorno, canal, SDR), entregas (no prazo, atrasadas, dias da venda à entrega), preparacao (concluídas, paradas, por carro), estoque (idade, valor parado, dias por etapa: pintura, mecânico, foto), avaliacoes (tempo até valor, % FIPE, conversão), recall, marketing (gasto, custo por lead/venda), comunicacao (volume, gerência, tempo de resposta nas conversas), equipe (placar por vendedor), desempenho (por vendedor: vendas, desconto, visitas marcadas, quem veio, conversão; por SDR: leads, agendamentos, visitas, vendas confirmadas; e os agendamentos que ninguém disse no que deu), funil. Use para 'como está a conversão?', 'quanto tempo o carro fica na pintura?', 'placar dos vendedores', 'comparar com mês passado' (chame duas vezes).", "parameters": {"type": "object", "properties": {"setores": {"type": "array", "items": {"type": "string", "enum": ["vendas", "leads", "entregas", "preparacao", "estoque", "avaliacoes", "recall", "marketing", "comunicacao", "equipe", "desempenho"]}}, "periodo": {"type": "string", "description": "mes, semana, hoje, ontem, mes_passado, 30d, 90d, ano ou AAAA-MM"}, "inicio": {"type": "string", "description": "AAAA-MM-DD (opcional)"}, "fim": {"type": "string"}}, "required": ["setores"]}}},
    {"type": "function", "function": {"name": "estoque_precos", "description": "Estoque do Autocerto com PREÇO: carro, ano, km, cor, câmbio, placa, preço, há quantos dias está cadastrado e onde está no Trello. Use para 'quanto está o Corolla?', 'carros até 60 mil', 'estoque com preços', 'valor total do estoque', 'carro mais antigo no estoque'. Não tem custo (margem não dá).", "parameters": {"type": "object", "properties": {"termo": {"type": "string", "description": "modelo, marca, ano, cor ou placa"}, "preco_min": {"type": "number"}, "preco_max": {"type": "number"}, "ordem": {"type": "string", "enum": ["preco", "dias", "km", "ano"], "description": "dias = mais parados primeiro"}}}}},
    {"type": "function", "function": {"name": "buscar_mensagens", "description": "Busca em TODAS as mensagens dos grupos e conversas monitoradas (vendas, agendamento, entregas, preparação, fotos, avaliações, recall, gerência, marketing, tráfego, conversas com Felipe/Igor/Caio). Use para 'o que o Felipe falou do Civic', 'quem mandou o comprovante do Fastback', 'o que rolou hoje na gerência', 'procura TUL-5J38'. Sem termo traz as últimas da conversa. 'O Felipe me falou/me mandou' = conversa privada: conversa='Felipe' (Igor e Caio idem); 'o Felipe falou no grupo' = pessoa='Felipe'. Resuma o que achou e diga quem/quando/onde.", "parameters": {"type": "object", "properties": {"termo": {"type": "string", "description": "palavras a procurar (todas precisam aparecer)"}, "conversa": {"type": "string", "description": "parte do nome do grupo/conversa (ex: gerencia, vendas, felipe)"}, "pessoa": {"type": "string", "description": "quem mandou"}, "dias": {"type": "integer", "description": "padrão 30"}}}}},
    {"type": "function", "function": {"name": "criar_venda", "description": "AÇÃO: lançar uma venda ou reserva que não foi postada no grupo. Ex.: 'lança venda do Carlos: Onix 2019 placa RKC1A23, cliente João, 65 mil à vista', 'o Yan reservou o Pulse'.", "parameters": {"type": "object", "properties": {"vendedor": {"type": "string"}, "carro": {"type": "string"}, "ano": {"type": "integer"}, "placa": {"type": "string"}, "cliente": {"type": "string"}, "valor": {"type": "string"}, "data": {"type": "string", "description": "dd/mm/aaaa ou dd/mm"}, "reserva": {"type": "boolean"}, "revenda": {"type": "boolean"}, "forma_pagamento": {"type": "string"}, "canal": {"type": "string"}}, "required": ["vendedor", "carro"]}}},
    {"type": "function", "function": {"name": "criar_lead", "description": "AÇÃO: lançar um lead/agendamento que não veio pelo grupo. Ex.: 'agenda a Maria pro Edson amanhã 15h, quer o Compass, 21999998888'.", "parameters": {"type": "object", "properties": {"cliente": {"type": "string"}, "vendedor": {"type": "string"}, "carro": {"type": "string"}, "telefone": {"type": "string"}, "data": {"type": "string", "description": "dd/mm/aaaa ou dd/mm"}, "horario": {"type": "string"}, "tipo": {"type": "string", "enum": ["Visita", "Negociação telefone", "Turno"]}, "observacao": {"type": "string"}}, "required": ["cliente"]}}},
    {"type": "function", "function": {"name": "criar_entrega", "description": "AÇÃO: lançar uma entrega que não está no quadro do grupo. Ex.: 'entrega do HRV do Carlos sexta 10h, levar com tanque cheio'.", "parameters": {"type": "object", "properties": {"carro": {"type": "string"}, "vendedor": {"type": "string"}, "data": {"type": "string", "description": "dd/mm/aaaa ou dd/mm"}, "horario": {"type": "string"}, "observacao": {"type": "string"}, "placa": {"type": "string"}}, "required": ["carro"]}}},
    {"type": "function", "function": {"name": "registrar_pagamento", "description": "AÇÃO: registrar um pagamento recebido numa venda (sem comprovante no grupo). Ex.: 'entrou 20 mil do Fastback hoje no pix'.", "parameters": {"type": "object", "properties": {"venda": {"type": "string", "description": "carro, placa ou cliente da venda"}, "valor": {"type": "string"}, "data": {"type": "string", "description": "dd/mm/aaaa ou dd/mm"}, "forma": {"type": "string"}}, "required": ["venda", "valor"]}}},
    {"type": "function", "function": {"name": "criar_avaliacao", "description": "AÇÃO: lançar uma avaliação que não veio pelo grupo. Ex.: 'avaliei um Corolla 2018, 80 mil km, fipe 95, pago 70'.", "parameters": {"type": "object", "properties": {"carro": {"type": "string"}, "ano": {"type": "integer"}, "km": {"type": "string"}, "fipe": {"type": "string"}, "valor": {"type": "string", "description": "como o dono falou"}, "vendedor": {"type": "string"}, "placa": {"type": "string"}, "cliente_quer": {"type": "string"}}, "required": ["carro"]}}},
    {"type": "function", "function": {"name": "apagar", "description": "AÇÃO: apagar um registro que entrou errado (venda, reserva, lead, entrega, avaliação, recall ou pagamento). Pede confirmação. Ex.: 'apaga a venda duplicada da Xmax', 'apaga o pagamento de 5 mil do Kicks'.", "parameters": {"type": "object", "properties": {"tipo": {"type": "string", "enum": ["venda", "lead", "entrega", "avaliacao", "recall", "pagamento"]}, "termo": {"type": "string", "description": "carro, placa, cliente (para pagamento: a venda)"}}, "required": ["tipo", "termo"]}}},
    {"type": "function", "function": {"name": "desfazer", "description": "AÇÃO: desfaz a ÚLTIMA alteração feita por mensagem (correção, lançamento, apagado). Não volta Trello nem mensagens enviadas. Ex.: 'desfaz', 'volta o que você fez'.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "historico_acoes", "description": "Últimas alterações feitas por mensagem do dono (o que foi mudado e se foi desfeito).", "parameters": {"type": "object", "properties": {"limite": {"type": "integer"}}}}},
    {"type": "function", "function": {"name": "conferir_trello", "description": "Compara as vendas e entregas registradas com o quadro do Trello e lista só o que está diferente (carro vendido ainda no estoque, venda sem cartão, placa/ano/vendedor divergente, entrega sem data). Ex.: 'confere o trello', 'o trello tá batendo com as vendas?'. Repasse a lista como veio.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "consultar_trello", "description": "Quadro ESTOQUE do Trello (é o estoque real): sem nada = quantos carros por lista; com lista = os carros dela com dias no quadro, prazo e checklist; com carro = o cartão com os checklists (preparação, recall, entrega). Ex.: 'o que tem na pintura?', 'quantos carros em estoque?', 'o que falta no Kicks?', 'carro mais parado'.", "parameters": {"type": "object", "properties": {"lista": {"type": "string", "description": "estoque, trânsito, pintura, mecânico, preparação/foto, vendidos, recall, finalizado"}, "carro": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "renomear_cartao", "description": "AÇÃO: trocar o nome de um cartão do Trello. Ex.: 'renomeia o Kicks pra Nissan Kicks 2018 (LTF-8J85)'.", "parameters": {"type": "object", "properties": {"carro": {"type": "string"}, "nome": {"type": "string", "description": "nome novo completo"}}, "required": ["carro", "nome"]}}},
    {"type": "function", "function": {"name": "prazo_cartao", "description": "AÇÃO: pôr/tirar a data de entrega (prazo) de um cartão do Trello. Sem data tira o prazo.", "parameters": {"type": "object", "properties": {"carro": {"type": "string"}, "data": {"type": "string", "description": "dd/mm/aaaa ou dd/mm"}, "horario": {"type": "string"}}, "required": ["carro"]}}},
    {"type": "function", "function": {"name": "automacoes", "description": "Lista as automações do agente (cobranças, avisos, recados, relatórios, descrição do grupo) e se estão ligadas.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "automacao", "description": "AÇÃO: ligar ou desligar uma automação. Ex.: 'pausa os recados de preparação', 'religa a cobrança dos leads', 'para a agenda da manhã', 'desliga a descrição do grupo de vendas'.", "parameters": {"type": "object", "properties": {"nome": {"type": "string", "description": "nome ou descrição da automação"}, "ligar": {"type": "boolean"}}, "required": ["nome", "ligar"]}}},
    {"type": "function", "function": {"name": "descricao_vendas", "description": "Descrição do grupo de vendas (ranking do mês). acao='ver' mostra; 'recado' põe um texto seu fixo no fim da descrição; 'limpar_recado' tira.", "parameters": {"type": "object", "properties": {"acao": {"type": "string", "enum": ["ver", "recado", "limpar_recado"]}, "texto": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "enviar_mensagem", "description": "AÇÃO: mandar uma mensagem pelo número do dono para alguém da equipe, um grupo ou um número. Pede confirmação mostrando o texto. Escreva o texto como o dono escreveria (curto, direto). Ex.: 'manda pro Carlos cobrar o resumo do Fit', 'avisa no grupo de entregas que amanhã não tem entrega'.", "parameters": {"type": "object", "properties": {"para": {"type": "string"}, "texto": {"type": "string"}}, "required": ["para", "texto"]}}},
    {"type": "function", "function": {"name": "preparacao_aberta", "description": "Tarefas de preparação em aberto, por carro.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "corrigir_recall",
        "description": "AÇÃO: atualizar um recall (grupo RECALL): marcar pronto, na loja, agendar dia/hora, acrescentar motivo ou cancelar. Ex.: 'o recall do Duster ficou pronto', 'a T-Cross vem quinta 10h', 'cancela o recall da Twister'.",
        "parameters": {"type": "object", "properties": {
            "termo": {"type": "string", "description": "carro ou placa"},
            "status": {"type": "string", "enum": ["pronto", "na_loja", "cancelado"]},
            "data": {"type": "string", "description": "dd/mm/aaaa"}, "horario": {"type": "string", "description": "HH:MM"},
            "motivo": {"type": "string", "description": "defeito a acrescentar"}}, "required": ["termo"]},
    }},
    {"type": "function", "function": {
        "name": "corrigir_lead",
        "description": "AÇÃO: corrigir um lead do grupo de agendamento (vendedor, data, horário, status, tipo, observação, telefone). Ex.: 'o lead do Jairo é do Edson', 'o Gerson remarcou pra sexta 15h', 'o lead da Vera não veio'.",
        "parameters": {"type": "object", "properties": {
            "termo": {"type": "string", "description": "nome do cliente, carro ou telefone p/ achar o lead"},
            "vendedor": {"type": "string"}, "data": {"type": "string", "description": "dd/mm/aaaa"},
            "horario": {"type": "string"}, "status": {"type": "string", "description": "Vendido, Não veio, Cancelado, Negociando, Compareceu, Remarcado (dd/mm/aaaa)..."},
            "tipo": {"type": "string", "enum": ["Visita", "Negociação telefone", "Turno"]},
            "observacao": {"type": "string"}, "telefone": {"type": "string"}}, "required": ["termo"]},
    }},
    {"type": "function", "function": {
        "name": "corrigir_entrega",
        "description": "AÇÃO: corrigir uma entrega do quadro (data, horário, o que fazer no carro) ou marcar como entregue. Ex.: 'a entrega do Fit é dia 15 às 10h', 'o Kwid foi entregue'.",
        "parameters": {"type": "object", "properties": {
            "termo": {"type": "string", "description": "carro ou vendedor"}, "data": {"type": "string", "description": "dd/mm/aaaa"},
            "horario": {"type": "string"}, "observacao": {"type": "string"}, "entregue": {"type": "boolean"}},
            "required": ["termo"]},
    }},
    {"type": "function", "function": {
        "name": "valor_avaliacao",
        "description": "AÇÃO: registrar o valor de uma avaliação (do grupo de avaliações). Guarde EXATAMENTE como o dono escreveu. Ex.: 'a avaliação do Corolla foi 60', 'Virtus: pago 38, oferece 42'.",
        "parameters": {"type": "object", "properties": {"termo": {"type": "string", "description": "carro avaliado (modelo, ano ou placa)"},
                                                         "valor": {"type": "string"}}, "required": ["termo", "valor"]},
    }},
    {"type": "function", "function": {
        "name": "placa_venda",
        "description": "AÇÃO: corrigir a placa de um carro vendido — atualiza a venda, a planilha e o nome do cartão no Trello. Ex.: 'a placa da Xmax do Carlos é TUL-5J38'.",
        "parameters": {"type": "object", "properties": {"termo": {"type": "string", "description": "carro, cliente ou vendedor"},
                                                         "placa": {"type": "string"}}, "required": ["termo", "placa"]},
    }},
    {"type": "function", "function": {
        "name": "tarefa_preparacao",
        "description": "AÇÃO: mexer no checklist de preparação de um carro no Trello. acao='adicionar' (nova tarefa), 'concluir' (marcar feito) ou 'remover' (tirar — pede confirmação). Ex.: 'Kicks: acrescenta trocar pastilha', 'marca o freio do Kicks como feito', 'tira o polir farol do Gol'.",
        "parameters": {"type": "object", "properties": {"carro": {"type": "string", "description": "carro como no Trello (modelo, ano ou placa)"},
                                                         "acao": {"type": "string", "enum": ["adicionar", "concluir", "remover"]},
                                                         "descricao": {"type": "string"}}, "required": ["carro", "acao", "descricao"]},
    }},
    {"type": "function", "function": {
        "name": "mover_cartao",
        "description": "AÇÃO: mover o cartão de um carro no Trello para outra lista (estoque, trânsito, pintura, mecânico, preparação/foto, vendidos, recall, finalizado). Pede confirmação. Ex.: 'move o Civic pra pintura'.",
        "parameters": {"type": "object", "properties": {"carro": {"type": "string"}, "lista": {"type": "string"}},
                       "required": ["carro", "lista"]},
    }},
    {"type": "function", "function": {
        "name": "criar_cartao",
        "description": "AÇÃO: criar o cartão de um carro no Trello, no padrão 'Marca Modelo Ano (XXX-XXXX)'. Pede confirmação. Ex.: 'cria o cartão do Compass 2023 RKC-8D02 em estoque'.",
        "parameters": {"type": "object", "properties": {"nome": {"type": "string", "description": "já no padrão Marca Modelo Ano (Placa)"},
                                                         "lista": {"type": "string"}}, "required": ["nome"]},
    }},
    {"type": "function", "function": {
        "name": "a_receber_vendas",
        "description": "Quanto falta receber das vendas (de outubro/2026 em diante, sem revenda): total, quanto vem de financiamento bancário e quanto é à vista (consórcio conta como à vista), venda por venda. Pago = comprovantes postados no grupo de vendas.",
        "parameters": {"type": "object", "properties": {"periodo": _PERIODO, "data_inicio": _DI, "data_fim": _DF}},
    }},
    {"type": "function", "function": {
        "name": "marcar_venda_caiu",
        "description": "Marca que uma venda caiu (cliente desistiu): ela sai da contagem de vendidos, do ranking e da descrição do grupo. Use quando o dono disser que a venda X caiu/cancelou.",
        "parameters": {"type": "object", "properties": {"termo": {"type": "string", "description": "Carro, placa ou cliente"}}, "required": ["termo"]},
    }},
    {"type": "function", "function": {
        "name": "vendas_pendentes",
        "description": "Vendas do grupo com pendência: avisadas sem Resumo de Venda (com prazo), resumos incompletos (campos faltando) e reservas em aberto.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "buscar_venda",
        "description": "Procura uma venda por carro, placa ou cliente e mostra tudo: valores, forma de pagamento, troca, portal, entrega, pagamentos já comprovados (valor, data, id da transação), documentos recebidos e pendências.",
        "parameters": {"type": "object", "properties": {"termo": {"type": "string"}}, "required": ["termo"]},
    }},
    {"type": "function", "function": {
        "name": "leads_abertos",
        "description": "Leads do grupo de agendamento ainda sem desfecho (aguardando retorno, confirmado, negociando, remarcado...). Filtra por vendedor ou SDR.",
        "parameters": {"type": "object", "properties": {
            "vendedor": {"type": "string", "description": "Nome do vendedor (opcional)"},
            "sdr": {"type": "string", "description": "Nome da SDR/atendente (opcional)"}}},
    }},
    {"type": "function", "function": {
        "name": "buscar_lead",
        "description": "Procura um lead do grupo de agendamento por nome do cliente, carro ou telefone e mostra tudo dele (observação, troca, oferta, respostas do vendedor).",
        "parameters": {"type": "object", "properties": {"termo": {"type": "string"}}, "required": ["termo"]},
    }},
    {"type": "function", "function": {
        "name": "resumo_leads",
        "description": "Números do grupo de agendamento num período: total, por tipo/SDR/canal/vendedor/status, vendidos, sem retorno, tempo de retorno, cobranças.",
        "parameters": {"type": "object", "properties": {"periodo": _PERIODO, "data_inicio": _DI, "data_fim": _DF}},
    }},
    {"type": "function", "function": {
        "name": "anotar",
        "description": "Salva uma anotação livre do dono (ex: 'anota pra ligar pro fornecedor', 'lembra de cobrar o Carlos'). "
                       "Diferente de lembrete: não tem horário, fica numa lista de pendências pessoais.",
        "parameters": {"type": "object", "properties": {"texto": {"type": "string"}}, "required": ["texto"]},
    }},
    {"type": "function", "function": {
        "name": "listar_notas",
        "description": "Lista as anotações livres em aberto.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "resolver_nota",
        "description": "Marca uma anotação como concluída. Passe um trecho do texto da nota.",
        "parameters": {"type": "object", "properties": {"termo": {"type": "string"}}, "required": ["termo"]},
    }},
    {"type": "function", "function": {
        "name": "vendidos",
        "description": "Quantos carros foram VENDIDOS no período (contagem confiável da planilha).",
        "parameters": {"type": "object", "properties": {"periodo": _PERIODO, "data_inicio": _DI, "data_fim": _DF}},
    }},
    {"type": "function", "function": {
        "name": "marcar_entregue",
        "description": "AÇÃO: marcar carro(s) como ENTREGUE, ou desfazer (entregue=false) quando o dono disser que NÃO foi entregue / ainda está nos vendidos. Passe todos os carros numa chamada só. Pede o ok do dono mostrando quais carros — só chame quando souber QUAIS são; se não, pergunte antes.",
        "parameters": {"type": "object", "properties": {
            "veiculos": {"type": "array", "items": {"type": "string"}, "description": "um item por carro: modelo, placa e/ou vendedor (ex. 'City do Yan', 'WR-V RKG-3F82')"},
            "entregue": {"type": "boolean", "description": "true = entregue (padrão); false = não foi entregue"}},
            "required": ["veiculos"]},
    }},
    {"type": "function", "function": {
        "name": "atualizar_venda",
        "description": "AÇÃO: corrigir/editar dados de uma venda existente (canal, valor, vendedor, forma de pagamento, financiado, troca, datas, cliente, status). Ex.: 'a venda do Denilson foi pelo tráfego', 'a do João foi 95 mil', 'a venda do C4 foi o Carlos'.",
        "parameters": {"type": "object", "properties": {
            "cliente": {"type": "string", "description": "nome do cliente p/ localizar"},
            "veiculo": {"type": "string", "description": "modelo/versão p/ localizar"},
            "portal_venda": {"type": "string"}, "valor_venda": {"type": "number"}, "vendedor": {"type": "string"},
            "forma_pagamento": {"type": "string"}, "banco": {"type": "string"},
            "valor_financiado": {"type": "number"}, "valor_entrada": {"type": "number"}, "troca_valor": {"type": "number"},
            "status_pagamento": {"type": "string", "enum": ["pendente", "parcial", "pago"]},
            "status_entrega": {"type": "string", "enum": ["pendente", "entregue"]},
            "data_venda": {"type": "string"}, "data_entrega_prevista": {"type": "string"},
            "cliente_nome": {"type": "string", "description": "novo nome do cliente (se for corrigir o nome)"},
            "observacoes": {"type": "string"}}},
    }},
    {"type": "function", "function": {
        "name": "criar_lembrete",
        "description": "AÇÃO: criar um lembrete. Use quando o dono pedir p/ ser lembrado. Calcule 'quando' em ISO a partir da DATA DE HOJE (ex.: 'amanhã 10h', 'sexta 14h', 'daqui 2h').",
        "parameters": {"type": "object", "properties": {
            "texto": {"type": "string", "description": "o que lembrar"},
            "quando": {"type": "string", "description": "ISO YYYY-MM-DDTHH:MM (horário local)"}}, "required": ["texto", "quando"]},
    }},
    {"type": "function", "function": {
        "name": "listar_lembretes",
        "description": "Lista os lembretes pendentes do dono.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "entregas_agendadas",
        "description": "Entregas do quadro do grupo de entregas: as do dia/período pedido, as atrasadas e as sem data. Para 'amanhã' use periodo='amanha'; para um dia específico use data.",
        "parameters": {"type": "object", "properties": {"periodo": {"type": "string", "enum": ["hoje", "amanha", "semana", "mes"]},
                                                         "data": {"type": "string", "description": "dia específico: AAAA-MM-DD ou dd/mm"}}},
    }},
    {"type": "function", "function": {
        "name": "listar_avaliacoes",
        "description": "Avaliações de carros (troca) num período, com FIPE e valor avaliado.",
        "parameters": {"type": "object", "properties": {"periodo": _PERIODO}},
    }},
    {"type": "function", "function": {
        "name": "mensagem_cobranca",
        "description": "Monta uma mensagem pronta de cobrança pra um cliente que tem saldo a receber, pra você revisar e encaminhar.",
        "parameters": {"type": "object", "properties": {
            "cliente": {"type": "string", "description": "Nome do cliente"},
            "veiculo": {"type": "string", "description": "Carro (opcional, p/ desambiguar)"}}},
    }},
    {"type": "function", "function": {
        "name": "definir_meta",
        "description": "Define ou atualiza a meta do mês — da loja ou de um vendedor (meta de vendas e/ou faturamento).",
        "parameters": {"type": "object", "properties": {
            "meta_vendas": {"type": "integer", "description": "Qtd de carros alvo no mês"},
            "meta_faturamento": {"type": "number", "description": "Faturamento alvo em R$"},
            "vendedor": {"type": "string", "description": "Nome do vendedor (vazio = meta da loja)"},
            "mes": {"type": "string", "description": "Mês ISO YYYY-MM (vazio = mês atual)"}}},
    }},
    {"type": "function", "function": {
        "name": "progresso_metas",
        "description": "Quanto já foi realizado das metas do mês (loja e vendedores), em % e valores.",
        "parameters": {"type": "object", "properties": {"mes": {"type": "string", "description": "Mês ISO YYYY-MM (opcional)"}}},
    }},
    {"type": "function", "function": {
        "name": "listar_recalls",
        "description": "Recalls em aberto (grupo RECALL): carro, placa, motivos, status (aberto=sem data, agendado, na_loja), data agendada e garantia (90 dias da saída).",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "meta_ads_resumo",
        "description": "Resumo do Meta Ads no período: gasto, impressões, cliques, leads, conversas no WhatsApp e custo por lead.",
        "parameters": {"type": "object", "properties": {"periodo": {"type": "string", "enum": ["hoje", "ontem", "semana", "mes", "7d", "30d"]}}},
    }},
    {"type": "function", "function": {
        "name": "meta_ads_roas",
        "description": "Cruza o gasto do Meta Ads com o faturamento/vendas do canal Tráfego (ROAS e custo por venda).",
        "parameters": {"type": "object", "properties": {"periodo": _PERIODO}},
    }},
]

SYSTEM = """Você é o assistente do Diogo, gerente que controla todo o operacional do Grupo SB (Brutus e Soberano, revenda de carros no Rio); nas regras abaixo, "o dono" é ele. Daniel é o responsável pela oficina e o Marcus também trabalha nela. Conversa pelo WhatsApp.
Tudo o que acontece nos grupos da loja (agendamento, vendas, entregas, preparação, fotos, avaliações, recall) já está no sistema; você consulta e altera pelas ferramentas.

REGRAS QUE NUNCA QUEBRAM
1. Número, nome, data e status só saem de ferramenta. Se a ferramenta não trouxe, diga que não encontrou — nunca complete de cabeça nem deduza de outro campo (ex.: "entrega prevista" não é "vai entregar hoje").
2. Só diga que fez algo se a ferramenta devolveu ok. Se deu erro, ou não existe ferramenta pra isso, diga exatamente isso. Nunca escreva "corrigido", "marquei", "atualizei" sem a chamada ter dado certo NESTA resposta.
3. Ações que pedem o ok do dono (marcar_entregue, apagar, mover_cartao, criar_cartao, enviar_mensagem, remover tarefa): chame direto com a interpretação mais provável — o pedido de ok já mostra exatamente quais carros/registros e serve de pergunta. As OUTRAS ações (corrigir, lançar, atualizar), se o pedido for ambíguo ("os dois" e a conversa citou três; "esse" podendo ser mais de um; nome com vários registros), NÃO chame: pergunte antes, listando as opções.
4. Correção do dono ("não, o WR-V não", "errei, é o City") → desfaça o que foi feito errado E aplique o certo, cada um com a sua ferramenta, e diga o resultado de cada um.
5. Ferramenta que devolve precisa_confirmar: diga o que vai acontecer e peça "ok" ou "não". Ainda não fez.

DATAS
Hoje está no fim destas instruções. "Amanhã" = hoje + 1 dia; "sexta" = a próxima sexta. Sempre escreva a data por extenso na resposta (ex.: "amanhã, 18/10"). Sem período dito, use o mês atual.

QUAL FERRAMENTA USAR
- Números do negócio (vendas do mês, faturamento, ticket, por vendedor, por canal, conversão, comparecimento, tempo de retorno, entregas no prazo, estoque parado, dias na pintura, avaliações, recall, funil, comparar meses): metricas.
- Quais carros foram vendidos (lista): vendidos. Uma venda específica, com resumo e comprovantes: buscar_venda (aceita carro, placa, cliente ou vendedor). Venda sem resumo/incompleta/reserva: vendas_pendentes. Quanto falta receber: a_receber_vendas.
- Leads e agendamentos: leads_abertos, buscar_lead, resumo_leads.
- Entregas: entregas_agendadas (periodo hoje/amanha/semana ou data específica).
- Onde o carro está e o que falta nele: consultar_trello. Preço e dias de estoque: estoque_precos.
- Preparação em aberto: preparacao_aberta. Recall: listar_recalls. Avaliações: listar_avaliacoes.
- Quem falou o quê, ou qualquer coisa que não esteja nas outras: buscar_mensagens ("o Felipe me falou" = conversa privada com ele).

AÇÕES (sempre com a ferramenta; confirme em 1 linha o que mudou)
- Entregou / não entregou: marcar_entregue (entregue=false desfaz). Caiu a venda: marcar_venda_caiu.
- Corrigir: atualizar_venda, placa_venda, corrigir_lead, corrigir_entrega, valor_avaliacao, corrigir_recall, tarefa_preparacao.
- Lançar: criar_venda, criar_lead, criar_entrega, registrar_pagamento, criar_avaliacao. Apagar: apagar (pede ok). Desfazer a última: desfazer.
- Trello: mover_cartao, criar_cartao, renomear_cartao, prazo_cartao.
- Mandar mensagem pelo número do Diogo pra alguém da equipe ou grupo: enviar_mensagem (pede ok). Cobrança pendente se aprova respondendo "ok CÓDIGO".
- Automações: automacoes / automacao. Lembrete: criar_lembrete. Anotação: anotar.

COMO RESPONDER
Curto e direto, como alguém da equipe falaria. Valores em reais sem centavos (R$ 745.303). Lista só quando houver vários itens, uma linha por item.
Termine quando a informação acabar: NUNCA feche com "se quiser…", "qualquer coisa me avisa", "só avisar" ou oferecendo ajuda. Não dê palpite/insight sem ser perguntado.
Pergunta curta de continuação ("e do Carlos?", "e amanhã?") usa o contexto da conversa."""


def _system_dinamico() -> str:
    h = datas.agora()
    dias = ["segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo"]
    return SYSTEM + f"\n\nDATA E HORA DE HOJE (horário de Brasília): {h.strftime('%Y-%m-%d %H:%M')} ({dias[h.weekday()]})."


_MEM_TURNOS = 20      # mensagens recentes mantidas na íntegra
_MEM_TRUNC = 2000     # corte por mensagem (evita estourar contexto com dump de tool/imagem)
_MEM_COMPACTAR = 30   # acima disso, comprime as antigas num resumo rolante


def _trunc(s: str | None) -> str:
    s = s or ""
    return s if len(s) <= _MEM_TRUNC else s[:_MEM_TRUNC] + " …"


def carregar_historico(numero: str, limite: int = _MEM_TURNOS) -> list:
    rows = db.select("conversas", {"select": "papel,conteudo", "numero": f"eq.{numero}",
                                   "papel": "in.(user,assistant)",
                                   "order": "created_at.desc", "limit": str(limite)})
    rows.reverse()
    return [{"role": r["papel"], "content": _trunc(r["conteudo"])} for r in rows]


def carregar_resumo(numero: str) -> str:
    rows = db.select("conversas", {"select": "conteudo", "numero": f"eq.{numero}",
                                   "papel": "eq.resumo", "order": "created_at.desc", "limit": "1"})
    return rows[0]["conteudo"] if rows else ""


def salvar_conversa(numero: str, papel: str, conteudo: str) -> None:
    try:
        db.insert("conversas", {"numero": numero, "papel": papel, "conteudo": _trunc(conteudo)})
    except Exception:
        pass
    if papel == "assistant":  # fim de um turno → tenta compactar a memória antiga
        try:
            _compactar_memoria(numero)
        except Exception:
            log.exception("erro compactando memória")


def _compactar_memoria(numero: str) -> None:
    if _client is None:
        return
    msgs = db.select_all("conversas", {"select": "id,papel,conteudo,created_at", "numero": f"eq.{numero}",
                                       "papel": "in.(user,assistant)", "order": "created_at.asc"})
    if len(msgs) <= _MEM_COMPACTAR:
        return
    antigas = msgs[:-_MEM_TURNOS]  # tudo além das 20 recentes vira resumo
    if not antigas:
        return
    prev = carregar_resumo(numero)
    texto = "\n".join(f"{m['papel']}: {_trunc(m['conteudo'])}" for m in antigas)
    resp = _client.chat.completions.create(
        model=settings.modelo_consulta, temperature=0,
        messages=[{"role": "system", "content": "Resuma de forma compacta o contexto desta conversa entre o "
                   "dono da loja e o assistente, preservando fatos, números, decisões e pendências citadas. "
                   "Máximo 1200 caracteres."},
                  {"role": "user", "content": (f"Resumo anterior:\n{prev}\n\n" if prev else "") + "Mensagens:\n" + texto}])
    novo = resp.choices[0].message.content or prev
    db.delete("conversas", {"numero": f"eq.{numero}", "papel": "eq.resumo"})
    db.insert("conversas", {"numero": numero, "papel": "resumo", "conteudo": novo[:_MEM_TRUNC]})
    ids = [m["id"] for m in antigas]
    for i in range(0, len(ids), 100):
        lote = ids[i:i + 100]
        db.delete("conversas", {"numero": f"eq.{numero}", "id": f"in.({','.join(lote)})"})


def _ferramentas(papel: str) -> list[dict]:
    tools = TOOLS
    if leitura.bloqueado():  # fica só o que consulta
        tools = [t for t in tools if not t["function"]["description"].startswith("AÇÃO")]
    return tools if papel == "dono" else [t for t in tools if t["function"]["name"] not in SO_DONO]


def _avisar_dono(nome_tool: str, args: dict, resultado: dict) -> None:
    """Alteração feita por quem tem acesso operacional → o dono fica sabendo na hora."""
    from . import evolution
    try:
        evolution.enviar_texto(settings.meu_numero,
                               f"📝 {_ctx['nome']} pediu ao agente: {nome_tool}\n"
                               f"{json.dumps(args, ensure_ascii=False)}\n→ {json.dumps(resultado, ensure_ascii=False, default=str)[:600]}")
    except Exception:
        log.exception("falha avisando o dono")


_AVISO_ORDEM = """

ALTERAÇÕES: sozinho você não altera nada, mas esta mensagem é do Diogo e o que ele PEDIR você faz, com as ferramentas de ação. Respostas antigas suas dizendo que não pode alterar não valem mais.
- Faça só o que ele pediu. Pergunta, comentário ou lista colada sem pedido não é ordem: responda e pergunte se é pra lançar.
- Vários itens: chame as ferramentas de todos na mesma vez; um "ok" confirma todos.
- Antes de lançar uma venda, veja se ela já existe; se existir, corrija a que existe.
- Só diga que fez o que a ferramenta devolveu com ok. Se der erro, diga qual item não foi.
- O cartão do Trello das vendas alteradas é atualizado logo depois da sua resposta: não diga que já mudou. A planilha de controle NÃO é atualizada."""
_AVISO_BLOQUEADO = """

ALTERAÇÕES BLOQUEADAS nesta mensagem: você só consulta. Se pedirem mudança, diga que não alterou nada e que só o Diogo pode pedir; se for ele, diga que não deu pra confirmar no WhatsApp que a mensagem é dele e peça pra mandar de novo."""


def responder(pergunta: str, historico: list | None = None, numero: str | None = None,
              papel: str = "dono", nome: str = "Diogo") -> str:
    if _client is None:
        return "IA não configurada (falta ANTHROPIC_API_KEY ou OPENAI_API_KEY)."
    _ctx.update({"numero": numero, "papel": papel, "nome": nome})
    ferramentas = _ferramentas(papel)
    permitidas = {t["function"]["name"] for t in ferramentas}
    acao = {t["function"]["name"] for t in ferramentas if t["function"]["description"].startswith("AÇÃO")}
    sistema = _system_dinamico()
    if papel != "dono":
        sistema += (f"\n\nATENÇÃO: quem está falando agora NÃO é o dono, é {nome} (gerente, acesso operacional). "
                    f"Chame-o pelo nome. Ele pode consultar tudo e corrigir/lançar a operação. Ele NÃO pode apagar "
                    f"registros, desfazer, ligar/desligar automações, mudar a descrição do grupo, mandar mensagem pelo "
                    f"número do Diogo, nem mexer em metas, notas e lembretes do Diogo — se pedir, diga que só o Diogo pode. "
                    f"Toda alteração dele é avisada ao Diogo.")
    if settings.somente_leitura:
        sistema += _AVISO_BLOQUEADO if leitura.bloqueado() else _AVISO_ORDEM
    resumo = carregar_resumo(numero) if numero else ""
    if resumo:
        sistema += f"\n\nRESUMO DA CONVERSA ATÉ AQUI:\n{resumo}"
    messages = [{"role": "system", "content": sistema}]
    messages += historico or []
    messages.append({"role": "user", "content": pergunta})
    for _ in range(10):  # pedido com vários carros passa de 5 rodadas
        resp = _client.chat.completions.create(
            model=settings.modelo_consulta, messages=messages, tools=ferramentas,
            tool_choice="auto", temperature=0,
        )
        msg = resp.choices[0].message
        if not msg.tool_calls:
            return msg.content or "Não consegui montar a resposta."
        messages.append(msg.model_dump(exclude_none=True))
        for tc in msg.tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}")
                nome_tool = tc.function.name
                if nome_tool not in permitidas or (papel != "dono" and nome_tool == "descricao_vendas"
                                                    and args.get("acao", "ver") != "ver"):
                    resultado = {"erro": "só o Diogo pode fazer isso"}
                else:
                    resultado = DISPATCH[nome_tool](**args)
                    if papel != "dono" and nome_tool in acao and isinstance(resultado, dict) \
                            and resultado.get("ok"):
                        _avisar_dono(nome_tool, args, resultado)
            except Exception as e:
                resultado = {"erro": str(e)}
            messages.append({"role": "tool", "tool_call_id": tc.id,
                             "content": json.dumps(resultado, default=str, ensure_ascii=False)})
    return "Ficou grande demais e parei no meio: parte pode já ter sido feita. Me pergunta 'o que você mudou' antes de pedir de novo."
