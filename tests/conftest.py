import os

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_ROLE", "test-key")
os.environ.setdefault("OPENAI_API_KEY", "sk-test")
os.environ["SOMENTE_LEITURA"] = "false"  # os testes de escrita usam clientes falsos; a trava tem teste próprio
