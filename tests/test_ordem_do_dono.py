"""Modo só leitura: o agente não altera nada sozinho, mas faz o que o dono pede por mensagem."""
import threading

import pytest

from app import acoes, consulta, controle, leitura, main, media, trello
from app.config import settings

DONO = "5521900000001"


@pytest.fixture(autouse=True)
def base(monkeypatch):
    monkeypatch.setattr(settings, "somente_leitura", True)
    monkeypatch.setattr(settings, "meu_numero", DONO)
    monkeypatch.setattr(settings, "evolution_assist_instance", "assist")
    monkeypatch.setattr(main._time, "sleep", lambda s: None)
    monkeypatch.setattr(main.flags, "operacionais", lambda: {"5521900000002": "Felipe"})
    monkeypatch.setitem(consulta._ctx, "numero", DONO)
    main._respondidas.clear()


def _evento(numero=DONO, texto="move o Civic pra pintura", mid="M1"):
    return {"instance": "assist", "event": "messages.upsert", "data": {
        "key": {"id": mid, "remoteJid": f"{numero}@s.whatsapp.net", "fromMe": False}, "message": {"conversation": texto}}}


def _guardada(numero=DONO, texto="move o Civic pra pintura", mid="M1", **k):
    return {"key": {"id": mid, "remoteJid": f"{numero}@s.whatsapp.net", "fromMe": False, **k}, "message": {"conversation": texto}}


@pytest.fixture
def liberado(monkeypatch):
    visto = []
    monkeypatch.setattr(main, "_atender", lambda p, n, papel, nome, o: visto.append(not leitura.bloqueado()) or {})
    return visto


def test_ordem_do_dono_libera_so_enquanto_atende(monkeypatch, liberado):
    monkeypatch.setattr(main.evolution, "mensagem_guardada", lambda *a: _guardada())
    main._rotear_evento(_evento())
    assert liberado == [True] and leitura.bloqueado()


@pytest.mark.parametrize("guardada", [
    None,                                                    # nunca existiu no WhatsApp
    _guardada(numero="5521999999999"),                       # é de outra pessoa
    _guardada(texto="oi"),                                   # existe, mas o texto foi trocado
    _guardada(fromMe=True),
    _guardada(remoteJid="77@lid"),                           # sem número de verdade
    _guardada(remoteJid="77@lid", remoteJidAlt="5521999999999@s.whatsapp.net"),
])
def test_mensagem_forjada_nao_altera_nada(monkeypatch, liberado, guardada):
    monkeypatch.setattr(main.evolution, "mensagem_guardada", lambda *a: guardada)
    main._rotear_evento(_evento())
    assert liberado == [False]


def test_dono_pelo_lid_e_mensagem_gravada_com_atraso(monkeypatch, liberado):
    respostas = [None, RuntimeError("fora"), _guardada(remoteJid="77@lid", remoteJidAlt=f"{DONO}@s.whatsapp.net")]

    def guardada(*a):
        r = respostas.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(main.evolution, "mensagem_guardada", guardada)
    ev = _evento()
    ev["data"]["key"].update(remoteJid="77@lid", remoteJidAlt=f"{DONO}@s.whatsapp.net")
    main._rotear_evento(ev)
    assert liberado == [True]


def test_webhook_repetido_nao_executa_duas_vezes(monkeypatch, liberado):
    monkeypatch.setattr(main.evolution, "mensagem_guardada", lambda *a: _guardada())
    main._rotear_evento(_evento())
    assert main._rotear_evento(_evento())["ignored"] == "duplicada" and len(liberado) == 1


def test_gerente_continua_so_consultando(liberado):
    main._rotear_evento(_evento(numero="5521900000002"))
    assert liberado == [False]


def test_ordem_nao_vaza_para_outra_thread():
    visto = []
    with leitura.ordem_do_dono():
        t = threading.Thread(target=lambda: visto.append(leitura.bloqueado()))
        t.start()
        t.join()
        assert not leitura.bloqueado()
        nomes = {x["function"]["name"] for x in consulta._ferramentas("dono")}
    assert visto == [True] and {"mover_cartao", "criar_venda", "enviar_mensagem"} <= nomes


def test_midia_compara_o_arquivo():
    a = {"audioMessage": {"directPath": "/a", "seconds": 3}}
    assert media.mesmo_conteudo(a, {**a, "base64": "x"})
    assert not media.mesmo_conteudo(a, {"audioMessage": {"directPath": "/b"}})
    assert media.mesmo_conteudo({"conversation": "oi"}, {"extendedTextMessage": {"text": "oi"}})
    assert not media.mesmo_conteudo({}, {})


@pytest.fixture
def pendentes(monkeypatch):
    linhas = []

    def insert(t, d):
        linhas.insert(0, {**d, "id": f"p{len(linhas)}", "status": "pendente"})
        return linhas[0]

    def update(t, d, f):
        for x in linhas:
            if f["id"] == f"eq.{x['id']}":
                x.update(d)
    monkeypatch.setattr(acoes.db, "insert", insert)
    monkeypatch.setattr(acoes.db, "update", update)
    monkeypatch.setattr(acoes.db, "select", lambda t, p=None: [x for x in linhas if x["status"] == "pendente"])
    return linhas


def test_um_ok_vale_para_todos_os_itens_do_pedido(monkeypatch, pendentes):
    feitos = []

    def executar(a):
        if a["descricao"] == "B":
            raise RuntimeError("Trello fora")
        feitos.append(a["descricao"])
    monkeypatch.setattr(acoes, "_executar", executar)
    with leitura.ordem_do_dono():
        acoes._pedir("mover_cartao", {}, "velho")
    with leitura.ordem_do_dono():
        for d in "ABC":
            acoes._pedir("mover_cartao", {}, d)
    r = acoes.tentar_confirmar("ok", DONO)
    assert feitos == ["A", "C"] and "Não consegui B" in r and "✅ Feito: A." in r
    assert {x["descricao"]: x["status"] for x in pendentes} == {"velho": "cancelada", "A": "feita", "B": "pendente", "C": "feita"}


def test_so_mudanca_que_mexe_no_cartao_vai_ao_trello(monkeypatch):
    monkeypatch.setattr(acoes.db, "update", lambda *a: None)
    monkeypatch.setattr(acoes.db, "insert", lambda *a: {})
    with leitura.ordem_do_dono() as o:
        acoes._alterar("vendas", {"id": "v1"}, {"valor_total": 1}, "x")
        assert o.vendas == set()
        acoes._alterar("vendas", {"id": "v1"}, {"status_entrega": "entregue"}, "x")
        acoes._alterar("entregas", {"id": "e", "venda_id": "v2"}, {"horario": "10h"}, "x")
        acoes._criado("vendas", {"id": "v3"}, "x")
        assert o.vendas == {"v1", "v2", "v3"}


def test_trello_atualiza_so_a_venda_pedida(monkeypatch):
    escritas = []

    class R:
        def __init__(self, d): self.d = d
        def json(self): return self.d
        def raise_for_status(self): pass

    class C:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def get(self, url, **k):
            return R([{"id": "L1", "name": "Vendidos / Para entregar"}, {"id": "L2", "name": "FINALIZADO"}] if url.endswith("lists")
                     else [{"id": "c1", "name": "Kicks 2024 (SSA-0J03) - Yan", "idList": "L1"},
                           {"id": "c2", "name": "HRV 2018 (LTD-8E40) - Yan", "idList": "L1"}])
        def put(self, url, **k):
            escritas.append((url, k["params"]))
            return R({})
    venda = {"status_venda": "completa", "status_entrega": "entregue", "vendedor_id": "y", "data_venda": "2026-12-10", "created_at": "2026-12-10"}
    tabelas = {"vendas": [{**venda, "id": "v1", "placa": "SSA0J03", "trello_card_id": "c1"},
                          {**venda, "id": "v2", "placa": "LTD8E40", "trello_card_id": "c2"}],
               "entregas": [], "vendedores": [{"id": "y", "nome": "Yan"}]}
    monkeypatch.setattr(trello, "_cliente", C)
    monkeypatch.setattr(trello, "configurado", lambda: True)
    for f in ("select", "select_all"):
        monkeypatch.setattr(trello.db, f, lambda t, p=None: tabelas[t])
    monkeypatch.setattr(trello.db, "update", lambda *a: None)
    with leitura.ordem_do_dono() as o:
        o.vendas.add("v1")
        r = main._levar_ao_trello(o)
    assert escritas == [("/cards/c1", {"idList": "L2"})] and "movi para finalizado" in r
    monkeypatch.setattr(trello, "sincronizar", lambda **k: 1 / 0)
    assert "não atualizou" in main._levar_ao_trello(o)


def test_nao_lanca_a_mesma_placa_duas_vezes(monkeypatch):
    from app import vendas_grupo
    monkeypatch.setattr(vendas_grupo, "vendedor_por_nome", lambda *a: {"id": "y", "nome": "Yan"})
    monkeypatch.setattr(vendas_grupo, "_nome_vendedor", lambda v: "Yan")
    monkeypatch.setattr(controle.db, "select", lambda t, p=None: [
        {"id": "v1", "modelo": "Kicks", "status_venda": "completa", "vendedor_id": "y", "data_venda": "2099-01-01"}])
    monkeypatch.setattr(controle.db, "insert", lambda *a: pytest.fail("lançou de novo"))
    assert "já tem venda" in controle.criar_venda("Yan", "Kicks", placa="SSA0J03")["erro"]


def test_automacao_nao_finge_que_ligou():
    assert "paradas" in controle.automacao("cobranca_leads", True)["erro"]


def test_recado_na_descricao_do_grupo_pede_ok(monkeypatch, pendentes):
    from app import vendas_grupo
    monkeypatch.setattr(vendas_grupo, "texto_ranking", lambda: "RANKING")
    monkeypatch.setattr(vendas_grupo, "atualizar_descricao", lambda **k: pytest.fail("trocou sem ok"))
    r = controle.descricao_vendas("recado", "Feirão sábado")
    assert r["precisa_confirmar"] and r["ranking_que_vai_aparecer"] == "RANKING"
