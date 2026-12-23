-- 026_funcao_oficina — responsável pela oficina não é vendedor nem gerente
alter type vendedor_funcao add value if not exists 'oficina';
