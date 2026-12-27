from datetime import datetime

import pytest

from app import cobranca_dia as cd, datas, main
from app.config import settings
from app.leitura import ordem_do_dono


def _lead(i, vend, dia, status="aguardando_retorno", **k):
    return {"id": i, "status": status, "vendedor_id": vend, "data_agendada": dia, "cliente_nome": f"C{i}", "veiculo": "Onix", **k}


@pytest.fixture
def cena(monkeypatch):
    monkeypatch.setattr(settings, "somente_leitura", True)
    monkeypatch.setattr(settings, "meu_numero", "551")
    monkeypatch.setattr(cd.datas, "hoje_iso", lambda: "2026-12-28")
    tab = {"vendedores": [{"id": "e", "nome": "Edson", "telefone": "5521", "ativo": True},
                          {"id": "y", "nome": "Yan", "telefone": None, "ativo": True}],
           "leads": [_lead("1", "e", "2026-12-28"), _lead("2", "e", "2026-12-29"), _lead("3", "e", "2026-12-10"),
                     _lead("4", "y", "2026-12-23", "remarcado", nova_data="2026-12-27"),
                     _lead("5", "e", "2026-12-23", "remarcado", nova_data="2027-01-02")],
           "vendas": [{"vendedor_id": "e", "modelo": "City", "ano": 2019, "valor_financiado": 9, "retorno": "5"},
                      {"vendedor_id": "e", "modelo": "Ora", "over_valor": "0"}]}
    marcas, zap = set(), []
    monkeypatch.setattr(cd.db, "select", lambda t, p=None: tab[t])
    monkeypatch.setattr(cd.db, "select_all", lambda t, p=None: tab[t])
    monkeypatch.setattr(cd.db, "insert_lock", lambda t, d: None if d["tipo"] in marcas else marcas.add(d["tipo"]) or d)
    monkeypatch.setattr(cd.db, "delete", lambda t, p: marcas.discard(p["tipo"][3:]))
    monkeypatch.setattr(cd.evolution, "enviar_por_coletor", lambda n, t: zap.append((n, t)))
    monkeypatch.setattr(cd.evolution, "enviar_texto", lambda n, t: zap.append((n, t)))
    return zap


def test_lista_vai_so_pro_dono(cena):
    assert cd.avisar_dono() and [n for n, _ in cena] == ["551"]
    t = cena[0][1]
    assert "C1" in t and "27/12 C4" in t and "City" in t and "falta over" in t
    assert not any(x in t for x in ("C2", "C3", "C5", "Ora"))


def test_cobrar_manda_uma_vez_e_ignora_outras_frases(cena):
    assert cd.tentar_resolver("cobrar o cliente do City") is None and cd.tentar_resolver("ok") is None
    assert cena == []
    r = cd.tentar_resolver("Cobrar")
    assert "Edson: cobrado (2)" in r and "Yan: não tenho o telefone" in r
    assert [n for n, _ in cena] == ["5521"] and "C4" not in cena[0][1]
    assert "já cobrei hoje" in cd.tentar_resolver("cobrar edson") and len(cena) == 1


def test_sem_ordem_do_dono_nao_sai_e_pode_tentar_de_novo(monkeypatch, cena):
    from app import leitura

    def envia(n, t):
        leitura.exigir_escrita("mensagem")
        cena.append((n, t))
    monkeypatch.setattr(cd.evolution, "enviar_por_coletor", envia)
    assert "não consegui" in cd.tentar_resolver("cobrar edson") and cena == []
    with ordem_do_dono():
        assert "cobrado" in cd.tentar_resolver("cobrar edson")


def test_horario(monkeypatch):
    feitos, reservas = [], set()
    monkeypatch.setattr(main.flags, "ativo", lambda n: True)
    monkeypatch.setattr(main, "_reservar_envio", lambda t, d: d not in reservas and not reservas.add(d))
    monkeypatch.setattr(main.cobranca_dia, "avisar_dono", lambda: feitos.append(1))
    for dia, h, total in ((27, 19, 0), (28, 18, 0), (28, 19, 1), (28, 20, 1), (29, 19, 2)):  # 27/12/2026 é domingo
        monkeypatch.setitem(main._ult_cobranca_dia, "t", 0.0)
        monkeypatch.setattr(main.datas, "agora", lambda: datetime(2026, 12, dia, h, 0, tzinfo=datas.TZ))
        main._checar_cobranca_dia()
        assert len(feitos) == total
