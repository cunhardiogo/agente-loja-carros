-- falhas do plano de ganhos decididas pelo dono (o que o agente só detectou não é gravado)
create table if not exists falhas (
    id uuid primary key default gen_random_uuid(),
    chave text not null unique,
    vendedor_id uuid not null references vendedores(id),
    tipo text not null,
    dia date not null,
    prova text,
    status text not null default 'confirmada' check (status in ('confirmada', 'cancelada', 'pendente')),
    decidido_em timestamptz not null default now(),
    created_at timestamptz not null default now()
);
alter table falhas enable row level security;
create index if not exists falhas_dia on falhas (dia);
