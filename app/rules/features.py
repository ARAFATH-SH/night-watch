"""Fact resolution: event fields, built-in facts and features (RL 1.5, 1.6, 2).

get_fact(name, event, history, state) -> value, or MISSING. `history` is every valid, non-duplicate event already
processed tonight, in seq order (the current event is NOT in it), whatever decision it got.

Features are one generic engine plus one FeatureSpec per keyword, copied from the keyword table (RL 2).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from typing import Any, Callable, Iterable

from app import ledger
from app.rules import keywords
from app.session import SessionState


class _Missing:
    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


MISSING = _Missing()

OUT = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})


# ---------------------------------------------------------------- small helpers

@lru_cache(maxsize=65536)
def epoch(ts: str) -> int:
    """Seconds since the epoch of a YYYY-MM-DDTHH:MM:SS+06:00 timestamp (whole seconds)."""
    return int(datetime.fromisoformat(ts).timestamp())


def path_get(event: dict[str, Any], path: str) -> Any:
    """Value at a dotted path, MISSING if absent or null. Arrays are not addressable."""
    node: Any = event
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return MISSING
        node = node[part]
    return MISSING if node is None else node


def _tag(v: Any) -> tuple[str, Any]:
    """Distinct-count identity: values of different types are different (True is not 1)."""
    return (type(v).__name__, v)


# ---------------------------------------------------------------- feature specs

@dataclass(frozen=True)
class FeatureSpec:
    types: frozenset[str]               # event types counted
    key: str                            # field shared with the current event (dotted path)
    agg: str                            # count | distinct | sum | max | latest | mins_since
    window: int | None = None           # minutes; None = no window (latest / mins_since)
    current: bool = False               # does the current event count if it qualifies
    field: str | None = None            # distinct / latest: the field; sum / max: amount
    where: Callable[[dict[str, Any]], bool] | None = None
    empty: Any = 0                      # value when nothing counts (MISSING for max / latest / mins_since)


def _spec(types: Iterable[str], key: str, agg: str, window: int | None = None, current: bool = False,
          field: str | None = None, where: Callable[[dict[str, Any]], bool] | None = None) -> FeatureSpec:
    empty = 0 if agg in ("count", "distinct", "sum") else MISSING
    if agg in ("sum", "max"):
        field = "amount"
    return FeatureSpec(frozenset(types), key, agg, window, current, field, where, empty)


def _failed(e: dict[str, Any]) -> bool:
    return e.get("success") is False


def _succeeded(e: dict[str, Any]) -> bool:
    return e.get("success") is True


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _build_specs() -> dict[str, FeatureSpec]:
    s: dict[str, FeatureSpec] = {}
    s["agents_90m"] = _spec(["MFS_CASHOUT"], "account_id", "distinct", 90, True, "agent_id")
    s["bills_20m"] = _spec(["BILL_PAY"], "account_id", "count", 20)
    for name, w in (("card_30m", 30), ("card_cnt_5m", 5), ("card_count_10m", 10), ("card_txn_15m", 15)):
        s[name] = _spec(["CARD_TXN"], "card_id", "count", w)
    s["card_max_120m"] = _spec(["CARD_TXN"], "card_id", "max", 120, True)
    s["card_max_30m"] = _spec(["CARD_TXN"], "card_id", "max", 30)
    s["cash_count_60m"] = _spec(["MFS_CASHOUT"], "customer.id", "count", 60)
    s["cash_max_45m"] = _spec(["MFS_CASHOUT"], "account_id", "max", 45)
    s["cashouts_10m"] = _spec(["MFS_CASHOUT"], "account_id", "count", 10)
    s["cp_senders_30m"] = _spec(["TRANSFER"], "counterparty.account_id", "distinct", 30, True, "account_id")
    s["cust_amt_60m"] = _spec(["TRANSFER", "LOGIN"], "customer.id", "sum", 60)
    s["dev_big_60m"] = _spec(["TRANSFER", "MFS_CASHOUT"], "device_id", "count", 60,
                             where=lambda e: _is_int(e.get("amount")) and e["amount"] >= 10000)
    s["dev_fail_30m"] = _spec(["LOGIN"], "device_id", "count", 30, where=_failed)
    s["dev_people_60m"] = _spec(["LOGIN", "TRANSFER"], "device_id", "distinct", 60, field="customer.id")
    s["devices_60m"] = _spec(["LOGIN"], "customer.id", "distinct", 60, field="device_id")
    s["failed_25m"] = _spec(["LOGIN"], "customer.id", "count", 25, where=_failed)
    for w in (20, 30, 45, 60):
        s[f"failed_logins_{w}m"] = _spec(["LOGIN"], "customer.id", "count", w, where=_failed)
    s["last_memo"] = _spec(["TRANSFER"], "account_id", "latest", field="memo")
    s["last_out_memo"] = _spec(["TRANSFER", "MFS_CASHOUT"], "account_id", "latest", field="memo")
    s["last_reset_method"] = _spec(["PASSWORD_RESET"], "customer.id", "latest", field="method")
    s["mins_since_device_change"] = _spec(["DEVICE_CHANGE"], "customer.id", "mins_since")
    s["mins_since_fail"] = _spec(["LOGIN"], "customer.id", "mins_since", where=_failed)
    s["mins_since_login"] = _spec(["LOGIN"], "customer.id", "mins_since", where=_succeeded)
    s["mins_since_out"] = _spec(OUT, "account_id", "mins_since")
    s["mins_since_reset"] = _spec(["PASSWORD_RESET"], "customer.id", "mins_since")
    s["mins_since_sim_swap"] = _spec(["SIM_SWAP"], "customer.id", "mins_since")
    s["new_device"] = _spec(["DEVICE_CHANGE"], "customer.id", "latest", field="new_device_id")
    s["out_cnt_60m"] = _spec(OUT, "account_id", "count", 60)
    for w in (10, 15, 20, 25, 30):
        s[f"out_count_{w}m"] = _spec(OUT, "account_id", "count", w)
    s["out_new_sum_90m"] = _spec(["TRANSFER"], "account_id", "sum", 90,
                                 where=lambda e: path_get(e, "counterparty.first_seen") is MISSING)
    s["out_sum_30m_inc"] = _spec(OUT, "account_id", "sum", 30, True)
    for w in (15, 30, 60, 90):
        s[f"out_sum_{w}m"] = _spec(OUT, "account_id", "sum", w)
    s["payers_60m"] = _spec(["TRANSFER"], "counterparty.account_id", "distinct", 60, field="account_id")
    s["senders_15m"] = _spec(["TRANSFER"], "counterparty.account_id", "distinct", 15, True, "account_id")
    s["senders_to_cp_60m"] = _spec(["TRANSFER"], "counterparty.account_id", "distinct", 60, True, "account_id")
    s["small_card_10m"] = _spec(["CARD_TXN"], "card_id", "count", 10,
                                where=lambda e: _is_int(e.get("amount")) and e["amount"] <= 100)
    s["tr_max_60m"] = _spec(["TRANSFER"], "account_id", "max", 60)
    return s


SPECS: dict[str, FeatureSpec] = _build_specs()
assert {f"f.{n}" for n in SPECS} == keywords.FEATURE_KEYWORDS, "feature specs and keyword table differ"


def _qualifies(spec: FeatureSpec, e: dict[str, Any], key: Any) -> bool:
    """Does event e count for the current event's key value?"""
    if e.get("type") not in spec.types:
        return False
    k = path_get(e, spec.key)
    if k is MISSING or _tag(k) != _tag(key):  # a past event with no value at the key never counts
        return False
    return spec.where is None or spec.where(e)


def feature(name: str, event: dict[str, Any], history: list[dict[str, Any]]) -> Any:
    spec = SPECS[name]
    key = path_get(event, spec.key)
    if key is MISSING:  # the current event has no value at the key
        return MISSING
    t = epoch(event["ts"])

    if spec.agg in ("latest", "mins_since"):
        for e in reversed(history):
            if _qualifies(spec, e, key):
                if spec.agg == "mins_since":
                    return (t - epoch(e["ts"])) // 60
                return path_get(e, spec.field)  # MISSING if that latest event has no such field
        return MISSING

    lo = t - spec.window * 60
    pool: list[dict[str, Any]] = []
    for e in reversed(history):  # ts increases with seq: stop at the first one before the window
        ets = epoch(e["ts"])
        if ets < lo:
            break
        if ets <= t and _qualifies(spec, e, key):
            pool.append(e)
    if spec.current and _qualifies(spec, event, key):
        pool.append(event)

    if spec.agg == "count":
        return len(pool)
    if spec.agg == "distinct":
        return len({_tag(v) for v in (path_get(e, spec.field) for e in pool) if v is not MISSING})
    amounts = [e["amount"] for e in pool if _is_int(e.get("amount"))]  # events without an amount are skipped
    if spec.agg == "sum":
        return sum(amounts)
    return max(amounts) if amounts else MISSING  # max


# ---------------------------------------------------------------- built-in facts

def _money_out(event: dict[str, Any]) -> bool:
    return event.get("type") in ledger.MONEY_OUT


def _builtin(name: str, event: dict[str, Any], history: list[dict[str, Any]], state: SessionState | None) -> Any:
    etype = event.get("type")
    if name == "account.balance":
        if not _money_out(event) or state is None:
            return MISSING
        return ledger.available(state, event["account_id"])  # before this event is applied
    if name == "txn.hour":
        return int(event["ts"][11:13]) if _money_out(event) else MISSING  # ts is Dhaka time (+06:00)
    if name == "txn.geo_is_home":
        if not _money_out(event) or path_get(event, "geo") is MISSING or path_get(event, "customer.home_geo") is MISSING:
            return MISSING
        return event["geo"] == event["customer"]["home_geo"]
    if name == "txn.amount_pct_of_monthly_avg":
        if not _money_out(event) or not _is_int(event.get("amount")):
            return MISSING
        avg = path_get(event, "customer.avg_monthly_out")
        return event["amount"] * 100 // max(1, avg if _is_int(avg) else 0)
    if etype != "TRANSFER":  # the counterparty.* facts are TRANSFER only
        return MISSING
    cp = event.get("counterparty")
    if not isinstance(cp, dict):
        return MISSING
    first_seen = cp.get("first_seen")
    if name == "counterparty.is_new":
        return first_seen is None
    if name == "counterparty.first_seen_days":
        if not isinstance(first_seen, str):
            return MISSING
        return (date.fromisoformat(event["ts"][:10]) - date.fromisoformat(first_seen[:10])).days
    if name == "counterparty.confirmed_fraud":
        return bool(state is not None and ledger.is_confirmed_fraud(state, cp["account_id"]))
    if name == "counterparty.mins_since_beneficiary_add":
        cust, payee = path_get(event, "customer.id"), cp.get("account_id")
        for e in reversed(history):
            if e.get("type") == "BENEFICIARY_ADD" and path_get(e, "customer.id") == cust \
                    and path_get(e, "beneficiary.account_id") == payee:
                return (epoch(event["ts"]) - epoch(e["ts"])) // 60
        return MISSING
    return MISSING


# ---------------------------------------------------------------- entry points

def get_fact(name: str, event: dict[str, Any], history: list[dict[str, Any]], state: SessionState | None = None) -> Any:
    """The value of keyword `name` for `event`, or MISSING. Anything the table does not define is MISSING."""
    if name.startswith("event."):
        return path_get(event, name[6:]) if name[6:] in keywords.EVENT_FIELDS else MISSING
    if name in keywords.BUILTIN_FACTS:
        return _builtin(name, event, history, state)
    if name in keywords.FEATURE_KEYWORDS:
        return feature(name[2:], event, history)
    return MISSING


def confirmed_fraud(state: SessionState, event: dict[str, Any]) -> bool | None:
    v = get_fact("counterparty.confirmed_fraud", event, state.history, state)
    return None if v is MISSING else v


class StateContext:
    """Facts of one event for the rule engine: resolve(keyword) -> value, None when missing."""

    def __init__(self, state: SessionState, event: dict[str, Any]) -> None:
        self.state, self.event = state, event

    def resolve(self, keyword: str) -> Any:
        v = get_fact(keyword, self.event, self.state.history, self.state)
        return None if v is MISSING else v
