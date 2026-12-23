"""Aprende o WhatsApp de quem já está cadastrado na equipe, na primeira mensagem da pessoa no grupo da função dela.
Só completa cadastro existente: nunca cria pessoa nem troca um contato já gravado. O dono é avisado de cada um."""
import logging
import re
import time

from . import db, evolution
from .config import settings
from .leads import _ascii, _texto, eh_formulario, parse_formulario

log = logging.getLogger("agente")

GRUPOS = {"sdr": {"agendamentos", "sdrs"}, "oficina": {"preparacao", "recall"}, "vendedor": {"vendas", "entregas"}}
RELER = 600  # segundos entre leituras de quem falta (cadastro novo entra sozinho)
FORMULARIOS = 2  # sem nome no WhatsApp: precisa assinar 2 formulários como ATENDENTE

_faltam: dict = {"em": 0.0, "pessoas": [], "lids": set()}
_assinou: dict = {}


def _carregar() -> None:
    if _faltam["em"] and time.monotonic() - _faltam["em"] < RELER:
        return
    todos = db.select("vendedores", {"select": "id,nome,apelidos,funcao,telefone,lid,ativo"})
    _faltam.update(em=time.monotonic(), lids={v["lid"] for v in todos if v.get("lid")},
                   pessoas=[v for v in todos if v.get("ativo") and not v.get("lid") and v["funcao"] in GRUPOS])


def _quem(nome: str | None, tipo: str) -> dict | None:
    """Cadastro sem contato que bate com o primeiro nome (ou apelido inteiro). Dúvida entre dois = ninguém."""
    palavras = re.findall(r"[a-z]+", _ascii(nome or ""))
    if not palavras:
        return None
    achados = [p for p in _faltam["pessoas"] if tipo in GRUPOS[p["funcao"]]
               and any(re.findall(r"[a-z]+", _ascii(n)) in (palavras[:1], palavras)
                       for n in [p["nome"], *(p.get("apelidos") or [])])]
    return achados[0] if len(achados) == 1 else None


def aprender(data: dict, grupo: dict) -> dict | None:
    try:
        key = data.get("key") or {}
        autor = key.get("participant") or ""
        if key.get("fromMe") or not autor or "@g.us" not in (key.get("remoteJid") or ""):
            return None
        tipo = "sdrs" if _ascii(grupo.get("nome") or "").startswith("sdr") else grupo.get("tipo")
        if not any(tipo in g for g in GRUPOS.values()):
            return None
        _carregar()
        contatos = [c for c in (autor, key.get("participantAlt"), key.get("participantPn")) if c]
        lid = next((c for c in contatos if c.endswith("@lid")), None)
        fone = next((c.split("@")[0].split(":")[0] for c in contatos if c.endswith("@s.whatsapp.net")), None)
        if not _faltam["pessoas"] or not lid or lid in _faltam["lids"]:
            return None
        pessoa = _quem(data.get("pushName"), tipo)
        if not pessoa and tipo == "agendamentos":
            texto = _texto(data.get("message") or {})
            if texto and eh_formulario(texto):
                p = _quem(parse_formulario(texto).get("sdr"), tipo)
                if p:
                    ids = _assinou.setdefault((lid, p["id"]), set())
                    ids.add(key.get("id"))
                    pessoa = p if len(ids) >= FORMULARIOS else None
        if not pessoa or (pessoa.get("telefone") and fone and pessoa["telefone"] != fone):
            return None
        campos = {"lid": lid, **({"telefone": fone} if fone and not pessoa.get("telefone") else {})}
        if not db.update("vendedores", campos, {"id": f"eq.{pessoa['id']}", "lid": "is.null"}):
            _faltam["em"] = 0.0
            return None
        _faltam["em"] = 0.0
        from . import arquivo
        arquivo._nomes.clear()
    except Exception:
        log.exception("falha aprendendo contato da equipe")
        return None
    try:
        evolution.enviar_texto(settings.meu_numero,
                               f"👤 Reconheci *{pessoa['nome']}* ({pessoa['funcao']}) no grupo {grupo.get('nome')} e "
                               f"gravei o WhatsApp{f' {fone}' if fone else ''}. Se não for a pessoa certa, me avise.")
    except Exception:
        log.exception("falha avisando contato da equipe")
    return {**pessoa, **campos}
