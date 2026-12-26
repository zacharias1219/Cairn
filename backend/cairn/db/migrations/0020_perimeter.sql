-- The outside edge: sign-in, channels and hand-offs.

-- Bumped when a password changes, which ends every session issued before it.
alter table users add column session_epoch int not null default 0;

drop function auth_user_by_email(text);
create function auth_user_by_email(p_email text)
returns table (id uuid, tenant_id uuid, password_hash text, role text, session_epoch int)
language sql security definer set search_path = public stable as $$
  select id, tenant_id, password_hash, role, session_epoch from users where lower(email) = lower(p_email)
$$;

-- Credentials a tenant gives us (or we generate for them), sealed with cairn.security.crypto.seal.
-- meta holds only what may be shown: a DKIM selector and public key, for example.
create table tenant_secrets (
  tenant_id    uuid not null references tenants(id) on delete cascade,
  name         text not null,
  ciphertext   bytea not null,
  wrapped_key  bytea not null,
  meta         jsonb not null default '{}'::jsonb,
  created_at   timestamptz not null default now(),
  primary key (tenant_id, name)
);
select cairn_protect('tenant_secrets');

-- Which emails have been taken in, so a relay delivering one twice gets one answer.
-- The key is a hash of the Message-ID; no personal data is kept here.
create table inbound_emails (
  tenant_id       uuid not null references tenants(id) on delete cascade,
  message_key     text not null,
  conversation_id uuid references conversations(id) on delete cascade,
  received_at     timestamptz not null default now(),
  processed_at    timestamptz,
  primary key (tenant_id, message_key)
);
select cairn_protect('inbound_emails');

alter table outbox_emails
  add column status text not null default 'queued' check (status in ('queued','sent','failed','not_configured')),
  add column error text,
  add column attempts int not null default 0,
  add column reply_to uuid references messages(id) on delete cascade,
  add unique (tenant_id, reply_to);
update outbox_emails set status = 'not_configured', error = 'Written before outgoing email existed' where sent_at is null;
create index on outbox_emails (tenant_id, message_id);

-- delivery_status is queued, delivered, failed or "not configured".
alter table handoffs
  add column attempts int not null default 0,
  add column error text,
  add column external_ref text,
  add column delivered_at timestamptz;

-- Demo companies get the demo store and the sandbox commerce server. Until now `cairn seed`
-- was the only way to create a company, and it always gave it the sandbox tools.
alter table tenants add column is_demo boolean not null default false;
update tenants set is_demo = true where id in (select tenant_id from tools where server_url = 'sandbox://commerce');

drop function auth_tenant_by_slug(text);
create function auth_tenant_by_slug(p_slug text)
returns table (id uuid, name text, is_demo boolean)
language sql security definer set search_path = public stable as $$
  select id, name, is_demo from tenants where slug = p_slug
$$;

-- Merging two records of one person moves their trail to the kept record. With cairn.merge = 'on'
-- a trail row may change its customer_id; every other column must stay as it was written.
create or replace function cairn_trail_guard() returns trigger
language plpgsql as $$
begin
  -- The trail is append-only. Erasure (F7) runs with cairn.erasure = 'on' inside its own transaction.
  if coalesce(current_setting('cairn.erasure', true), '') = 'on' then
    return case when tg_op = 'DELETE' then old else new end;
  end if;
  if tg_op = 'UPDATE' and coalesce(current_setting('cairn.merge', true), '') = 'on'
     and to_jsonb(new) - 'customer_id' = to_jsonb(old) - 'customer_id' then
    return new;
  end if;
  raise exception 'trail tables are append-only (%.%)', tg_table_name, tg_op;
end $$;
