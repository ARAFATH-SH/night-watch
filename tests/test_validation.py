"""Table-driven validation tests (PS sections 7 and 8.4)."""
import copy
import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.session import store

client = TestClient(app)
STUB = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
DEL = object()  # sentinel: delete the key
SID = "S-T"
MONEY_TYPES = {"TRANSFER", "CARD_TXN", "BILL_PAY", "MFS_CASHOUT", "SALARY_CREDIT", "REMITTANCE_IN"}

CUSTOMER = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 1460,
            "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}
TS = "2026-12-10T23:20:00+06:00"
RULESET = {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"},
           "rules": [{"id": "R-1", "priority": 1, "enabled": True, "text": "approve it"}]}
CONFIG = {"night_start": "2026-12-10T22:00:00+06:00", "night_end": "2026-12-11T06:00:00+06:00",
          "hold_capacity_per_hour": 2, "gap_timeout_ms": 1500,
          "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 80000},
                       {"account_id": "A-2", "customer_id": "C-2", "balance": 0}],
          "rules": RULESET}
MONEY = {"customer": CUSTOMER, "account_id": "A-1", "amount": 15000}

BODIES = {
    "SESSION_START": {"config": CONFIG},
    "SESSION_END": {},
    "RULES_UPDATE": {"rules": RULESET},
    "ANALYST_VERDICT": {"ref_seq": 3, "verdict": "FRAUD"},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": {"account_id": "X-1", "bank": "B", "name": "N"}},
    "BILL_PAY": {**MONEY, "biller_category": "ELECTRICITY"},
    "CARD_TXN": {**MONEY, "card_id": "K-1", "entry_mode": "POS",
                 "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"}},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": "D-1", "new_device_id": "D-2"},
    "LOGIN": {"customer": CUSTOMER, "device_id": "D-1", "geo": "Dhaka", "success": False},
    "MFS_CASHOUT": {**MONEY, "agent_id": "AG-1", "geo": "Dhaka", "memo": "Cash"},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": "D-1", "method": "SMS_OTP"},
    "REMITTANCE_IN": {**MONEY, "source_country": "MY"},
    "SALARY_CREDIT": {**MONEY, "source": "ACME"},
    "SIM_SWAP": {"customer": CUSTOMER},
    "TRANSFER": {**MONEY, "rail": "NPSB", "device_id": "D-1", "geo": "Dhaka", "memo": "invest bonus",
                 "counterparty": {"account_id": "X-771", "bank": "Eastern Bank", "name": "Rakib",
                                  "first_seen": None}},
}


def make(etype, session_id=SID, seq=2, **_):
    ev = {"session_id": session_id, "seq": seq, "type": etype, "ts": TS, "received_at": TS}
    return copy.deepcopy({**ev, **BODIES[etype]})


def mutate(ev, path, value):
    parts = path.split(".")
    node = ev
    for p in parts[:-1]:
        node = node[p]
    if value is DEL:
        del node[parts[-1]]
    else:
        node[parts[-1]] = value
    return ev


def post(ev):
    body = ev if isinstance(ev, (bytes, str)) else json.dumps(ev)
    return client.post("/decide", content=body, headers={"content-type": "application/json"})


@pytest.fixture(autouse=True)
def fresh_store():
    store.clear()
    yield
    store.clear()


@pytest.fixture
def started():
    assert post(make("SESSION_START", seq=1)).status_code == 200


# ------------------------------------------------------------ valid: one per type

@pytest.mark.parametrize("etype", sorted(BODIES))
def test_valid_event_per_type(etype, started):
    sid = SID
    r = post(make(etype, sid, 2 if etype != "SESSION_START" else 1))
    assert r.status_code == 200, r.text
    if etype in MONEY_TYPES:  # real pipeline: A-1 has 80000, every money event here is for 15000
        assert r.json()["decision"] == "APPROVE" and isinstance(r.json()["balance_after"], int)
    else:
        assert r.json() == STUB


def test_valid_transfer_variants(started):
    for n, mod in enumerate([("memo", None), ("memo", DEL), ("counterparty.first_seen", "2026-11-30"),
                             ("rail", "INTERNAL"), ("extra_unknown_field", {"x": 1}), ("customer.extra", 5)]):
        ev = mutate(make("TRANSFER", seq=2 + n), *mod)
        if mod == ("rail", "INTERNAL"):
            mutate(ev, "counterparty.account_id", "A-2")
        assert post(ev).status_code == 200, mod


def test_big_amount_over_32_bits_is_valid(started):
    assert post(mutate(make("TRANSFER"), "amount", 2**40)).status_code == 200


# ------------------------------------------------------------ failing cases

# (id, type, path, value, expected error)
FIELD_CASES = [
    # --- MISSING_FIELD: absent or null
    ("env-session_id-absent", "LOGIN", "session_id", DEL, "MISSING_FIELD"),
    ("env-seq-null", "LOGIN", "seq", None, "MISSING_FIELD"),
    ("env-type-absent", "LOGIN", "type", DEL, "MISSING_FIELD"),
    ("env-ts-absent", "LOGIN", "ts", DEL, "MISSING_FIELD"),
    ("env-received_at-null", "LOGIN", "received_at", None, "MISSING_FIELD"),
    ("transfer-amount-absent", "TRANSFER", "amount", DEL, "MISSING_FIELD"),
    ("transfer-amount-null", "TRANSFER", "amount", None, "MISSING_FIELD"),
    ("transfer-rail-absent", "TRANSFER", "rail", DEL, "MISSING_FIELD"),
    ("transfer-device-null", "TRANSFER", "device_id", None, "MISSING_FIELD"),
    ("transfer-geo-absent", "TRANSFER", "geo", DEL, "MISSING_FIELD"),
    ("transfer-customer-absent", "TRANSFER", "customer", DEL, "MISSING_FIELD"),
    ("transfer-customer-segment-absent", "TRANSFER", "customer.segment", DEL, "MISSING_FIELD"),
    ("transfer-customer-home_geo-null", "TRANSFER", "customer.home_geo", None, "MISSING_FIELD"),
    ("transfer-cp-absent", "TRANSFER", "counterparty", DEL, "MISSING_FIELD"),
    ("transfer-cp-first_seen-key-absent", "TRANSFER", "counterparty.first_seen", DEL, "MISSING_FIELD"),
    ("transfer-cp-name-null", "TRANSFER", "counterparty.name", None, "MISSING_FIELD"),
    ("mfs-agent-absent", "MFS_CASHOUT", "agent_id", DEL, "MISSING_FIELD"),
    ("card-merchant-absent", "CARD_TXN", "merchant", DEL, "MISSING_FIELD"),
    ("card-merchant-country-null", "CARD_TXN", "merchant.country", None, "MISSING_FIELD"),
    ("card-entry_mode-absent", "CARD_TXN", "entry_mode", DEL, "MISSING_FIELD"),
    ("card-card_id-absent", "CARD_TXN", "card_id", DEL, "MISSING_FIELD"),
    ("bill-category-absent", "BILL_PAY", "biller_category", DEL, "MISSING_FIELD"),
    ("login-success-absent", "LOGIN", "success", DEL, "MISSING_FIELD"),
    ("login-success-null", "LOGIN", "success", None, "MISSING_FIELD"),
    ("devchg-new-absent", "DEVICE_CHANGE", "new_device_id", DEL, "MISSING_FIELD"),
    ("pwreset-method-null", "PASSWORD_RESET", "method", None, "MISSING_FIELD"),
    ("benef-absent", "BENEFICIARY_ADD", "beneficiary", DEL, "MISSING_FIELD"),
    ("benef-bank-absent", "BENEFICIARY_ADD", "beneficiary.bank", DEL, "MISSING_FIELD"),
    ("remit-country-absent", "REMITTANCE_IN", "source_country", DEL, "MISSING_FIELD"),
    ("salary-source-null", "SALARY_CREDIT", "source", None, "MISSING_FIELD"),
    ("simswap-customer-absent", "SIM_SWAP", "customer", DEL, "MISSING_FIELD"),
    ("verdict-ref_seq-absent", "ANALYST_VERDICT", "ref_seq", DEL, "MISSING_FIELD"),
    ("verdict-verdict-null", "ANALYST_VERDICT", "verdict", None, "MISSING_FIELD"),
    ("rules-update-rules-absent", "RULES_UPDATE", "rules", DEL, "MISSING_FIELD"),
    ("rules-update-rules-null", "RULES_UPDATE", "rules", None, "MISSING_FIELD"),
    ("ruleset-default-absent", "RULES_UPDATE", "rules.default", DEL, "MISSING_FIELD"),
    ("start-config-absent", "SESSION_START", "config", DEL, "MISSING_FIELD"),
    ("start-config-accounts-absent", "SESSION_START", "config.accounts", DEL, "MISSING_FIELD"),
    ("start-config-gap-null", "SESSION_START", "config.gap_timeout_ms", None, "MISSING_FIELD"),
    ("start-config-rules-absent", "SESSION_START", "config.rules", DEL, "MISSING_FIELD"),
    # --- INVALID_FIELD: wrong type / impossible value
    ("seq-string", "LOGIN", "seq", "2", "INVALID_FIELD"),
    ("seq-bool", "LOGIN", "seq", True, "INVALID_FIELD"),
    ("seq-zero", "LOGIN", "seq", 0, "INVALID_FIELD"),
    ("seq-negative", "LOGIN", "seq", -1, "INVALID_FIELD"),
    ("seq-float", "LOGIN", "seq", 2.0, "INVALID_FIELD"),
    ("session_id-int", "LOGIN", "session_id", 5, "INVALID_FIELD"),
    ("type-int", "LOGIN", "type", 7, "INVALID_FIELD"),
    ("ts-no-zone", "LOGIN", "ts", "2026-12-10T23:20:00", "INVALID_FIELD"),
    ("ts-utc-offset", "LOGIN", "ts", "2026-12-10T23:20:00+00:00", "INVALID_FIELD"),
    ("ts-z", "LOGIN", "ts", "2026-12-10T23:20:00Z", "INVALID_FIELD"),
    ("ts-millis", "LOGIN", "ts", "2026-12-10T23:20:00.000+06:00", "INVALID_FIELD"),
    ("ts-space", "LOGIN", "ts", "2026-12-10 23:20:00+06:00", "INVALID_FIELD"),
    ("ts-month13", "LOGIN", "ts", "2026-13-10T23:20:00+06:00", "INVALID_FIELD"),
    ("ts-hour24", "LOGIN", "ts", "2026-12-10T24:20:00+06:00", "INVALID_FIELD"),
    ("ts-number", "LOGIN", "ts", 1765000000, "INVALID_FIELD"),
    ("received_at-garbage", "LOGIN", "received_at", "yesterday", "INVALID_FIELD"),
    ("received_at-trailing", "LOGIN", "received_at", TS + " ", "INVALID_FIELD"),
    ("amount-zero", "TRANSFER", "amount", 0, "INVALID_FIELD"),
    ("amount-negative", "TRANSFER", "amount", -5, "INVALID_FIELD"),
    ("amount-float", "TRANSFER", "amount", 1500.5, "INVALID_FIELD"),
    ("amount-float-whole", "TRANSFER", "amount", 1500.0, "INVALID_FIELD"),
    ("amount-string", "TRANSFER", "amount", "15000", "INVALID_FIELD"),
    ("amount-bool", "TRANSFER", "amount", True, "INVALID_FIELD"),
    ("amount-bool-card", "CARD_TXN", "amount", False, "INVALID_FIELD"),
    ("amount-salary-zero", "SALARY_CREDIT", "amount", 0, "INVALID_FIELD"),
    ("amount-remit-negative", "REMITTANCE_IN", "amount", -1, "INVALID_FIELD"),
    ("rail-unknown", "TRANSFER", "rail", "SWIFT", "INVALID_FIELD"),
    ("rail-lowercase", "TRANSFER", "rail", "npsb", "INVALID_FIELD"),
    ("rail-int", "TRANSFER", "rail", 1, "INVALID_FIELD"),
    ("entry_mode-unknown", "CARD_TXN", "entry_mode", "NFC", "INVALID_FIELD"),
    ("verdict-unknown", "ANALYST_VERDICT", "verdict", "MAYBE", "INVALID_FIELD"),
    ("verdict-lowercase", "ANALYST_VERDICT", "verdict", "fraud", "INVALID_FIELD"),
    ("ref_seq-string", "ANALYST_VERDICT", "ref_seq", "3", "INVALID_FIELD"),
    ("ref_seq-bool", "ANALYST_VERDICT", "ref_seq", True, "INVALID_FIELD"),
    ("ref_seq-zero", "ANALYST_VERDICT", "ref_seq", 0, "INVALID_FIELD"),
    ("segment-unknown", "SIM_SWAP", "customer.segment", "VIP", "INVALID_FIELD"),
    ("age_band-unknown", "SIM_SWAP", "customer.age_band", "30-40", "INVALID_FIELD"),
    ("age_band-int", "SIM_SWAP", "customer.age_band", 30, "INVALID_FIELD"),
    ("customer-not-object", "SIM_SWAP", "customer", "C-1", "INVALID_FIELD"),
    ("customer-list", "SIM_SWAP", "customer", [CUSTOMER], "INVALID_FIELD"),
    ("customer-avg-negative", "SIM_SWAP", "customer.avg_monthly_out", -1, "INVALID_FIELD"),
    ("customer-age-days-string", "SIM_SWAP", "customer.account_age_days", "9", "INVALID_FIELD"),
    ("customer-last-active-bool", "SIM_SWAP", "customer.last_active_days", True, "INVALID_FIELD"),
    ("customer-id-int", "SIM_SWAP", "customer.id", 113, "INVALID_FIELD"),
    ("success-int", "LOGIN", "success", 1, "INVALID_FIELD"),
    ("success-string", "LOGIN", "success", "false", "INVALID_FIELD"),
    ("geo-int", "LOGIN", "geo", 5, "INVALID_FIELD"),
    ("memo-int", "TRANSFER", "memo", 5, "INVALID_FIELD"),
    ("memo-list", "MFS_CASHOUT", "memo", ["x"], "INVALID_FIELD"),
    ("cp-not-object", "TRANSFER", "counterparty", "X-771", "INVALID_FIELD"),
    ("cp-first_seen-bad-format", "TRANSFER", "counterparty.first_seen", "30/11/2026", "INVALID_FIELD"),
    ("cp-first_seen-bad-date", "TRANSFER", "counterparty.first_seen", "2026-02-30", "INVALID_FIELD"),
    ("cp-first_seen-timestamp", "TRANSFER", "counterparty.first_seen", TS, "INVALID_FIELD"),
    ("cp-first_seen-int", "TRANSFER", "counterparty.first_seen", 20261130, "INVALID_FIELD"),
    ("cp-bank-int", "TRANSFER", "counterparty.bank", 1, "INVALID_FIELD"),
    ("merchant-not-object", "CARD_TXN", "merchant", [], "INVALID_FIELD"),
    ("merchant-id-int", "CARD_TXN", "merchant.id", 4, "INVALID_FIELD"),
    ("benef-not-object", "BENEFICIARY_ADD", "beneficiary", 1, "INVALID_FIELD"),
    ("config-not-object", "SESSION_START", "config", "x", "INVALID_FIELD"),
    ("config-night_start-bad", "SESSION_START", "config.night_start", "tonight", "INVALID_FIELD"),
    ("config-hold-capacity-string", "SESSION_START", "config.hold_capacity_per_hour", "2", "INVALID_FIELD"),
    ("config-hold-capacity-negative", "SESSION_START", "config.hold_capacity_per_hour", -1, "INVALID_FIELD"),
    ("config-gap-bool", "SESSION_START", "config.gap_timeout_ms", True, "INVALID_FIELD"),
    ("config-accounts-not-array", "SESSION_START", "config.accounts", {"A-1": 1}, "INVALID_FIELD"),
    ("config-accounts-item-not-object", "SESSION_START", "config.accounts", ["A-1"], "INVALID_FIELD"),
    ("config-accounts-balance-string", "SESSION_START", "config.accounts",
     [{"account_id": "A-1", "customer_id": "C-1", "balance": "80000"}], "INVALID_FIELD"),
    ("config-accounts-balance-bool", "SESSION_START", "config.accounts",
     [{"account_id": "A-1", "customer_id": "C-1", "balance": True}], "INVALID_FIELD"),
    ("config-accounts-missing-balance", "SESSION_START", "config.accounts",
     [{"account_id": "A-1", "customer_id": "C-1"}], "MISSING_FIELD"),
    ("config-rules-not-object", "SESSION_START", "config.rules", "approve all", "INVALID_FIELD"),
    ("rules-update-rules-not-object", "RULES_UPDATE", "rules", [], "INVALID_FIELD"),
    ("ruleset-rules-not-array", "RULES_UPDATE", "rules.rules", {}, "INVALID_FIELD"),
    ("ruleset-version-int", "RULES_UPDATE", "rules.version", 1, "INVALID_FIELD"),
    # --- UNKNOWN_ACCOUNT
    ("account-unknown-transfer", "TRANSFER", "account_id", "A-999", "UNKNOWN_ACCOUNT"),
    ("account-unknown-card", "CARD_TXN", "account_id", "A-999", "UNKNOWN_ACCOUNT"),
    ("account-unknown-bill", "BILL_PAY", "account_id", "A-999", "UNKNOWN_ACCOUNT"),
    ("account-unknown-mfs", "MFS_CASHOUT", "account_id", "A-999", "UNKNOWN_ACCOUNT"),
    ("account-unknown-salary", "SALARY_CREDIT", "account_id", "X-1", "UNKNOWN_ACCOUNT"),
    ("account-unknown-remit", "REMITTANCE_IN", "account_id", "A-999", "UNKNOWN_ACCOUNT"),
]


@pytest.mark.parametrize("case", FIELD_CASES, ids=[c[0] for c in FIELD_CASES])
def test_field_errors(case, started):
    _, etype, path, value, code = case
    ev = mutate(make(etype, seq=1 if etype == "SESSION_START" else 2), path, value)
    sid = ev.get("session_id", SID)
    if etype == "SESSION_START" and path != "session_id":
        sid = ev["session_id"] = "S-FRESH"
    r = post(ev)
    assert (r.status_code, r.json()) == (400, {"error": code})
    if etype == "SESSION_START":
        assert store.get(sid) is None  # invalid event changed no state


def test_internal_transfer_unknown_counterparty_account(started):
    ev = mutate(mutate(make("TRANSFER"), "rail", "INTERNAL"), "counterparty.account_id", "A-404")
    r = post(ev)
    assert (r.status_code, r.json()) == (400, {"error": "UNKNOWN_ACCOUNT"})


def test_external_transfer_to_unknown_x_account_is_fine(started):
    ev = mutate(make("TRANSFER"), "counterparty.account_id", "A-404")  # NPSB: not checked
    assert post(ev).status_code == 200


# ------------------------------------------------------------ MALFORMED_JSON / UNKNOWN_TYPE / UNKNOWN_SESSION

@pytest.mark.parametrize("body", [
    b"", b"not json", b"{", b'{"a":1,}', b"[1,2,3]", b'"str"', b"42", b"null", b"true",
    b"\xff\xfe\x00", b'{"seq": NaN}', b'{"seq": Infinity}', b"{'a':1}",
], ids=lambda b: repr(b)[:20])
def test_malformed_json(body, started):
    r = post(body)
    assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})


@pytest.mark.parametrize("etype", ["login", "UNKNOWN", "", "TRANSFER ", "Transfer", "SESSION_STARTED"])
def test_unknown_type(etype, started):
    ev = make("LOGIN")
    ev["type"] = etype
    r = post(ev)
    assert (r.status_code, r.json()) == (400, {"error": "UNKNOWN_TYPE"})


@pytest.mark.parametrize("etype", sorted(set(BODIES) - {"SESSION_START"}))
def test_unknown_session_for_every_type_but_start(etype):
    r = post(make(etype, session_id="S-NEVER"))
    assert (r.status_code, r.json()) == (400, {"error": "UNKNOWN_SESSION"})


def test_session_start_never_unknown_session():
    assert post(make("SESSION_START", "S-NEW", 1)).status_code == 200


def test_sessions_are_isolated():
    post(make("SESSION_START", "S-A", 1))
    assert post(make("LOGIN", "S-A")).status_code == 200
    r = post(make("LOGIN", "S-B"))
    assert r.json() == {"error": "UNKNOWN_SESSION"}


def test_accounts_are_per_session():
    cfg2 = copy.deepcopy(BODIES["SESSION_START"])
    cfg2["config"]["accounts"] = [{"account_id": "A-9", "customer_id": "C-9", "balance": 1}]
    ev = make("SESSION_START", "S-2", 1)
    ev["config"] = cfg2["config"]
    post(make("SESSION_START", "S-1", 1))
    post(ev)
    assert post(make("TRANSFER", "S-1")).status_code == 200            # A-1 in S-1
    assert post(make("TRANSFER", "S-2")).json() == {"error": "UNKNOWN_ACCOUNT"}  # not in S-2


# ------------------------------------------------------------ check order & no-state

def test_check_order_json_before_everything():
    assert post(b"[]").json() == {"error": "MALFORMED_JSON"}


def test_check_order_type_before_fields():
    ev = make("LOGIN", "S-NEVER")
    ev["type"] = "BOGUS"
    del ev["device_id"]
    assert post(ev).json() == {"error": "UNKNOWN_TYPE"}


def test_check_order_fields_before_session():
    ev = make("LOGIN", "S-NEVER")
    del ev["device_id"]
    assert post(ev).json() == {"error": "MISSING_FIELD"}


def test_check_order_session_before_account():
    ev = make("TRANSFER", "S-NEVER")
    ev["account_id"] = "A-999"
    assert post(ev).json() == {"error": "UNKNOWN_SESSION"}


def test_invalid_event_changes_no_state_and_seq_can_be_resent(started):
    before = store.get(SID)
    bad = mutate(make("TRANSFER", seq=2), "amount", -1)
    assert post(bad).status_code == 400
    assert store.get(SID) is before
    good = make("TRANSFER", seq=2)  # same seq, now valid: its turn was not taken
    assert post(good).status_code == 200


def test_invalid_session_start_leaves_session_unknown():
    bad = mutate(make("SESSION_START", "S-X", 1), "config.accounts", "nope")
    assert post(bad).status_code == 400
    assert store.get("S-X") is None
    assert post(make("LOGIN", "S-X")).json() == {"error": "UNKNOWN_SESSION"}


def test_unknown_extra_fields_ignored_everywhere(started):
    types = [t for t in sorted(BODIES) if t != "SESSION_START"]
    for n, etype in enumerate(types):
        ev = make(etype, seq=2 + n)
        ev["surprise"] = {"a": [1, 2]}
        assert post(ev).status_code == 200, etype


def test_error_bodies_are_json_with_only_error_key(started):
    r = post(b"nope")
    assert r.headers["content-type"].startswith("application/json")
    assert set(r.json()) == {"error"}
