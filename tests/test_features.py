"""One unit test per feature / built-in fact, with hand-built histories (no pipeline, no API)."""
from datetime import datetime, timedelta, timezone

import pytest

from app.rules import features, keywords
from app.rules.features import MISSING, SPECS, get_fact
from app.session import SessionConfig, SessionState

TZ = timezone(timedelta(hours=6))
T0 = datetime(2026, 12, 10, 20, 0, 0, tzinfo=TZ)
NOW = 120  # the current event is always at minute 120


def ts(minutes, seconds=0):
    return (T0 + timedelta(minutes=minutes, seconds=seconds)).isoformat()


def cust(cid="C1", **kw):
    return {"id": cid, "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
            "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka", **kw}


def ev(etype, m, s=0, customer="C1", **fields):
    e = {"type": etype, "ts": ts(m, s), "customer": cust(customer)}
    e.update(fields)
    return e


def transfer(m, s=0, amount=100, acct="A1", customer="C1", dev="D1", cp="X1", first_seen=None, **kw):
    return ev("TRANSFER", m, s, customer, account_id=acct, amount=amount, rail="NPSB", device_id=dev, geo="Dhaka",
              counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen}, **kw)


def cash(m, s=0, amount=100, acct="A1", customer="C1", agent="AG1", **kw):
    return ev("MFS_CASHOUT", m, s, customer, account_id=acct, amount=amount, agent_id=agent, geo="Dhaka", **kw)


def card(m, s=0, amount=100, acct="A1", customer="C1", card_id="K1", **kw):
    return ev("CARD_TXN", m, s, customer, account_id=acct, amount=amount, card_id=card_id, entry_mode="ONLINE",
              merchant={"id": "M", "category": "GROCERY", "country": "BD"}, **kw)


def bill(m, s=0, amount=100, acct="A1", customer="C1"):
    return ev("BILL_PAY", m, s, customer, account_id=acct, amount=amount, biller_category="GAS")


def login(m, s=0, ok=False, customer="C1", dev="D1"):
    return ev("LOGIN", m, s, customer, device_id=dev, geo="Dhaka", success=ok)


def F(name, current, history=(), state=None):
    return get_fact(name, current, list(history), state)


def edge(name, make, now_event, w, expect_in=1, expect_out=0):
    """Exactly W minutes before counts; one second earlier does not."""
    assert F(name, now_event, [make(NOW - w)]) == expect_in
    assert F(name, now_event, [make(NOW - w, -1)]) == expect_out


# ------------------------------------------------------------------ every keyword has a spec / a meaning

def test_every_feature_keyword_has_a_spec_and_a_meaning():
    assert {f"f.{n}" for n in SPECS} == keywords.FEATURE_KEYWORDS and len(SPECS) == 49
    assert len(keywords.ALL_KEYWORDS) == 93 and all(keywords.MEANING[k] for k in keywords.ALL_KEYWORDS)
    for n in (20, 30, 45, 60):
        assert f"f.failed_logins_{n}m" in keywords.ALL_KEYWORDS
    for n in (10, 15, 20, 25, 30):
        assert f"f.out_count_{n}m" in keywords.ALL_KEYWORDS
    for n in (15, 30, 60, 90):
        assert f"f.out_sum_{n}m" in keywords.ALL_KEYWORDS
    assert "f.out_count_5m" not in keywords.ALL_KEYWORDS and "f.failed_logins_10m" not in keywords.ALL_KEYWORDS


# ------------------------------------------------------------------ counts by account (OUT kinds)

OUT_MAKERS = [transfer, cash, card, bill]


@pytest.mark.parametrize("w", [10, 15, 20, 25, 30])
def test_out_count_n(w):
    name, now = f"f.out_count_{w}m", transfer(NOW)
    edge(name, transfer, now, w)
    assert F(name, now, [m(NOW - 1) for m in OUT_MAKERS]) == 4  # all four kinds count
    assert F(name, now, [login(NOW - 1), ev("SIM_SWAP", NOW - 1)]) == 0  # other kinds do not
    assert F(name, now, [transfer(NOW - 1, acct="A2")]) == 0  # other account
    assert F(name, now) == 0  # empty


def test_out_cnt_60m_and_current_never_counts():
    now = card(NOW)
    edge("f.out_cnt_60m", bill, now, 60)
    assert F("f.out_cnt_60m", now, []) == 0  # the current card payment is not counted


@pytest.mark.parametrize("w", [15, 30, 60, 90])
def test_out_sum_n(w):
    name, now = f"f.out_sum_{w}m", transfer(NOW, amount=999)
    edge(name, lambda m, s=0: cash(m, s, amount=700), now, w, 700, 0)
    assert F(name, now, [transfer(NOW - 1, amount=10), card(NOW - 2, amount=20), bill(NOW - 3, amount=30),
                         login(NOW - 1)]) == 60
    assert F(name, now) == 0


def test_out_sum_30m_inc_counts_the_current_event():
    now = transfer(NOW, amount=999)
    assert F("f.out_sum_30m_inc", now, [cash(NOW - 30, amount=1)]) == 1000
    assert F("f.out_sum_30m_inc", now, [cash(NOW - 30, -1, amount=1)]) == 999
    assert F("f.out_sum_30m_inc", now) == 999
    assert F("f.out_sum_30m_inc", login(NOW, ok=True)) is MISSING  # no account_id on a login


def test_out_new_sum_90m_only_transfers_to_never_paid_payees():
    now = transfer(NOW, amount=5)
    hist = [transfer(NOW - 90, amount=10), transfer(NOW - 80, amount=20, first_seen="2026-01-01"),
            cash(NOW - 70, amount=40), transfer(NOW - 60, amount=30)]
    assert F("f.out_new_sum_90m", now, hist) == 40
    assert F("f.out_new_sum_90m", now, [transfer(NOW - 90, -1, amount=10)]) == 0
    assert F("f.out_new_sum_90m", now) == 0


def test_bills_20m():
    now = bill(NOW)
    edge("f.bills_20m", bill, now, 20)
    assert F("f.bills_20m", now, [transfer(NOW - 1), bill(NOW - 1, acct="A9")]) == 0


def test_cashouts_10m_by_account_and_cash_count_60m_by_customer():
    now = cash(NOW)
    edge("f.cashouts_10m", cash, now, 10)
    edge("f.cash_count_60m", cash, now, 60)
    other_acct_same_customer = cash(NOW - 1, acct="A2")
    assert F("f.cashouts_10m", now, [other_acct_same_customer]) == 0
    assert F("f.cash_count_60m", now, [other_acct_same_customer]) == 1  # keyed on customer.id
    assert F("f.cash_count_60m", now, [cash(NOW - 1, customer="C2")]) == 0


def test_cash_max_45m():
    now = cash(NOW, amount=9999)
    assert F("f.cash_max_45m", now, [cash(NOW - 45, amount=70), cash(NOW - 10, amount=50)]) == 70
    assert F("f.cash_max_45m", now, [cash(NOW - 45, -1, amount=70)]) is MISSING  # current does not count
    assert F("f.cash_max_45m", now) is MISSING


def test_tr_max_60m():
    now = transfer(NOW, amount=9999)
    assert F("f.tr_max_60m", now, [transfer(NOW - 60, amount=70), transfer(NOW - 5, amount=50),
                                   cash(NOW - 5, amount=5000)]) == 70
    assert F("f.tr_max_60m", now, [transfer(NOW - 60, -1, amount=70)]) is MISSING


# ------------------------------------------------------------------ cards

@pytest.mark.parametrize("name,w", [("f.card_cnt_5m", 5), ("f.card_count_10m", 10), ("f.card_txn_15m", 15),
                                    ("f.card_30m", 30)])
def test_card_counts_by_card(name, w):
    now = card(NOW)
    edge(name, card, now, w)
    assert F(name, now, [card(NOW - 1, card_id="K2"), transfer(NOW - 1)]) == 0
    assert F(name, now, []) == 0 and F(name, transfer(NOW), [card(NOW - 1)]) is MISSING  # no card on a transfer


def test_card_max_30m_excludes_current_and_120m_includes_it():
    now = card(NOW, amount=500)
    assert F("f.card_max_30m", now, [card(NOW - 30, amount=70)]) == 70
    assert F("f.card_max_30m", now, [card(NOW - 30, -1, amount=70)]) is MISSING
    assert F("f.card_max_120m", now, [card(NOW - 120, amount=70)]) == 500
    assert F("f.card_max_120m", now, [card(NOW - 120, amount=700)]) == 700
    assert F("f.card_max_120m", now, [card(NOW - 120, -1, amount=700)]) == 500  # outside; only the current one
    assert F("f.card_max_120m", transfer(NOW)) is MISSING


def test_small_card_10m():
    now = card(NOW)
    edge("f.small_card_10m", lambda m, s=0: card(m, s, amount=100), now, 10)
    assert F("f.small_card_10m", now, [card(NOW - 1, amount=101)]) == 0


# ------------------------------------------------------------------ logins, devices

def test_failed_login_counts():
    now = transfer(NOW)
    for name, w in (("f.failed_25m", 25), ("f.failed_logins_20m", 20), ("f.failed_logins_30m", 30),
                    ("f.failed_logins_45m", 45), ("f.failed_logins_60m", 60)):
        edge(name, login, now, w)
        assert F(name, now, [login(NOW - 1, ok=True), login(NOW - 1, customer="C2")]) == 0
        assert F(name, now) == 0


def test_dev_fail_30m_by_device():
    now = login(NOW, dev="D1")
    edge("f.dev_fail_30m", login, now, 30)
    assert F("f.dev_fail_30m", now, [login(NOW - 1, dev="D2"), login(NOW - 1, ok=True)]) == 0
    assert F("f.dev_fail_30m", cash(NOW), [login(NOW - 1)]) is MISSING  # a cash-out has no device


def test_dev_people_60m_distinct_customers_on_the_device():
    now = transfer(NOW, dev="D1")
    hist = [login(NOW - 60, customer="C2"), transfer(NOW - 5, customer="C3"), login(NOW - 5, customer="C2"),
            login(NOW - 5, customer="C1")]
    assert F("f.dev_people_60m", now, hist) == 3  # C1 earlier events count too; current only via history
    assert F("f.dev_people_60m", now, [login(NOW - 60, -1, customer="C2")]) == 0
    assert F("f.dev_people_60m", now, [login(NOW - 5, customer="C2", dev="D2")]) == 0


def test_dev_big_60m():
    now = transfer(NOW)
    edge("f.dev_big_60m", lambda m, s=0: transfer(m, s, amount=10000), now, 60)
    assert F("f.dev_big_60m", now, [transfer(NOW - 1, amount=9999)]) == 0
    assert F("f.dev_big_60m", now, [cash(NOW - 1, amount=50000)]) == 0  # a cash-out has no device_id


def test_devices_60m_distinct_devices_of_the_customer():
    now = login(NOW, ok=True)
    hist = [login(NOW - 60, dev="D1"), login(NOW - 3, dev="D1"), login(NOW - 2, dev="D2"),
            login(NOW - 1, dev="D3", customer="C2"), transfer(NOW - 1, dev="D9")]
    assert F("f.devices_60m", now, hist) == 2
    assert F("f.devices_60m", now, [login(NOW - 60, -1, dev="D1")]) == 0


def test_cust_amt_60m_sums_transfers_skips_logins_without_amount():
    now = cash(NOW, amount=5)
    hist = [transfer(NOW - 60, amount=10), transfer(NOW - 9, amount=20, acct="A2"), login(NOW - 5),
            cash(NOW - 5, amount=1000), transfer(NOW - 5, amount=30, customer="C2")]
    assert F("f.cust_amt_60m", now, hist) == 30
    assert F("f.cust_amt_60m", now, [transfer(NOW - 60, -1, amount=10)]) == 0


# ------------------------------------------------------------------ distinct counts incl. current

def test_agents_90m_counts_the_current_cashout():
    now = cash(NOW, agent="AG3")
    hist = [cash(NOW - 90, agent="AG1"), cash(NOW - 10, agent="AG1"), cash(NOW - 5, agent="AG2"),
            cash(NOW - 5, acct="A2", agent="AG9")]
    assert F("f.agents_90m", now, hist) == 3  # AG1, AG2 and the current AG3
    assert F("f.agents_90m", now, [cash(NOW - 90, -1, agent="AG1")]) == 1
    assert F("f.agents_90m", transfer(NOW), [cash(NOW - 5, agent="AG1")]) == 1  # current not a cash-out: not counted
    assert F("f.agents_90m", now, [cash(NOW - 5, agent="AG3")]) == 1


def test_distinct_treats_different_types_as_different():
    now = cash(NOW, agent="7")
    assert F("f.agents_90m", now, [cash(NOW - 5, agent=7), cash(NOW - 4, agent=7.0 if False else True)]) == 3


def test_cp_senders_30m_includes_current_sender():
    now = transfer(NOW, acct="A1", cp="X1")
    assert F("f.cp_senders_30m", now, [transfer(NOW - 30, acct="A2", cp="X1")]) == 2
    assert F("f.cp_senders_30m", now, [transfer(NOW - 30, -1, acct="A2", cp="X1")]) == 1
    assert F("f.cp_senders_30m", now, [transfer(NOW - 5, acct="A2", cp="X2")]) == 1
    assert F("f.cp_senders_30m", cash(NOW)) is MISSING


def test_senders_15m_and_senders_to_cp_60m_count_current_payers_60m_does_not():
    now = transfer(NOW, acct="A1", cp="X1")
    hist = lambda m, s=0: [transfer(m, s, acct="A2", cp="X1")]  # noqa: E731
    assert F("f.senders_15m", now, hist(NOW - 15)) == 2
    assert F("f.senders_15m", now, hist(NOW - 15, -1)) == 1
    assert F("f.senders_to_cp_60m", now, hist(NOW - 60)) == 2
    assert F("f.senders_to_cp_60m", now, hist(NOW - 60, -1)) == 1
    assert F("f.payers_60m", now, hist(NOW - 60)) == 1  # the current sender A1 is not counted
    assert F("f.payers_60m", now, hist(NOW - 60, -1)) == 0
    assert F("f.payers_60m", now, [transfer(NOW - 5, acct="A1", cp="X1")]) == 1  # earlier A1 does count
    assert F("f.payers_60m", card(NOW)) is MISSING


# ------------------------------------------------------------------ latest / minutes since

def test_last_memo_and_last_out_memo():
    now = transfer(NOW)
    assert F("f.last_memo", now) is MISSING
    assert F("f.last_memo", now, [transfer(NOW - 99, memo="old"), transfer(NOW - 5, memo="gift"),
                                  cash(NOW - 1, memo="cash")]) == "gift"
    assert F("f.last_memo", now, [transfer(NOW - 9, memo="old"), transfer(NOW - 5)]) is MISSING  # latest has none
    assert F("f.last_memo", now, [transfer(NOW - 5, memo=None)]) is MISSING
    assert F("f.last_memo", now, [transfer(NOW - 5, memo="")]) == ""  # empty string is present
    assert F("f.last_memo", now, [transfer(NOW - 5, memo="x", acct="A2")]) is MISSING
    assert F("f.last_out_memo", now, [transfer(NOW - 5, memo="gift"), cash(NOW - 1, memo="cash")]) == "cash"
    assert F("f.last_out_memo", now, [transfer(NOW - 5, memo="gift"), cash(NOW - 1)]) is MISSING
    assert F("f.last_out_memo", now, [card(NOW - 1)]) == MISSING


def test_last_reset_method_and_new_device():
    now = transfer(NOW)
    assert F("f.last_reset_method", now) is MISSING and F("f.new_device", now) is MISSING
    hist = [ev("PASSWORD_RESET", 1, method="SMS_OTP", device_id="D1"), ev("PASSWORD_RESET", 5, method="CALL_CENTER"),
            ev("PASSWORD_RESET", 6, customer="C2", method="X"),
            ev("DEVICE_CHANGE", 2, old_device_id="D1", new_device_id="D2"),
            ev("DEVICE_CHANGE", 7, old_device_id="D2", new_device_id="D3")]
    assert F("f.last_reset_method", now, hist) == "CALL_CENTER"
    assert F("f.new_device", now, hist) == "D3"
    assert F("f.new_device", now, [ev("DEVICE_CHANGE", 2, old_device_id="D1")]) is MISSING  # no such field
    assert F("f.new_device", {"type": "SESSION_END", "ts": ts(NOW)}) is MISSING  # no customer: no key


def test_mins_since_family_whole_minutes_rounded_down():
    now = transfer(NOW)
    cases = {
        "f.mins_since_sim_swap": ev("SIM_SWAP", 0),
        "f.mins_since_device_change": ev("DEVICE_CHANGE", 0, old_device_id="a", new_device_id="b"),
        "f.mins_since_reset": ev("PASSWORD_RESET", 0, method="m"),
        "f.mins_since_fail": login(0, ok=False),
        "f.mins_since_login": login(0, ok=True),
        "f.mins_since_out": cash(0),
    }
    for name, e in cases.items():
        assert F(name, now) is MISSING
        e1 = dict(e, ts=ts(NOW - 15))
        e2 = dict(e, ts=ts(NOW - 15, -1))   # 15 min 1 s ago -> 15
        e3 = dict(e, ts=ts(NOW - 15, 1))    # 14 min 59 s ago -> 14
        assert F(name, now, [e1]) == 15 and F(name, now, [e2]) == 15 and F(name, now, [e3]) == 14, name
        assert F(name, now, [dict(e, ts=ts(NOW))]) == 0
    # the latest wins; other customers / accounts / success flags do not interfere
    assert F("f.mins_since_login", now, [login(10, ok=True), login(50, ok=False), login(60, ok=True, customer="C2")]) == 110
    assert F("f.mins_since_fail", now, [login(10, ok=True), login(50, ok=False)]) == 70
    assert F("f.mins_since_out", now, [cash(10, acct="A2"), bill(30), card(40)]) == 80
    assert F("f.mins_since_sim_swap", now, [ev("SIM_SWAP", 5, customer="C2")]) is MISSING


# ------------------------------------------------------------------ key rules

def test_missing_when_the_current_event_has_no_key_and_past_events_without_key_never_count():
    assert F("f.out_count_10m", {"type": "SESSION_END", "ts": ts(NOW)}) is MISSING
    end = {"type": "SESSION_END", "ts": ts(NOW)}
    assert F("f.failed_logins_30m", end) is MISSING
    nokey = {"type": "TRANSFER", "ts": ts(NOW - 1), "amount": 5}  # no account_id, no customer
    assert F("f.out_count_10m", transfer(NOW), [nokey]) == 0


def test_history_includes_events_whatever_decision_they_got_and_nothing_from_the_future():
    now = transfer(NOW)
    assert F("f.out_count_10m", now, [transfer(NOW - 1), transfer(NOW - 2)]) == 2
    assert F("f.out_count_10m", now, [transfer(NOW + 1)]) == 0  # never after t


# ------------------------------------------------------------------ built-in facts

class Fake:
    def __init__(self):
        self.state = SessionState(session_id="S", config=SessionConfig.from_event(
            {"night_start": "a", "night_end": "b", "hold_capacity_per_hour": 2, "gap_timeout_ms": 1500,
             "accounts": [{"account_id": "A1", "customer_id": "C1", "balance": 5000}],
             "rules": {"version": "v", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}}),
            ruleset=None, balances={"A1": 5000})


def test_account_balance_is_the_available_balance_before_the_event():
    st = Fake().state
    assert F("account.balance", transfer(NOW), state=st) == 5000
    st.balances["A1"] = 1234
    assert F("account.balance", card(NOW), state=st) == 1234
    assert F("account.balance", ev("SALARY_CREDIT", NOW, account_id="A1", amount=5), state=st) is MISSING
    assert F("account.balance", login(NOW), state=st) is MISSING


def test_txn_hour_is_the_dhaka_clock_hour_money_out_only():
    assert F("txn.hour", dict(transfer(NOW), ts="2026-12-10T00:05:00+06:00")) == 0
    assert F("txn.hour", dict(cash(NOW), ts="2026-12-10T23:59:59+06:00")) == 23
    assert F("txn.hour", dict(bill(NOW), ts="2026-12-10T07:00:00+06:00")) == 7
    assert F("txn.hour", login(NOW)) is MISSING
    assert F("txn.hour", ev("REMITTANCE_IN", NOW, account_id="A1", amount=1)) is MISSING


def test_txn_geo_is_home():
    assert F("txn.geo_is_home", transfer(NOW)) is True
    assert F("txn.geo_is_home", dict(cash(NOW), geo="dhaka")) is False  # exact, case-sensitive
    assert F("txn.geo_is_home", card(NOW)) is MISSING  # a card payment carries no geo
    assert F("txn.geo_is_home", bill(NOW)) is MISSING
    assert F("txn.geo_is_home", login(NOW)) is MISSING  # not money-out


def test_txn_amount_pct_of_monthly_avg():
    mk = lambda amount, avg: dict(transfer(NOW, amount=amount), customer=cust(avg_monthly_out=avg))  # noqa: E731
    assert F("txn.amount_pct_of_monthly_avg", mk(15000, 30000)) == 50
    assert F("txn.amount_pct_of_monthly_avg", mk(10, 30000)) == 0
    assert F("txn.amount_pct_of_monthly_avg", mk(1, 3)) == 33  # floor
    assert F("txn.amount_pct_of_monthly_avg", mk(500, 0)) == 50000  # max(1, avg)
    assert F("txn.amount_pct_of_monthly_avg", login(NOW)) is MISSING


def test_counterparty_is_new_and_first_seen_days():
    assert F("counterparty.is_new", transfer(NOW)) is True
    assert F("counterparty.is_new", transfer(NOW, first_seen="2026-12-01")) is False
    assert F("counterparty.is_new", cash(NOW)) is MISSING
    now = dict(transfer(NOW, first_seen="2026-12-01"), ts="2026-12-10T00:30:00+06:00")
    assert F("counterparty.first_seen_days", now) == 9  # calendar days, not 24 h periods
    assert F("counterparty.first_seen_days", dict(now, ts="2026-12-10T23:59:59+06:00")) == 9
    assert F("counterparty.first_seen_days", transfer(NOW)) is MISSING  # first_seen null
    assert F("counterparty.first_seen_days", card(NOW)) is MISSING


def test_counterparty_confirmed_fraud_uses_state():
    st = Fake().state
    assert F("counterparty.confirmed_fraud", transfer(NOW, cp="X9"), state=st) is False
    st.fraud_payees.add("X9")
    assert F("counterparty.confirmed_fraud", transfer(NOW, cp="X9"), state=st) is True
    assert F("counterparty.confirmed_fraud", transfer(NOW, cp="X1"), state=st) is False
    assert F("counterparty.confirmed_fraud", cash(NOW), state=st) is MISSING


def beneficiary(m, s=0, acct="X1", customer="C1"):
    return ev("BENEFICIARY_ADD", m, s, customer, beneficiary={"account_id": acct, "bank": "B", "name": "N"})


def test_mins_since_beneficiary_add_is_since_the_last_add_by_this_customer():
    now = transfer(NOW, cp="X1")
    f = "counterparty.mins_since_beneficiary_add"
    assert F(f, now) is MISSING
    assert F(f, now, [beneficiary(NOW - 90), beneficiary(NOW - 7), beneficiary(NOW - 2, acct="X2"),
                      beneficiary(NOW - 1, customer="C2")]) == 7
    assert F(f, now, [beneficiary(NOW - 7, -30)]) == 7  # 7 min 30 s -> 7
    assert F(f, cash(NOW), [beneficiary(NOW - 7)]) is MISSING


def test_unknown_and_undefined_names_are_missing():
    for name in ("undefined.risk_score", "f.out_count_5m", "f.failed_logins_10m", "account.nothing", "event.nothing", ""):
        assert F(name, transfer(NOW), [transfer(NOW - 1)]) is MISSING


# ------------------------------------------------------------------ event.<path>

def test_event_paths():
    e = transfer(NOW, memo="")
    assert F("event.amount", e) == 100 and F("event.counterparty.bank", e) == "B"
    assert F("event.memo", e) == ""  # an empty string is present
    assert F("event.memo", transfer(NOW, memo=None)) is MISSING
    assert F("event.counterparty.first_seen", e) is MISSING  # null
    assert F("event.merchant.country", e) is MISSING
    assert F("event.customer.home_geo", e) == "Dhaka"
    assert F("event.nope", e) is MISSING
    assert F("event.amount.x", e) is MISSING


# ------------------------------------------------------------------ the state context used by the engine

def test_state_context_maps_missing_to_none():
    st = Fake().state
    st.history.append(ev("SIM_SWAP", NOW - 15))
    ctx = features.StateContext(st, transfer(NOW))
    assert ctx.resolve("f.mins_since_sim_swap") == 15
    assert ctx.resolve("f.mins_since_login") is None
    assert ctx.resolve("counterparty.is_new") is True
    assert ctx.resolve("undefined.x") is None
