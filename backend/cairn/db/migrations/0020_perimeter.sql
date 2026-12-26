-- The outside edge: sign-in, channels and hand-offs.

-- Bumped when a password changes, which ends every session issued before it.
alter table users add column session_epoch int not null default 0;

drop function auth_user_by_email(text);
create function auth_user_by_email(p_email text)
returns table (id uuid, tenant_id uuid, password_hash text, role text, session_epoch int)
language sql security definer set search_path = public stable as $$
  select id, tenant_id, password_hash, role, session_epoch from users where lower(email) = lower(p_email)
$$;
