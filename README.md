# Agente Loja de Carros — Grupo SB

Agente de IA que lê os grupos de WhatsApp da loja (via Evolution API), extrai eventos de
negócio (vendas, agendamentos, anúncios, entregas, pagamentos, comparecimento) com IA e
grava estruturado no Supabase. Consulta por WhatsApp + dashboard.

## Stack
FastAPI (Render) · Evolution API (VPS) · Supabase (Postgres) · OpenAI · Dashboard React (depois)

## Rodar local
```bash
python -m venv .venv && .venv\Scripts\activate
pip install -r requirements.txt
# preencher OPENAI_API_KEY e MEU_NUMERO no .env
uvicorn app.main:app --reload
```

## Endpoints
- `GET  /health` — healthcheck; `problemas` traz os códigos do que está parado (`banco`, `ia`, `ia_consulta`, `whatsapp`, `webhook`, `grupos`)
- `POST /webhook/evolution` — recebe mensagens do Evolution (configurar webhook na instância)

## Configurar webhook no Evolution
Apontar a instância `diogo4895` para `https://agente.agenteintel.com.br/webhook/evolution`,
eventos `MESSAGES_UPSERT` e `MESSAGES_EDITED`.

## Quem pode alterar
Com `SOMENTE_LEITURA=true` (padrão) o agente não altera nada por conta própria. O que o dono pede por mensagem ele faz:
a liberação (`app/leitura.py`, `ordem_do_dono`) vale só durante aquela mensagem, e só depois de o Evolution confirmar que
ela existe e veio do número do dono. Cartão das vendas alteradas é atualizado na hora; a planilha de controle não é escrita.

## Quando algo falha
- Mensagem que não deu pra tratar vai pra fila (`app/fila.py`) e é tentada de novo em 5 min, 20 min, 1 h, 4 h e 12 h.
  Com a IA fora do ar a fila espera, sem gastar tentativas. Se desistir, avisa o dono.
- `app/saude.py` avisa o dono quando o banco, a IA, o WhatsApp, o webhook ou a leitura de um grupo para, e quando volta.
- `app/conferencia.py` compara vendas e entregas com o Trello todo dia às 18h30 e manda só as diferenças ao dono.
- `app/cobranca_dia.py` (seg a sáb, 18h45) manda ao dono as visitas sem resultado e as vendas sem over/retorno dos últimos 7 dias.
  Os vendedores só recebem se ele responder "cobrar" ou "cobrar Fulano", uma vez por dia cada.
- `app/equipe.py` grava o WhatsApp de quem já está cadastrado (`vendedores`) na primeira mensagem da pessoa no grupo da função dela, e avisa o dono.
- O vigia do GitHub (`.github/workflows/vigia.yml`) falha, e manda e-mail, se o `/health` não responde ou traz problema.

## Fluxo de ingestão
1. mensagem de grupo monitorado chega no webhook
2. idempotência por `message_id`
3. IA (`app/llm.py`) classifica + extrai → `Extracao`
4. confiança ≥ 0.8 → grava na tabela de domínio; senão → pede confirmação no seu WhatsApp
5. tudo é logado em `eventos_brutos` (auditoria/correção)

## Banco
Schema em `db/schema.sql`, seed em `db/seed.sql`. Já aplicados no projeto Supabase.

## Status das fases
- [x] Fase 0 — Infra (schema + seed + scaffold)
- [x] Fase 1 — Ingestão vendas/estoque/agendamento (IA structured output)
- [x] Fase 2 — comparecimento/pagamento/entrega (UPDATE) + loop de confirmação (sim/não/corrigir)
- [x] Fase 3 — Agente de consulta (Q&A WhatsApp, function calling)
- [x] Fase 4 — Mídia: ouve áudio (Whisper) e lê imagem/documento (visão)
- [x] Fase 5 — Dashboard (servido em /dashboard, protegido por DASHBOARD_TOKEN)
      Desempenho por vendedor, SDR, canal e carro (`app/desempenho.py`); precisa da migração `027_sdr_visitas.sql`.

## Dashboard
`https://<app>/dashboard` — pede o nome (lista em `config_flags`, `acesso_painel`, separada por vírgula) ou o `DASHBOARD_TOKEN` (env var obrigatória). Páginas: Visão geral, Vendedores, SDRs,
Agenda, Plano de ganhos, Canais e carros (por semana ou mês), Radar, Financeiro e Estoque.
Plano de ganhos (`app/plano.py`, migração `028_falhas.sql`): comissão, nível, bônus, pontos e prêmio do trimestre, contando carro
entregue. O agente aponta visita sem aviso, resumo atrasado e venda abaixo da tabela; só tira ponto o que o dono confirma.
Pontos valem desde 01/01/2027 e cortam o bônus a partir de fevereiro (`INICIO` e `OFICIAL`).
Na Agenda dá para marcar o resultado da visita: grava só no banco do agente e o "desfaz" do WhatsApp reverte.

## Timezone
Datas usam America/Sao_Paulo (`app/datas.py`), não o UTC do servidor.

## Segurança / segredos
- Nenhum segredo no repo: todas as chaves vivem nas env vars do Portainer
  (`SUPABASE_SERVICE_ROLE`, `OPENAI_API_KEY`, `EVOLUTION_APIKEY`, `DASHBOARD_TOKEN`,
  `WEBHOOK_TOKEN`). Números e id da planilha em `CONTEXTO_PRIVADO.md` (fora do git).
- Endpoints `/cron/*` e `/api/metrics` exigem `DASHBOARD_TOKEN` (comparação em tempo
  constante). O webhook aceita `WEBHOOK_TOKEN` opcional via `Authorization: Bearer` e
  tem rate limit de 300 req/min.
- **Rotação de chaves**: como o repo é público, rotacione periodicamente
  `SUPABASE_SERVICE_ROLE`, `OPENAI_API_KEY` e `EVOLUTION_APIKEY` (gerar nova no painel
  de origem → atualizar no Portainer → `docker service update --force agente_agente`).
  Qualquer chave que tenha passado por chat/log deve ser rotacionada na primeira
  oportunidade.
