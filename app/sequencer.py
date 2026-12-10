"""Ordering and gap timeout (PS section 6).

Events of one night are PROCESSED strictly in seq order, one at a time, however they arrive.
A request for seq k waits (asyncio, never blocking the loop) until every earlier seq has been
processed or given up, then is processed and answered in its own HTTP response.

Duplicates and stale seqs (decided order of checks for a seq that has been seen before):
  1. stored seq, same payload      -> the stored response, byte for byte (never re-evaluated)
  2. stored seq, different payload -> 409 PAYLOAD_MISMATCH (even if the seq is below next_seq)
  3. waiting seq, same payload     -> awaits the very same result (processed once)
  4. waiting seq, different payload-> 409 PAYLOAD_MISMATCH
  5. given-up seq, or any seq below next_seq with nothing stored -> 409 STALE_SEQ
A given-up seq has no stored payload to compare with, so whatever arrives for it is STALE_SEQ.
Errors (400/409) are never stored, so they can never be replayed as an "original" answer.

Gap timeout: when the next expected seq has not arrived while a later one is waiting, the gap is
given up `gap_timeout_ms` after it became the blocker. Several consecutive missing seqs are given
up one after the other, but no request ever waits longer than MAX_WAIT_S, so the 8 s HTTP timeout
is always respected: when that budget runs out, every missing seq below the impatient request is
given up at once.

All of the above is per session; nothing here is shared between nights.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from app import pipeline
from app.rules import compiler
from app.session import PayloadMismatch, SessionState, SessionStore, encode, payload_hash

log = logging.getLogger("night_watch.sequencer")

MAX_WAIT_S = 6.0  # a request is never held longer than this (HTTP timeout is 8 s)
_EPS = 0.005  # timers may fire a hair early

Result = tuple[int, bytes]  # (HTTP status, exact JSON bytes to send)


def _err(status: int, code: str) -> Result:
    return status, encode({"error": code})
_tasks: set[asyncio.Task[None]] = set()  # strong refs to timer tasks


@dataclass
class Pending:
    seq: int
    event: dict[str, Any]
    hash: str
    future: asyncio.Future[Result]
    deadline: float  # monotonic time after which the budget forces its missing predecessors to be given up


# --------------------------------------------------------------------------- entry point

async def handle_event(st: SessionStore, event: dict[str, Any]) -> Result:
    """Handle one validated event; returns (http status, body)."""
    sid = event["session_id"]
    if event["type"] == "SESSION_START" and st.get(sid) is None:
        return await _start(st, event)
    state = st.get(sid)
    assert state is not None  # validation guarantees the session exists
    return await submit(st, state, event)


async def _start(st: SessionStore, event: dict[str, Any]) -> Result:
    # Compile first (counts toward the 8 s limit); the session is created with no await between check and insert.
    ok = True
    try:
        ruleset = await compiler.compile_ruleset(event["config"]["rules"])
    except compiler.CompilationError as e:
        log.warning("SESSION_START compile failed: session=%s: %s", event["session_id"], e)
        ruleset, ok = None, False
    if st.get(event["session_id"]) is not None:  # a duplicate START won the race: answer it as a duplicate
        return await submit(st, st.get(event["session_id"]), event)
    state = st.create(event, ruleset)
    async with st.lock(event["session_id"]):
        status, body = (200, dict(pipeline.ACK)) if ok else (422, {"error": "COMPILATION_FAILED"})
        raw = state.store_response(event, status, body)
        state.record(event)
        state.next_seq = event["seq"] + 1
        state.touch()
    return status, raw


async def submit(st: SessionStore, state: SessionState, event: dict[str, Any]) -> Result:
    seq = event["seq"]
    state.touch()
    # Everything up to the first await is atomic (single event loop).
    try:
        stored = state.lookup(seq, event)
    except PayloadMismatch:
        return _err(409, "PAYLOAD_MISMATCH")
    if stored is not None:  # a duplicate: exactly the first answer, even a 422
        return stored.status, stored.raw

    waiting = state.pending.get(seq)
    if waiting is not None:  # duplicate of a request still waiting for its turn
        if waiting.hash != payload_hash(event):
            return _err(409, "PAYLOAD_MISMATCH")
        return await asyncio.shield(waiting.future)

    if seq in state.given_up or seq < state.next_seq:  # the night moved past it without it
        return _err(409, "STALE_SEQ")

    fut: asyncio.Future[Result] = asyncio.get_running_loop().create_future()
    state.pending[seq] = Pending(seq, event, payload_hash(event), fut, time.monotonic() + MAX_WAIT_S)
    await _drain(st, state)
    return await asyncio.shield(fut)  # shield: a disconnecting client must not cancel the shared future


# --------------------------------------------------------------------------- the drain

async def _drain(st: SessionStore, state: SessionState) -> None:
    """Process every ready seq in order, giving up skipped ones, then (re)arm the gap timer."""
    async with st.lock(state.session_id):
        while True:
            seq = state.next_seq
            p = state.pending.pop(seq, None)
            if p is not None:
                await _process(state, p)
            elif seq < state.skip_upto:
                state.given_up.add(seq)
                state.next_seq = seq + 1
            else:
                break
        _arm_timer(st, state)


async def _process(state: SessionState, p: Pending) -> None:
    try:
        status, body = await pipeline.process_event(state, p.event)
    except Exception:  # never wedge a night on a bug: answer 500 and move on
        log.exception("processing failed: session=%s seq=%s", state.session_id, p.seq)
        status, body = 500, {"error": "INTERNAL_ERROR"}
    raw = state.store_response(p.event, status, body)  # a 422 stores too: it takes its seq's turn
    state.record(p.event)
    state.next_seq = p.seq + 1
    state.touch()
    if not p.future.done():
        p.future.set_result((status, raw))


# --------------------------------------------------------------------------- gap timer

def _arm_timer(st: SessionStore, state: SessionState) -> None:
    """Called with the lock held, after a drain: next_seq is missing if anything is still pending."""
    if state.timer is not None:
        state.timer.cancel()
        state.timer = None
    if not state.pending:
        return
    now = time.monotonic()
    if state.gap_seq != state.next_seq:  # a new gap just became the blocker: its clock starts now
        state.gap_seq, state.gap_started = state.next_seq, now
    due = min(state.gap_started + state.config.gap_timeout_ms / 1000,
              min(p.deadline for p in state.pending.values()))
    state.timer = asyncio.get_running_loop().call_later(max(0.0, due - now), _fire, st, state)


def _fire(st: SessionStore, state: SessionState) -> None:
    state.timer = None
    task = asyncio.get_running_loop().create_task(_expire(st, state))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _expire(st: SessionStore, state: SessionState) -> None:
    if state.pending and state.next_seq not in state.pending:
        now = time.monotonic()
        eldest = min(state.pending.values(), key=lambda p: p.deadline)
        if now >= eldest.deadline - _EPS:  # out of patience: give up every missing seq below it
            state.skip_upto = max(state.skip_upto, eldest.seq)
        elif now >= state.gap_started + state.config.gap_timeout_ms / 1000 - _EPS:
            state.skip_upto = max(state.skip_upto, state.next_seq + 1)  # give up the blocking seq only
    await _drain(st, state)
