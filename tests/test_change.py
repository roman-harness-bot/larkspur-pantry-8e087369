"""Change larkspur-change-1: R7, R16, R17, R23, R24."""

import asyncio

import pytest

import logic
from appkit import Context, Delivery, Policies, State
from tests.test_logic import World

CHANGE = "2026-03-10T13:00:00Z"
AFTER = "2026-12-21T10:00:00+00:00"
DELIVERED = "2026-12-17 12:00"
MISSING_MONEY = "The lamb stew was missing. I want my money back."


@pytest.fixture
def run(tmp_path):
    state = State(str(tmp_path / "s.db"))
    policies = Policies([{"from": None, "file": "policy/v1.json"}, {"from": CHANGE, "file": "policy/v2.json"}])

    def go(world, kind="ticket.created", payload=None, now=AFTER):
        ctx = Context(world, state, policies, "p", "2", now)
        d = Delivery("r", kind, now, {"ticket_id": "TK-2"} if payload is None else payload)
        return asyncio.run(logic.handle(d, ctx))

    return go


def approve(by):
    return {"approval_id": "AP-1", "decision": "approved", "by": by, "event_id": "E1"}


@pytest.mark.parametrize("total,asked", [(8000, False), (8004, True)])
def test_missing_refund_limit(run, total, asked):
    w = World(MISSING_MONEY, delivered_at=DELIVERED, total=total)
    assert run(w)["status"] == "deferred"
    run(w)
    assert [r["channel"] for r in w.did("teamchat_request_approval")] == (["accounts"] if asked else [])
    assert len(w.did("payments_refund")) == (0 if asked else 1)
    assert w.did("helpdesk_set_status")[-1]["status"] == "pending"


def test_retried_direct_refund_pays_once(run):
    w = World(MISSING_MONEY, delivered_at=DELIVERED)
    w.fail["helpdesk_set_status"] = RuntimeError("crash after the refund")
    with pytest.raises(RuntimeError):
        run(w)
    w.fail = {}
    run(w)
    assert len(w.did("payments_refund")) == 1 and not w.did("teamchat_post")


@pytest.mark.parametrize("by,paid", [("Aoife", 1), ("Aoife Byrne", 1), ("Sean", 0), (None, 0)])
def test_only_aoife_approves(run, by, paid):
    w = World(MISSING_MONEY, delivered_at=DELIVERED, total=12000)
    run(w)
    run(w, "approval.decided", approve(by))
    assert len(w.did("payments_refund")) == paid
    assert w.did("helpdesk_set_status")[-1]["status"] == ("pending" if paid else "open")


def test_old_case_keeps_old_approval(run):
    w = World(MISSING_MONEY, delivered_at=DELIVERED)
    run(w, now="2026-03-09T10:00:00Z")
    assert w.did("teamchat_request_approval")[0]["channel"] == "box-desk-approvals"
    run(w, "approval.decided", approve("Sean"))
    assert len(w.did("payments_refund")) == 1


@pytest.mark.parametrize("attachments,gift,remedy", [
    ([{"filename": "stew.jpg"}], False, "refund"),
    ([], False, "store_credit"),
    ([{"filename": "receipt.pdf"}], False, "store_credit"),
    ([{"filename": "stew.jpg"}], True, "store_credit"),
    (None, False, None),
    ([{"id": "a1"}], False, None),
])
def test_spoiled_photo(run, attachments, gift, remedy):
    w = World("The lamb stew arrived mouldy. See the photo.", delivered_at=DELIVERED, gift_card=gift)
    if attachments is not None:
        w.tickets["TK-2"]["attachments"] = attachments
    run(w)
    requests = w.did("teamchat_request_approval")
    if remedy is None:
        assert not requests and w.did("helpdesk_set_status")[-1]["status"] == "open"
    else:
        assert f"remedy {remedy};" in requests[0]["reason"] and requests[0]["channel"] == "box-desk-approvals"
    assert not w.did("payments_refund")


@pytest.mark.parametrize("now,skipped", [("2026-12-22T11:59:00+00:00", 1), ("2026-12-22T12:00:00+00:00", 0)])
def test_thursday_cutoff_is_noon(run, now, skipped):
    w = World("Please skip my next box.")  # the live kitchen still answers tue 18:00
    run(w, now=now)
    assert len(w.did("subscription_skip")) == skipped


def test_before_the_change_the_live_cutoff_wins(run):
    w = World("Please skip my next box.")
    run(w, now="2026-03-10T12:59:00Z")  # a Tuesday: past noon, before 18:00
    assert len(w.did("subscription_skip")) == 1
