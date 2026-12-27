from datetime import datetime

import pytest

from app import datas, plano as p


def _v(i="1", **k):
    return {"id": i, "vendedor_id": "a", "modelo": "City", "ano": 2019, "tabela_preco": 100000, "valor_venda": 100000, "status_venda": "completa",
            "data_venda": "2027-02-02", "status_entrega": "entregue", "data_entrega_real": "2027-02-05", **k}


def _f(tipo, dia="2027-02-02", **k):
    return {"id": tipo, "chave": tipo + dia, "vendedor_id": "a", "tipo": tipo, "dia": dia, "prova": "x", "status": "confirmada", **k}


@pytest.mark.parametrize("venda,vale", [
    ({}, 1000), ({"valor_venda": 96000}, 700), ({"desconto": 500}, 700), ({"valor_venda": 100100}, 1050),
    ({"over_valor": "500 no cartão"}, 1250), ({"over_valor": "0"}, 1000), ({"tabela_preco": None}, None)])
def test_comissao(venda, vale):
    assert p.comissao(_v(**venda)) == vale


def test_niveis_e_fatia_do_bonus():
    assert [p.nivel(n)["bonus_cheio"] for n in (7, 8, 10, 12, 15, 20)] == [0, 0, 900, 1400, 2400, 2400]
    assert p.nivel(9) == {"nivel": "Bronze", "bonus_cheio": 0, "proximo": "Prata", "faltam": 1}
    assert [p.fatia(x) for x in (100, 90, 89, 70, 69)] == [1, 1, .5, .5, 0]


def test_pontos_seguem_os_exemplos_do_plano():
    assert p.pontos([_f("aviso")] * 3) == 91 and p.pontos([_f("debito")] * 2) == 80 and p.pontos([_f("desconto")]) == 65
    assert p.pontos([_f("atraso", "2027-02-02"), _f("atraso", "2027-02-04")]) == 65
    assert p.pontos([_f("atraso", "2027-02-02"), _f("atraso", "2027-02-10")]) == 80
    assert p.pontos([_f("mentir")]) == 0


def test_prazo_do_resumo():
    f = lambda *a: p._prazo_resumo(datetime(*a, tzinfo=datas.TZ)).strftime("%d/%m %H:%M")
    assert f(2027, 1, 5, 14, 0) == "05/01 14:30" and f(2027, 1, 5, 19, 50) == "06/01 09:30"
    assert f(2027, 1, 9, 16, 0) == "11/01 09:30" and f(2027, 1, 5, 8, 0) == "05/01 09:30"  # sábado à tarde → segunda


@pytest.fixture
def banco(monkeypatch):
    t = {"vendedores": [{"id": "a", "nome": "Ana", "funcao": "vendedor", "ativo": True}], "vendas": [], "leads": [], "lead_eventos": [], "falhas": []}
    monkeypatch.setattr(p.datas, "hoje_iso", lambda: "2027-02-20")
    monkeypatch.setattr(p.db, "select_all", lambda n, q=None: list(t[n]))
    monkeypatch.setattr(p.db, "select", lambda n, q=None: [x for x in t[n] if "chave" not in (q or {}) or x["chave"] == q["chave"][3:]])

    def upsert(n, rows, on_conflict):
        t[n] = [x for x in t[n] if x["chave"] != rows[0]["chave"]] + rows
    monkeypatch.setattr(p.db, "upsert", upsert)
    return t


def _lead(i, status="aguardando_retorno", dia="2027-02-10"):
    return {"id": i, "status": status, "vendedor_id": "a", "data_agendada": dia, "cliente_nome": i, "veiculo": "Onix"}


def test_so_conta_depois_de_confirmar_e_da_para_rever(banco):
    banco["vendas"] = [_v(str(i)) for i in range(9)] + [_v("9", valor_venda=96000), _v("10", status_entrega="pendente", data_entrega_real=None)]
    r = p.calcular("2027-02")
    v = r["vendedores"][0]
    assert (v["entregues"], v["nivel"], v["pontos"], v["bonus"], v["comissao"], v["a_entregar"]) == (10, "Prata", 100, 900, 9700, 1)
    assert [f["chave"] for f in r["a_confirmar"]] == ["desconto:9"] and "vazio" in r["a_confirmar"][0]["prova"]
    assert p.decidir("desconto:9", "confirmar") == {"ok": True}
    r = p.calcular("2027-02")
    assert (r["vendedores"][0]["pontos"], r["vendedores"][0]["bonus"], r["custo"]["retido"], r["a_confirmar"]) == (65, 0, 900, [])
    p.decidir("desconto:9", "rever")
    r = p.calcular("2027-02")
    assert r["vendedores"][0]["pontos"] == 100 and len(r["a_confirmar"]) == 1
    assert p.decidir("nada", "confirmar")["erro"]


def test_janeiro_mostra_ponto_mas_nao_corta(banco):
    banco["vendas"] = [_v(str(i), data_venda="2027-01-05", data_entrega_real="2027-01-08") for i in range(10)]
    banco["falhas"] = [_f("desconto", "2027-01-05")]
    r = p.calcular("2027-01")
    v = r["vendedores"][0]
    assert (r["fase"], v["pontos"], v["bonus"], v["bonus_na_regra"]) == ("teste", 65, 900, 0)
    assert p.calcular("2026-12")["vendedores"][0]["pontos"] is None


def test_aviso_da_visita(banco):
    banco["leads"] = [_lead("mudo"), _lead("avisou", "compareceu"), _lead("agenda", "compareceu"), _lead("tarde", "nao_veio"),
                      _lead("conversou", "retorno"), _lead("vendeu", "vendido"), _lead("hoje", dia="2027-02-20")]
    banco["lead_eventos"] = [{"lead_id": "avisou", "em": "2027-02-10T18:00:00-03:00", "status": "compareceu"},
                             {"lead_id": "tarde", "em": "2027-02-12T10:00:00-03:00", "status": "nao_veio"},
                             {"lead_id": "conversou", "em": "2027-02-10T10:00:00-03:00", "status": "retorno"}]
    a = {f["chave"].split(":")[1]: f["prova"] for f in p.calcular("2027-02")["a_confirmar"]}
    assert set(a) == {"mudo", "agenda", "tarde", "conversou"} and "só avisou em 12/02" in a["tarde"]


def test_lancar_valida(banco):
    assert p.lancar("a", "atraso", "2027-02-10") == {"ok": True} and banco["falhas"][0]["status"] == "confirmada"
    assert p.lancar("a", "atraso", "2026-12-10")["erro"] and p.lancar("a", "xx", "2027-02-10")["erro"] and p.lancar("a", "atraso", "x")["erro"]
    p.decidir(banco["falhas"][0]["chave"], "rever")
    assert banco["falhas"][0]["status"] == "cancelada"


def test_api_exige_token(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setattr(main.settings, "dashboard_token", "segredo")
    monkeypatch.setattr(main.plano, "calcular", lambda m: {"mes": m})
    monkeypatch.setattr(main.plano, "decidir", lambda *a: {"ok": True})
    c, h = TestClient(main.app), {"Authorization": "Bearer segredo"}
    assert c.get("/api/plano").status_code == 401 and c.post("/api/plano/falhas/decidir?chave=a&decisao=confirmar").status_code == 401
    assert c.get("/api/plano?mes=2027-01", headers=h).json() == {"mes": "2027-01"} and c.get("/api/plano?mes=x", headers=h).status_code == 400
