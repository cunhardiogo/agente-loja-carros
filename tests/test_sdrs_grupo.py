from datetime import date

from app import sdrs_grupo


def test_le_relatorio_de_produtividade():
    t = "Produtividade 15/10/2026\n\nLeads - 57\nAgendamentos -03\nNegociação -05\nVendas  - 00"
    assert sdrs_grupo.ler(t) == {"data": "2026-10-15", "leads": 57, "agendamentos": 3, "visitas": None, "negociacao": 5, "vendas": 0}
    assert sdrs_grupo.ler("Produtividade 08/09\nLeads - 12\nAgendamentos -01\nVendas - 0", date(2026, 9, 9))["negociacao"] is None
    assert sdrs_grupo.ler("Quem está disponível agora?") is None


def test_data_repetida_vale_o_dia_do_envio(monkeypatch):
    salvos = []
    monkeypatch.setattr(sdrs_grupo.db, "select", lambda t, p: [{"message_id": "ANTIGA"}])
    monkeypatch.setattr(sdrs_grupo.db, "upsert", lambda t, rows, on_conflict: salvos.extend(rows))
    sdrs_grupo.processar({"message_id": "NOVA", "autor_nome": "Mario", "em": "2026-10-17T20:18:00+00:00",
                          "texto": "Produtividade 16/10/2026\nLeads - 34\nAgendamentos -02\nNegociação -02\nVendas - 00"})
    assert salvos[0]["data"] == "2026-10-17" and salvos[0]["sdr"] == "Mario"


def test_data_adiantada_nao_apaga_o_outro_dia(monkeypatch):
    """O de 22/12 saiu com data de 23/12, e o de 23/12 apagava os números dele."""
    tabela = {}
    monkeypatch.setattr(sdrs_grupo.db, "select", lambda t, p: [r for (d, _), r in tabela.items() if f"eq.{d}" == p.get("data")])
    monkeypatch.setattr(sdrs_grupo.db, "upsert", lambda t, rows, on_conflict: tabela.update({(r["data"], r["sdr"]): r for r in rows}))
    for mid, em, leads in (("A", "2026-12-22T21:04:20+00:00", 63), ("B", "2026-12-23T20:58:43+00:00", 42)):
        sdrs_grupo.processar({"message_id": mid, "autor_nome": "Mario", "em": em, "texto":
                              f"RELATÓRIO DE PRODUTIVIDADE *MÁRIO*— 23/12/2026\n\n📥 Leads: {leads}\n📅 Agendamentos: 07\n📍 Visitas: 02"})
    assert {d: (r["leads"], r["visitas"]) for (d, _), r in tabela.items()} == {"2026-12-22": (63, 2), "2026-12-23": (42, 2)}


def test_edicao_corrige_no_mesmo_dia(monkeypatch):
    mudou = []
    monkeypatch.setattr(sdrs_grupo.db, "select", lambda t, p: [{"data": "2026-12-22"}] if "message_id" in p else [])
    monkeypatch.setattr(sdrs_grupo.db, "update", lambda t, campos, filtro: mudou.append((campos["leads"], filtro)))
    sdrs_grupo.processar({"message_id": "E", "citada": "A", "tipo": "edicao", "autor_nome": "Mario",
                          "em": "2026-12-23T12:00:00+00:00", "texto": "Produtividade 23/12/2026\nLeads: 60"})
    assert mudou == [(60, {"message_id": "eq.A"})]
