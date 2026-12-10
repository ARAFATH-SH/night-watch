"""Per-night state (SessionState) and the registry of nights (SessionStore).

Nothing is shared between sessions. Each session has its own asyncio.Lock; there is no global
lock for event processing. Everything is deterministic: the only wall-clock use is idle eviction,
which never influences a decision.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any

from app.rules import compiler
from app.rules.model import CompiledRuleset

IDLE_EVICTION_SECONDS = 30 * 60

ACK: dict[str, Any] = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def payload_hash(event: dict[str, Any]) -> str:
    """Hash of the canonical payload. received_at is excluded: it is network noise that no rule uses,
    and a redelivery must still count as the same event."""
    body = {k: v for k, v in event.items() if k != "received_at"}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SessionConfig:
    night_start: str
    night_end: str
    hold_capacity_per_hour: int
    gap_timeout_ms: int
    accounts: tuple[dict[str, Any], ...]  # opening: {account_id, customer_id, balance}
    rules: dict[str, Any]  # the English ruleset as received

    @classmethod
    def from_event(cls, config: dict[str, Any]) -> SessionConfig:
        return cls(
            night_start=config["night_start"], night_end=config["night_end"],
            hold_capacity_per_hour=config["hold_capacity_per_hour"],
            gap_timeout_ms=config["gap_timeout_ms"],
            accounts=tuple(dict(a) for a in config["accounts"]), rules=config["rules"],
        )


@dataclass
class Hold:
    """A reserved amount awaiting an analyst verdict."""
    seq: int
    account_id: str
    amount: int
    credit_account_id: str | None  # receiving A- account of a held INTERNAL transfer


@dataclass(frozen=True)
class StoredResponse:
    payload_hash: str
    status: int
    body: dict[str, Any]


@dataclass
class SessionState:
    session_id: str
    config: SessionConfig
    ruleset: CompiledRuleset
    balances: dict[str, int]  # available balance by account_id
    open_holds: dict[int, Hold] = field(default_factory=dict)  # by seq of the held event
    frozen: set[str] = field(default_factory=set)
    fraud_payees: set[str] = field(default_factory=set)  # counterparty.account_id confirmed by analysts
    holds_used: dict[str, int] = field(default_factory=dict)  # Dhaka hour key "YYYY-MM-DDTHH" -> final HOLDs
    history: list[dict[str, Any]] = field(default_factory=list)  # processed events, in seq order
    responses: dict[int, StoredResponse] = field(default_factory=dict)  # by seq
    next_seq: int = 1
    given_up: set[int] = field(default_factory=set)
    last_active: float = field(default_factory=time.monotonic)

    @property
    def accounts(self) -> frozenset[str]:
        return frozenset(a["account_id"] for a in self.config.accounts)

    def touch(self) -> None:
        self.last_active = time.monotonic()

    def lookup(self, seq: int, event: dict[str, Any]) -> StoredResponse | None:
        """Stored response if this seq was already answered. Raises PayloadMismatch on a different payload."""
        stored = self.responses.get(seq)
        if stored is None:
            return None
        if stored.payload_hash != payload_hash(event):
            raise PayloadMismatch
        return stored

    def store_response(self, event: dict[str, Any], status: int, body: dict[str, Any]) -> None:
        self.responses[event["seq"]] = StoredResponse(payload_hash(event), status, body)

    def record(self, event: dict[str, Any]) -> None:
        """Append a processed (valid, non-duplicate) event to the history."""
        self.history.append(event)


class PayloadMismatch(Exception):
    """A seq we already have arrived with a different payload (409 PAYLOAD_MISMATCH)."""


class SessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def get(self, session_id: str) -> SessionState | None:
        return self._sessions.get(session_id)

    def lock(self, session_id: str) -> asyncio.Lock:
        """The session's own lock: serialises its events, never blocks other sessions."""
        return self._locks[session_id]

    def create(self, event: dict[str, Any]) -> tuple[SessionState, bool]:
        """Create the session from a valid SESSION_START. Returns (state, compiled_ok).

        On a compile failure the night still exists, with its config and accounts but no rules (RL 1.8).
        Synchronous on purpose: no await between the existence check and the insert.
        """
        sid = event["session_id"]
        self.evict_idle()
        cfg = SessionConfig.from_event(event["config"])
        try:
            ruleset, ok = compiler.compile_ruleset(cfg.rules), True
        except compiler.CompilationError:
            ruleset, ok = compiler.default_only(cfg.rules), False
        state = SessionState(
            session_id=sid, config=cfg, ruleset=ruleset,
            balances={a["account_id"]: a["balance"] for a in cfg.accounts},
        )
        self._sessions[sid] = state
        self._locks[sid] = asyncio.Lock()
        return state, ok

    def evict_idle(self, max_idle: float = IDLE_EVICTION_SECONDS, now: float | None = None) -> list[str]:
        """Drop sessions idle for more than max_idle seconds (never one whose lock is held)."""
        now = time.monotonic() if now is None else now
        gone = [sid for sid, s in self._sessions.items()
                if now - s.last_active > max_idle and not self._locks[sid].locked()]
        for sid in gone:
            del self._sessions[sid]
            del self._locks[sid]
        return gone

    def clear(self) -> None:
        self._sessions.clear()
        self._locks.clear()


store = SessionStore()


# ------------------------------------------------------------------ event handling (session events)

Result = tuple[int, dict[str, Any]]


async def handle_event(st: SessionStore, event: dict[str, Any]) -> Result:
    """Handle one validated event; returns (http status, body).

    Only SESSION_START and SESSION_END are processed so far; every other type still gets the stub
    ACK and is not stored (the sequencer and pipeline arrive in later phases).
    """
    sid, seq, etype = event["session_id"], event["seq"], event["type"]

    if etype == "SESSION_START" and st.get(sid) is None:
        state, ok = st.create(event)  # no await: atomic with the check above
        async with st.lock(sid):
            status, body = (200, dict(ACK)) if ok else (422, {"error": "COMPILATION_FAILED"})
            state.store_response(event, status, body)
            state.record(event)
            state.next_seq = seq + 1
            state.touch()
        return status, body

    state = st.get(sid)
    assert state is not None  # validation guarantees the session exists
    async with st.lock(sid):
        state.touch()
        try:
            stored = state.lookup(seq, event)
        except PayloadMismatch:
            return 409, {"error": "PAYLOAD_MISMATCH"}
        if stored is not None:  # duplicate: exactly the first answer, even a 422
            return stored.status, stored.body
        if etype == "SESSION_END":
            body = dict(ACK)
            state.store_response(event, 200, body)
            state.record(event)
            return 200, body
        return 200, dict(ACK)  # stub until the sequencer/pipeline exist
