from app import desempenho as d
from app import metricas as m

PESSOAS = [{"id": "c", "nome": "Carlos", "funcao": "vendedor", "ativo": True},
           {"id": "y", "nome": "Yan", "funcao": "vendedor", "ativo": True},
           {"id": "m", "nome": "Mario", "funcao": "sdr", "ativo": True},
           {"id": "r", "nome": "Raquel", "funcao": "sdr", "ativo": True}]


def _lead(i, status, dia, **kw):
    return {"id": i, "tipo": "visita", "status": status, "data_agendada": dia, "nova_data": None, "vendedor_id": "c",
            "sdr": "Mário", "canal": "Trafego", "veiculo": "Grande Vitara 2012", "recebido_em": "2026-12-21T12:00:00+00:00", **kw}


def test_desempenho_da_semana(monkeypatch):
    leads = [_lead("1", "vendido", "2026-12-22"), _lead("2", "compareceu", "2026-12-22"), _lead("3", "nao_veio", "2026-12-23"),
             _lead("4", "aguardando_retorno", "2026-12-23"), _lead("5", "aguardando_retorno", "2026-12-27"),
             _lead("6", "remarcado", "2026-12-22", nova_data="2026-12-29"),
             _lead("7", "aguardando_retorno", "2026-12-22", tipo="negociacao_telefone")]
    vendas = [{"status_venda": "completa", "data_venda": "2026-12-24", "vendedor_id": "c", "tabela_preco": 100000,
               "valor_total": None, "valor_venda": 96000, "lead_id": "1", "portal_venda": "TRÁFEGO", "modelo": "Grand Vitara",
               "banco": "Itaú", "retorno": "0", "over_valor": "R$ 1.500,00", "troca_modelo": "Fox", "data_entrega_real": "2026-12-26",
               "status_entrega": "entregue"},
              {"status_venda": "completa", "data_venda": "2026-12-10", "vendedor_id": "y", "valor_venda": 1}]
    rel = [{"sdr": "Mario", "leads": 63, "agendamentos": 7, "visitas": 2, "negociacao": 1, "vendas": 0},
           {"sdr": "Mario", "leads": 42, "agendamentos": 4, "visitas": None, "negociacao": 0, "vendas": 0}]
    monkeypatch.setattr(d.datas, "hoje_iso", lambda: "2026-12-26")
    monkeypatch.setattr(m, "_vendas", lambda: vendas)
    monkeypatch.setattr(m, "avaliacoes", lambda i, f: {"por_vendedor": {"Yan": {"avaliacoes": 2, "fechou": 1, "minutos_ate_valor": 8.0}}})
    monkeypatch.setattr(d.db, "select", lambda t, p: PESSOAS)
    monkeypatch.setattr(d.db, "select_all", lambda t, p: {"leads": leads, "sdr_produtividade": rel}[t])
    r = m.calcular(inicio="2026-12-21", fim="2026-12-27", setores=["desempenho", "painel"])["desempenho"]

    carlos, yan = r["vendedores"]
    assert (carlos["nome"], carlos["vendas"], carlos["faturamento"], carlos["desconto_pct"]) == ("Carlos", 1, 96000, 4.0)
    assert (carlos["agendamentos"], carlos["vieram"], carlos["nao_vieram"], carlos["sem_resultado"]) == (5, 2, 1, 1)
    assert (carlos["comparecimento_pct"], carlos["conversao_pct"]) == (66.7, 50.0)
    assert (yan["vendas"], yan["avaliacoes"], yan["conversao_pct"]) == (0, 2, None)
    mario, raquel = r["sdrs"]
    assert (mario["leads"], mario["agendamento_pct"], mario["declarou"]["visitas"], mario["vendas_confirmadas"]) == (105, 10.5, 2, 1)
    assert (mario["fichas"], raquel["nome"], raquel["relatorios"]) == (7, "Raquel", 0)
    assert [x["dia"] for x in r["sem_resultado"]] == ["2026-12-23"]
    assert (carlos["financiadas"], carlos["financiadas_com_retorno"], carlos["com_troca"], carlos["com_over"], carlos["over"],
            carlos["dias_ate_entrega"], carlos["a_entregar"]) == (1, 1, 1, 1, 1500, 2, 0)
    assert carlos["com_resposta_pct"] == 75.0 and (yan["avaliacoes_fechadas"], yan["minutos_ate_valor"]) == (1, 8.0)
    assert mario["canais"] == {"Tráfego": 5}
    canal, = r["canais"]
    assert (canal["nome"], canal["agendamentos"], canal["vendas"], canal["faturamento"]) == ("Tráfego", 5, 1, 96000)
    vitara, = r["carros"]  # "Grande Vitara 2012" na ficha e "Grand Vitara" na venda são o mesmo carro
    assert (vitara["nome"], vitara["agendamentos"], vitara["vendas"]) == ("Vitara", 5, 1)
    assert [s["vendas"] for s in r["semanas"]] == [1, 0, 1]
    assert [v["id"] for v in r["visitas"] if v["sem_resultado"]] == ["4"] and r["vendas"][0]["financiada"]


def test_nome_do_carro_junta_o_mesmo_modelo():
    iguais = {"Vitara": ["Grande Vitara 2012", "Grand Vitara 2.0"], "Dolphin": ["Dolphin GS", "BYD / BYD DOLPHIN"], "DS3": ["DS3", "ds3 2012"],
              "Onix": ["Onix Branco 2024", "ONIX  LT 1.4"], "208": ["208 STYLE"], "ORA": ["Ora"], "HRV": ["HR-V 2017"], "Mini": ["Mini Branco"],
              "Não informado": [None, ""]}
    for nome, textos in iguais.items():
        assert {d.nome_do_carro(t) for t in textos} == {nome}


def test_resultado_da_visita_pelo_painel(monkeypatch):
    from app import acoes
    gravado, log = [], []
    monkeypatch.setattr(acoes.db, "select", lambda t, p: [{"id": "1", "cliente_nome": "Ana", "status": "aguardando_retorno"}])
    monkeypatch.setattr(acoes.db, "update", lambda t, u, p: gravado.append((t, u, p)))
    monkeypatch.setattr(acoes.db, "insert", lambda t, u: log.append(u))
    m._cache_calc["x"] = (0, {})
    assert acoes.resultado_visita("1", "nao_veio") == {"ok": True}
    assert (gravado[0][0], gravado[0][1]["status"], gravado[0][2]) == ("leads", "nao_veio", {"id": "eq.1"})
    assert log[0]["antes"]["status"] == "aguardando_retorno" and not m._cache_calc
    assert acoes.resultado_visita("1", "remarcado")["erro"] and acoes.resultado_visita("1", "x")["erro"]
    assert len(gravado) == 1
    acoes.resultado_visita("1", "remarcado", "2026-12-30")
    assert gravado[1][1]["nova_data"] == "2026-12-30"


def test_resultado_da_visita_exige_token(monkeypatch):
    from fastapi.testclient import TestClient
    from app import acoes, main
    monkeypatch.setattr(main.settings, "dashboard_token", "segredo")
    monkeypatch.setattr(acoes, "resultado_visita", lambda *a: {"ok": True})
    c, url = TestClient(main.app), "/api/visitas/7d9f3c1e-0000-4000-8000-000000000000/resultado?status=nao_veio"
    assert c.post(url).status_code == 401
    assert c.post(url, headers={"Authorization": "Bearer segredo"}).status_code == 200


def test_desconto_sai_da_tabela():
    assert d.abaixo_da_tabela({"tabela_preco": 115900, "valor_total": 111900, "desconto": None}) == 4000
    assert d.abaixo_da_tabela({"tabela_preco": None, "valor_total": 1, "desconto": 500}) == 500
    assert d.abaixo_da_tabela({}) is None


def test_taxa_some_quando_quase_ninguem_respondeu():
    um = [_lead("1", "vendido", "2026-12-22")]
    mudos = [_lead(str(i), "aguardando_retorno", "2026-12-22") for i in range(2, 5)]
    assert d._visitas(um + mudos[:1], "2026-12-26")["comparecimento_pct"] == 100.0
    r = d._visitas(um + mudos, "2026-12-26")
    assert (r["comparecimento_pct"], r["conversao_pct"], r["sem_resultado"]) == (None, None, 3)
