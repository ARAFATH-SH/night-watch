import asyncio
import copy
import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.rules import compiler
from app.rules.model import CompiledRuleset
from app.sequencer import handle_event
from app.session import SessionStore, payload_hash, store

client = TestClient(app)
TS = "2026-12-10T22:00:00+06:00"
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def start_event(sid="S-1", balance=80000, decision="APPROVE", cap=2):
    return {
        "session_id": sid, "seq": 1, "type": "SESSION_START", "ts": TS, "received_at": TS,
        "config": {"night_start": TS, "night_end": "2026-12-11T06:00:00+06:00",
                   "hold_capacity_per_hour": cap, "gap_timeout_ms": 1500,
                   "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": balance},
                                {"account_id": "A-2", "customer_id": "C-2", "balance": 500}],
                   "rules": {"version": f"R-{sid}", "default": {"decision": decision, "reason": "NONE"},
                             "rules": []}},
    }


def end_event(sid="S-1", seq=2):
    return {"session_id": sid, "seq": seq, "type": "SESSION_END", "ts": TS, "received_at": TS}


def post(ev):
    return client.post("/decide", json=ev)


@pytest.fixture(autouse=True)
def clean():
    store.clear()
    yield
    store.clear()


# ---------------------------------------------------------------- SESSION_START

def test_session_start_creates_state():
    r = post(start_event(balance=123))
    assert (r.status_code, r.json()) == (200, ACK)
    s = store.get("S-1")
    assert s.balances == {"A-1": 123, "A-2": 500}
    assert s.config.hold_capacity_per_hour == 2 and s.config.gap_timeout_ms == 1500
    assert s.config.night_start == TS and s.accounts == {"A-1", "A-2"}
    assert isinstance(s.ruleset, CompiledRuleset) and s.ruleset.default_decision == "APPROVE"
    assert s.open_holds == {} and s.frozen == set() and s.fraud_payees == set()
    assert s.holds_used == {} and s.given_up == set()
    assert s.next_seq == 2
    assert [e["type"] for e in s.history] == ["SESSION_START"]
    assert s.responses[1].status == 200 and json.loads(s.responses[1].raw) == ACK


def test_session_start_stores_payload_hash():
    ev = start_event()
    post(ev)
    assert store.get("S-1").responses[1].payload_hash == payload_hash(ev)


def test_duplicate_session_start_returns_first_answer_and_keeps_state():
    post(start_event(balance=100))
    state = store.get("S-1")
    state.balances["A-1"] = 7  # pretend the night moved on
    r = post(start_event(balance=100))
    assert (r.status_code, r.json()) == (200, ACK)
    assert store.get("S-1") is state and state.balances["A-1"] == 7
    assert len(state.history) == 1  # a duplicate is not history


def test_session_start_same_seq_different_payload_is_409():
    post(start_event(balance=100))
    r = post(start_event(balance=999))
    assert (r.status_code, r.json()) == (409, {"error": "PAYLOAD_MISMATCH"})
    assert store.get("S-1").balances["A-1"] == 100


def test_received_at_does_not_make_a_new_payload():
    post(start_event())
    again = start_event()
    again["received_at"] = "2026-12-10T22:00:09+06:00"
    assert post(again).status_code == 200


def test_payload_hash_ignores_key_order():
    a = {"x": 1, "y": {"b": 1, "a": 2}}
    b = {"y": {"a": 2, "b": 1}, "x": 1}
    assert payload_hash(a) == payload_hash(b)
    assert payload_hash(a) != payload_hash({"x": 2, "y": {"a": 2, "b": 1}})


# ---------------------------------------------------------------- compile failure (RL 1.8)

def test_failed_session_start_is_422_night_exists_without_rules_and_duplicate_repeats(monkeypatch):
    async def boom(raw):
        raise compiler.CompilationError("cannot")
    monkeypatch.setattr(compiler, "compile_ruleset", boom)
    r = post(start_event(decision="HOLD"))
    assert (r.status_code, r.json()) == (422, {"error": "COMPILATION_FAILED"})
    s = store.get("S-1")
    assert s is not None and s.balances["A-1"] == 80000
    assert s.ruleset.rules == () and s.ruleset.default_decision == "HOLD"  # default only
    assert s.next_seq == 2  # the 422 took its seq's turn
    monkeypatch.undo()
    r2 = post(start_event(decision="HOLD"))  # duplicate gets the same 422 even though compile works now
    assert (r2.status_code, r2.json()) == (422, {"error": "COMPILATION_FAILED"})


# ---------------------------------------------------------------- SESSION_END

def test_session_end_acks_and_session_stays():
    post(start_event())
    r = post(end_event())
    assert (r.status_code, r.json()) == (200, ACK)
    assert store.get("S-1") is not None
    r = post(end_event())  # late duplicate still answered
    assert (r.status_code, r.json()) == (200, ACK)
    assert [e["type"] for e in store.get("S-1").history] == ["SESSION_START", "SESSION_END"]


# ---------------------------------------------------------------- isolation

def test_two_sessions_same_account_ids_do_not_share_state():
    post(start_event("S-A", balance=1000, decision="APPROVE", cap=1))
    post(start_event("S-B", balance=9999, decision="DECLINE", cap=5))
    a, b = store.get("S-A"), store.get("S-B")
    assert a is not b
    assert a.balances is not b.balances and a.frozen is not b.frozen and a.history is not b.history
    # mutate every piece of A's state
    a.balances["A-1"] -= 400
    a.frozen.add("A-1")
    a.fraud_payees.add("X-1")
    a.holds_used["2026-12-10T23"] = 1
    a.open_holds[3] = object()
    a.given_up.add(4)
    a.history.append({"seq": 3})
    a.store_response({"seq": 3, "x": 1}, 200, {"decision": "HOLD"})
    # B is untouched
    assert b.balances == {"A-1": 9999, "A-2": 500}
    assert b.frozen == set() and b.fraud_payees == set() and b.holds_used == {}
    assert b.open_holds == {} and b.given_up == set() and len(b.history) == 1
    assert 3 not in b.responses
    assert (a.config.hold_capacity_per_hour, b.config.hold_capacity_per_hour) == (1, 5)
    assert (a.ruleset.default_decision, b.ruleset.default_decision) == ("APPROVE", "DECLINE")
    assert a.ruleset.version == "R-S-A" and b.ruleset.version == "R-S-B"


def test_same_seq_in_two_sessions_are_independent():
    post(start_event("S-A"))
    post(start_event("S-B"))
    post(end_event("S-A"))
    assert 2 in store.get("S-A").responses and 2 not in store.get("S-B").responses
    # S-B's seq 2 is a different event with no clash against S-A's stored seq 2
    other = end_event("S-B")
    other["ts"] = "2026-12-10T23:59:00+06:00"
    assert post(other).status_code == 200


def test_session_ids_are_independent_locks():
    post(start_event("S-A"))
    post(start_event("S-B"))
    assert store.lock("S-A") is not store.lock("S-B")


def test_held_lock_of_one_session_does_not_block_another():
    async def go():
        st = SessionStore()
        await handle_event(st, start_event("S-A"))
        await handle_event(st, start_event("S-B"))
        async with st.lock("S-A"):  # night A is busy
            res = await asyncio.wait_for(handle_event(st, end_event("S-B")), timeout=1)
            assert (res[0], json.loads(res[1])) == (200, ACK)
            blocked = asyncio.ensure_future(handle_event(st, end_event("S-A")))
            await asyncio.sleep(0.05)
            assert not blocked.done()  # same session is serialised
        assert (await asyncio.wait_for(blocked, 1))[0] == 200
    asyncio.run(go())


def test_many_concurrent_sessions_same_accounts():
    async def go():
        st = SessionStore()
        sids = [f"S-{i}" for i in range(50)]
        res = await asyncio.gather(*(handle_event(st, start_event(s, balance=i)) for i, s in enumerate(sids)))
        assert all((r[0], json.loads(r[1])) == (200, ACK) for r in res)
        assert [st.get(s).balances["A-1"] for s in sids] == list(range(50))
    asyncio.run(go())


# ---------------------------------------------------------------- eviction

def test_idle_sessions_are_evicted_after_30_minutes_but_active_ones_stay():
    st = SessionStore()
    asyncio.run(handle_event(st, start_event("S-OLD")))
    asyncio.run(handle_event(st, start_event("S-NEW")))
    now = st.get("S-OLD").last_active
    st.get("S-NEW").last_active = now + 1500
    assert st.evict_idle(now=now + 1799) == []
    assert st.evict_idle(now=now + 1801) == ["S-OLD"]  # idle > 1800 s
    assert st.get("S-OLD") is None and st.get("S-NEW") is not None


def test_session_with_held_lock_is_not_evicted():
    async def go():
        st = SessionStore()
        await handle_event(st, start_event("S-A"))
        async with st.lock("S-A"):
            assert st.evict_idle(now=st.get("S-A").last_active + 99999) == []
    asyncio.run(go())


def test_events_after_eviction_are_unknown_session():
    post(start_event())
    store.evict_idle(now=store.get("S-1").last_active + 99999)
    assert post(end_event()).json() == {"error": "UNKNOWN_SESSION"}
