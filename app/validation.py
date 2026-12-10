"""Manual validation of the raw /decide body, returning our own error codes (PS section 7, 8.4).

Check order: JSON -> envelope/type -> fields -> session -> account.
Validation never mutates state: it only reads the SessionStore.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from app.session import SessionStore

MALFORMED_JSON = "MALFORMED_JSON"
MISSING_FIELD = "MISSING_FIELD"
INVALID_FIELD = "INVALID_FIELD"
UNKNOWN_TYPE = "UNKNOWN_TYPE"
UNKNOWN_SESSION = "UNKNOWN_SESSION"
UNKNOWN_ACCOUNT = "UNKNOWN_ACCOUNT"


class ValidationError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _bad() -> ValidationError:
    return ValidationError(INVALID_FIELD)


# ---------------------------------------------------------------- leaf checks

Check = Callable[[Any], None]

_TS_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})\+06:00", re.ASCII)
_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})", re.ASCII)


def is_str(v: Any) -> None:
    if not isinstance(v, str):
        raise _bad()


def is_bool(v: Any) -> None:
    if not isinstance(v, bool):
        raise _bad()


def int_min(lo: int) -> Check:
    def check(v: Any) -> None:
        if type(v) is not int or v < lo:  # `type() is int` excludes bool
            raise _bad()
    return check


def enum(*values: str) -> Check:
    allowed = frozenset(values)

    def check(v: Any) -> None:
        if not isinstance(v, str) or v not in allowed:
            raise _bad()
    return check


def is_ts(v: Any) -> None:
    m = _TS_RE.fullmatch(v) if isinstance(v, str) else None
    if not m:
        raise _bad()
    try:
        datetime(*(int(g) for g in m.groups()))
    except ValueError:
        raise _bad() from None


def is_date(v: Any) -> None:
    m = _DATE_RE.fullmatch(v) if isinstance(v, str) else None
    if not m:
        raise _bad()
    try:
        datetime(*(int(g) for g in m.groups()))
    except ValueError:
        raise _bad() from None


# ---------------------------------------------------------------- object schemas
# A schema maps field -> (check, nullable). Absent -> MISSING_FIELD; null -> MISSING_FIELD
# unless nullable. `nullable` fields that are absent are still MISSING unless listed in `optional`.

Schema = dict[str, tuple[Check, bool]]


def obj(required: Schema, optional: dict[str, Check] | None = None) -> Check:
    optional = optional or {}

    def check(v: Any) -> None:
        if not isinstance(v, dict):
            raise _bad()
        for key, (fn, nullable) in required.items():
            if key not in v:
                raise ValidationError(MISSING_FIELD)
            val = v[key]
            if val is None:
                if nullable:
                    continue
                raise ValidationError(MISSING_FIELD)
            fn(val)
        for key, fn in optional.items():
            val = v.get(key)
            if val is not None:
                fn(val)
    return check


def arr_of(item: Check) -> Check:
    def check(v: Any) -> None:
        if not isinstance(v, list):
            raise _bad()
        for x in v:
            item(x)
    return check


def req(fn: Check) -> tuple[Check, bool]:
    return (fn, False)


def nullable(fn: Check) -> tuple[Check, bool]:
    return (fn, True)


SEGMENTS = ("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL")
AGE_BANDS = ("18-25", "26-35", "36-45", "46-59", "60+")
RAILS = ("NPSB", "BEFTN", "RTGS", "INTERNAL")

customer = obj({
    "id": req(is_str), "segment": req(enum(*SEGMENTS)), "age_band": req(enum(*AGE_BANDS)),
    "account_age_days": req(int_min(0)), "last_active_days": req(int_min(0)),
    "avg_monthly_out": req(int_min(0)), "home_geo": req(is_str),
})
counterparty = obj({
    "account_id": req(is_str), "bank": req(is_str), "name": req(is_str),
    "first_seen": nullable(is_date),  # key required, value may be null
})
beneficiary = obj({"account_id": req(is_str), "bank": req(is_str), "name": req(is_str)})
merchant = obj({"id": req(is_str), "category": req(is_str), "country": req(is_str)})
# A ruleset is never validated beyond its shape: its English is the compiler's business (422).
ruleset = obj({"version": req(is_str), "default": req(obj({})), "rules": req(arr_of(obj({})))})
config = obj({
    "night_start": req(is_ts), "night_end": req(is_ts),
    "hold_capacity_per_hour": req(int_min(0)), "gap_timeout_ms": req(int_min(0)),
    "accounts": req(arr_of(obj({
        "account_id": req(is_str), "customer_id": req(is_str), "balance": req(int_min(0)),
    }))),
    "rules": req(ruleset),
})

_AMOUNT = req(int_min(1))
_MONEY_OUT_COMMON: Schema = {"customer": req(customer), "account_id": req(is_str), "amount": _AMOUNT}

# type -> (required fields besides envelope, optional fields)
EVENT_SPECS: dict[str, tuple[Schema, dict[str, Check]]] = {
    "ANALYST_VERDICT": ({"ref_seq": req(int_min(1)), "verdict": req(enum("FRAUD", "LEGIT"))}, {}),
    "BENEFICIARY_ADD": ({"customer": req(customer), "beneficiary": req(beneficiary)}, {}),
    "BILL_PAY": ({**_MONEY_OUT_COMMON, "biller_category": req(is_str)}, {}),
    "CARD_TXN": ({**_MONEY_OUT_COMMON, "card_id": req(is_str), "merchant": req(merchant),
                  "entry_mode": req(enum("ONLINE", "POS"))}, {}),
    "DEVICE_CHANGE": ({"customer": req(customer), "old_device_id": req(is_str),
                       "new_device_id": req(is_str)}, {}),
    "LOGIN": ({"customer": req(customer), "device_id": req(is_str), "geo": req(is_str),
               "success": req(is_bool)}, {}),
    "MFS_CASHOUT": ({**_MONEY_OUT_COMMON, "agent_id": req(is_str), "geo": req(is_str)},
                    {"memo": is_str}),
    "PASSWORD_RESET": ({"customer": req(customer), "device_id": req(is_str), "method": req(is_str)}, {}),
    "REMITTANCE_IN": ({**_MONEY_OUT_COMMON, "source_country": req(is_str)}, {}),
    "RULES_UPDATE": ({"rules": req(ruleset)}, {}),
    "SALARY_CREDIT": ({**_MONEY_OUT_COMMON, "source": req(is_str)}, {}),
    "SESSION_END": ({}, {}),
    "SESSION_START": ({"config": req(config)}, {}),
    "SIM_SWAP": ({"customer": req(customer)}, {}),
    "TRANSFER": ({**_MONEY_OUT_COMMON, "rail": req(enum(*RAILS)), "device_id": req(is_str),
                  "geo": req(is_str), "counterparty": req(counterparty)}, {"memo": is_str}),
}
EVENT_TYPES = frozenset(EVENT_SPECS)
MONEY_TYPES = frozenset({"BILL_PAY", "CARD_TXN", "MFS_CASHOUT", "REMITTANCE_IN", "SALARY_CREDIT", "TRANSFER"})

_ENVELOPE: Schema = {
    "session_id": req(is_str), "seq": req(int_min(1)), "type": req(is_str),
    "ts": req(is_ts), "received_at": req(is_ts),
}
_ENVELOPE_CHECK = obj(_ENVELOPE)


# ---------------------------------------------------------------- entry point

def _reject_constant(name: str) -> Any:
    raise ValueError(name)  # NaN / Infinity are not JSON


def parse_body(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValidationError(MALFORMED_JSON) from None
    if not isinstance(data, dict):
        raise ValidationError(MALFORMED_JSON)
    return data


def validate_event(raw: bytes, store: SessionStore) -> dict[str, Any]:
    """Return the parsed event, or raise ValidationError(code). Reads state, never writes it."""
    event = parse_body(raw)

    # envelope / type
    _ENVELOPE_CHECK(event)
    etype = event["type"]
    if etype not in EVENT_TYPES:
        raise ValidationError(UNKNOWN_TYPE)

    # type's own fields
    required, optional = EVENT_SPECS[etype]
    obj(required, optional)(event)

    # session
    if etype == "SESSION_START":
        return event
    state = store.get(event["session_id"])
    if state is None:
        raise ValidationError(UNKNOWN_SESSION)

    # accounts
    if etype in MONEY_TYPES:
        if event["account_id"] not in state.accounts:
            raise ValidationError(UNKNOWN_ACCOUNT)
        if etype == "TRANSFER" and event["rail"] == "INTERNAL" \
                and event["counterparty"]["account_id"] not in state.accounts:
            raise ValidationError(UNKNOWN_ACCOUNT)
    return event
