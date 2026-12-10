"""Rule evaluation.

STUB: no rule is evaluated yet; every event gets the ruleset's default (RL 1.2).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.session import SessionState


@dataclass
class RuleOutcome:
    decision: str  # APPROVE | HOLD | DECLINE
    reason_codes: list[str]  # from the matched rules (in order), or the default's reason
    matched_rules: list[str] = field(default_factory=list)  # rule ids in evaluation order
    freeze: bool = False  # a matched DECLINE rule has "freeze": true
    facts: dict[str, Any] = field(default_factory=dict)  # features / built-ins read by enabled rules


def evaluate(state: SessionState, event: dict[str, Any]) -> RuleOutcome:
    rs = state.ruleset
    return RuleOutcome(decision=rs.default_decision, reason_codes=[rs.default_reason])
