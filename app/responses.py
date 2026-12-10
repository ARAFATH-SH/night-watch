"""Response builder and explanation (PS section 8). Bodies are plain dicts with a fixed key order."""
from __future__ import annotations

import json
from typing import Any


def ack() -> dict[str, Any]:
    return {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def money_response(decision: str, reason_codes: list[str], matched_rules: list[str],
                   actions: list[dict[str, str]], balance_after: int, explanation: str,
                   facts: dict[str, Any] | None = None) -> dict[str, Any]:
    """Money events. `facts` is {} for responses that never reached the rule engine (steps 1-3)."""
    return {
        "decision": decision, "reason_codes": list(reason_codes), "matched_rules": list(matched_rules),
        "actions": list(actions), "balance_after": int(balance_after),
        "facts": dict(facts) if facts else {}, "explanation": explanation,
    }


def _facts_text(facts: dict[str, Any]) -> str:
    return ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in facts.items())


def explain_credit(account_id: str, amount: int) -> str:
    return f"APPROVE: money coming in, {amount} credited to {account_id}."


def explain_frozen(account_id: str) -> str:
    return f"DECLINE: ACCOUNT_FROZEN (account {account_id} is frozen)."


def explain_funds(balance: int, amount: int) -> str:
    return f"DECLINE: INSUFFICIENT_FUNDS (available {balance} < amount {amount})."


def explain_rules(decision: str, reason_codes: list[str], matched: list[str], facts: dict[str, Any],
                  default_version: str, capacity_exceeded: bool, froze: str | None) -> str:
    """Night 0 format: "HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: f.a=15, counterparty.is_new=true."""
    codes = ", ".join(reason_codes)
    if capacity_exceeded:
        by = f" by {', '.join(matched)}" if matched else ""
        text = f"APPROVE: HOLD_CAPACITY_EXCEEDED (the rules said HOLD{by}, but this hour's analyst capacity is used up)"
    elif matched:
        text = f"{decision} by {', '.join(matched)} ({codes})"
    else:
        text = f"{decision} by default ({codes})"
    if froze:
        text += f"; account {froze} frozen"
    return text + (f"; facts: {_facts_text(facts)}." if facts else ".")
