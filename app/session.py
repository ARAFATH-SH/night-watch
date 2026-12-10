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


def payload_hash(event: dict[str, Any]) -> str:
    """sha256 of the canonical event JSON (sort_keys, compact separators). received_at is excluded: it is network noise that no rule uses,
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


def encode(body: dict[str, Any]) -> bytes:
    """The one serialisation of a response body: what we store is what we send, every time."""
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


@dataclass(frozen=True)
class StoredResponse:
    """An answer given once, kept as the exact bytes sent. A duplicate gets `raw` back untouched,
    so later changes to rules, balances or freezes (or to any dict) can never alter it."""
    payload_hash: str
    status: int
    raw: bytes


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
    events: dict[int, dict[str, Any]] = field(default_factory=dict)  # the same events by seq
    responses: dict[int, StoredResponse] = field(default_factory=dict)  # by seq
    next_seq: int = 1
    given_up: set[int] = field(default_factory=set)
    last_active: float = field(default_factory=time.monotonic)
    # sequencer state (see app/sequencer.py)
    pending: dict[int, Any] = field(default_factory=dict)  # seq -> Pending, waiting for its turn
    skip_upto: int = 0  # missing seqs below this are given up as the drain reaches them
    gap_seq: int = 0  # the missing seq that currently blocks the night ...
    gap_started: float = 0.0  # ... and when it became the blocker (monotonic)
    timer: Any = None  # asyncio.TimerHandle for the earliest give-up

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

    def store_response(self, event: dict[str, Any], status: int, body: dict[str, Any]) -> bytes:
        """Serialise and keep the answer under its seq; returns the bytes to send."""
        raw = encode(body)
        self.responses[event["seq"]] = StoredResponse(payload_hash(event), status, raw)
        return raw

    def record(self, event: dict[str, Any]) -> None:
        """Append a processed (valid, non-duplicate) event to the history."""
        self.history.append(event)
        self.events[event["seq"]] = event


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
                if now - s.last_active > max_idle and not s.pending and not self._locks[sid].locked()]
        for sid in gone:
            del self._sessions[sid]
            del self._locks[sid]
        return gone

    def clear(self) -> None:
        for s in self._sessions.values():
            if s.timer is not None:
                s.timer.cancel()
        self._sessions.clear()
        self._locks.clear()


store = SessionStore()
