"""Cobrança do fim do dia: visitas sem resultado e vendas sem over/retorno, por vendedor.
A lista vai só para o dono; os vendedores recebem apenas depois que ele responde "cobrar"."""
import logging
from datetime import date, timedelta

from . import datas, db, evolution
from .config import settings
from .desempenho import _SEM_RESULTADO, dia_da_visita
from .leads import _ascii

log = logging.getLogger("agente")
DIAS = 7  # mais velho que isso o vendedor já não lembra; o dono marca pela Agenda do painel
MAX_DONO = 6


def _br(iso: str) -> str:
    return f"{iso[8:10]}/{iso[5:7]}"


def abertos() -> list[dict]:
    """[{nome, telefone, visitas: [texto], vendas: [texto]}] só de quem tem algo em aberto."""
    from . import vendas_grupo as vg
    hoje = datas.hoje_iso()
    desde = (date.fromisoformat(hoje) - timedelta(days=DIAS)).isoformat()
    equipe = {p["id"]: {"nome": p["nome"], "telefone": p.get("telefone"), "visitas": [], "vendas": []}
              for p in db.select("vendedores", {"select": "id,nome,telefone,ativo"}) if p.get("ativo")}
    outros = {"nome": "Sem vendedor", "telefone": None, "visitas": [], "vendas": []}
    leads = db.select_all("leads", {"select": "*", "removido": "eq.false", "tipo": "eq.visita",
                                    "status": f"in.({','.join(_SEM_RESULTADO)})"})
    for l in sorted(leads, key=lambda l: dia_da_visita(l) or ""):
        if desde <= (dia_da_visita(l) or "") <= hoje:
            equipe.get(l.get("vendedor_id"), outros)["visitas"].append(
                f"{_br(dia_da_visita(l))} {l.get('cliente_nome') or 'cliente'} ({l.get('veiculo') or 'carro não informado'})")
    vendas = db.select_all("vendas", {"select": "*", "removido": "eq.false", "origem": "eq.grupo",
                                      "status_venda": "eq.completa", "data_venda": f"gte.{desde}"})
    for v in vendas:
        falta = [] if v.get("revenda") else vg.falta_retorno_over(v)
        if falta:
            equipe.get(v.get("vendedor_id"), outros)["vendas"].append(f"{vg._carro(v)}: falta {' e '.join(falta)}")
    return [p for p in [*equipe.values(), outros] if p["visitas"] or p["vendas"]]


def texto_dono(itens: list[dict]) -> str:
    partes = [f"📋 *Fim do dia {datas.agora():%d/%m}*: o que ficou sem resposta nos últimos {DIAS} dias"]
    for p in itens:
        linhas = p["visitas"] + p["vendas"]
        resto = len(linhas) - MAX_DONO
        partes.append(f"*{p['nome']}* ({len(linhas)})\n" + "\n".join(f"• {x}" for x in linhas[:MAX_DONO])
                      + (f"\n… e mais {resto}" if resto > 0 else ""))
    exemplo = next((p["nome"] for p in itens if p["telefone"]), None)
    if exemplo:
        partes.append(f"Responda *cobrar* e eu mando a lista de cada vendedor pra ele, ou *cobrar {exemplo}* pra um só. "
                      "Sem resposta, não mando nada.")
    return "\n\n".join(partes)


def texto_vendedor(p: dict) -> str:
    partes = [f"Fala {p['nome']}! Ficou coisa sem resposta:"]
    if p["visitas"]:
        partes.append("*Visitas sem resultado*\n" + "\n".join(f"• {x}" for x in p["visitas"])
                      + "\nResponde no grupo citando a ficha: *veio*, *não veio*, *comprou* ou *remarcou dd/mm*.")
    if p["vendas"]:
        partes.append("*Vendas*\n" + "\n".join(f"• {x}" for x in p["vendas"])
                      + "\nManda o Resumo de Venda de novo no grupo com isso preenchido. Se não teve, escreve 0.")
    return "\n\n".join(partes)


def tentar_resolver(texto: str) -> str | None:
    """'cobrar', 'cobrar todos' ou 'cobrar Fulano' do dono. None = a mensagem é outra coisa."""
    r = _ascii(texto).strip(" .!")
    if r != "cobrar" and not r.startswith("cobrar "):
        return None
    alvo = r[len("cobrar"):].strip()
    itens = abertos()
    if alvo not in ("", "todos", "todo mundo", "a equipe", "equipe"):
        equipe = [_ascii(p["nome"]) for p in db.select("vendedores", {"select": "nome,ativo"}) if p.get("ativo")]
        if alvo not in equipe:
            return None  # "cobrar o cliente do City": segue para o assistente
        itens = [p for p in itens if _ascii(p["nome"]) == alvo]
    if not itens:
        return "Não tem nada em aberto pra cobrar."
    hoje, linhas = datas.hoje_iso(), []
    for p in itens:
        if not p["telefone"]:
            linhas.append(f"{p['nome']}: não tenho o telefone, não mandei")
            continue
        marca = {"tipo": f"cobranca_dia:{_ascii(p['nome'])}", "data": hoje}
        if db.insert_lock("relatorios_enviados", marca) is None:
            linhas.append(f"{p['nome']}: já cobrei hoje")
            continue
        try:
            evolution.enviar_por_coletor(p["telefone"], texto_vendedor(p))
            linhas.append(f"{p['nome']}: cobrado ({len(p['visitas']) + len(p['vendas'])})")
        except Exception:
            log.exception("falha cobrando %s", p["nome"])
            db.delete("relatorios_enviados", {k: f"eq.{v}" for k, v in marca.items()})
            linhas.append(f"{p['nome']}: não consegui mandar")
    return "\n".join(linhas)


def avisar_dono() -> bool:
    itens = abertos()
    if itens:
        evolution.enviar_texto(settings.meu_numero, texto_dono(itens))
    return bool(itens)
