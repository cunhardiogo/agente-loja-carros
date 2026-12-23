from app import db, leads, vendas_grupo

EQUIPE = [{"id": "c", "nome": "Carlos", "apelidos": [], "funcao": "vendedor", "telefone": "1", "lid": "c@lid"},
          {"id": "r", "nome": "Renata", "apelidos": [], "funcao": "sdr", "telefone": None, "lid": "r@lid"},
          {"id": "g", "nome": "Diogo", "apelidos": [], "funcao": "gerente", "telefone": None, "lid": None},
          {"id": "o", "nome": "Daniel", "apelidos": [], "funcao": "oficina", "telefone": "2", "lid": "o@lid"}]


def _banco(monkeypatch):
    def select(tabela, params=None):
        f = (params or {}).get("funcao")
        return [v for v in EQUIPE if not f or v["funcao"] in f[4:-1].split(",")]
    monkeypatch.setattr(db, "select", select)


def test_gerente_e_oficina_nao_viram_vendedor(monkeypatch):
    _banco(monkeypatch)
    assert vendas_grupo.vendedor_por_nome("Vendido pelo Carlos")["id"] == "c"
    assert vendas_grupo.vendedor_por_nome("Daniel, prepara o carro") is None
    assert vendas_grupo.vendedor_por_nome("Vendido, avisa o Diogo") is None
    assert vendas_grupo.vendedor_por_lid("o@lid") is None
    assert leads._vendedor("Daniel") is None and leads._vendedor("Carlos")["id"] == "c"


def test_mensagem_ainda_acha_a_oficina(monkeypatch):
    _banco(monkeypatch)
    assert vendas_grupo.vendedor_por_nome("Daniel", vendas_grupo.equipe())["telefone"] == "2"


# ===== aprender o contato sozinho =====
import pytest

from app import arquivo, equipe, evolution

SDRS = {"nome": "Sdr's", "tipo": "arquivo"}
AGENDA = {"nome": "Agendamento SDR SB", "tipo": "agendamentos"}
PREP = {"nome": "PREPARAÇÃO", "tipo": "preparacao"}


@pytest.fixture
def cadastro(monkeypatch):
    pessoas = [{"id": n, "nome": n, "apelidos": a, "funcao": f, "telefone": None, "lid": l, "ativo": True}
               for n, a, f, l in [("Raquel", [], "sdr", None), ("Bruna", [], "sdr", None), ("Renata", [], "sdr", "r@lid"),
                                  ("Marcus", ["Marcos"], "oficina", None), ("Diogo", [], "gerente", None)]]
    avisos = []

    def update(tabela, campos, params):
        alvo = [p for p in pessoas if f"eq.{p['id']}" == params["id"] and p["lid"] is None]
        for p in alvo:
            p.update(campos)
        return alvo
    monkeypatch.setattr(db, "select", lambda t, p=None: [dict(x) for x in pessoas])
    monkeypatch.setattr(db, "update", update)
    monkeypatch.setattr(evolution, "enviar_texto", lambda n, t: avisos.append(t))
    equipe._faltam.update(em=0.0, pessoas=[], lids=set())
    equipe._assinou.clear()
    arquivo._nomes.clear()
    return {p["nome"]: p for p in pessoas}, avisos


def _msg(lid, nome, texto="bom dia", mid="1", **key):
    return {"key": {"remoteJid": "1@g.us", "participant": lid, "id": mid, **key}, "pushName": nome,
            "message": {"conversation": texto}}


def test_reconhece_e_grava_uma_vez(cadastro):
    p, avisos = cadastro
    assert equipe.aprender(_msg("q@lid", "Raquel Souza 💙", participantAlt="5521999@s.whatsapp.net"), SDRS)
    assert (p["Raquel"]["lid"], p["Raquel"]["telefone"]) == ("q@lid", "5521999")
    assert equipe.aprender(_msg("outra@lid", "Raquel"), SDRS) is None  # já tem dono: não troca
    assert p["Raquel"]["lid"] == "q@lid" and len(avisos) == 1
    assert equipe.aprender(_msg("m@lid", "Marcos"), PREP) and p["Marcus"]["lid"] == "m@lid"


def test_nao_grava_na_duvida(cadastro):
    p, avisos = cadastro
    equipe.aprender(_msg("x@lid", "Bruna"), PREP)            # SDR no grupo da oficina
    equipe.aprender(_msg("x@lid", "Bruna"), {"nome": "Marketing", "tipo": "marketing"})
    equipe.aprender(_msg("x@lid", "Loja da Bruna"), SDRS)    # não é o primeiro nome
    equipe.aprender(_msg("x@lid", "Diogo"), SDRS)            # gerente não é aprendido
    equipe.aprender(_msg("r@lid", "Bruna"), SDRS)            # contato já é da Renata
    equipe.aprender(_msg("x@lid", "Bruna", fromMe=True), SDRS)
    assert not avisos and not p["Bruna"]["lid"]


def test_sem_nome_precisa_de_dois_formularios(cadastro):
    p, _ = cadastro
    f = "*AGENDAMENTO*\n👨🏻‍💻 ATENDENTE: Bruna\n🙎🏻‍♂️ CLIENTE: Ana"
    assert equipe.aprender(_msg("b@lid", "💕", f, "1"), AGENDA) is None
    assert equipe.aprender(_msg("b@lid", "💕", f, "1"), AGENDA) is None  # a mesma mensagem não conta duas vezes
    assert equipe.aprender(_msg("b@lid", "💕", f, "2"), AGENDA) and p["Bruna"]["lid"] == "b@lid"


def test_banco_fora_nao_derruba_a_mensagem(cadastro, monkeypatch):
    monkeypatch.setattr(db, "select", lambda *a, **k: 1 / 0)
    assert equipe.aprender(_msg("q@lid", "Raquel"), SDRS) is None
