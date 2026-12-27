"""Mensagens reais (ou do manual do vendedor) que o agente lia errado."""
from datetime import date

import pytest

from app import leads, vendas_grupo as v

SEG = date(2026, 12, 28)


@pytest.mark.parametrize("texto,esperado", [
    ("Desmarcou", ("cancelado", None)), ("Desmarcou, remarcou para 30/12", ("remarcado", "2026-12-30")),
    ("não confirmou", ("retorno", None)), ("ainda não me confirmou", ("retorno", None)), ("confirmado", ("confirmado", None)),
    ("remarcou para sexta", ("remarcado", "2027-01-01")), ("reagendou pra segunda", ("remarcado", "2027-01-04")),
    ("furou", ("nao_veio", None)), ("COMPARECEU", ("compareceu", None)), ("reagendou para dia 30", ("remarcado", "2026-12-30"))])
def test_resposta_da_visita(texto, esperado):
    assert leads.classificar_resposta(texto, SEG) == esperado


def test_aviso_de_venda_com_detalhes_embaixo():
    t = "Suzuki Vitara vendido !\n2011 - manual com 50.000km\nCliente reservou e quarta dará o restante do dinheiro .\nCartão de crédito mais pix!"
    assert len(t) > 120 and v.classificar_aviso(t) == "venda" and v._modelo_do_aviso(t) == "Suzuki Vitara"
    assert v.classificar_aviso("Pessoal, " + "feliz natal a todos que fizeram cada carro vendido " * 4) is None
    assert v.classificar_aviso("Vitara de volta a venda.\n@1 @2 falem\nCom os clientes " + "x" * 90) == "queda"


def test_data_sem_dois_pontos_e_versao_nao_e_pendencia():
    c = v.parse_resumo("Resumo de Venda\n\n📆 Data da venda:22/12/26\n📅 Data da entrega24/12/26\n🚘 Modelo: City")
    assert (c["data_venda"], c["data_entrega"], c["modelo"]) == ("22/12/26", "24/12/26", "City")
    assert "versão" not in v.pendencias_venda({})


def test_ficha_editada_sem_a_original_vira_agendamento(monkeypatch):
    gravado = []
    monkeypatch.setattr(leads.db, "select", lambda *a, **k: [])
    monkeypatch.setattr(leads.db, "insert_lock", lambda t, r: gravado.append((t, r)) or {"id": "1"})
    ficha = "*AGENDAMENTO*\n\nATENDENTE: Mário\n\nCLIENTE: Teste\n\n21 90000-0000\n\nDATA: 28/12/2026\n\n*HORÁRIO: 10h*\n\nVEÍCULO: Onix\n\nVENDEDOR: Yan"
    ed = lambda t: {"key": {"id": "e", "participant": "sdr@lid"}, "messageTimestamp": 1798000000,
                    "message": {"protocolMessage": {"key": {"id": "original"}, "type": 14, "editedMessage": {"conversation": t}}}}
    assert leads.processar(ed(ficha))["cliente"] == "Teste"
    assert (gravado[0][0], gravado[0][1]["message_id"], gravado[0][1]["autor"]) == ("leads", "original", "sdr@lid")
    assert leads.processar(ed("bom dia")) == {"ignored": "protocolo_sem_lead"} and len(gravado) == 1


def test_pix_com_espacos_antes_do_valor():
    b = " " * 60
    c = v.parse_resumo(f"Resumo de Venda\n🚘 Modelo: ONIX  LT 1.4{b}📅 Ano: 2015\n 💸 Over:{b}♻ Retorno: \n🏦 Banco:{b}🏦 Financiado: \n"
                       f"🏦 Pix:    TED DE R$48.000 JA PAGO{b}🚘Carro: \n🚘 Placa:\n✅ Total: R$48.000")
    assert (c["pix"], c["modelo"], c["ano"]) == ("TED DE R$48.000 JA PAGO", "ONIX  LT 1.4", "2015")
    assert (c["over"], c["retorno"], c["banco"], c["financiado"], c["troca_carro"]) == ("", "", "", "", "")
