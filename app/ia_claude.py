"""Claude no lugar da OpenAI, ligado pela env ANTHROPIC_API_KEY (vazia = OpenAI, como antes).

O resto do agente chama `client.chat.completions.create(...)`. Este cliente aceita essa mesma chamada e a faz pelo
SDK oficial da Anthropic, para a troca ser reversível sem mexer nos grupos. Áudio não passa por aqui: o Claude não
transcreve, então o Whisper continua na OpenAI."""
import json
import re
from types import SimpleNamespace

import anthropic

MAX_TOKENS = 16000
_DATA_URI = re.compile(r"^data:([^;]+);base64,(.*)$", re.S)
_TIPOS_IMAGEM = {"image/jpeg", "image/png", "image/gif", "image/webp"}


class RespostaInvalida(RuntimeError):
    """Recusa ou resposta cortada: quem chamou trata como falha da IA (e a mensagem pode ser relida depois)."""


class _Mensagem(SimpleNamespace):
    def model_dump(self, **_) -> dict:
        # os blocos originais voltam intactos no próximo passo (o raciocínio do Claude não pode ser alterado)
        return {"role": "assistant", "content": self.content, "_blocos": self.blocos}


def _bloco(parte: dict) -> dict:
    if parte["type"] == "text":
        return {"type": "text", "text": parte["text"]}
    m = _DATA_URI.match(parte["image_url"]["url"])
    if not m:
        raise ValueError("imagem precisa vir em base64")
    mime = m.group(1).strip().lower().replace("image/jpg", "image/jpeg")
    return {"type": "image", "source": {"type": "base64", "media_type": mime if mime in _TIPOS_IMAGEM else "image/jpeg",
                                        "data": m.group(2)}}


def _mensagens(messages: list[dict]) -> tuple[str, list[dict]]:
    sistema, out, ultimo_tool = [], [], False
    for m in messages:
        papel = m["role"]
        if papel == "system":
            sistema.append(m["content"])
            continue
        if papel == "tool":  # todos os resultados de uma rodada vão numa única mensagem
            r = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
            if ultimo_tool:
                out[-1]["content"].append(r)
            else:
                out.append({"role": "user", "content": [r]})
            ultimo_tool = True
            continue
        ultimo_tool = False
        if papel == "assistant" and not out:
            continue  # a conversa precisa começar pelo usuário
        c = m.get("_blocos") or m.get("content")
        if isinstance(c, list) and not m.get("_blocos"):
            c = [_bloco(p) for p in c]
        if c:
            out.append({"role": papel, "content": c})
    return "\n\n".join(sistema), out


def _so_json(texto: str) -> str:
    i, f = texto.find("{"), texto.rfind("}")
    if i < 0 or f < i:
        raise RespostaInvalida("a IA não devolveu JSON")
    texto = texto[i:f + 1]
    json.loads(texto)
    return texto


class ClienteClaude:
    def __init__(self, api_key: str, modelo_extracao: str, verify: bool = True, sdk=None):
        self._sdk = sdk or anthropic.Anthropic(
            api_key=api_key, timeout=60, http_client=anthropic.DefaultHttpxClient(verify=verify))
        self._modelo_extracao = modelo_extracao
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, *, model: str, messages: list[dict], tools: list | None = None,
                response_format: dict | None = None, **_ignorados):
        # temperature e tool_choice="auto" ficam de fora: os modelos atuais recusam a primeira e já usam o segundo
        sistema, msgs = _mensagens(messages)
        k: dict = {"model": model, "max_tokens": MAX_TOKENS, "messages": msgs,
                   "output_config": {"effort": "low" if model == self._modelo_extracao else "medium"}}
        if sistema:
            k["system"] = sistema
        if tools:
            k["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                           "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}}
                          for t in tools]
        if "haiku" in model:  # não tem modelo reserva do lado do servidor
            r = self._sdk.messages.create(**k)
        else:  # recusa por filtro de segurança: a própria API refaz em outro modelo
            r = self._sdk.beta.messages.create(**k, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        if r.stop_reason not in ("end_turn", "tool_use", "stop_sequence"):
            raise RespostaInvalida(f"resposta da IA interrompida: {r.stop_reason}")

        texto = "".join(b.text for b in r.content if b.type == "text").strip()
        if (response_format or {}).get("type") == "json_object":
            texto = _so_json(texto)
        chamadas = [SimpleNamespace(id=b.id, type="function", function=SimpleNamespace(
            name=b.name, arguments=json.dumps(b.input, ensure_ascii=False)))
            for b in r.content if b.type == "tool_use"] if r.stop_reason == "tool_use" else []
        entrada = r.usage.input_tokens + (r.usage.cache_read_input_tokens or 0) + (r.usage.cache_creation_input_tokens or 0)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=_Mensagem(content=texto, tool_calls=chamadas or None, blocos=r.content))],
            usage=SimpleNamespace(prompt_tokens=entrada, completion_tokens=r.usage.output_tokens))
