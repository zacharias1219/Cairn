-- Outcomes that can be defended, erasure that survives a restore, and learning from conversations.

-- ------------------------------------------------------------- outcomes (F9)

-- What each turn was about: 'order:A1001', 'subscription:SUB-1', 'topic:gift_cards', or 'intent:refund_request'
-- when the customer named nothing. Repeat contacts are found by comparing these.
alter table turns add column intent text;
alter table turns add column issues text[] not null default '{}';
create index on turns using gin (issues);
create index on turns (tenant_id, customer_id, started_at);

-- verified: solved, and the re-contact window passed quietly. billable: verified, and charged for.
-- They differ when a spending cap is reached or no rate has been agreed yet.
alter table outcomes add column verified boolean not null default false;
alter table outcomes add column issues text[] not null default '{}';
update outcomes set verified = true where billable;
update outcomes set billable = false where billable and amount_usd = 0;
create index on outcomes (tenant_id, finalized_at) where status = 'final';

-- Turns and pending outcomes from before this migration.
update turns t set intent = tr.output->>'intent' from turn_traces tr where tr.turn_id = t.id and tr.step = 'triage';
with old as (
  select id, split_part(issue_key, ':', 1) as intent, substr(issue_key, strpos(issue_key, ':') + 1) as ref
  from conversations where issue_key is not null
), refs as (
  select id, case when intent = 'policy_question' then 'topic:' || ref
                  when intent = ref then 'intent:' || intent
                  when ref like 'SUB%' then 'subscription:' || ref
                  else 'order:' || ref end as issue
  from old
), t as (
  update turns set issues = array[refs.issue] from refs where turns.conversation_id = refs.id
    and turns.intent is distinct from 'thanks' and turns.intent is distinct from 'greeting' returning 1
)
update outcomes set issues = array[refs.issue] from refs
where outcomes.conversation_id = refs.id and outcomes.status = 'pending';

-- ------------------------------------------------------------ erasure (F7)

-- error names what went wrong and never quotes data. log_entry is what goes to the external erasure log
-- (keyed hashes, no personal data) and logged_at when it got there.
alter table erasure_requests add column error text;
alter table erasure_requests add column log_entry jsonb;
alter table erasure_requests add column logged_at timestamptz;
create index on erasure_requests (tenant_id, customer_id);

-- ---------------------------------------------------------- retention (F10)

-- When the order and membership records were dropped from this conversation; null while it still needs them.
alter table conversations add column account_data_removed_at timestamptz;
create index on conversations (tenant_id, ended_at) where account_data_removed_at is null;
create index on conversations (tenant_id, last_activity_at);

-- cairn.retention = 'on' lets the retention job delete trail rows past the company's own limit, and nothing else.
create or replace function cairn_trail_guard() returns trigger
language plpgsql as $$
begin
  -- The trail is append-only. Erasure (F7) runs with cairn.erasure = 'on' inside its own transaction.
  if coalesce(current_setting('cairn.erasure', true), '') = 'on' then
    return case when tg_op = 'DELETE' then old else new end;
  end if;
  if tg_op = 'DELETE' and coalesce(current_setting('cairn.retention', true), '') = 'on' then
    return old;
  end if;
  if tg_op = 'UPDATE' and coalesce(current_setting('cairn.merge', true), '') = 'on'
     and to_jsonb(new) - 'customer_id' = to_jsonb(old) - 'customer_id' then
    return new;
  end if;
  raise exception 'trail tables are append-only (%.%)', tg_table_name, tg_op;
end $$;

-- ---------------------------------------------------- contact reasons (F13)

-- in_scope: at least one turn was about something the agent is meant to solve.
alter table outcomes add column in_scope boolean not null default false;
update outcomes set in_scope = intent in ('order_status','refund_request','cancel_subscription','change_address',
                                          'policy_question','complaint');

create table contact_reasons (
  id          uuid primary key default gen_random_uuid(),
  tenant_id   uuid not null references tenants(id) on delete cascade,
  label       text not null,
  centroid    vector(384) not null,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now()
);
select cairn_protect('contact_reasons');

-- What a closed conversation was about, in a line without personal data, and the group it fell into.
create table conversation_topics (
  conversation_id uuid primary key references conversations(id) on delete cascade,
  tenant_id       uuid not null references tenants(id) on delete cascade,
  customer_id     uuid references customers(id) on delete cascade,
  summary         text not null,
  heading         text not null,     -- the part of the summary that names the subject
  embedding       vector(384) not null,
  reason_id       uuid references contact_reasons(id) on delete set null,
  created_at      timestamptz not null default now()
);
create index on conversation_topics (tenant_id, reason_id);
select cairn_protect('conversation_topics');
