from app import desempenho as d
from app import metricas as m

PESSOAS = [{"id": "c", "nome": "Carlos", "funcao": "vendedor", "ativo": True},
           {"id": "y", "nome": "Yan", "funcao": "vendedor", "ativo": True},
           {"id": "m", "nome": "Mario", "funcao": "sdr", "ativo": True},
           {"id": "r", "nome": "Raquel", "funcao": "sdr", "ativo": True}]


def _lead(i, status, dia, **kw):
    return {"id": i, "tipo": "visita", "status": status, "data_agendada": dia, "nova_data": None, "vendedor_id": "c",
            "sdr": "Mário", "canal": "Trafego", "recebido_em": "2026-12-21T12:00:00+00:00", **kw}


def test_desempenho_da_semana(monkeypatch):
    leads = [_lead("1", "vendido", "2026-12-22"), _lead("2", "compareceu", "2026-12-22"), _lead("3", "nao_veio", "2026-12-23"),
             _lead("4", "aguardando_retorno", "2026-12-23"), _lead("5", "aguardando_retorno", "2026-12-27"),
             _lead("6", "remarcado", "2026-12-22", nova_data="2026-12-29"),
             _lead("7", "aguardando_retorno", "2026-12-22", tipo="negociacao_telefone")]
    vendas = [{"status_venda": "completa", "data_venda": "2026-12-24", "vendedor_id": "c", "tabela_preco": 100000,
               "valor_total": None, "valor_venda": 96000, "lead_id": "1", "portal_venda": "TRÁFEGO"},
              {"status_venda": "completa", "data_venda": "2026-12-10", "vendedor_id": "y", "valor_venda": 1}]
    rel = [{"sdr": "Mario", "leads": 63, "agendamentos": 7, "visitas": 2, "negociacao": 1, "vendas": 0},
           {"sdr": "Mario", "leads": 42, "agendamentos": 4, "visitas": None, "negociacao": 0, "vendas": 0}]
    monkeypatch.setattr(d.datas, "hoje_iso", lambda: "2026-12-26")
    monkeypatch.setattr(m, "_vendas", lambda: vendas)
    monkeypatch.setattr(m, "avaliacoes", lambda i, f: {"por_vendedor": {"Yan": {"avaliacoes": 2}}})
    monkeypatch.setattr(d.db, "select", lambda t, p: PESSOAS)
    monkeypatch.setattr(d.db, "select_all", lambda t, p: {"leads": leads, "sdr_produtividade": rel}[t])
    r = m.calcular(inicio="2026-12-21", fim="2026-12-27", setores=["desempenho"])["desempenho"]

    carlos, yan = r["vendedores"]
    assert (carlos["nome"], carlos["vendas"], carlos["faturamento"], carlos["desconto_pct"]) == ("Carlos", 1, 96000, 4.0)
    assert (carlos["agendamentos"], carlos["vieram"], carlos["nao_vieram"], carlos["sem_resultado"]) == (5, 2, 1, 1)
    assert (carlos["comparecimento_pct"], carlos["conversao_pct"]) == (66.7, 50.0)
    assert (yan["vendas"], yan["avaliacoes"], yan["conversao_pct"]) == (0, 2, None)
    mario, raquel = r["sdrs"]
    assert (mario["leads"], mario["agendamento_pct"], mario["declarou"]["visitas"], mario["vendas_confirmadas"]) == (105, 10.5, 2, 1)
    assert (mario["fichas"], raquel["nome"], raquel["relatorios"]) == (7, "Raquel", 0)
    assert [x["dia"] for x in r["sem_resultado"]] == ["2026-12-23"]
    assert r["canais"] == {"vendas": {"Tráfego": 1}, "agendamentos": {"Tráfego": 5}}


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
