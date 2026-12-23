import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from app import conferencia, datas, entregas_grupo as eg, fila, flags, main, saude, trello, uso_ia
from app.config import settings
from app.leitura import SomenteLeitura


class ErroAPI(Exception):
    def __init__(self, status, msg=""):
        super().__init__(msg)
        self.status_code = status


class Banco:
    """webhook_amostras em memória; o resto vem de `tabelas`."""
    def __init__(self, **tabelas):
        self.filas, self.tabelas, self.n, self.upd = [], tabelas, 0, []

    def select(self, t, p=None):
        p = p or {}
        if t != fila.TABELA:
            return [dict(x) for x in self.tabelas.get(t, [])]
        mid = p.get("corpo->>mid")
        return [r for r in self.filas if not mid or f"eq.{r['corpo']['mid']}" == mid]

    select_all = select

    def insert(self, t, d):
        self.n += 1
        self.filas.append({"id": self.n, **d})

    def update(self, t, d, p):
        self.upd.append((t, d))
        for r in self.filas:
            if t == fila.TABELA and f"eq.{r['id']}" == p["id"]:
                r.update(d)

    def delete(self, t, p):
        self.filas = [r for r in self.filas if f"eq.{r['id']}" != p["id"]]


@pytest.fixture(autouse=True)
def limpo(monkeypatch):
    uso_ia._servico.update(seguidas=0, motivo=None, definitiva=False)
    uso_ia.limpar_falha()
    saude._abertos.clear()
    saude._repassadas.clear()
    saude._estado.update(conexao_ruim=0, banco_ruim=0, repesca_em=0.0, grupos_ruins={}, atrasos=0)
    fila.desistencias.clear()
    main._reaper_tent.clear()
    monkeypatch.setattr(settings, "evolution_instance", "cap")
    yield
    uso_ia._servico.update(seguidas=0, motivo=None, definitiva=False)
    saude._abertos.clear()
    fila.desistencias.clear()


@pytest.fixture
def banco(monkeypatch):
    b = Banco()
    monkeypatch.setattr(fila, "db", b)
    monkeypatch.setattr("app.arquivo.db", b)
    monkeypatch.setattr(fila.ingest, "grupo_por_jid", lambda j: {"nome": "Preparação"} if j == "g@g.us" else None)
    monkeypatch.setattr(fila.ingest, "ja_processada", lambda m: False)
    return b


@pytest.fixture
def avisos(monkeypatch):
    out = []
    monkeypatch.setattr(saude.evolution, "enviar_texto", lambda n, t: out.append(t))
    return out


def _body(mid="m1", jid="g@g.us", inst="cap"):
    return {"instance": inst, "event": "messages.upsert", "data": {
        "key": {"id": mid, "remoteJid": jid}, "message": {"conversation": "trocar pneu do Kicks"},
        "messageTimestamp": int(time.time())}}


def _vencer(b):
    for r in b.filas:
        r["corpo"]["proxima"] = 0


# ===== fila =====
@pytest.mark.parametrize("falha", ["exceção", "erro devolvido", "IA engolida"])
def test_falha_vai_pra_fila_uma_vez_e_sai_quando_da_certo(banco, falha):
    def ruim(body):
        if falha == "exceção":
            raise RuntimeError("x")
        if falha == "IA engolida":
            uso_ia._anotar(ErroAPI(500))
            return {"ignored": "sem_conteudo"}
        return {"erro": "extracao"}
    fila.tratar(ruim, _body())
    fila.tratar(ruim, _body())
    assert len(banco.filas) == 1 and banco.filas[0]["corpo"]["trecho"] == "trocar pneu do Kicks"
    assert fila.tentar(lambda b: {"tarefas": 1})["ok"] == 0  # ainda não venceu o intervalo
    _vencer(banco)
    assert fila.tentar(lambda b: {"tarefas": 1})["ok"] == 1 and banco.filas == [] and fila.desistencias == []


def test_nao_enfileira_bloqueio_sucesso_nem_conversa_de_fora(banco):
    def bloqueia(b):
        raise SomenteLeitura("Trello")
    def quebra(b):
        raise RuntimeError
    fila.tratar(bloqueia, _body())
    fila.tratar(lambda b: {"ok": 1}, _body())
    fila.tratar(quebra, _body(jid="outro@g.us"))
    fila.tratar(quebra, _body(inst="lojasb"))
    assert banco.filas == []


def test_desiste_depois_das_tentativas_e_avisa_uma_vez(banco, avisos):
    ruim = lambda b: {"erro": "x"}
    fila.tratar(ruim, _body())
    for _ in fila.ESPERAS:
        _vencer(banco)
        fila.tentar(ruim)
    assert banco.filas == []
    saude.avisar_desistencias()
    saude.avisar_desistencias()
    assert len(avisos) == 1 and "trocar pneu do Kicks" in avisos[0]


def test_ia_fora_nao_gasta_tentativa(banco):
    fila.tratar(lambda b: {"erro": "x"}, _body())
    _vencer(banco)
    uso_ia._anotar(ErroAPI(401))
    assert fila.tentar(lambda b: pytest.fail("não devia tentar")) == {"ok": 0, "falhou": 0, "desistiu": 0}
    uso_ia._anotar(None)
    def cai(b):
        uso_ia._anotar(ErroAPI(401))
        return {"erro": "x"}
    fila.tentar(cai)
    assert banco.filas[0]["corpo"]["tentativas"] == 0


def test_duplicada_na_nova_tentativa_pede_conferencia_ou_fica_com_o_reaper(banco, monkeypatch):
    for ja, avisa in ((False, 1), (True, 0)):
        fila.desistencias.clear()
        fila.tratar(lambda b: {"erro": "x"}, _body())
        _vencer(banco)
        monkeypatch.setattr(fila.ingest, "ja_processada", lambda m, ja=ja: ja)
        fila.tentar(lambda b: {"ignored": "duplicada"})
        assert banco.filas == [] and len(fila.desistencias) == avisa


def test_recupera_so_as_que_nunca_foram_tratadas(monkeypatch):
    msg = lambda i, m: {"key": {"id": i, "remoteJid": "g@g.us"}, "message": m, "messageTimestamp": 1}
    ms = [msg("a", {"conversation": "1"}), msg("b", {"conversation": "2"}), msg("c", {"protocolMessage": {}})]
    monkeypatch.setattr(fila, "db", Banco(prep_msgs=[{"message_id": "a"}],
                                          grupos=[{"jid": "g@g.us", "nome": "P", "tipo": "preparacao"}]))
    vistas = []
    assert fila.recuperar_antigas(lambda b: vistas.append(b["data"]["key"]["id"]) or {"tarefas": 1}, lambda j, d: ms) == 1
    assert vistas == ["b"]


def test_reaper_espera_a_ia_e_so_desiste_na_quarta(monkeypatch):
    b = Banco(eventos_brutos=[{"id": "e1", "mensagem_original": "venda X"}])
    monkeypatch.setattr(main, "db", b)
    def ruim(ev):
        raise RuntimeError
    monkeypatch.setattr(main.ingest, "reprocessar", ruim)
    uso_ia._anotar(ErroAPI(401))
    main._reaper_eventos()
    assert main._reaper_tent == {}
    uso_ia._anotar(None)
    for i in range(4):
        assert b.upd == []
        main._reaper_eventos()
        main._reaper_tent.update({k: (n, 0) for k, (n, _) in main._reaper_tent.items()})
    assert b.upd == [("eventos_brutos", {"status": "erro"})] and "venda X" in fila.desistencias[0]


# ===== alertas =====
@pytest.mark.parametrize("erro,definitiva", [(ErroAPI(400, "Your credit balance is too low"), True), (ErroAPI(401), True),
                                            (ErroAPI(403), True), (ErroAPI(404), True), (ErroAPI(529), False)])
def test_avisa_qualquer_parada_da_ia_e_a_volta(erro, definitiva, avisos, monkeypatch):
    estado = {"erro": erro}
    def create(**k):
        if estado["erro"]:
            raise estado["erro"]
        return SimpleNamespace(usage=None)
    cli = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    uso_ia.medir(cli)
    monkeypatch.setattr(saude.llm, "_client", cli)
    adiantou = []
    monkeypatch.setattr(saude.fila, "adiantar", lambda: adiantou.append(1))
    saude.checar_ia()
    assert len(avisos) == (1 if definitiva else 0)
    saude.checar_ia(); saude.checar_ia(); saude.checar_ia()
    assert len(avisos) == 1 and saude.problemas() == ["ia"] and main.saude.problemas() == ["ia"]
    estado["erro"] = None
    saude.checar_ia()
    assert "voltou" in avisos[1] and saude.problemas() == [] and adiantou == [1]


def _db_402(*a, **k):
    r = httpx.Response(402, request=httpx.Request("GET", "http://b"))
    raise httpx.HTTPStatusError("402", request=r.request, response=r)


@pytest.mark.parametrize("leitura", [True, False])
def test_banco_bloqueado_avisa_mesmo_com_todo_o_resto_falhando(monkeypatch, avisos, leitura):
    fora = {"v": True}
    real = SimpleNamespace(**{n: (lambda *a, **k: _db_402() if fora["v"] else []) for n in
                              ("select", "select_all", "insert", "insert_lock", "update", "delete", "upsert")})
    for m in (saude, main, fila, flags):
        monkeypatch.setattr(m, "db", real)
    monkeypatch.setattr(settings, "somente_leitura", leitura)
    monkeypatch.setattr(main, "_ult_saude", {k: time.time() for k in
                        ("conexao", "ia", "repesca", "webhook", "silencio", "desistencias", "uso_ia")})
    for nome in ("_checar_relatorios", "_checar_conferencia"):
        monkeypatch.setattr(main, nome, _db_402)
    monkeypatch.setitem(main._ult_lembrete, "t", 0.0)
    for ult in (main._ult_trello, main._ult_planilha):
        monkeypatch.setitem(ult, "t", time.time())
    main_tick = main._tick_inner
    try:
        main_tick()
    except httpx.HTTPStatusError:
        pass  # fora do modo leitura o resto do ciclo ainda pode falhar; o aviso já saiu
    assert len(avisos) == 1 and "BLOQUEADO" in avisos[0] and saude.problemas() == ["banco"]
    fora["v"] = False
    saude.checar_banco()
    assert "voltou" in avisos[1] and saude.problemas() == []


def test_pergunta_com_banco_bloqueado_diz_o_motivo(monkeypatch):
    ditas = []
    monkeypatch.setattr(main.acoes, "tentar_confirmar", _db_402)
    monkeypatch.setattr(main.consulta, "salvar_conversa", lambda *a: None)
    monkeypatch.setattr(main.evolution, "enviar_texto", lambda n, t: ditas.append(t))
    main._consulta("oi", settings.meu_numero or "1")
    assert "Supabase" in ditas[0]


def test_modelo_das_perguntas_parado_avisa_sem_pausar_os_grupos(monkeypatch, avisos):
    ruim = {"v": True}
    def create(model, **k):
        if model == settings.modelo_consulta and ruim["v"]:
            raise ErroAPI(404)
        return SimpleNamespace(usage=None)
    monkeypatch.setattr(settings, "anthropic_api_key", "k")
    cli = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    uso_ia.medir(cli)
    monkeypatch.setattr(saude.llm, "_client", cli)
    saude.checar_ia()
    assert saude.problemas() == ["ia_consulta"] and len(avisos) == 1 and not uso_ia.fora_do_ar()
    ruim["v"] = False
    saude.checar_ia()
    assert saude.problemas() == [] and "responder" in avisos[1]


def test_mensagem_ruim_nao_conta_como_ia_fora():
    for _ in range(5):
        uso_ia._anotar(ValueError("a IA não devolveu JSON"))
    assert not uso_ia.fora_do_ar() and uso_ia.falha()
    for _ in range(5):
        uso_ia._anotar(ErroAPI(429, "insufficient_quota"), texto=False)  # áudio é outro serviço
    assert not uso_ia.fora_do_ar()


def test_aviso_que_nao_saiu_e_tentado_de_novo(monkeypatch):
    def cai(n, t):
        raise httpx.ConnectError("x")
    monkeypatch.setattr(saude.evolution, "enviar_texto", cai)
    saude._abrir("ia", "a")
    assert saude.problemas() == ["ia"]
    ok = []
    monkeypatch.setattr(saude.evolution, "enviar_texto", lambda n, t: ok.append(t))
    saude._abrir("ia", "a")
    saude._abrir("ia", "a")
    assert ok == ["a"]


def _evolution(monkeypatch, resposta):
    monkeypatch.setattr(saude, "_cliente", lambda: httpx.Client(
        base_url="http://evo", transport=httpx.MockTransport(resposta)))


def test_webhook_desligado_e_ligado_sem_entregar(monkeypatch, avisos):
    bom = {"enabled": True, "url": "https://x/webhook/evolution", "events": ["MESSAGES_UPSERT"]}
    atual = {"w": None}
    _evolution(monkeypatch, lambda r: httpx.Response(200, content=json.dumps(atual["w"])))
    saude.checar_webhook()
    assert "desligado" in avisos[0]
    atual["w"] = bom
    saude.checar_webhook()
    assert "voltou" in avisos[1] and saude.problemas() == []
    saude._estado["atrasos"] = 3
    saude.checar_webhook()
    assert "não estão chegando" in avisos[2]


def test_repescagem_avisa_grupo_que_nao_le_e_nao_repassa_duas_vezes(monkeypatch, avisos):
    monkeypatch.setattr(saude, "db", Banco(grupos=[{"jid": "a", "nome": "Vendas"}, {"jid": "b", "nome": "Recall"}]))
    monkeypatch.setattr(saude.flags, "valor", lambda n: None)
    monkeypatch.setattr(saude.flags, "definir", lambda *a, **k: None)
    quebrado = {"v": True}
    def ler(c, jid, desde):
        if jid == "b" and quebrado["v"]:
            raise RuntimeError
        return [{"key": {"id": "r1"}, "message": {"reactionMessage": {}}, "messageTimestamp": 1}] if jid == "a" else []
    monkeypatch.setattr(saude, "mensagens_desde", ler)
    vistos = []
    rotear = lambda b: vistos.append(1) or {"ignored": "x"}
    saude.repescar(rotear)
    assert avisos == []
    saude.repescar(rotear)
    assert "Recall" in avisos[0] and "Vendas" not in avisos[0] and vistos == [1]
    assert saude._estado["atrasos"] == 0  # reação não é atraso do webhook
    quebrado["v"] = False
    saude.repescar(rotear)
    assert "Voltei" in avisos[1]


def test_repescagem_volta_ate_a_ultima_leitura(monkeypatch):
    monkeypatch.setattr(saude.flags, "valor", lambda n: str(time.time() - 10 * 3600))
    assert 10 < saude._janela_repesca() < 11
    monkeypatch.setattr(saude.flags, "valor", lambda n: "1")
    assert saude._janela_repesca() == 15 * 24
    # sem marco gravado (banco já estava parado): volta até a última mensagem guardada
    monkeypatch.setattr(saude.flags, "valor", lambda n: None)
    monkeypatch.setattr(saude, "db", Banco(mensagens=[{"em": (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()}]))
    assert 120 < saude._janela_repesca() < 121
    monkeypatch.setattr(saude, "db", Banco())
    assert saude._janela_repesca() == 2


@pytest.mark.parametrize("quando,avisa", [("2026-12-22T15:00", 1), ("2026-12-22T10:00", 0), ("2026-12-20T15:00", 0)])
def test_silencio_so_em_horario_de_loja(monkeypatch, avisos, quando, avisa):
    agora = datetime.fromisoformat(quando).replace(tzinfo=datas.TZ)
    monkeypatch.setattr(saude.datas, "agora", lambda: agora)
    monkeypatch.setattr(saude, "db", Banco(mensagens=[{"em": (agora - timedelta(hours=5)).astimezone(timezone.utc).isoformat()}]))
    saude.checar_silencio()
    assert len(avisos) == avisa and saude.problemas() == []


# ===== conferência =====
def test_conferencia_aponta_o_que_foi_achado_a_mao(monkeypatch):
    listas = {"E": trello.ESTOQUE, "V": trello.VENDIDOS, "F": trello.FINALIZADO}
    cards = [{"id": "c1", "name": "GWM Haval H6 2025 (TKZ-9I52)", "idList": "E"},
             {"id": "c2", "name": "Fiat Uno 2013 (KPH-3727)", "idList": "E"},
             {"id": "c3", "name": "Peugeot 2008 2022 (RKR-6J56) - Edson", "idList": "F"},
             {"id": "c4", "name": "Renault Sandero 2012 (KYM-3F25)", "idList": "E"},
             {"id": "c5", "name": "Honda City 2019 (LMZ-5C74) - Carlos", "idList": "V"}]
    v = lambda **k: {"vendedor_id": "v1", "status_venda": "completa", "status_entrega": "pendente", "data_venda": "2026-12-10",
                     "created_at": "2026-12-10T00:00:00Z", **k}
    vendas = [v(id="1", modelo="Haval H6", ano=2025, placa="TKZ5I52"),
              v(id="2", modelo="Uno", ano=2013, placa="KPH3727", status_entrega="entregue"),
              v(id="3", modelo="Peugeot 2008", ano=2019, placa="RKR6J56", vendedor_id="v2", status_entrega="entregue", trello_card_id="c3"),
              v(id="4", modelo="Sandero", ano=2012, placa="KYM3F25", revenda=True),
              v(id="5", modelo="Argo", ano=2019, placa="LNH7B84"),
              v(id="6", modelo="Onix")]
    b = Banco(vendas=vendas, vendedores=[{"id": "v1", "nome": "Vinicius"}, {"id": "v2", "nome": "Edson"}],
              entregas=[{"veiculo": "Vitara", "vendedor_nome": "Edson", "venda_id": None}])
    for m in (conferencia, trello):
        monkeypatch.setattr(m, "db", b)
    for k in ("trello_key", "trello_token", "trello_board"):
        monkeypatch.setattr(settings, k, "x")
    metodos = []
    def api(r):
        metodos.append(r.method)
        return httpx.Response(200, json=cards if r.url.path.endswith("cards") else [{"id": i, "name": n} for i, n in listas.items()])
    monkeypatch.setattr(trello, "_cliente", lambda: httpx.Client(base_url="http://t", transport=httpx.MockTransport(api)))
    d = conferencia.diferencas()
    assert "TKZ-9I52" in d["Placa diferente"][0]
    assert "KPH-3727" in d["Cartão na lista errada"][0] and "finalizado" in d["Cartão na lista errada"][0]
    assert "2019" in d["Ano diferente"][0] and len(d["Ano diferente"]) == 1
    assert d["Vendido para revenda e ainda no estoque"] == [cards[3]["name"]]
    assert "LNH-7B84" in d["Venda sem cartão no Trello"][0] and len(d["Venda sem placa, não achei o cartão"]) == 1
    assert d["Em Vendidos, sem venda registrada"] == [cards[4]["name"]]
    assert d["Entrega com dado faltando"] == ["Vitara · Edson — falta placa, dia, horário"]
    assert set(metodos) == {"GET"} and b.upd == [] and "Não alterei nada" in conferencia.texto()


def test_conferencia_uma_vez_por_dia_e_repete_se_falhar(monkeypatch):
    agora = datetime(2026, 12, 22, 18, 40, tzinfo=datas.TZ)
    monkeypatch.setattr(main.datas, "agora", lambda: agora)
    monkeypatch.setattr(main.flags, "ativo", lambda n: True)
    monkeypatch.setitem(main._ult_conferencia, "t", 0.0)
    reservas = set()
    monkeypatch.setattr(main, "_reservar_envio", lambda t, d: (t, d) not in reservas and not reservas.add((t, d)))
    monkeypatch.setattr(main.db, "delete", lambda *a: reservas.clear())
    enviados = []
    monkeypatch.setattr(main.evolution, "enviar_texto", lambda n, t: enviados.append(t))
    def quebra():
        raise RuntimeError
    monkeypatch.setattr(main.conferencia, "texto", quebra)
    main._checar_conferencia()
    assert enviados == [] and not reservas
    monkeypatch.setattr(main.conferencia, "texto", lambda: "ok")
    for _ in range(3):
        main._ult_conferencia["t"] = 0.0
        main._checar_conferencia()
    assert enviados == ["ok"]


# ===== placa na lista de entregas =====
def test_placa_decide_qual_carro():
    item = eg.parse_lista("🎁 ENTREGAS:\nDia da entrega: 24/12/2026\nHorário: 10:00\nVendedor: Edson\n"
                          "Veículo: Mitsubishi Outlander Sport 2022 (RKH-5I14)\nObservação: lavar")[0]
    assert item["placa"] == "RKH5I14"
    abertas = [{"id": "1", "veiculo": "Outlander 2021", "placa": "RKU1D84"}, {"id": "2", "veiculo": "Outlander 2022", "placa": None}]
    assert eg._casar(item, abertas, None)["id"] == "2"
    assert eg._casar(item, [*abertas, {"id": "3", "veiculo": "x", "placa": "RKH-5I14"}], None)["id"] == "3"
    assert eg._casar(item, abertas[:1], None) is None
    assert eg.chave_carro("Toyota Corolla Cross 2022") == "corolla" and eg.chave_carro("Peugeot 208 Allure") == "208"
