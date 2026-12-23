import io
import json
import threading

import httpx
import openpyxl
import pytest

from app import db, planilha


@pytest.fixture
def api(monkeypatch):
    estado = {"gets": 0, "bytes": 0, "metodos": [], "linhas": [{"id": 1, "x": {"a": 1}}], "no_get": None}

    def responder(r):
        estado["metodos"].append(r.method)
        corpo = json.dumps(estado["linhas"]).encode()
        if r.method == "GET":
            estado["gets"] += 1
            estado["bytes"] += len(corpo)
            if estado["no_get"]:
                estado["no_get"]()
        return httpx.Response(200, content=corpo)
    monkeypatch.setattr(db, "_client", httpx.Client(base_url="http://b", transport=httpx.MockTransport(responder)))
    monkeypatch.setattr(db, "_cache", {})
    monkeypatch.setattr(db, "_versoes", {})
    monkeypatch.setattr(planilha, "_ultima", {"marca": None, "versao": -1})
    return estado


def test_so_baixa_de_novo_quando_alguem_grava(api):
    a = db.select_all("vendas", {"select": "*"})
    a[0]["x"]["a"] = 99  # quem chamou mexe na cópia dele
    assert db.select_all("vendas", {"select": "*"})[0]["x"]["a"] == 1 and api["gets"] == 1
    db.select_all("vendas", {"select": "id"})
    assert api["gets"] == 2  # outra pergunta, outra leitura
    for n, gravar in enumerate((lambda: db.update("vendas", {}, {}), lambda: db.insert("vendas", {}),
                                lambda: db.insert_lock("vendas", {}), lambda: db.upsert("vendas", [{}], "id"),
                                lambda: db.delete("leads", {})), 3):  # apagar lead mexe na venda ligada a ele
        gravar()
        db.select_all("vendas", {"select": "*"})
        assert api["gets"] == n
    db.update("leads", {}, {})
    db.select_all("vendas", {"select": "*"})
    assert api["gets"] == 7


def test_gravacao_durante_a_leitura_nao_guarda_dado_velho(api):
    def grava_no_meio():
        api["no_get"] = None
        t = threading.Thread(target=lambda: db.update("vendas", {}, {}))
        t.start()
        t.join()
    api["no_get"] = grava_no_meio
    db.select_all("vendas")
    db.select_all("vendas")
    assert api["gets"] == 2


def test_prazo_e_tabelas_de_fora(api, monkeypatch):
    db.select_all("vendas")
    agora = db.time.time()
    monkeypatch.setattr(db.time, "time", lambda: agora + db.CACHE_SEGUNDOS + 1)
    db.select_all("vendas")
    db.select_all("mensagens")
    db.select_all("mensagens")
    assert api["gets"] == 4


def test_planilha_igual_nao_regrava(api, monkeypatch):
    def arquivo(status):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "DEZEMBRO 2026"
        ws.append(["CLIENTE", "DATA", "HORA", "VENDEDOR", "STATUS", "VEICULO", "CANAL"])
        ws.append(["Ana", "10/12/2026", "10:00", "Carlos", status, "Onix", "OLX"])
        b = io.BytesIO()
        wb.save(b)
        return b.getvalue()
    atual = {"s": "Agendado"}
    monkeypatch.setattr(planilha.httpx, "get", lambda *a, **k: httpx.Response(
        200, content=arquivo(atual["s"]), request=httpx.Request("GET", "http://p")))
    monkeypatch.setattr(planilha, "_re_abas", lambda: __import__("re").compile("DEZEMBRO"))
    api["linhas"] = []
    gravacoes = lambda: sum(m != "GET" for m in api["metodos"])
    assert planilha.sincronizar()["sincronizados"] == 1 and gravacoes() == 1
    planilha.sincronizar()
    planilha.sincronizar()
    assert gravacoes() == 1
    atual["s"] = "Compareceu"
    planilha.sincronizar()
    assert gravacoes() == 2
    db.update("agendamentos", {}, {})  # alguém corrigiu no banco: a planilha volta a valer, como antes
    planilha.sincronizar()
    assert gravacoes() == 4
