"""Balances, holds and freezes of one night (PS section 10.1, 10.3, 10.5).

`state.balances[account]` IS the available balance: opening + credits - approved debits - open
hold reservations. Integers only. These functions mutate SessionState and are only ever called
from the pipeline, which the sequencer runs one event at a time per session, so they need no locking.
"""
from __future__ import annotations

from app.session import Hold, SessionState

MONEY_IN = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})
MONEY_OUT = frozenset({"TRANSFER", "CARD_TXN", "BILL_PAY", "MFS_CASHOUT"})
MONEY_EVENTS = MONEY_IN | MONEY_OUT


def available(state: SessionState, account_id: str) -> int:
    return state.balances[account_id]


def credit(state: SessionState, account_id: str, amount: int) -> None:
    state.balances[account_id] += amount


def debit(state: SessionState, account_id: str, amount: int) -> None:
    """A final debit (APPROVE). The pipeline has already checked funds."""
    state.balances[account_id] -= amount


# ---------------------------------------------------------------- holds

def reserve(state: SessionState, seq: int, account_id: str, amount: int,
            credit_account_id: str | None = None) -> Hold:
    """HOLD: set the amount aside (lowers the available balance) until an analyst decides."""
    state.balances[account_id] -= amount
    hold = state.open_holds[seq] = Hold(seq, account_id, amount, credit_account_id)
    return hold


def release(state: SessionState, seq: int) -> Hold | None:
    """FRAUD verdict: the reserved amount goes back to the sender. None if there is no open hold."""
    hold = state.open_holds.pop(seq, None)
    if hold is not None:
        state.balances[hold.account_id] += hold.amount
    return hold


def capture(state: SessionState, seq: int) -> Hold | None:
    """LEGIT verdict: the reservation becomes a final debit; a held INTERNAL transfer credits its payee now."""
    hold = state.open_holds.pop(seq, None)
    if hold is not None and hold.credit_account_id is not None:
        state.balances[hold.credit_account_id] += hold.amount
    return hold


# ---------------------------------------------------------------- hold capacity (Dhaka hours)

def hour_key(ts: str) -> str:
    """The Dhaka-clock hour of an event: ts is always YYYY-MM-DDTHH:MM:SS+06:00 (validated), i.e. already Dhaka time."""
    return ts[:13]


def hold_capacity_left(state: SessionState, ts: str) -> int:
    return state.config.hold_capacity_per_hour - state.holds_used.get(hour_key(ts), 0)


def use_hold_capacity(state: SessionState, ts: str) -> None:
    key = hour_key(ts)
    state.holds_used[key] = state.holds_used.get(key, 0) + 1


# ---------------------------------------------------------------- freezes

def is_frozen(state: SessionState, account_id: str) -> bool:
    return account_id in state.frozen


def freeze(state: SessionState, account_id: str) -> None:
    state.frozen.add(account_id)  # for the rest of the night; there is no unfreeze


# ---------------------------------------------------------------- confirmed fraudster payees (PS 10.4)

def confirm_fraud_payee(state: SessionState, payee_account_id: str) -> None:
    """Analysts said FRAUD on a transfer to this payee: it is a fraudster from now on. Idempotent."""
    state.fraud_payees.add(payee_account_id)


def is_confirmed_fraud(state: SessionState, payee_account_id: str) -> bool:
    return payee_account_id in state.fraud_payees
