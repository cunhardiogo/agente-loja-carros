from app import db, leads, vendas_grupo

EQUIPE = [{"id": "c", "nome": "Carlos", "apelidos": [], "funcao": "vendedor", "telefone": "1", "lid": "c@lid"},
          {"id": "r", "nome": "Renata", "apelidos": [], "funcao": "sdr", "telefone": None, "lid": "r@lid"},
          {"id": "g", "nome": "Diogo", "apelidos": [], "funcao": "gerente", "telefone": None, "lid": None},
          {"id": "o", "nome": "Daniel", "apelidos": [], "funcao": "oficina", "telefone": "2", "lid": "o@lid"}]


def _banco(monkeypatch):
    def select(tabela, params=None):
        f = (params or {}).get("funcao")
        return [v for v in EQUIPE if not f or v["funcao"] in f[4:-1].split(",")]
    monkeypatch.setattr(db, "select", select)


def test_gerente_e_oficina_nao_viram_vendedor(monkeypatch):
    _banco(monkeypatch)
    assert vendas_grupo.vendedor_por_nome("Vendido pelo Carlos")["id"] == "c"
    assert vendas_grupo.vendedor_por_nome("Daniel, prepara o carro") is None
    assert vendas_grupo.vendedor_por_nome("Vendido, avisa o Diogo") is None
    assert vendas_grupo.vendedor_por_lid("o@lid") is None
    assert leads._vendedor("Daniel") is None and leads._vendedor("Carlos")["id"] == "c"


def test_mensagem_ainda_acha_a_oficina(monkeypatch):
    _banco(monkeypatch)
    assert vendas_grupo.vendedor_por_nome("Daniel", vendas_grupo.equipe())["telefone"] == "2"
