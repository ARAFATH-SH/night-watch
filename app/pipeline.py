"""The decision pipeline (PS section 10.2).

The sequencer calls process_event(state, event) strictly in seq order, one event at a time per
session, so this code may freely mutate `state`. Returns (http status, body).

Money events (valid, new) go through, in order; the first step that answers ends it, except that
steps 5-7 always follow step 4:
  1 money in   2 frozen   3 funds   4 rule engine   5 hold capacity   6 freeze   7 apply and store
(Step 7's "store" is done by the sequencer, which keeps the response under its seq.)
Non-money events skip the pipeline and answer the plain ACK; they are still recorded in history
by the sequencer, because features read them.
"""
from __future__ import annotations

from typing import Any

from app import ledger, responses
from app.rules import compiler, engine
from app.session import SessionState

ACK: dict[str, Any] = responses.ack()


async def process_event(state: SessionState, event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    etype = event["type"]
    if etype in ledger.MONEY_EVENTS:
        return 200, process_money(state, event)
    if etype == "RULES_UPDATE":
        try:
            state.ruleset = compiler.compile_ruleset(event["rules"])
        except compiler.CompilationError:
            return 422, {"error": "COMPILATION_FAILED"}  # takes its seq's turn; the old ruleset stays (RL 1.8)
    return 200, responses.ack()  # ANALYST_VERDICT effects come with the verdict phase


def process_money(state: SessionState, event: dict[str, Any]) -> dict[str, Any]:
    etype, seq, ts = event["type"], event["seq"], event["ts"]
    account, amount = event["account_id"], event["amount"]

    # 1. Money coming in: credited even into a frozen account; no rules.
    if etype in ledger.MONEY_IN:
        ledger.credit(state, account, amount)
        return responses.money_response("APPROVE", ["NONE"], [], [], ledger.available(state, account),
                                        responses.explain_credit(account, amount))

    # 2. Frozen account.
    if ledger.is_frozen(state, account):
        return responses.money_response("DECLINE", ["ACCOUNT_FROZEN"], [], [], ledger.available(state, account),
                                        responses.explain_frozen(account))

    # 3. Funds: available balance (after approved debits and open holds) must cover the amount.
    balance = ledger.available(state, account)
    if balance < amount:
        return responses.money_response("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], balance,
                                        responses.explain_funds(balance, amount))

    # 4. Rule engine.
    outcome = engine.evaluate(state, event)
    decision, reason_codes = outcome.decision, list(outcome.reason_codes)

    # 5. Hold capacity: a HOLD with this (Dhaka) hour's capacity used up becomes APPROVE.
    capacity_exceeded = False
    if decision == "HOLD" and ledger.hold_capacity_left(state, ts) <= 0:
        decision, reason_codes, capacity_exceeded = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"], True

    # 6. Freeze: a final DECLINE with a matched freeze rule freezes the account.
    actions: list[dict[str, str]] = []
    if decision == "DECLINE" and outcome.freeze:
        actions = [{"type": "FREEZE", "account_id": account}]
        ledger.freeze(state, account)

    # 7. Apply the money effect and answer (the sequencer stores the response under its seq).
    payee = None
    if etype == "TRANSFER" and event["rail"] == "INTERNAL":
        payee = event["counterparty"]["account_id"]
    if decision == "APPROVE":
        ledger.debit(state, account, amount)
        if payee is not None:
            ledger.credit(state, payee, amount)  # approved INTERNAL transfer: receiver credited immediately
    elif decision == "HOLD":
        ledger.reserve(state, seq, account, amount, credit_account_id=payee)  # credited only on a LEGIT verdict
        ledger.use_hold_capacity(state, ts)  # only final HOLDs use capacity

    explanation = responses.explain_rules(decision, reason_codes, outcome.matched_rules, outcome.facts,
                                          state.ruleset.version, capacity_exceeded,
                                          account if actions else None)
    return responses.money_response(decision, reason_codes, outcome.matched_rules, actions,
                                    ledger.available(state, account), explanation, outcome.facts)
