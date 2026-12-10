"""Response builder and explanation (PS section 8). Bodies are plain dicts with a fixed key order."""
from __future__ import annotations

import json
from typing import Any


def ack() -> dict[str, Any]:
    return {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def money_response(decision: str, reason_codes: list[str], matched_rules: list[str],
                   actions: list[dict[str, str]], balance_after: int, explanation: str,
                   facts: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "decision": decision, "reason_codes": list(reason_codes), "matched_rules": list(matched_rules),
        "actions": list(actions), "balance_after": balance_after,
    }
    if facts is not None:  # only responses that reached the rule engine carry facts
        body["facts"] = facts
    body["explanation"] = explanation
    return body


def _facts_text(facts: dict[str, Any]) -> str:
    return ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in facts.items())


def explain_credit(account_id: str, amount: int) -> str:
    return f"APPROVE: money coming in, {amount} Taka credited to {account_id}; no rules apply."


def explain_frozen(account_id: str) -> str:
    return f"DECLINE (ACCOUNT_FROZEN): account {account_id} is frozen, so money cannot go out."


def explain_funds(balance: int, amount: int) -> str:
    return f"DECLINE (INSUFFICIENT_FUNDS): available balance {balance} is lower than the amount {amount}."


def explain_rules(decision: str, reason_codes: list[str], matched: list[str], facts: dict[str, Any],
                  default_version: str, capacity_exceeded: bool, froze: str | None) -> str:
    codes = ", ".join(reason_codes)
    if capacity_exceeded:
        text = f"APPROVE ({codes}): the rules said HOLD but this hour's analyst capacity was used up"
        text += f"; matched {', '.join(matched)}" if matched else ""
    elif matched:
        text = f"{decision} by {', '.join(matched)} ({codes})"
    else:
        text = f"{decision} ({codes}): no rule matched, so ruleset {default_version}'s default applies"
    if froze:
        text += f"; account {froze} frozen"
    text += f"; facts: {_facts_text(facts)}." if facts else "."
    return text
