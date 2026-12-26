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
