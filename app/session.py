"""Session registry.

Minimal for now: it only records which sessions have had a valid SESSION_START and their
accounts, so validation can answer UNKNOWN_SESSION / UNKNOWN_ACCOUNT. SessionState (history,
ledger, ruleset, sequencer) will grow here in later phases.
"""
from __future__ import annotations

from typing import Any


class SessionState:
    def __init__(self, session_id: str, config: dict[str, Any]) -> None:
        self.session_id = session_id
        self.config = config
        self.accounts: frozenset[str] = frozenset(a["account_id"] for a in config["accounts"])


class SessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}

    def get(self, session_id: str) -> SessionState | None:
        return self._sessions.get(session_id)

    def start(self, session_id: str, config: dict[str, Any]) -> SessionState:
        """Register a session from a valid SESSION_START. A repeated start keeps the first."""
        state = self._sessions.get(session_id)
        if state is None:
            state = self._sessions[session_id] = SessionState(session_id, config)
        return state

    def clear(self) -> None:
        self._sessions.clear()


store = SessionStore()
