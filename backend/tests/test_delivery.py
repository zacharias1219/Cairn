"""Replies leave through the channel's sender, whenever they are produced."""

from cairn.channels.email import parse_inbound
from cairn.channels.service import start_conversation
from cairn.engine import approvals
from cairn.engine.orchestrator import handle_message
from cairn.jobs import worker

from .helpers import rows


def _email(body: str, mid: str) -> bytes:
    return (f"From: Sam <sam@example.com>\r\nTo: support@acme.example\r\nSubject: Refund\r\n"
            f"Message-ID: <{mid}@example.com>\r\n\r\n{body}\r\n").encode()


async def test_an_email_customer_hears_back_after_a_human_approves(acme, sandbox):
    worker.load()
    order = next(o for o in sandbox.orders.values() if o["customer_email"].startswith("sam"))
    first = parse_inbound(_email(f"I want a refund for order {order['order_id']}", "a1"), str(acme))
    first.customer.email = order["customer_email"]
    first.customer.verified = True
    cid, _ = await start_conversation(acme, "email", first.customer, external_thread_id="<a1@example.com>")
    await handle_message(first, cid)
    second = parse_inbound(_email("Yes, please go ahead", "a2"), str(acme))
    second.customer = first.customer
    res = await handle_message(second, cid)
    assert res.approval, res.reply
    await worker.run_pending()
    before = await rows(acme, "select body from outbox_emails where conversation_id=%s", (cid,))
    assert len(before) == 2

    done = await approvals.decide(acme, res.approval["call_id"], approve=True, approver_id=None, approver_label="Riley")
    await worker.run_pending()
    after = await rows(acme, "select body, in_reply_to from outbox_emails where conversation_id=%s "
                             "order by created_at", (cid,))
    assert after[-1]["body"].strip() == done.reply.strip()
    assert after[-1]["in_reply_to"] == "<a2@example.com>"
