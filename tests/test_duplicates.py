"""Duplicate handling in front of the sequencer (PS section 6, 8.4)."""
import asyncio
import hashlib
import json

import httpx
import pytest

from app import pipeline
from app.main import app
from app.rules import compiler
from app.session import StoredResponse, payload_hash, store

TS = "2026-12-10T22:00:00+06:00"
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 1460,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}
RULES = {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}


def start_ev(sid="S-1", gap_ms=1500, balance=20000):
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": TS, "received_at": TS,
            "config": {"night_start": TS, "night_end": "2026-12-11T06:00:00+06:00",
                       "hold_capacity_per_hour": 2, "gap_timeout_ms": gap_ms,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": balance}],
                       "rules": RULES}}


def transfer(seq, amount=1000, sid="S-1"):
    return {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": TS, "received_at": TS,
            "customer": CUST, "account_id": "A-1", "amount": amount, "rail": "NPSB", "device_id": "D-1",
            "geo": "Dhaka", "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None}}


def swap(seq, sid="S-1"):
    return {"session_id": sid, "seq": seq, "type": "SIM_SWAP", "ts": TS, "received_at": TS, "customer": CUST}


def update(seq, version="R-2", sid="S-1"):
    return {"session_id": sid, "seq": seq, "type": "RULES_UPDATE", "ts": TS, "received_at": TS,
            "rules": {**RULES, "version": version}}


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
def ledger(monkeypatch):
    """A toy processor whose answers change with every call and with the state: it exposes any re-evaluation."""
    calls: list[int] = []

    async def process(state, event):
        calls.append(event["seq"])
        if event["type"] == "RULES_UPDATE":
            return 200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
        if event["type"] == "TRANSFER":
            state.balances["A-1"] -= event["amount"]
            return 200, {"decision": "APPROVE", "call_no": len(calls), "ruleset": state.ruleset.version,
                         "frozen": sorted(state.frozen), "balance_after": state.balances["A-1"]}
        return 200, {"decision": "ACK", "call_no": len(calls)}
    monkeypatch.setattr(pipeline, "process_event", process)
    return calls


async def begin(client, **kw):
    assert (await client.post("/decide", json=start_ev(**kw))).status_code == 200


# ------------------------------------------------------------------ exact replay

async def test_duplicate_is_byte_for_byte_even_after_everything_changed(client, ledger):
    await begin(client)
    first = await client.post("/decide", json=transfer(2, 1000))
    assert first.status_code == 200 and first.json()["balance_after"] == 19000
    # the night moves on: new rules, a freeze, a further debit
    assert (await client.post("/decide", json=update(3, "R-2"))).status_code == 200
    store.get("S-1").frozen.add("A-1")
    assert (await client.post("/decide", json=transfer(4, 5000))).json()["balance_after"] == 14000
    for _ in range(3):
        dup = await client.post("/decide", json=transfer(2, 1000))
        assert dup.status_code == 200
        assert dup.content == first.content  # byte for byte
        assert dup.headers["content-type"] == first.headers["content-type"]
    assert ledger == [2, 3, 4]  # never re-evaluated
    assert store.get("S-1").balances["A-1"] == 14000  # and never debited twice
    assert [e["seq"] for e in store.get("S-1").history] == [1, 2, 3, 4]


async def test_stored_response_is_immutable_bytes(client, ledger):
    await begin(client)
    r = await client.post("/decide", json=transfer(2))
    stored = store.get("S-1").responses[2]
    assert isinstance(stored, StoredResponse) and isinstance(stored.raw, bytes)
    assert stored.raw == r.content and stored.status == 200
    with pytest.raises(AttributeError):
        stored.raw = b"x"  # frozen


async def test_duplicate_session_start_replays_exact_bytes(client):
    first = await client.post("/decide", json=start_ev())
    dup = await client.post("/decide", json=start_ev())
    assert dup.content == first.content and dup.status_code == 200


async def test_422_duplicate_is_the_same_422_bytes(client, monkeypatch):
    await begin(client)

    async def boom(raw):
        raise compiler.CompilationError("no")
    monkeypatch.setattr(compiler, "compile_ruleset", boom)
    first = await client.post("/decide", json=update(2))
    assert (first.status_code, first.json()) == (422, {"error": "COMPILATION_FAILED"})
    monkeypatch.undo()  # the compiler works now; the duplicate must still be the 422
    dup = await client.post("/decide", json=update(2))
    assert (dup.status_code, dup.content) == (422, first.content)


async def test_reordered_keys_and_whitespace_are_the_same_payload(client, ledger):
    await begin(client)
    ev = transfer(2)
    first = await client.post("/decide", json=ev)
    scrambled = json.dumps(dict(reversed(list(ev.items()))), indent=3)  # other key order, other whitespace
    dup = await client.post("/decide", content=scrambled, headers={"content-type": "application/json"})
    assert dup.content == first.content and ledger == [2]


async def test_received_at_alone_does_not_make_a_new_payload(client, ledger):
    await begin(client)
    first = await client.post("/decide", json=transfer(2))
    again = await client.post("/decide", json={**transfer(2), "received_at": "2026-12-10T22:00:09+06:00"})
    assert again.content == first.content and ledger == [2]


# ------------------------------------------------------------------ mismatch

@pytest.mark.parametrize("change", [
    lambda e: {**e, "amount": 1001},
    lambda e: {**e, "rail": "RTGS"},
    lambda e: {**e, "customer": {**e["customer"], "home_geo": "Dhaka"}},
    lambda e: {**e, "counterparty": {**e["counterparty"], "first_seen": "2026-12-01"}},
    lambda e: {**e, "ts": "2026-12-10T22:00:01+06:00"},
    lambda e: {**e, "memo": "hello"},
    lambda e: {**e, "type": "BILL_PAY", "biller_category": "GAS"},
    lambda e: {**e, "unlisted_extra": 1},
], ids=["amount", "rail", "nested-customer", "nested-counterparty", "ts", "memo", "type", "extra-field"])
async def test_same_seq_different_payload_is_409_and_keeps_the_original(client, ledger, change):
    await begin(client)
    first = await client.post("/decide", json=transfer(2))
    clash = await client.post("/decide", json=change(transfer(2)))
    assert (clash.status_code, clash.json()) == (409, {"error": "PAYLOAD_MISMATCH"})
    again = await client.post("/decide", json=transfer(2))  # the 409 did not replace the stored answer
    assert again.content == first.content
    assert ledger == [2] and store.get("S-1").balances["A-1"] == 19000


async def test_mismatch_on_session_start(client):
    first = await client.post("/decide", json=start_ev(balance=100))
    clash = await client.post("/decide", json=start_ev(balance=999))
    assert (clash.status_code, clash.json()) == (409, {"error": "PAYLOAD_MISMATCH"})
    assert store.get("S-1").balances["A-1"] == 100
    assert (await client.post("/decide", json=start_ev(balance=100))).content == first.content


# ------------------------------------------------------------------ while waiting

async def test_duplicate_while_original_waits_shares_one_processing(client, ledger):
    await begin(client)
    original = asyncio.create_task(client.post("/decide", json=transfer(3)))
    await asyncio.sleep(0.05)
    dups = [asyncio.create_task(client.post("/decide", json=transfer(3))) for _ in range(4)]
    await asyncio.sleep(0.05)
    assert not original.done() and not any(d.done() for d in dups)
    assert store.get("S-1").pending.keys() == {3}
    await client.post("/decide", json=swap(2))  # releases seq 3
    results = [await original] + [await d for d in dups]
    assert {r.content for r in results} == {results[0].content}  # the very same bytes
    assert results[0].json()["balance_after"] == 19000
    assert ledger == [2, 3]  # seq 3 processed once, debited once
    assert store.get("S-1").balances["A-1"] == 19000


async def test_different_payload_while_waiting_is_mismatch_and_does_not_disturb_the_original(client, ledger):
    await begin(client)
    original = asyncio.create_task(client.post("/decide", json=transfer(3, 1000)))
    await asyncio.sleep(0.05)
    clash = await client.post("/decide", json=transfer(3, 7777))
    assert (clash.status_code, clash.json()) == (409, {"error": "PAYLOAD_MISMATCH"})
    await client.post("/decide", json=swap(2))
    r = await original
    assert r.json()["balance_after"] == 19000  # the original payload won


async def test_cancelled_duplicate_does_not_cancel_the_original(client, ledger):
    await begin(client)
    original = asyncio.create_task(client.post("/decide", json=transfer(3)))
    await asyncio.sleep(0.05)
    dup = asyncio.create_task(client.post("/decide", json=transfer(3)))
    await asyncio.sleep(0.05)
    dup.cancel()  # the grader gave up on one copy
    await asyncio.gather(dup, return_exceptions=True)
    await client.post("/decide", json=swap(2))
    assert (await original).status_code == 200 and ledger == [2, 3]


# ------------------------------------------------------------------ 400s are never stored

async def test_400_is_not_stored_and_a_later_valid_event_with_that_seq_is_processed(client, ledger):
    await begin(client)
    bad = {**transfer(2), "amount": -5}
    for _ in range(2):
        r = await client.post("/decide", json=bad)
        assert (r.status_code, r.json()) == (400, {"error": "INVALID_FIELD"})
    st = store.get("S-1")
    assert 2 not in st.responses and not st.pending and st.next_seq == 2 and ledger == []
    good = await client.post("/decide", json=transfer(2))
    assert good.status_code == 200 and ledger == [2]
    assert (await client.post("/decide", json=transfer(2))).content == good.content  # now it IS stored
    assert (await client.post("/decide", json=bad)).status_code == 400  # and a bad one is still just a 400


async def test_missing_and_unknown_account_400s_are_never_stored(client, ledger):
    await begin(client)
    no_amount = {k: v for k, v in transfer(2).items() if k != "amount"}
    assert (await client.post("/decide", json=no_amount)).json() == {"error": "MISSING_FIELD"}
    assert (await client.post("/decide", json={**transfer(2), "account_id": "A-9"})).json() == {"error": "UNKNOWN_ACCOUNT"}
    assert 2 not in store.get("S-1").responses
    assert (await client.post("/decide", json=transfer(2))).status_code == 200


# ------------------------------------------------------------------ STALE_SEQ vs PAYLOAD_MISMATCH

async def test_given_up_seq_is_stale_whatever_its_payload(client, ledger):
    await begin(client, gap_ms=100)
    assert (await client.post("/decide", json=swap(4))).status_code == 200  # 2 and 3 given up
    st = store.get("S-1")
    assert st.given_up == {2, 3}
    for ev in (swap(2), transfer(2), {**transfer(3), "amount": 5}):
        r = await client.post("/decide", json=ev)
        assert (r.status_code, r.json()) == (409, {"error": "STALE_SEQ"})
    assert 2 not in st.responses and 3 not in st.responses and ledger == [4]  # nothing stored or processed


async def test_stored_seq_with_other_payload_is_mismatch_not_stale(client, ledger):
    await begin(client, gap_ms=100)
    assert (await client.post("/decide", json=swap(2))).status_code == 200
    assert (await client.post("/decide", json=swap(5))).status_code == 200  # 3 and 4 given up; next_seq is 6
    st = store.get("S-1")
    assert st.next_seq == 6 and 2 < st.next_seq
    r = await client.post("/decide", json=transfer(2))  # below next_seq, but stored -> payload decides
    assert (r.status_code, r.json()) == (409, {"error": "PAYLOAD_MISMATCH"})
    r = await client.post("/decide", json=swap(3))  # below next_seq, given up -> stale
    assert (r.status_code, r.json()) == (409, {"error": "STALE_SEQ"})
    assert (await client.post("/decide", json=swap(2))).status_code == 200  # same payload: the stored 200


# ------------------------------------------------------------------ the hash

def test_payload_hash_is_sha256_of_canonical_json():
    ev = {"b": [1, {"y": 2, "x": 1}], "a": "বাংলা", "received_at": "ignored"}
    canon = json.dumps({"b": [1, {"y": 2, "x": 1}], "a": "বাংলা"}, sort_keys=True,
                       separators=(",", ":"), ensure_ascii=False)
    assert payload_hash(ev) == hashlib.sha256(canon.encode("utf-8")).hexdigest()
    assert payload_hash(ev) == payload_hash({"a": "বাংলা", "b": [1, {"x": 1, "y": 2}]})
    assert payload_hash(ev) != payload_hash({"a": "বাংলা", "b": [1, {"x": 1, "y": 3}]})
    assert payload_hash({"a": [1, 2]}) != payload_hash({"a": [2, 1]})  # arrays keep their order
