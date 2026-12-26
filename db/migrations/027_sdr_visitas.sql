-- o relatório diário das SDRs passou a trazer "Visitas"
alter table sdr_produtividade add column if not exists visitas int;
