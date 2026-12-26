from datetime import date, datetime, timedelta, timezone

from app import leads

FORM_FILA = """*AGENDAMENTO*
*(Fila Negociação)*

🏛️ LOJA: Soberano

📍LOCALIZAÇÃO: Barra

👨🏻‍💻 ATENDENTE: Renata

🙎🏻‍♂️ CLIENTE: Adilson
(21) 98050-3235


📆 DATA: 29/09/2026

🕐 *HORÁRIO: Ligação*

🚘 VEÍCULO: *Outalander azul*

🙋🏻‍♂️ VENDEDOR: Edson

📩 CANAL DE VENDA: Tráfego"""

FORM_TURNO = FORM_FILA.replace("*(Fila Negociação)*", "*(Fila Negociação)*\n*TURNO MANHÃ*").replace("Ligação", "9h")
FORM_VISITA = FORM_FILA.replace("*AGENDAMENTO*\n*(Fila Negociação)*", "*AGENDAMENTO NORMAL*") \
    .replace("Ligação", "10:00").replace("VENDEDOR: Edson", "VENDEDOR: Vinícius")


def test_parse_fila_vira_negociacao_telefone():
    p = leads.parse_formulario(FORM_FILA, date(2026, 9, 29))
    assert p["tipo"] == "negociacao_telefone"
    assert p["fila"] == "Fila Negociação"
    assert (p["sdr"], p["cliente_nome"], p["telefone"]) == ("Renata", "Adilson", "5521980503235")
    assert (p["data_agendada"], p["veiculo"], p["vendedor_nome"], p["canal"]) == \
        ("2026-09-29", "Outalander azul", "Edson", "Tráfego")


def test_parse_turno_e_visita():
    assert leads.parse_formulario(FORM_TURNO)["tipo"] == "turno"
    v = leads.parse_formulario(FORM_VISITA)
    assert (v["tipo"], v["horario"], v["fila"]) == ("visita", "10:00", None)


def test_vendedor_sem_nome_fica_vazio():
    assert leads.parse_formulario(FORM_FILA.replace("Edson", "???"))["vendedor_nome"] is None


def test_eh_formulario():
    assert leads.eh_formulario(FORM_FILA) and leads.eh_formulario(FORM_VISITA)
    assert not leads.eh_formulario("☝🏼*Cliente a caminho da loja.*")


def test_classificar_resposta():
    ref = date(2026, 10, 3)
    casos = {"Vendido Fastback 2026": "vendido", "Não veio e não tem previsão": "nao_veio",
             "Cancelado": "cancelado", "Negociando": "negociando", "Confirmado, mas vem a tarde!": "confirmado",
             "Já em contato !": "retorno"}
    for texto, esperado in casos.items():
        assert leads.classificar_resposta(texto, ref)[0] == esperado
    assert leads.classificar_resposta("05/10", ref) == ("remarcado", "2026-10-05")


def _lead(**kw):
    base = {"id": "abcd1234-0000", "tipo": "negociacao_telefone", "cliente_nome": "Jairo", "veiculo": "Toro",
            "vendedor_nome": "Yan", "vendedor_id": "v1", "sdr": "Renata", "status": "aguardando_retorno",
            "recebido_em": "2026-10-07T12:00:00+00:00", "cobranca_status": None, "aviso_dono_em": None,
            "ultimo_retorno_em": None, "cobranca_texto": "texto padrão da cobrança"}
    base.update(kw)
    return base


def test_prazos_avisa_30_e_propoe_60(monkeypatch):
    enviados, updates = [], []
    lead = _lead()
    monkeypatch.setattr(leads.db, "select_all", lambda *a, **k: [lead])
    monkeypatch.setattr(leads.db, "update", lambda t, d, p: updates.append(d) or lead.update(d))
    monkeypatch.setattr(leads.evolution, "enviar_texto", lambda n, t: enviados.append(t))
    t0 = datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc)
    leads.checar_prazos(t0 + timedelta(minutes=10))
    assert not enviados
    leads.checar_prazos(t0 + timedelta(minutes=31))
    assert enviados[-1].startswith("⏰") and lead["aviso_dono_em"]
    leads.checar_prazos(t0 + timedelta(minutes=45))
    assert len(enviados) == 1
    leads.checar_prazos(t0 + timedelta(minutes=61))
    assert enviados[-1].startswith("📨") and "ABCD" in enviados[-1] and lead["cobranca_status"] == "proposta"


def test_prazos_so_cobram_negociacao_telefone(monkeypatch):
    filtros = []
    monkeypatch.setattr(leads.db, "select_all", lambda t, p: filtros.append(p) or [])
    leads.checar_prazos()
    assert filtros[0]["tipo"] == "eq.negociacao_telefone"


def test_agenda_do_dia_ordena_por_horario(monkeypatch):
    rows = [_lead(id="bbbb0000", cliente_nome="Mônica", horario="A tarde", tipo="visita", troca="Onix 2019"),
            _lead(id="aaaa0000", cliente_nome="Genilson", horario="11:00", tipo="visita", telefone="5521973620392")]
    monkeypatch.setattr(leads.db, "select_all", lambda t, p: list(rows))
    txt = leads.agenda_do_dia_texto("2026-10-07")
    assert txt.index("Genilson") < txt.index("Mônica")
    assert "(2)" in txt and "troca: Onix 2019" in txt and "📞 5521973620392" in txt and "[#AAAA]" in txt


def _setup_aprovacao(monkeypatch, lead, telefone="5521981262421"):
    enviados, updates = [], []

    def select(tabela, params=None):
        if tabela == "leads":
            return [lead] if params.get("cobranca_status") == "eq.proposta" or params.get("id") else []
        if tabela == "vendedores":
            return [{"telefone": telefone}]
        return []
    monkeypatch.setattr(leads.db, "select", select)
    monkeypatch.setattr(leads.db, "update", lambda t, d, p: updates.append(d))
    monkeypatch.setattr(leads.evolution, "enviar_por_coletor", lambda n, t: enviados.append((n, t)))
    return enviados, updates


def test_aprovar_com_codigo_envia_texto_padrao(monkeypatch):
    lead = _lead(cobranca_status="proposta")
    enviados, updates = _setup_aprovacao(monkeypatch, lead)
    assert "enviada" in leads.tentar_resolver("ok ABCD")
    assert enviados == [("5521981262421", "texto padrão da cobrança")]
    assert updates[-1]["cobranca_status"] == "enviada"


def test_texto_corrigido_e_descartar(monkeypatch):
    lead = _lead(cobranca_status="proposta")
    enviados, updates = _setup_aprovacao(monkeypatch, lead)
    leads.tentar_resolver("abcd: Yan, me dá um retorno do Jairo agora por favor")
    assert enviados[-1][1] == "Yan, me dá um retorno do Jairo agora por favor"
    leads.tentar_resolver("não abcd")
    assert updates[-1]["cobranca_status"] == "descartada"


def test_codigo_de_outra_pendencia_nao_e_capturado(monkeypatch):
    lead = _lead(cobranca_status="proposta")
    _setup_aprovacao(monkeypatch, lead)
    assert leads.tentar_resolver("sim F00D") is None
    assert leads.tentar_resolver("quantos carros vendemos hoje?") is None


def test_nao_envia_se_vendedor_ja_respondeu(monkeypatch):
    lead = _lead(cobranca_status="proposta", ultimo_retorno_em="2026-10-07T13:10:00+00:00")
    enviados, _ = _setup_aprovacao(monkeypatch, lead)
    assert "já teve retorno" in leads.tentar_resolver("ok abcd") and not enviados


def test_converter_status_tipo_data():
    from app import sheets
    assert sheets._converter("Status", "Vendido")["status"] == "vendido"
    assert sheets._converter("Status", "Não veio")["status"] == "nao_veio"
    r = sheets._converter("Status", "Remarcado (15/10/2026)")
    assert (r["status"], r["nova_data"]) == ("remarcado", "2026-10-15")
    assert sheets._converter("Tipo", "Negociação telefone") == {"tipo": "negociacao_telefone"}
    assert sheets._converter("Data", "20/10/2026") == {"data_agendada": "2026-10-20"}
    assert sheets._converter("Cliente", " ") == {"cliente_nome": None}


def test_importar_edicoes_edita_inclui_e_remove(monkeypatch):
    from app import sheets
    updates, inserts = [], []
    monkeypatch.setattr(sheets.db, "update", lambda t, d, p: updates.append((p["id"], d)))
    monkeypatch.setattr(sheets.db, "insert", lambda t, d: inserts.append(d))
    monkeypatch.setattr(leads, "_vendedor", lambda n: None)
    l1 = _lead(id="11111111-aaaa")
    l1["planilha_snap"] = sheets._snap(sheets._linha({**l1, "data_agendada": "2026-10-07"}))
    l2 = _lead(id="22222222-bbbb")
    l2["planilha_snap"] = sheets._snap(sheets._linha({**l2, "data_agendada": "2026-10-07"}))
    editada = dict(zip(sheets.CABECALHO, sheets._linha({**l1, "data_agendada": "2026-10-07"})))
    editada["Status"] = "Vendido"
    nova = {c: "" for c in sheets.CABECALHO} | {"Cliente": "Carla", "Veículo": "HRV", "Data": "10/10/2026"}
    n = sheets.importar_edicoes([editada, nova], {l1["id"]: l1, l2["id"]: l2})
    assert n == 3
    assert ("eq.11111111-aaaa", ) == (updates[0][0],) and updates[0][1]["status"] == "vendido"
    assert inserts[0]["cliente_nome"] == "Carla" and inserts[0]["data_agendada"] == "2026-10-10"
    assert updates[-1] == ("eq.22222222-bbbb", {"removido": True})


def test_texto_novo_sem_codigo_e_pode_enviar(monkeypatch):
    lead = _lead(cobranca_status="proposta")
    enviados, _ = _setup_aprovacao(monkeypatch, lead)
    from app import ingest
    monkeypatch.setattr(ingest, "PERGUNTAR_DONO", False)
    r = leads.tentar_resolver("Texto novo.\nYan, o cara sentou na avaliação que você passou do Fit?")
    assert "enviada" in r and enviados[-1][1] == "Yan, o cara sentou na avaliação que você passou do Fit?"
    leads.tentar_resolver("Pode enviar")
    assert enviados[-1][1] == "texto padrão da cobrança"
    assert leads.tentar_resolver("Esse lead é de negociação ou visita?") is None


def test_duas_cobrancas_sem_codigo_pede_codigo(monkeypatch):
    from app import cobrancas
    a, b = _lead(cobranca_status="proposta"), _lead(id="cafe0000-1", cobranca_status="proposta")
    monkeypatch.setattr(cobrancas.db, "select", lambda t, p=None: [a, b] if t == "leads" else [])
    r = cobrancas.tentar_resolver("pode enviar")
    assert "#ABCD" in r and "#CAFE" in r and "código" in r


RESUMO_DIA = "🗓️ AGENDAMENTOS DO DIA — 21/12/2026\n\n👤 Carlos: 2\n👤 Vinicius: 1\n\n📌 Total geral: 3"


def test_resumo_do_dia_nao_vira_cliente(monkeypatch):
    assert not leads.eh_formulario(RESUMO_DIA) and leads.eh_resumo_do_dia(RESUMO_DIA)
    monkeypatch.setattr(leads.db, "select", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(leads.db, "insert_lock", lambda *a, **k: 1 / 0)
    assert leads.processar({"key": {"id": "R", "participant": "x@lid"}, "message": {"conversation": RESUMO_DIA}}) == \
        {"ignored": "resumo_do_dia"}


def test_carro_que_saiu_nao_e_venda_do_cliente():
    ref = date(2026, 12, 23)
    casos = {"Carro foi vendido minha amiga": "retorno", "Já foi vendido": "retorno", "esse carro já vendeu": "retorno",
             "vendido pra outra pessoa": "retorno", "Veio mas não fechou": "compareceu", "não comprou": "retorno",
             "comprou em outra loja": "cancelado", "Comprou!": "vendido", "vendido": "vendido",
             "Vendido Fastback 2026": "vendido", "fechou o Onix": "vendido"}
    for texto, esperado in casos.items():
        assert leads.classificar_resposta(texto, ref)[0] == esperado, texto
    assert leads.classificar_resposta("reagendou para dia 28", ref) == ("remarcado", "2026-12-28")
    assert leads.classificar_resposta("reagendou pro dia 4", ref) == ("remarcado", "2027-01-04")
    assert leads.classificar_resposta("Cliente virá amanhã", ref) == ("remarcado", "2026-12-24")


def test_data_da_visita_com_mes_errado_ou_sem_ano():
    ref = date(2026, 12, 21)
    data = lambda d: leads.parse_formulario(FORM_VISITA.replace("29/09/2026", d), ref)["data_agendada"]
    assert data("22/07/2026") == "2026-12-22" and data("04/01") == "2027-01-04" and data("05/01/2026") == "2027-01-05"
    assert data("23/13/2026") == "2026-12-23"
    assert data("28/12/2026") == "2026-12-28" and data("15/12/2026") == "2026-12-15"
    assert leads._data("28/12", date(2027, 1, 3)) == date(2026, 12, 28)
    assert leads._data("29/02", date(2028, 2, 1)) == date(2028, 2, 29) and leads._data("31/02", ref) is None
