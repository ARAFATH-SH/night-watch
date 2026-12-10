"""Sequencer tests: ordering, gap timeout, stale seqs, concurrency. One event loop, real timers."""
import asyncio
import random
import time

import httpx
import pytest

from app import pipeline, sequencer
from app.main import app
from app.rules import compiler
from app.session import store

TS = "2026-12-10T22:00:00+06:00"
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 1460,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}
RULES = {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}


def start_ev(sid="S-1", gap_ms=1500, balance=20000):
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": TS, "received_at": TS,
            "config": {"night_start": TS, "night_end": "2026-12-11T06:00:00+06:00",
                       "hold_capacity_per_hour": 2, "gap_timeout_ms": gap_ms,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": balance}],
                       "rules": RULES}}


def swap(seq, sid="S-1"):
    return {"session_id": sid, "seq": seq, "type": "SIM_SWAP", "ts": TS, "received_at": TS, "customer": CUST}


def transfer(seq, amount=1000, sid="S-1"):
    return {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": TS, "received_at": TS,
            "customer": CUST, "account_id": "A-1", "amount": amount, "rail": "NPSB", "device_id": "D-1",
            "geo": "Dhaka", "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None}}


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
def order(monkeypatch):
    """Record the order in which events are PROCESSED (not received)."""
    seen: list[tuple[str, int]] = []
    real = pipeline.process_event

    async def spy(state, event):
        seen.append((state.session_id, event["seq"]))
        return await real(state, event)
    monkeypatch.setattr(pipeline, "process_event", spy)
    return seen


async def begin(client, **kw):
    r = await client.post("/decide", json=start_ev(**kw))
    assert r.status_code == 200
    return kw.get("sid", "S-1")


async def timed(client, ev, delay=0.0, t0=None):
    if delay:
        await asyncio.sleep(delay)
    r = await client.post("/decide", json=ev)
    return r, time.monotonic() - (t0 or 0)


# ------------------------------------------------------------------ ordering

async def test_in_order_events_are_immediate(client, order):
    await begin(client)
    t = time.monotonic()
    for seq in (2, 3, 4):
        r = await client.post("/decide", json=swap(seq))
        assert (r.status_code, r.json()) == (200, ACK)
    assert time.monotonic() - t < 0.5
    assert [s for _, s in order] == [2, 3, 4]
    assert store.get("S-1").next_seq == 5


async def test_reversed_wave_4_then_3(client, order):
    await begin(client)
    assert (await client.post("/decide", json=swap(2))).status_code == 200
    t0 = time.monotonic()
    t4 = asyncio.create_task(timed(client, swap(4), t0=t0))
    await asyncio.sleep(0.05)
    assert not t4.done()  # 4 waits for 3, without blocking the loop
    r3, _ = await timed(client, swap(3), t0=t0)
    r4, elapsed4 = await t4
    assert r3.status_code == r4.status_code == 200
    assert elapsed4 < 0.5  # no gap timeout was involved
    assert [s for _, s in order] == [2, 3, 4]
    assert store.get("S-1").given_up == set()


async def test_shuffled_10_events_with_100ms_stagger(client, order):
    await begin(client)
    rng = random.Random(2027)
    seqs = list(range(2, 12))
    rng.shuffle(seqs)
    delays, t = [], 0.0
    for _ in seqs:
        delays.append(t)
        t += rng.uniform(0, 0.1)  # stagger of at most 100 ms between consecutive arrivals
    t0 = time.monotonic()
    out = await asyncio.gather(*(timed(client, swap(s), d, t0) for s, d in zip(seqs, delays)))
    assert all(r.status_code == 200 and r.json() == ACK for r, _ in out)
    assert [s for _, s in order] == list(range(2, 12))  # processed strictly in seq order
    assert max(e for _, e in out) < 1.4  # nobody hit the 1.5 s gap timeout
    st = store.get("S-1")
    assert st.given_up == set() and st.next_seq == 12 and not st.pending
    assert [e["seq"] for e in st.history] == list(range(1, 12))


async def test_30_concurrent_transfers_one_account_have_ordered_balances(client, monkeypatch):
    inflight = peak = 0

    async def toy(state, event):  # a tiny ledger: approve while funds last
        nonlocal inflight, peak
        inflight += 1
        peak = max(peak, inflight)
        await asyncio.sleep(0)  # a real await point: another request could interleave if not serialised
        bal = state.balances["A-1"]
        if bal >= event["amount"]:
            state.balances["A-1"] = bal - event["amount"]
            res = {"decision": "APPROVE", "balance_after": state.balances["A-1"]}
        else:
            res = {"decision": "DECLINE", "balance_after": bal}
        inflight -= 1
        return 200, res
    monkeypatch.setattr(pipeline, "process_event", toy)
    await begin(client, balance=20000)
    seqs = list(range(2, 32))
    random.Random(7).shuffle(seqs)
    out = await asyncio.gather(*(client.post("/decide", json=transfer(s)) for s in seqs))
    by_seq = {s: r.json() for s, r in zip(seqs, out)}
    assert peak == 1  # strictly one event at a time
    for seq in range(2, 22):  # the first 20 are approved, each leaving 1000 less
        assert by_seq[seq] == {"decision": "APPROVE", "balance_after": 20000 - 1000 * (seq - 1)}
    for seq in range(22, 32):  # then the money is gone: never one withdrawal too many
        assert by_seq[seq] == {"decision": "DECLINE", "balance_after": 0}
    assert store.get("S-1").balances["A-1"] == 0


# ------------------------------------------------------------------ gap timeout / stale

async def test_dropped_seq_is_given_up_after_gap_timeout_then_stale(client, order):
    await begin(client)  # gap_timeout_ms = 1500
    assert (await client.post("/decide", json=swap(2))).status_code == 200
    assert (await client.post("/decide", json=swap(3))).status_code == 200
    t0 = time.monotonic()
    out = await asyncio.gather(timed(client, swap(5), t0=t0), timed(client, swap(6), t0=t0))  # 4 never arrives
    for r, elapsed in out:
        assert (r.status_code, r.json()) == (200, ACK)
        assert 1.4 <= elapsed < 2.2  # ~1.5 s, nowhere near 8 s
    st = store.get("S-1")
    assert st.given_up == {4} and st.next_seq == 7
    assert [s for _, s in order] == [2, 3, 5, 6]
    late = await client.post("/decide", json=swap(4))  # the late copy of the dropped event
    assert (late.status_code, late.json()) == (409, {"error": "STALE_SEQ"})
    assert [e["seq"] for e in st.history] == [1, 2, 3, 5, 6]  # a given-up seq is not history


async def test_consecutive_missing_seqs_each_wait_their_own_gap(client):
    await begin(client, gap_ms=200)
    t0 = time.monotonic()
    r, elapsed = await timed(client, swap(5), t0=t0)  # 2, 3 and 4 missing
    assert r.status_code == 200
    assert 0.55 <= elapsed < 1.2  # 3 x 200 ms
    assert store.get("S-1").given_up == {2, 3, 4}


async def test_gap_clock_starts_when_the_gap_becomes_the_blocker(client):
    await begin(client, gap_ms=600)
    t0 = time.monotonic()
    a = asyncio.create_task(timed(client, swap(3), t0=t0))  # blocked by 2 from t=0
    b = asyncio.create_task(timed(client, swap(5), delay=0.4, t0=t0))  # blocked by 4
    (ra, ea), (rb, eb) = await a, await b
    assert ra.status_code == rb.status_code == 200
    assert 0.55 <= ea < 0.95  # 2 given up at ~0.6
    assert 1.15 <= eb < 1.6  # 4 became the blocker at ~0.6, so given up at ~1.2 (not 1.0)
    assert store.get("S-1").given_up == {2, 4}


async def test_total_wait_is_capped_below_the_http_timeout(client, monkeypatch):
    monkeypatch.setattr(sequencer, "MAX_WAIT_S", 0.5)
    await begin(client, gap_ms=3000)
    t0 = time.monotonic()
    r, elapsed = await timed(client, swap(6), t0=t0)  # 2,3,4,5 missing: 4 x 3 s would be 12 s
    assert r.status_code == 200
    assert 0.45 <= elapsed < 1.0
    assert store.get("S-1").given_up == {2, 3, 4, 5}


async def test_any_unprocessed_seq_below_next_is_stale(client):
    await begin(client, gap_ms=100)
    assert (await client.post("/decide", json=swap(4))).status_code == 200  # 2, 3 given up
    for seq in (2, 3):
        r = await client.post("/decide", json=swap(seq))
        assert (r.status_code, r.json()) == (409, {"error": "STALE_SEQ"})


async def test_gap_in_one_night_does_not_delay_another(client):
    await begin(client, sid="S-A", gap_ms=800)
    await begin(client, sid="S-B", gap_ms=800)
    t0 = time.monotonic()
    blocked = asyncio.create_task(timed(client, swap(3, "S-A"), t0=t0))  # S-A waits for its seq 2
    await asyncio.sleep(0.05)
    r, elapsed = await timed(client, swap(2, "S-B"), t0=time.monotonic())
    assert r.status_code == 200 and elapsed < 0.3
    rb, eb = await blocked
    assert rb.status_code == 200 and eb >= 0.75


# ------------------------------------------------------------------ duplicates, 400, 422

async def test_duplicate_of_a_waiting_request_shares_its_answer(client):
    await begin(client)
    first = asyncio.create_task(client.post("/decide", json=swap(3)))
    await asyncio.sleep(0.05)
    dup = asyncio.create_task(client.post("/decide", json=swap(3)))
    clash = await client.post("/decide", json={**swap(3), "customer": {**CUST, "id": "C-9"}})
    assert (clash.status_code, clash.json()) == (409, {"error": "PAYLOAD_MISMATCH"})
    await client.post("/decide", json=swap(2))
    r1, r2 = await first, await dup
    assert r1.json() == r2.json() == ACK
    assert [e["seq"] for e in store.get("S-1").history] == [1, 2, 3]  # processed once


async def test_duplicate_of_processed_seq_repeats_first_answer(client):
    await begin(client)
    await client.post("/decide", json=swap(2))
    again = await client.post("/decide", json=swap(2))
    assert (again.status_code, again.json()) == (200, ACK)
    mismatch = await client.post("/decide", json={**swap(2), "customer": {**CUST, "id": "C-9"}})
    assert (mismatch.status_code, mismatch.json()) == (409, {"error": "PAYLOAD_MISMATCH"})
    assert len(store.get("S-1").history) == 2


async def test_invalid_400_does_not_take_its_seq(client, order):
    await begin(client)
    bad = {**transfer(2), "amount": -1}
    assert (await client.post("/decide", json=bad)).status_code == 400
    st = store.get("S-1")
    assert st.next_seq == 2 and not st.pending and 2 not in st.responses
    assert order == []
    t = time.monotonic()
    assert (await client.post("/decide", json=swap(2))).status_code == 200  # 2 is still the expected seq
    assert time.monotonic() - t < 0.5


async def test_422_rules_update_takes_its_turn_and_old_rules_stay(client, monkeypatch):
    await begin(client)
    before = store.get("S-1").ruleset
    update = {"session_id": "S-1", "seq": 2, "type": "RULES_UPDATE", "ts": TS, "received_at": TS,
              "rules": {**RULES, "version": "R-2"}}

    async def boom(raw):
        raise compiler.CompilationError("no")
    monkeypatch.setattr(compiler, "compile_ruleset", boom)
    r = await client.post("/decide", json=update)
    assert (r.status_code, r.json()) == (422, {"error": "COMPILATION_FAILED"})
    st = store.get("S-1")
    assert st.next_seq == 3 and st.ruleset is before  # the seq was used, the previous ruleset stays
    monkeypatch.undo()
    t = time.monotonic()
    assert (await client.post("/decide", json=swap(3))).status_code == 200  # no waiting for 2
    assert time.monotonic() - t < 0.5
    dup = await client.post("/decide", json=update)  # a duplicate of the 422 gets the same 422
    assert (dup.status_code, dup.json()) == (422, {"error": "COMPILATION_FAILED"})
    assert st.ruleset is before


async def test_successful_rules_update_replaces_ruleset(client):
    await begin(client)
    update = {"session_id": "S-1", "seq": 2, "type": "RULES_UPDATE", "ts": TS, "received_at": TS,
              "rules": {**RULES, "version": "R-2"}}
    assert (await client.post("/decide", json=update)).status_code == 200
    assert store.get("S-1").ruleset.version == "R-2"


async def test_processing_exception_does_not_wedge_the_night(client, monkeypatch):
    real = pipeline.process_event

    async def flaky(state, event):
        if event["seq"] == 3:
            raise RuntimeError("bug")
        return await real(state, event)
    monkeypatch.setattr(pipeline, "process_event", flaky)
    await begin(client)
    assert (await client.post("/decide", json=swap(2))).status_code == 200
    assert (await client.post("/decide", json=swap(3))).status_code == 500
    assert (await client.post("/decide", json=swap(4))).status_code == 200
    assert store.get("S-1").next_seq == 5


async def test_session_end_waits_for_its_turn(client, order):
    await begin(client)
    end = {"session_id": "S-1", "seq": 4, "type": "SESSION_END", "ts": TS, "received_at": TS}
    t_end = asyncio.create_task(client.post("/decide", json=end))
    await asyncio.sleep(0.05)
    t3 = asyncio.create_task(client.post("/decide", json=swap(3)))
    await asyncio.sleep(0.05)
    await client.post("/decide", json=swap(2))
    assert (await t3).json() == (await t_end).json() == ACK
    assert [s for _, s in order] == [2, 3, 4]
