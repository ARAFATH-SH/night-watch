"""The decision pipeline (PS 10.2).

STUB: every event is just acknowledged. The sequencer calls process_event(state, event) strictly
in seq order, one event at a time per session, so this function may freely mutate `state`.
It may be sync or async and returns (http status, body).
"""
from __future__ import annotations

from typing import Any

from app.rules import compiler
from app.session import SessionState

ACK: dict[str, Any] = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


async def process_event(state: SessionState, event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if event["type"] == "RULES_UPDATE":
        try:
            state.ruleset = compiler.compile_ruleset(event["rules"])
        except compiler.CompilationError:
            return 422, {"error": "COMPILATION_FAILED"}  # takes its seq's turn; the old ruleset stays (RL 1.8)
    return 200, dict(ACK)
