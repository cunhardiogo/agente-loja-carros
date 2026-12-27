from app import main
from app.config import settings


def test_token_ok_constante(monkeypatch):
    monkeypatch.setattr(settings, "dashboard_token", "segredo")
    assert main._token_ok("segredo") is True
    assert main._token_ok("errado") is False
    assert main._token_ok("") is False


def test_token_ok_sem_token_configurado_nega(monkeypatch):
    monkeypatch.setattr(settings, "dashboard_token", "")
    assert main._token_ok("") is False  # sem token configurado, ninguém entra


def test_rate_limit(monkeypatch):
    main._rate["min"], main._rate["n"] = 0, 0
    monkeypatch.setattr(main._time, "time", lambda: 0.0)
    assert all(main._rate_limit_ok(limite=5) for _ in range(5))
    assert main._rate_limit_ok(limite=5) is False  # 6ª no mesmo minuto → barra


def test_rate_limit_reseta_no_minuto_seguinte(monkeypatch):
    main._rate["min"], main._rate["n"] = 0, 0
    t = {"v": 0.0}
    monkeypatch.setattr(main._time, "time", lambda: t["v"])
    assert main._rate_limit_ok(limite=1) is True
    assert main._rate_limit_ok(limite=1) is False
    t["v"] = 61.0  # minuto seguinte
    assert main._rate_limit_ok(limite=1) is True


def test_log_nao_grava_url_com_chave_do_trello():
    import logging
    from app import main  # noqa: F401
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


def test_nome_liberado_abre_o_painel_mas_nao_o_cron(monkeypatch):
    from app import flags, main
    monkeypatch.setattr(main.settings, "dashboard_token", "segredo")
    monkeypatch.setattr(flags, "valor", lambda n: "ana, Zé" if n == "acesso_painel" else None)
    assert main._autorizado("", "Bearer Ana") and main._autorizado("", "Bearer  ze ") and main._autorizado("", "Bearer segredo")
    assert not main._autorizado("", "Bearer ") and not main._autorizado("", "Bearer outro") and not main._autorizado("ana", None)
    assert not main._token_ok("ana")
    monkeypatch.setattr(flags, "valor", lambda n: None)
    assert not main._autorizado("", "Bearer ana") and not main._autorizado("", "Bearer ")
