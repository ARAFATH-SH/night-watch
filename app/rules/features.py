"""Features and built-in facts (RL 1.5, 1.6).

Only the built-in fact counterparty.confirmed_fraud exists so far; the rest arrives with the feature phase.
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
