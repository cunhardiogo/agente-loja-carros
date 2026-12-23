import json
from types import SimpleNamespace as N

import pytest

from app import consulta, llm
from app.config import settings
from app.ia_claude import ClienteClaude, RespostaInvalida


class SDK:
    def __init__(self, *respostas):
        self.pedidos, self._r = [], list(respostas)
        self.messages = N(create=self._create)
        self.beta = N(messages=N(create=self._create))

    def _create(self, **k):
        self.pedidos.append(json.loads(json.dumps(k, default=vars)))
        return self._r.pop(0)


def resp(*blocos, stop="end_turn"):
    return N(content=list(blocos), stop_reason=stop,
             usage=N(input_tokens=10, output_tokens=5, cache_read_input_tokens=2, cache_creation_input_tokens=None))


def txt(t):
    return N(type="text", text=t)


def cli(*r):
    sdk = SDK(*r)
    return ClienteClaude("k", "claude-haiku-5-5", sdk=sdk), sdk


def test_json_com_imagem_e_sem_temperature():
    c, sdk = cli(resp(txt('```json\n{"itens": []}\n```')))
    r = c.chat.completions.create(model="claude-haiku-5-5", temperature=0, response_format={"type": "json_object"}, messages=[
        {"role": "system", "content": "S"},
        {"role": "user", "content": [{"type": "text", "text": "oi"},
                                     {"type": "image_url", "image_url": {"url": "data:image/jpg;base64,QUJD"}}]}])
    assert json.loads(r.choices[0].message.content) == {"itens": []}
    assert (r.usage.prompt_tokens, r.usage.completion_tokens) == (12, 5)
    p = sdk.pedidos[0]
    assert "temperature" not in p and "fallbacks" not in p and p["system"] == "S"
    assert p["messages"][0]["content"][1]["source"] == {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}


@pytest.mark.parametrize("r", [resp(txt("{"), stop="max_tokens"), resp(stop="refusal"), resp(txt("não sei"))])
def test_resposta_ruim_vira_erro(r):
    c, _ = cli(r)
    with pytest.raises(RespostaInvalida):
        c.chat.completions.create(model="claude-haiku-5-5", response_format={"type": "json_object"},
                                  messages=[{"role": "user", "content": "x"}])


def test_responder_usa_ferramentas(monkeypatch):
    c, sdk = cli(resp(N(type="thinking", thinking="", signature="s"),
                      N(type="tool_use", id="a", name="ranking_vendedores", input={"periodo": "mes"}),
                      N(type="tool_use", id="b", name="ranking_vendedores", input={"periodo": "semana"}), stop="tool_use"),
                 resp(txt("Carlos lidera")))
    monkeypatch.setattr(consulta, "_client", c)
    monkeypatch.setattr(consulta, "_system_dinamico", lambda: "S")
    monkeypatch.setitem(consulta.DISPATCH, "ranking_vendedores", lambda periodo="mes": {"p": periodo})
    monkeypatch.setattr(type(settings), "modelo_consulta", property(lambda s: "claude-opus-5-6"))
    hist = [{"role": "assistant", "content": "antigo"}, {"role": "user", "content": "oi"}]
    assert consulta.responder("quem lidera?", hist) == "Carlos lidera"
    p = sdk.pedidos[1]
    assert p["fallbacks"] == "default" and p["tools"][0]["input_schema"]["type"] == "object"
    assert p["messages"][0] == {"role": "user", "content": "oi"}
    assert p["messages"][-2]["content"][0] == {"type": "thinking", "thinking": "", "signature": "s"}
    assert [b["tool_use_id"] for b in p["messages"][-1]["content"]] == ["a", "b"]


def test_extrair_valida_no_schema(monkeypatch):
    c, _ = cli(resp(txt('{"tipo_evento": "venda", "confianca": 0.9, "modelo": "Onix"}')))
    monkeypatch.setattr(llm, "_client", c)
    monkeypatch.setattr(settings, "anthropic_api_key", "k")
    e = llm.extrair("Onix vendido", "VENDAS", "vendas", [])
    assert e.tipo_evento.value == "venda" and e.modelo == "Onix"
