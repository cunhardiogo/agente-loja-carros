from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    supabase_url: str
    supabase_service_role: str

    openai_api_key: str = ""
    openai_model_extracao: str = "gpt-4.1-mini"
    openai_model_consulta: str = "gpt-4.1"
    # LLM plugável: base_url compatível-OpenAI (OpenRouter/Together/local etc.). Vazio = OpenAI padrão.
    openai_base_url: str = ""
    # Claude no lugar da OpenAI: basta preencher a chave (vazia = OpenAI). Áudio continua no Whisper/OpenAI.
    anthropic_api_key: str = ""
    claude_model_extracao: str = "claude-haiku-5-5"
    claude_model_consulta: str = "claude-opus-5-6"

    # Meta Ads (cruzamento gasto/leads x vendas do canal Tráfego)
    meta_token: str = ""
    meta_ad_account: str = ""  # ex: act_3259576197605298

    # só leitura: não mexe em Trello, planilha nem WhatsApp dos outros (só responde ao dono). Ver app/leitura.py
    somente_leitura: bool = True

    evolution_url: str = ""
    # Coletor: lê os grupos (diogo4895)
    evolution_instance: str = ""
    evolution_apikey: str = ""
    # Assistente: manda relatórios e responde o dono (2º chip)
    evolution_assist_instance: str = ""
    evolution_assist_apikey: str = ""

    meu_numero: str = ""
    # números extras que recebem os relatórios (separados por vírgula) — vem do ambiente
    numeros_relatorio: str = ""
    confianca_minima: float = 0.8
    verify_ssl: bool = True
    dashboard_token: str = ""
    # token opcional do webhook (header Authorization: Bearer ...). Vazio = sem checagem.
    webhook_token: str = ""
    # agendamentos vêm da planilha (fonte única); grupos não criam agendamento
    agendamento_via_grupo: bool = False
    # id da planilha de agendamentos — sem default; configurar no ambiente
    planilha_sheet_id: str = ""
    # planilha de controle (Google Sheets) escrita por conta de serviço — JSON cru ou base64
    google_sa_json: str = ""
    # Trello (quadro ESTOQUE): venda/entrega movem o cartão do carro
    trello_key: str = ""
    trello_token: str = ""
    trello_board: str = ""
    # link de avaliação no Google (vai na mensagem de pós-venda, se configurado)
    google_review_url: str = ""
    autocerto_base: str = "https://integracao.autocerto.com"
    autocerto_user: str = ""
    autocerto_pass: str = ""
    autocerto_unidade: int = 1824  # estoque real do site (a 3049 é cadastro antigo)
    autocerto_unidades: str = ""   # várias lojas no mesmo login: "1824,3050"
    # alternativa à conta de serviço: cliente OAuth + refresh token (autorizado uma vez)
    google_client_id: str = ""
    google_client_secret: str = ""
    google_refresh_token: str = ""
    controle_sheet_id: str = ""

    @property
    def usa_claude(self) -> bool:
        return bool(self.anthropic_api_key)

    @property
    def modelo_extracao(self) -> str:
        return self.claude_model_extracao if self.usa_claude else self.openai_model_extracao

    @property
    def modelo_consulta(self) -> str:
        return self.claude_model_consulta if self.usa_claude else self.openai_model_consulta


settings = Settings()
