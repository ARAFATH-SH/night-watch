"""Hold capacity, freeze, analyst verdicts and confirmed-fraud payees (PS 10.2 - 10.5)."""
import pytest

from app import ledger
from app.rules import engine, features
from app.rules.engine import RuleOutcome
from tests.test_ledger_pipeline import ACK, Night, assert_shape, clean, client, cust  # noqa: F401 (fixtures)

H22 = "2026-12-10T22:05:00+06:00"


@pytest.fixture
def plan(monkeypatch):
    """Per-seq rule outcomes: plan[seq] = RuleOutcome; every other seq gets APPROVE with no match."""
    outcomes: dict[int, RuleOutcome] = {}
    monkeypatch.setattr(engine, "evaluate", lambda ruleset, event, ctx: outcomes.get(
        event["seq"], RuleOutcome("APPROVE", ["NONE"])))
    return outcomes


def hold(rule="R-H"):
    return RuleOutcome("HOLD", ["ACCOUNT_TAKEOVER"], [rule])


def decline(freeze=False, rule="R-D"):
    return RuleOutcome("DECLINE", ["MULE_ACTIVITY"], [rule], freeze=freeze)


def verdict(n, ref, v):
    return n.send("ANALYST_VERDICT", ref_seq=ref, verdict=v)


# ================================================================== step 5: hold capacity

async def test_capacity_counts_the_hour_of_the_held_events_own_ts(client, plan):
    n = await Night(client, cap=1).start()
    plan.update({2: hold(), 3: hold(), 4: hold(), 5: hold()})
    r2 = await n.transfer("A-1", 10, ts="2026-12-10T22:59:59+06:00")
    r3 = await n.transfer("A-1", 10, ts="2026-12-10T23:00:00+06:00")  # next Dhaka hour: its own capacity
    r4 = await n.transfer("A-1", 10, ts="2026-12-10T23:30:00+06:00")  # 23:00 hour is full
    r5 = await n.transfer("A-1", 10, ts="2026-12-11T23:30:00+06:00")  # same clock hour, next day: not the same hour
    assert [r["decision"] for r in (r2, r3, r4, r5)] == ["HOLD", "HOLD", "APPROVE", "HOLD"]
    assert n.state.holds_used == {"2026-12-10T22": 1, "2026-12-10T23": 1, "2026-12-11T23": 1}


async def test_hold_over_capacity_becomes_approve_that_debits_and_keeps_matched_rules(client, plan):
    n = await Night(client, cap=1).start()
    plan.update({2: hold("R-A"), 3: hold("R-B")})
    await n.transfer("A-1", 1000)
    body = await n.transfer("A-1", 2000)
    assert_shape(body, "APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["R-B"], balance=7000)  # 10000 - 1000 held - 2000 debited
    assert body["actions"] == [] and 3 not in n.state.open_holds and 2 in n.state.open_holds
    assert n.state.holds_used == {"2026-12-10T22": 1}


async def test_over_capacity_internal_hold_credits_the_receiver_like_an_approve(client, plan):
    n = await Night(client, cap=0).start()
    plan[2] = hold()
    body = await n.transfer("A-1", 2000, rail="INTERNAL", to="A-2")
    assert body["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"] and (n.bal("A-1"), n.bal("A-2")) == (8000, 2500)


async def test_only_final_holds_use_capacity(client, plan):
    n = await Night(client, cap=1).start()
    plan.update({2: RuleOutcome("APPROVE", ["NONE"]), 3: decline(), 4: hold()})
    await n.transfer("A-1", 10)
    await n.transfer("A-1", 10)
    assert n.state.holds_used == {}
    assert (await n.transfer("A-1", 10))["decision"] == "HOLD"  # capacity was still free
    assert n.state.holds_used == {"2026-12-10T22": 1}


async def test_capacity_never_comes_back_within_the_hour_even_after_a_verdict(client, plan):
    n = await Night(client, cap=1).start()
    plan.update({2: hold(), 4: hold()})
    await n.transfer("A-1", 100)
    await verdict(n, 2, "FRAUD")  # resolves the hold
    assert n.state.open_holds == {}
    assert (await n.transfer("A-1", 100))["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]


# ================================================================== step 6: freeze

async def test_freeze_needs_final_decline_and_a_freeze_rule(client, plan):
    n = await Night(client).start()
    plan.update({2: decline(freeze=False), 3: RuleOutcome("HOLD", ["ACCOUNT_TAKEOVER"], ["R-H"], freeze=True)})
    assert (await n.transfer("A-1", 10))["actions"] == []
    assert (await n.transfer("A-1", 10))["actions"] == [] and not n.state.frozen  # a HOLD never freezes
    plan[4] = decline(freeze=True)
    body = await n.transfer("A-1", 10)
    assert body["actions"] == [{"type": "FREEZE", "account_id": "A-1"}] and n.state.frozen == {"A-1"}


async def test_freeze_applies_to_the_account_id_of_the_event_and_lasts_all_night(client, plan):
    n = await Night(client).start()
    plan[2] = decline(freeze=True)
    body = await n.transfer("A-2", 100)
    assert body["actions"] == [{"type": "FREEZE", "account_id": "A-2"}]
    assert (await n.transfer("A-1", 100))["decision"] == "APPROVE"  # A-1 not frozen
    for _ in range(3):
        assert (await n.transfer("A-2", 1))["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert n.state.frozen == {"A-2"}


async def test_system_declines_never_freeze(client, plan):
    n = await Night(client).start()
    plan.update({2: decline(freeze=True), 3: decline(freeze=True)})
    body = await n.transfer("A-2", 10**6)  # insufficient funds: the rules are never consulted
    assert body["reason_codes"] == ["INSUFFICIENT_FUNDS"] and body["actions"] == [] and not n.state.frozen
    ledger.freeze(n.state, "A-1")
    body = await n.transfer("A-1", 1)  # frozen already
    assert body["reason_codes"] == ["ACCOUNT_FROZEN"] and body["actions"] == []


async def test_freeze_response_keeps_rule_reasons_and_matched_rules(client, plan):
    n = await Night(client).start()
    plan[2] = RuleOutcome("DECLINE", ["ACCOUNT_TAKEOVER"], ["R-ATO-02"], freeze=True, facts={"f.out_count_10m": 0})
    body = await n.transfer("A-1", 15000 - 5001)
    assert_shape(body, "DECLINE", ["ACCOUNT_TAKEOVER"], ["R-ATO-02"], [{"type": "FREEZE", "account_id": "A-1"}], 10000)
    assert body["facts"] == {"f.out_count_10m": 0}


# ================================================================== ANALYST_VERDICT: money

async def test_fraud_verdict_releases_the_reservation(client, plan):
    n = await Night(client).start()
    plan[2] = hold()
    assert (await n.transfer("A-1", 4000))["balance_after"] == 6000
    assert await verdict(n, 2, "FRAUD") == ACK
    assert n.bal() == 10000 and n.state.open_holds == {}


async def test_legit_verdict_captures_the_reservation(client, plan):
    n = await Night(client).start()
    plan[2] = hold()
    await n.transfer("A-1", 4000)
    assert await verdict(n, 2, "LEGIT") == ACK
    assert n.bal() == 6000 and n.state.open_holds == {}  # final debit: nothing returns


async def test_legit_on_held_internal_transfer_credits_the_receiver_fraud_does_not(client, plan):
    n = await Night(client).start()
    plan.update({2: hold(), 3: hold()})
    await n.transfer("A-1", 3000, rail="INTERNAL", to="A-2")  # seq 2
    await n.transfer("A-1", 2000, rail="INTERNAL", to="A-2")  # seq 3
    assert (n.bal("A-1"), n.bal("A-2")) == (5000, 500)
    await verdict(n, 2, "LEGIT")
    assert (n.bal("A-1"), n.bal("A-2")) == (5000, 3500)
    await verdict(n, 3, "FRAUD")
    assert (n.bal("A-1"), n.bal("A-2")) == (7000, 3500)  # sender refunded, receiver never credited


async def test_verdict_works_on_held_card_cash_and_bill_events(client, plan):
    n = await Night(client, cap=5).start()
    plan.update({2: hold(), 3: hold(), 4: hold()})
    await n.money("CARD_TXN", "A-1", 100, card_id="k", entry_mode="POS", merchant={"id": "m", "category": "c", "country": "BD"})
    await n.money("MFS_CASHOUT", "A-1", 200, agent_id="a", geo="g")
    await n.money("BILL_PAY", "A-1", 300, biller_category="g")
    assert n.bal() == 9400
    await verdict(n, 2, "FRAUD")
    await verdict(n, 3, "LEGIT")
    await verdict(n, 4, "FRAUD")
    assert n.bal() == 9800  # only the 200 cash-out stays debited


async def test_repeated_and_conflicting_verdicts_change_nothing_more(client, plan):
    n = await Night(client).start()
    plan.update({2: hold(), 3: hold()})
    await n.transfer("A-1", 1000)
    await n.transfer("A-1", 500)
    await verdict(n, 2, "FRAUD")
    assert n.bal() == 9500
    for v in ("FRAUD", "FRAUD", "LEGIT"):  # already resolved: no second refund, no capture
        assert await verdict(n, 2, v) == ACK and n.bal() == 9500
    await verdict(n, 3, "LEGIT")
    for v in ("LEGIT", "FRAUD"):
        assert await verdict(n, 3, v) == ACK and n.bal() == 9500


@pytest.mark.parametrize("v", ["FRAUD", "LEGIT"])
async def test_verdict_on_a_non_hold_has_no_money_effect(client, plan, v):
    n = await Night(client).start()
    plan.update({3: decline(), 5: hold()})
    await n.transfer("A-1", 1000)  # 2: approved
    await n.transfer("A-1", 1000)  # 3: declined by rule
    await n.transfer("A-1", 10**6)  # 4: insufficient funds
    n2 = await Night(client, sid="S-C", cap=0).start()
    plan[2] = hold()
    await n2.transfer("A-1", 700)  # HOLD turned into APPROVE by capacity: not a hold
    for ref in (2, 3, 4):
        await verdict(n, ref, v)
    assert n.bal() == 9000
    await verdict(n2, 2, v)
    assert n2.bal() == 9300


@pytest.mark.parametrize("v", ["FRAUD", "LEGIT"])
async def test_verdict_on_non_money_events_credits_and_frozen_has_no_effect(client, plan, v):
    n = await Night(client).start()
    await n.send("LOGIN", customer=cust("C-1"), device_id="D", geo="g", success=True)  # 2
    await n.money("SALARY_CREDIT", "A-1", 500, source="X")  # 3
    await verdict(n, 1, v)  # SESSION_START
    await verdict(n, 2, v)
    await verdict(n, 3, v)
    assert n.bal() == 10500 and not n.state.fraud_payees


@pytest.mark.parametrize("v", ["FRAUD", "LEGIT"])
async def test_verdict_for_a_future_seq_has_no_effect_and_the_later_hold_stays_open(client, plan, v):
    n = await Night(client).start()
    plan[3] = hold()
    assert await verdict(n, 3, v) == ACK  # seq 2 names seq 3, which has not happened yet
    assert n.bal() == 10000 and not n.state.fraud_payees
    body = await n.transfer("A-1", 1000, to="X-1")  # seq 3: now held; the earlier verdict did nothing to it
    assert body["decision"] == "HOLD" and 3 in n.state.open_holds and n.bal() == 9000
    assert not n.state.fraud_payees  # a FRAUD verdict that came before the transfer did not mark its payee


async def test_verdict_for_a_seq_that_does_not_exist_has_no_effect(client, plan):
    n = await Night(client).start()
    plan[2] = hold()
    await n.transfer("A-1", 1000)
    await verdict(n, 99, "FRAUD")
    assert n.bal() == 9000 and 2 in n.state.open_holds and not n.state.fraud_payees


async def test_verdict_naming_itself_has_no_effect(client, plan):
    n = await Night(client).start()
    await verdict(n, 2, "FRAUD")
    assert n.bal() == 10000 and n.state.fraud_payees == set()


async def test_verdict_for_a_given_up_seq_has_no_effect(client, plan):
    n = Night(client)
    n.cfg["gap_timeout_ms"] = 100
    await n.start()
    plan[2] = hold()
    n.seq = 2  # seq 2 (a would-be HOLD) never arrives; the verdict is seq 3 and waits for the gap to be given up
    await verdict(n, 2, "FRAUD")
    assert n.state.given_up == {2} and n.bal() == 10000 and not n.state.fraud_payees


# ================================================================== confirmed_fraud payees

async def test_fraud_verdict_marks_the_payee_whatever_we_decided(client, plan):
    n = await Night(client, balances=(("A-1", 10000), ("A-2", 500))).start()
    plan.update({3: decline(), 5: hold(), 6: RuleOutcome("APPROVE", ["NONE"])})
    await n.transfer("A-1", 100, to="X-APPROVED")  # 2 approved
    await n.transfer("A-1", 100, to="X-DECLINED")  # 3 declined by rule
    await n.transfer("A-2", 10**6, to="X-BROKE")  # 4 insufficient funds
    await n.transfer("A-1", 100, to="X-HELD")  # 5 held
    await n.transfer("A-1", 100, to="X-LEGITHELD")  # 6 approved
    for seq in (2, 3, 4, 5):
        await verdict(n, seq, "FRAUD")
    assert n.state.fraud_payees == {"X-APPROVED", "X-DECLINED", "X-BROKE", "X-HELD"}


async def test_fraud_on_a_frozen_decline_and_on_a_captured_hold_still_marks_the_payee(client, plan):
    n = await Night(client).start()
    plan.update({2: hold(), 4: decline(freeze=True)})
    await n.transfer("A-1", 100, to="X-1")  # 2: held
    await verdict(n, 2, "LEGIT")  # 3: captured
    await n.transfer("A-1", 100, to="X-2")  # 4: declined + froze
    await n.transfer("A-1", 100, to="X-3")  # 5: ACCOUNT_FROZEN
    for seq in (2, 4, 5):
        await verdict(n, seq, "FRAUD")
    assert n.state.fraud_payees == {"X-1", "X-2", "X-3"} and n.bal() == 9900


async def test_legit_and_other_event_types_never_mark_a_payee(client, plan):
    n = await Night(client).start()
    await n.transfer("A-1", 100, to="X-1")  # 2
    await n.money("BILL_PAY", "A-1", 100, biller_category="g")  # 3
    await n.money("SALARY_CREDIT", "A-1", 100, source="x")  # 4
    await n.send("BENEFICIARY_ADD", customer=cust("C-1"), beneficiary={"account_id": "X-1", "bank": "B", "name": "N"})  # 5
    await verdict(n, 2, "LEGIT")
    for seq in (3, 4, 5):
        await verdict(n, seq, "FRAUD")
    assert n.state.fraud_payees == set()


async def test_confirmed_fraud_fact_is_true_for_every_later_transfer_to_that_payee(client, plan):
    n = await Night(client, balances=(("A-1", 10000), ("A-2", 5000))).start()
    await n.transfer("A-1", 100, to="X-BAD")  # 2: approved, payee not yet known to be bad
    before = n.state.events[2]
    assert features.confirmed_fraud(n.state, before) is False
    await verdict(n, 2, "FRAUD")
    after_same = {**before, "seq": 4, "amount": 5}
    other_customer = {**before, "seq": 5, "account_id": "A-2", "customer": cust("C-2")}
    other_payee = {**before, "seq": 6, "counterparty": {**before["counterparty"], "account_id": "X-OK"}}
    assert features.confirmed_fraud(n.state, after_same) is True
    assert features.confirmed_fraud(n.state, other_customer) is True  # the payee, not the customer
    assert features.confirmed_fraud(n.state, other_payee) is False
    assert features.confirmed_fraud(n.state, {"type": "BILL_PAY"}) is None  # transfers only: missing elsewhere
    assert features.confirmed_fraud(n.state, {"type": "SALARY_CREDIT"}) is None


async def test_repeated_fraud_verdicts_change_nothing_more(client, plan):
    n = await Night(client).start()
    await n.transfer("A-1", 100, to="X-BAD")
    await verdict(n, 2, "FRAUD")
    snap = (set(n.state.fraud_payees), dict(n.state.balances), len(n.state.open_holds))
    for _ in range(3):
        assert await verdict(n, 2, "FRAUD") == ACK
    assert (n.state.fraud_payees, n.state.balances, len(n.state.open_holds)) == snap


async def test_fraud_payees_are_per_night(client, plan):
    a = await Night(client, sid="S-A").start()
    b = await Night(client, sid="S-B").start()
    await a.transfer("A-1", 100, to="X-BAD")
    await verdict(a, 2, "FRAUD")
    probe = {**a.state.events[2], "session_id": "S-B"}
    assert features.confirmed_fraud(a.state, probe) is True
    assert features.confirmed_fraud(b.state, probe) is False


async def test_verdict_for_an_unprocessed_transfer_does_not_mark_its_payee(client, plan):
    n = await Night(client).start()
    n.seq = 2  # seq 2 is "never processed" here: only the verdict arrives, naming it
    n.cfg["gap_timeout_ms"] = 100
    await verdict(n, 2, "FRAUD")
    assert n.state.fraud_payees == set()
