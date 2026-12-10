"""Ledger and the 7-step decision pipeline (PS section 10)."""
import httpx
import pytest

from app import ledger
from app.main import app
from app.rules import engine
from app.rules.engine import RuleOutcome
from app.session import SessionState, SessionConfig, store

TS = "2026-12-10T22:10:00+06:00"
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def cust(cid):
    return {"id": cid, "segment": "SALARIED", "age_band": "26-35", "account_age_days": 1460,
            "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}


class Night:
    """Drives one night over HTTP, numbering events 2, 3, 4... in order."""

    def __init__(self, client, sid="S-1", balances=(("A-1", 10000), ("A-2", 500)), cap=2, default="APPROVE"):
        self.c, self.sid, self.seq = client, sid, 1
        self.cfg = {"night_start": TS, "night_end": "2026-12-11T06:00:00+06:00",
                    "hold_capacity_per_hour": cap, "gap_timeout_ms": 1500,
                    "accounts": [{"account_id": a, "customer_id": "C-" + a[2:], "balance": b} for a, b in balances],
                    "rules": {"version": "R-1", "default": {"decision": default, "reason": "NONE"}, "rules": []}}

    async def start(self):
        r = await self.c.post("/decide", json={"session_id": self.sid, "seq": 1, "type": "SESSION_START",
                                               "ts": TS, "received_at": TS, "config": self.cfg})
        assert r.status_code == 200
        return self

    async def send(self, etype, ts=TS, **fields):
        self.seq += 1
        ev = {"session_id": self.sid, "seq": self.seq, "type": etype, "ts": ts, "received_at": ts, **fields}
        r = await self.c.post("/decide", json=ev)
        assert r.status_code == 200, r.text
        return r.json()

    def money(self, etype, account, amount, **extra):
        return self.send(etype, customer=cust(account), account_id=account, amount=amount, **extra)

    def transfer(self, account, amount, rail="NPSB", to="X-9", ts=TS):
        return self.send("TRANSFER", ts=ts, customer=cust(account), account_id=account, amount=amount, rail=rail,
                         device_id="D-1", geo="Dhaka",
                         counterparty={"account_id": to, "bank": "B", "name": "N", "first_seen": None})

    @property
    def state(self):
        return store.get(self.sid)

    def bal(self, account="A-1"):
        return self.state.balances[account]


@pytest.fixture(autouse=True)
def clean():
    store.clear()
    yield
    store.clear()


@pytest.fixture
async def client():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


@pytest.fixture
def rules(monkeypatch):
    """Replace the (stub) rule engine's answer: rules(decision, reasons=[...], matched=[...], freeze=False)."""
    def set_outcome(decision, reasons=("ACCOUNT_TAKEOVER",), matched=("R-1",), freeze=False, facts=None):
        monkeypatch.setattr(engine, "evaluate", lambda ruleset, event, ctx: RuleOutcome(
            decision, list(reasons), list(matched), freeze, dict(facts or {})))
    return set_outcome


def assert_shape(body, decision, reasons, matched=(), actions=(), balance=None):
    assert body["decision"] == decision
    assert body["reason_codes"] == list(reasons)
    assert body["matched_rules"] == list(matched)
    assert body["actions"] == list(actions)
    if balance is not None:
        assert body["balance_after"] == balance
        assert type(body["balance_after"]) is int
    assert isinstance(body["explanation"], str) and body["explanation"]


# ------------------------------------------------------------------ step 1: money in

async def test_salary_credit_is_approved_and_credited(client):
    n = await Night(client).start()
    body = await n.money("SALARY_CREDIT", "A-1", 2500, source="ACME")
    assert_shape(body, "APPROVE", ["NONE"], balance=12500)
    assert "facts" not in body  # never reached the rule engine
    assert n.bal() == 12500


async def test_remittance_is_approved_and_credited(client):
    n = await Night(client).start()
    body = await n.money("REMITTANCE_IN", "A-2", 40000, source_country="MY")
    assert_shape(body, "APPROVE", ["NONE"], balance=40500)
    assert n.bal("A-2") == 40500 and n.bal("A-1") == 10000


async def test_money_in_never_runs_rules(client, rules):
    rules("DECLINE", freeze=True)  # would decline and freeze if consulted
    n = await Night(client).start()
    body = await n.money("SALARY_CREDIT", "A-1", 100, source="X")
    assert_shape(body, "APPROVE", ["NONE"], balance=10100)
    assert not n.state.frozen


async def test_credits_accumulate_and_can_be_spent(client):
    n = await Night(client, balances=(("A-1", 0),)).start()
    await n.money("SALARY_CREDIT", "A-1", 3000, source="X")
    await n.money("REMITTANCE_IN", "A-1", 2000, source_country="SA")
    body = await n.transfer("A-1", 5000)  # exactly the available 5000
    assert_shape(body, "APPROVE", ["NONE"], balance=0)


# ------------------------------------------------------------------ steps 3, 7: debits and funds

@pytest.mark.parametrize("etype,extra", [
    ("BILL_PAY", {"biller_category": "GAS"}),
    ("MFS_CASHOUT", {"agent_id": "AG-1", "geo": "Dhaka"}),
    ("CARD_TXN", {"card_id": "K-1", "entry_mode": "POS", "merchant": {"id": "M", "category": "G", "country": "BD"}}),
])
async def test_other_money_out_events_debit(client, etype, extra):
    n = await Night(client).start()
    body = await n.money(etype, "A-1", 1500, **extra)
    assert_shape(body, "APPROVE", ["NONE"], balance=8500)
    assert body["facts"] == {} and "default applies" in body["explanation"]  # reached the (stub) rule engine


async def test_transfer_debits_and_balance_after_tracks_every_event(client):
    n = await Night(client).start()
    seen = [(await n.transfer("A-1", a))["balance_after"] for a in (1000, 2500, 500)]
    assert seen == [9000, 6500, 6000]


async def test_insufficient_funds_declines_and_changes_nothing(client):
    n = await Night(client).start()
    body = await n.transfer("A-1", 10001)
    assert_shape(body, "DECLINE", ["INSUFFICIENT_FUNDS"], balance=10000)
    assert body["matched_rules"] == [] and body["actions"] == []
    assert n.bal() == 10000
    assert_shape(await n.transfer("A-1", 10000), "APPROVE", ["NONE"], balance=0)  # exact balance is enough
    assert_shape(await n.transfer("A-1", 1), "DECLINE", ["INSUFFICIENT_FUNDS"], balance=0)


async def test_insufficient_funds_is_checked_before_the_rules(client, rules):
    rules("HOLD")
    n = await Night(client).start()
    body = await n.transfer("A-2", 501)  # A-2 has 500
    assert_shape(body, "DECLINE", ["INSUFFICIENT_FUNDS"], balance=500)
    assert n.state.holds_used == {} and n.state.open_holds == {}


async def test_accounts_do_not_share_balances(client):
    n = await Night(client).start()
    await n.transfer("A-1", 4000)
    assert (n.bal("A-1"), n.bal("A-2")) == (6000, 500)


async def test_big_numbers_stay_exact_integers(client):
    big = 2**53 + 1  # not representable as a float
    n = await Night(client, balances=(("A-1", big),)).start()
    body = await n.transfer("A-1", 2)
    assert body["balance_after"] == big - 2 and type(body["balance_after"]) is int


# ------------------------------------------------------------------ INTERNAL transfers

async def test_approved_internal_transfer_credits_the_receiver_immediately(client):
    n = await Night(client).start()
    body = await n.transfer("A-1", 3000, rail="INTERNAL", to="A-2")
    assert_shape(body, "APPROVE", ["NONE"], balance=7000)
    assert (n.bal("A-1"), n.bal("A-2")) == (7000, 3500)


async def test_receiver_can_spend_the_credit_at_once(client):
    n = await Night(client).start()
    await n.transfer("A-1", 3000, rail="INTERNAL", to="A-2")
    assert_shape(await n.transfer("A-2", 3500), "APPROVE", ["NONE"], balance=0)


@pytest.mark.parametrize("rail", ["NPSB", "BEFTN", "RTGS"])
async def test_external_rails_credit_nobody(client, rail):
    n = await Night(client).start()
    await n.transfer("A-1", 3000, rail=rail, to="A-2")  # an A- account, but not INTERNAL
    assert (n.bal("A-1"), n.bal("A-2")) == (7000, 500)


async def test_declined_internal_transfer_credits_nobody(client):
    n = await Night(client).start()
    await n.transfer("A-1", 99999, rail="INTERNAL", to="A-2")
    assert (n.bal("A-1"), n.bal("A-2")) == (10000, 500)


async def test_held_internal_transfer_credits_only_on_legit(client, rules):
    rules("HOLD")
    n = await Night(client).start()
    body = await n.transfer("A-1", 3000, rail="INTERNAL", to="A-2")
    assert_shape(body, "HOLD", ["ACCOUNT_TAKEOVER"], ["R-1"], balance=7000)
    assert (n.bal("A-1"), n.bal("A-2")) == (7000, 500)  # reserved, receiver not credited
    hold = ledger.capture(n.state, 2)  # a later LEGIT verdict
    assert hold.amount == 3000 and (n.bal("A-1"), n.bal("A-2")) == (7000, 3500)


# ------------------------------------------------------------------ frozen accounts

async def test_frozen_account_declines_money_out_but_still_receives_credits(client):
    n = await Night(client).start()
    ledger.freeze(n.state, "A-1")
    body = await n.transfer("A-1", 100)
    assert_shape(body, "DECLINE", ["ACCOUNT_FROZEN"], balance=10000)
    assert body["matched_rules"] == [] and body["actions"] == []
    for etype, extra in [("SALARY_CREDIT", {"source": "X"}), ("REMITTANCE_IN", {"source_country": "MY"})]:
        assert (await n.money(etype, "A-1", 1000, **extra))["decision"] == "APPROVE"
    assert n.bal() == 12000
    assert_shape(await n.transfer("A-1", 100), "DECLINE", ["ACCOUNT_FROZEN"], balance=12000)  # still frozen


async def test_frozen_is_checked_before_funds_and_every_money_out_type_is_blocked(client):
    n = await Night(client).start()
    ledger.freeze(n.state, "A-1")
    assert (await n.transfer("A-1", 10**9))["reason_codes"] == ["ACCOUNT_FROZEN"]  # not INSUFFICIENT_FUNDS
    assert (await n.money("BILL_PAY", "A-1", 1, biller_category="G"))["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert (await n.money("MFS_CASHOUT", "A-1", 1, agent_id="a", geo="g"))["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert (await n.money("CARD_TXN", "A-1", 1, card_id="k", entry_mode="POS",
                          merchant={"id": "m", "category": "c", "country": "BD"}))["reason_codes"] == ["ACCOUNT_FROZEN"]


async def test_freezing_one_account_leaves_others_alone(client):
    n = await Night(client).start()
    ledger.freeze(n.state, "A-1")
    assert (await n.transfer("A-2", 100))["decision"] == "APPROVE"


async def test_freeze_by_rule_then_credit_then_decline(client, rules):
    rules("DECLINE", reasons=("ACCOUNT_TAKEOVER",), matched=("R-ATO-02",), freeze=True)
    n = await Night(client).start()
    body = await n.transfer("A-1", 100)
    assert_shape(body, "DECLINE", ["ACCOUNT_TAKEOVER"], ["R-ATO-02"],
                 [{"type": "FREEZE", "account_id": "A-1"}], balance=10000)
    assert n.state.frozen == {"A-1"} and n.bal() == 10000  # a DECLINE changes no money
    assert (await n.money("SALARY_CREDIT", "A-1", 50, source="X"))["balance_after"] == 10050
    assert_shape(await n.transfer("A-1", 100), "DECLINE", ["ACCOUNT_FROZEN"], balance=10050)


async def test_decline_without_freeze_flag_does_not_freeze(client, rules):
    rules("DECLINE", freeze=False)
    n = await Night(client).start()
    body = await n.transfer("A-1", 100)
    assert body["actions"] == [] and not n.state.frozen


async def test_freeze_flag_is_ignored_unless_final_decision_is_decline(client, rules):
    rules("APPROVE", freeze=True, matched=("R-X",))
    n = await Night(client).start()
    body = await n.transfer("A-1", 100)
    assert body["actions"] == [] and not n.state.frozen and body["balance_after"] == 9900


# ------------------------------------------------------------------ HOLD and capacity

async def test_hold_reserves_and_lowers_available_balance(client, rules):
    rules("HOLD")
    n = await Night(client).start()
    body = await n.transfer("A-1", 4000)
    assert_shape(body, "HOLD", ["ACCOUNT_TAKEOVER"], ["R-1"], balance=6000)
    assert n.bal() == 6000 and 2 in n.state.open_holds
    # the reservation counts against the next event's funds check
    assert_shape(await n.transfer("A-1", 6001), "DECLINE", ["INSUFFICIENT_FUNDS"], balance=6000)


async def test_release_and_capture_of_holds(client, rules):
    rules("HOLD")
    n = await Night(client).start()
    await n.transfer("A-1", 4000)   # seq 2
    await n.transfer("A-1", 1000)   # seq 3
    assert n.bal() == 5000
    assert ledger.release(n.state, 2).amount == 4000 and n.bal() == 9000  # FRAUD: money returns
    assert ledger.capture(n.state, 3).amount == 1000 and n.bal() == 9000  # LEGIT: stays debited
    assert ledger.release(n.state, 2) is None and ledger.capture(n.state, 99) is None  # nothing open
    assert n.state.open_holds == {}


async def test_hold_capacity_per_dhaka_hour(client, rules):
    rules("HOLD")
    n = await Night(client, cap=2).start()
    a = await n.transfer("A-1", 100, ts="2026-12-10T22:05:00+06:00")
    b = await n.transfer("A-1", 100, ts="2026-12-10T22:55:00+06:00")
    c = await n.transfer("A-1", 100, ts="2026-12-10T22:59:59+06:00")  # third hold of the 22:00 hour
    assert (a["decision"], b["decision"]) == ("HOLD", "HOLD")
    assert_shape(c, "APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["R-1"], balance=10000 - 300)  # matched_rules unchanged
    assert n.state.holds_used == {"2026-12-10T22": 2}  # the converted one used no capacity
    d = await n.transfer("A-1", 100, ts="2026-12-10T23:00:00+06:00")  # new hour: capacity is back
    assert d["decision"] == "HOLD"
    assert n.state.holds_used == {"2026-12-10T22": 2, "2026-12-10T23": 1}


async def test_zero_capacity_never_holds(client, rules):
    rules("HOLD")
    n = await Night(client, cap=0).start()
    assert_shape(await n.transfer("A-1", 100), "APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["R-1"], balance=9900)


async def test_capacity_does_not_come_back_when_a_hold_is_resolved(client, rules):
    rules("HOLD")
    n = await Night(client, cap=1).start()
    await n.transfer("A-1", 100)
    ledger.release(n.state, 2)
    assert (await n.transfer("A-1", 100))["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]


async def test_capacity_is_per_night(client, rules):
    rules("HOLD")
    a = await Night(client, sid="S-A", cap=1).start()
    b = await Night(client, sid="S-B", cap=1).start()
    assert (await a.transfer("A-1", 100))["decision"] == "HOLD"
    assert (await b.transfer("A-1", 100))["decision"] == "HOLD"  # S-A's use of the hour does not count here


async def test_default_decision_of_the_ruleset_is_used_when_no_rule_matches(client):
    n = await Night(client, default="DECLINE").start()
    body = await n.transfer("A-1", 100)
    assert_shape(body, "DECLINE", ["NONE"], balance=10000)
    assert not n.state.frozen and n.bal() == 10000


# ------------------------------------------------------------------ non-money events, order, isolation

@pytest.mark.parametrize("etype,fields", [
    ("LOGIN", {"customer": cust("C-1"), "device_id": "D", "geo": "g", "success": True}),
    ("SIM_SWAP", {"customer": cust("C-1")}),
    ("DEVICE_CHANGE", {"customer": cust("C-1"), "old_device_id": "a", "new_device_id": "b"}),
    ("PASSWORD_RESET", {"customer": cust("C-1"), "device_id": "D", "method": "SMS_OTP"}),
    ("BENEFICIARY_ADD", {"customer": cust("C-1"), "beneficiary": {"account_id": "X-1", "bank": "B", "name": "N"}}),
    ("ANALYST_VERDICT", {"ref_seq": 2, "verdict": "FRAUD"}),
])
async def test_non_money_events_ack_move_no_money_and_enter_history(client, rules, etype, fields):
    rules("DECLINE", freeze=True)  # must not be consulted
    n = await Night(client).start()
    assert await n.send(etype, **fields) == ACK
    assert (n.bal("A-1"), n.bal("A-2")) == (10000, 500) and not n.state.frozen
    assert [e["type"] for e in n.state.history] == ["SESSION_START", etype]


async def test_session_end_and_rules_update_ack_and_enter_history(client):
    n = await Night(client).start()
    assert await n.send("RULES_UPDATE", rules=n.cfg["rules"]) == ACK
    assert await n.send("SESSION_END") == ACK
    assert [e["type"] for e in n.state.history] == ["SESSION_START", "RULES_UPDATE", "SESSION_END"]


async def test_history_holds_every_processed_event_whatever_its_decision(client):
    n = await Night(client).start()
    await n.transfer("A-1", 99999)  # declined
    await n.transfer("A-1", 100)  # approved
    await n.money("SALARY_CREDIT", "A-1", 5, source="X")
    assert [e["seq"] for e in n.state.history] == [1, 2, 3, 4]


async def test_same_account_ids_in_two_nights_are_independent(client):
    a = await Night(client, sid="S-A").start()
    b = await Night(client, sid="S-B").start()
    await a.transfer("A-1", 7000)
    ledger.freeze(a.state, "A-1")
    assert (a.bal(), b.bal()) == (3000, 10000)
    assert (await b.transfer("A-1", 100))["decision"] == "APPROVE"  # not frozen there


async def test_a_replayed_night_gives_identical_bytes(client, rules):
    async def play(sid):
        n = await Night(client, sid=sid, cap=1).start()
        out = [await n.transfer("A-1", 4000), await n.transfer("A-1", 7000),
               await n.money("SALARY_CREDIT", "A-1", 900, source="X"),
               await n.transfer("A-1", 100, rail="INTERNAL", to="A-2")]
        return out
    rules("HOLD", facts={"f.x": 1})
    assert await play("S-1") == await play("S-2")


# ------------------------------------------------------------------ ledger unit tests

def make_state(balances, cap=1):
    cfg = SessionConfig("t", "t", cap, 1500, tuple({"account_id": a, "customer_id": "c", "balance": b} for a, b in balances.items()),
                        {"version": "v", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []})
    from app.rules.model import CompiledRuleset
    return SessionState("S", cfg, CompiledRuleset("v", "APPROVE", "NONE"), dict(balances))


def test_ledger_primitives_use_integers_only():
    st = make_state({"A-1": 100, "A-2": 0})
    ledger.credit(st, "A-1", 50)
    ledger.debit(st, "A-1", 30)
    ledger.reserve(st, 5, "A-1", 20, "A-2")
    assert st.balances == {"A-1": 100, "A-2": 0} and all(type(v) is int for v in st.balances.values())
    assert ledger.available(st, "A-1") == 100


def test_ledger_hour_key_and_capacity():
    st = make_state({"A-1": 1}, cap=2)
    assert ledger.hour_key("2026-12-10T23:59:59+06:00") == "2026-12-10T23"
    assert ledger.hold_capacity_left(st, "2026-12-10T23:10:00+06:00") == 2
    ledger.use_hold_capacity(st, "2026-12-10T23:10:00+06:00")
    assert ledger.hold_capacity_left(st, "2026-12-10T23:59:00+06:00") == 1
    assert ledger.hold_capacity_left(st, "2026-12-11T00:00:00+06:00") == 2  # next hour, and next day
