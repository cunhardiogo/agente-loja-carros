import httpx
import pytest

from app import consulta, evolution, main, sheets, trello
from app.config import Settings, settings
from app.leitura import SomenteLeitura


@pytest.fixture(autouse=True)
def so_leitura(monkeypatch):
    monkeypatch.setattr(settings, "somente_leitura", True)
    monkeypatch.setattr(settings, "meu_numero", "551")


def test_ligado_por_padrao():
    assert Settings.model_fields["somente_leitura"].default is True


@pytest.mark.parametrize("mod", [trello, sheets])
def test_cliente_le_mas_nao_escreve(mod, monkeypatch):
    if mod is sheets:
        monkeypatch.setattr(sheets, "_token", lambda: "t")
    with mod._cliente() as c:
        c._transport = httpx.MockTransport(lambda r: httpx.Response(200, json={}))
        c._mounts = {}
        assert c.get("/x").status_code == 200
        for metodo in ("POST", "PUT", "DELETE", "PATCH"):
            with pytest.raises(SomenteLeitura):
                c.request(metodo, "/x")


def test_whatsapp_so_para_o_dono(monkeypatch):
    enviados = []

    class C:
        def __init__(self, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def post(self, url, **k):
            enviados.append(k["json"]["number"])
            return httpx.Response(200, json={}, request=httpx.Request("POST", "http://x"))
    monkeypatch.setattr(evolution.httpx, "Client", C)
    evolution.enviar_texto("551", "oi")
    for fn in (evolution.enviar_texto, evolution.enviar_por_coletor):
        with pytest.raises(SomenteLeitura):
            fn("120@g.us", "oi")
    with pytest.raises(SomenteLeitura):
        evolution.alterar_descricao_grupo("120@g.us", "x")
    assert enviados == ["551"]


def test_assistente_so_com_consultas():
    nomes = {t["function"]["name"] for t in consulta._ferramentas("dono")}
    assert "consultar_trello" in nomes
    assert not any(t["function"]["description"].startswith("AÇÃO") for t in consulta._ferramentas("dono"))


def test_agendador_nao_chama_nada_que_escreve(monkeypatch):
    chamou = []
    for alvo, nome in ((main.trello, "sincronizar"), (main.sheets, "sincronizar_tudo"), (main, "_checar_relatorios"),
                       (main.fotos_grupo, "trocas_para_transito"), (main.fotos_grupo, "completar_placas"),
                       (main.vendas_grupo, "atualizar_descricao"), (main.entregas_grupo, "checar_posvenda")):
        monkeypatch.setattr(alvo, nome, lambda *a, _n=nome, **k: chamou.append(_n))
    lidos = []
    monkeypatch.setattr(main, "_reaper_eventos", lambda: lidos.append("reaper"))
    monkeypatch.setattr(main, "_disparar_lembretes", lambda: lidos.append("lembretes"))
    monkeypatch.setattr(main, "_checar_saude", lambda: lidos.append("saude"))
    monkeypatch.setattr(main.preparacao_grupo, "sincronizar_trello", lambda: lidos.append("trello"))
    monkeypatch.setattr(main.planilha, "sincronizar", lambda: lidos.append("planilha"))
    for u in (main._ult_lembrete, main._ult_trello, main._ult_planilha):
        monkeypatch.setitem(u, "t", 0.0)
    main._tick_inner()
    assert chamou == [] and lidos == ["saude", "reaper", "lembretes", "trello", "planilha"]
