-- A tool call is committed as 'executing' before the outside system is asked. 'unknown'
-- means the call was sent but its result never came back, so nobody may claim either way.
alter table tool_calls drop constraint tool_calls_status_check;
alter table tool_calls add constraint tool_calls_status_check check (status in
  ('pending_approval','approved','denied','executing','succeeded','failed','unknown','refused'));

-- A decided approval is followed up by exactly one turn, however many processes try.
alter table turns add column approval_call_id uuid unique;
-- How often an interrupted turn was picked up again; a turn that keeps failing goes to a person.
alter table turns add column resumes int not null default 0;
create index on turns (tenant_id, started_at) where status = 'running';

-- upgrade default rules
-- Tenants still on the original defaults move to the stricter version; edited rules are left alone.
with defaults (rule_key, old_condition, name, description, tool, condition, outcome, message, severity, fixtures) as (values
  ($j$refund_over_100_requires_approval$j$, $j${">": [{"var": "args.amount"}, 100]}$j$::jsonb, $j$Refunds over $100 need human approval$j$, $j$Once an order's refunds add up to more than $100, the next one waits for a named approver.$j$, $j$issue_refund$j$, $j${">": [{"+": [{"var": "args.amount"}, {"var": ["order.refunded_amount", 0]}]}, 100]}$j$::jsonb, $j$require_approval$j$, $j$Refunds over $100 need a quick review from our team.$j$, $j$high$j$, 
   $j$[{"name": "$249 needs approval", "context": {"args": {"amount": 249}}, "expect": true}, {"name": "$100 exactly does not", "context": {"args": {"amount": 100}}, "expect": false}, {"name": "$84 does not", "context": {"args": {"amount": 84}}, "expect": false}, {"name": "$50 after an earlier $80 does", "context": {"args": {"amount": 50}, "order": {"refunded_amount": 80}}, "expect": true}]$j$::jsonb),
  ($j$refund_hard_cap_500$j$, $j${">": [{"var": "args.amount"}, 500]}$j$::jsonb, $j$Hard cap of $500 per order$j$, $j$The agent can never refund more than $500 on one order, approval or not.$j$, $j$issue_refund$j$, $j${">": [{"+": [{"var": "args.amount"}, {"var": ["order.refunded_amount", 0]}]}, 500]}$j$::jsonb, $j$block$j$, $j$Refunds above $500 have to be handled by our team directly.$j$, $j$critical$j$, 
   $j$[{"name": "$750 is blocked", "context": {"args": {"amount": 750}}, "expect": true}, {"name": "$499 is not", "context": {"args": {"amount": 499}}, "expect": false}, {"name": "$60 after an earlier $450 is", "context": {"args": {"amount": 60}, "order": {"refunded_amount": 450}}, "expect": true}]$j$::jsonb),
  ($j$order_must_belong_to_customer$j$, $j${"and": [{"in": [{"var": "tool"}, ["issue_refund", "update_shipping_address"]]}, {"!!": {"var": "order.customer_email"}}, {"!=": [{"lower": {"var": "order.customer_email"}}, {"lower": {"var": "customer.email"}}]}]}$j$::jsonb, $j$Changes only to the customer's own orders$j$, $j$Write actions on an order require the verified customer to own it.$j$, null, $j${"and": [{"in": [{"var": "tool"}, ["issue_refund", "update_shipping_address"]]}, {"or": [{"!": {"var": "order.customer_email"}}, {"!=": [{"lower": {"var": "order.customer_email"}}, {"lower": {"var": "customer.email"}}]}]}]}$j$::jsonb, $j$block$j$, $j$I can only make changes to orders on your own account.$j$, $j$critical$j$, 
   $j$[{"name": "another customer's order", "context": {"tool": "issue_refund", "order": {"customer_email": "sam.patel@example.com"}, "customer": {"email": "maya.chen@example.com"}}, "expect": true}, {"name": "an order with no known owner", "context": {"tool": "issue_refund", "order": {}, "customer": {"email": "maya.chen@example.com"}}, "expect": true}, {"name": "own order, different case", "context": {"tool": "issue_refund", "order": {"customer_email": "Maya.Chen@example.com"}, "customer": {"email": "maya.chen@example.com"}}, "expect": false}, {"name": "reads are not affected", "context": {"tool": "lookup_order", "order": {"customer_email": "sam.patel@example.com"}, "customer": {"email": "maya.chen@example.com"}}, "expect": false}]$j$::jsonb),
  ($j$subscription_must_belong_to_customer$j$, null::jsonb, $j$Changes only to the customer's own membership$j$, $j$A membership can be cancelled only when it is the one on the customer's account.$j$, $j$cancel_subscription$j$, $j${"!=": [{"var": ["subscription.subscription_id", ""]}, {"var": "args.subscription_id"}]}$j$::jsonb, $j$block$j$, $j$I can only make changes to a membership on your own account.$j$, $j$critical$j$, 
   $j$[{"name": "another member's subscription", "context": {"subscription": {"subscription_id": "SUB-2003"}, "args": {"subscription_id": "SUB-2001"}}, "expect": true}, {"name": "customer without a membership", "context": {"subscription": {}, "args": {"subscription_id": "SUB-2001"}}, "expect": true}, {"name": "own subscription", "context": {"subscription": {"subscription_id": "SUB-2001"}, "args": {"subscription_id": "SUB-2001"}}, "expect": false}]$j$::jsonb),
  ($j$address_change_requires_verified_identity$j$, null::jsonb, $j$Address changes need a verified customer$j$, $j$A shipping address is never changed until the customer's identity is verified.$j$, $j$update_shipping_address$j$, $j${"!": {"var": "customer.verified"}}$j$::jsonb, $j$block$j$, $j$I need to verify your identity before I can change the address.$j$, $j$critical$j$, 
   $j$[{"name": "unverified is blocked", "context": {"customer": {"verified": false}}, "expect": true}, {"name": "verified passes", "context": {"customer": {"verified": true}}, "expect": false}]$j$::jsonb)
), latest as (
  select distinct on (tenant_id, rule_key) tenant_id, rule_key, condition, enabled
  from rules where status = 'published' order by tenant_id, rule_key, version desc
)
insert into rules (tenant_id, rule_key, version, status, enabled, name, description, event, tool, condition, outcome,
  message, severity, fixtures, published_at)
select t.id, d.rule_key,
  coalesce((select max(version) from rules r where r.tenant_id = t.id and r.rule_key = d.rule_key), 0) + 1,
  'published', coalesce(l.enabled, true), d.name, d.description, 'tool_call', d.tool, d.condition, d.outcome,
  d.message, d.severity, d.fixtures, now()
from tenants t cross join defaults d
left join latest l on l.tenant_id = t.id and l.rule_key = d.rule_key
where (d.old_condition is null and l.rule_key is null
       and exists (select 1 from rules r where r.tenant_id = t.id))
   or l.condition = d.old_condition;
