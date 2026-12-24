-- A table added after the foundation gets the same tenant isolation by calling
--   select cairn_protect('table_name');
create or replace function cairn_protect(t text) returns void
language plpgsql as $$
begin
  execute format('alter table %I enable row level security', t);
  execute format('alter table %I force row level security', t);
  execute format('create policy tenant_isolation on %I using (tenant_id = cairn_tenant()) '
                 'with check (tenant_id = cairn_tenant())', t);
end $$;

alter table conversations drop constraint conversations_channel_check;
alter table conversations add constraint conversations_channel_check
  check (channel in ('web','email','pap','sms','whatsapp','voice','playground','eval','replay'));
