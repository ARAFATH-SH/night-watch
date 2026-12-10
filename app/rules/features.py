"""Features and built-in facts (RL 1.5, 1.6).

Only the built-in fact counterparty.confirmed_fraud exists so far; the rest arrives with the feature phase
(every other keyword resolves to missing for now).
"""
from __future__ import annotations

from typing import Any

from app import ledger
from app.session import SessionState


def confirmed_fraud(state: SessionState, event: dict[str, Any]) -> bool | None:
    """counterparty.confirmed_fraud: TRANSFER only (None = missing on every other event)."""
    if event["type"] != "TRANSFER":
        return None
    return ledger.is_confirmed_fraud(state, event["counterparty"]["account_id"])


class StateContext:
    """Facts of one event for the rule engine: resolve(keyword) -> value, None when missing."""

    def __init__(self, state: SessionState, event: dict[str, Any]) -> None:
        self.state, self.event = state, event

    def resolve(self, keyword: str) -> Any:
        if keyword == "counterparty.confirmed_fraud":
            return confirmed_fraud(self.state, self.event)
        return None  # TODO: the other built-ins and the features
