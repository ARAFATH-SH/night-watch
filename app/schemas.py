"""Pydantic models for events and responses.

Used ONLY to document the API in OpenAPI. Real validation is manual (app/validation.py)
so that we control every error code.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Segment = Literal["STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"]
AgeBand = Literal["18-25", "26-35", "36-45", "46-59", "60+"]
Rail = Literal["NPSB", "BEFTN", "RTGS", "INTERNAL"]
Decision = Literal["APPROVE", "HOLD", "DECLINE", "ACK"]
TS_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$"
Timestamp = Field(..., pattern=TS_PATTERN, description="YYYY-MM-DDTHH:MM:SS+06:00", examples=["2026-12-10T23:20:00+06:00"])


class _Base(BaseModel):
    model_config = ConfigDict(extra="allow")  # unlisted fields may appear on any event: ignored


class Customer(_Base):
    id: str = Field(..., examples=["C-113"])
    segment: Segment
    age_band: AgeBand
    account_age_days: int = Field(..., ge=0)
    last_active_days: int = Field(..., ge=0)
    avg_monthly_out: int = Field(..., ge=0, description="Taka; can be 0")
    home_geo: str


class Counterparty(_Base):
    account_id: str = Field(..., description="A-... at Byte City Bank or X-... elsewhere")
    bank: str
    name: str
    first_seen: str | None = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$", description="YYYY-MM-DD or null; the key is required")


class Beneficiary(_Base):
    account_id: str
    bank: str
    name: str


class Merchant(_Base):
    id: str
    category: str
    country: str


class AccountOpening(_Base):
    account_id: str
    customer_id: str
    balance: int = Field(..., ge=0)


class Ruleset(_Base):
    version: str
    default: dict[str, str] = Field(..., examples=[{"decision": "APPROVE", "reason": "NONE"}])
    rules: list[dict[str, Any]] = Field(..., description="Each: {id, priority, enabled, text(English)}")


class SessionConfig(_Base):
    night_start: str = Timestamp
    night_end: str = Timestamp
    hold_capacity_per_hour: int = Field(..., ge=0)
    gap_timeout_ms: int = Field(..., ge=0)
    accounts: list[AccountOpening]
    rules: Ruleset


class Envelope(_Base):
    session_id: str
    seq: int = Field(..., ge=1)
    ts: str = Timestamp
    received_at: str = Timestamp


class SessionStartEvent(Envelope):
    type: Literal["SESSION_START"]
    config: SessionConfig


class SessionEndEvent(Envelope):
    type: Literal["SESSION_END"]


class RulesUpdateEvent(Envelope):
    type: Literal["RULES_UPDATE"]
    rules: Ruleset


class AnalystVerdictEvent(Envelope):
    type: Literal["ANALYST_VERDICT"]
    ref_seq: int = Field(..., ge=1)
    verdict: Literal["FRAUD", "LEGIT"]


class BeneficiaryAddEvent(Envelope):
    type: Literal["BENEFICIARY_ADD"]
    customer: Customer
    beneficiary: Beneficiary


class BillPayEvent(Envelope):
    type: Literal["BILL_PAY"]
    customer: Customer
    account_id: str
    amount: int = Field(..., gt=0)
    biller_category: str


class CardTxnEvent(Envelope):
    type: Literal["CARD_TXN"]
    customer: Customer
    account_id: str
    amount: int = Field(..., gt=0)
    card_id: str
    merchant: Merchant
    entry_mode: Literal["ONLINE", "POS"]


class DeviceChangeEvent(Envelope):
    type: Literal["DEVICE_CHANGE"]
    customer: Customer
    old_device_id: str
    new_device_id: str


class LoginEvent(Envelope):
    type: Literal["LOGIN"]
    customer: Customer
    device_id: str
    geo: str
    success: bool


class MfsCashoutEvent(Envelope):
    type: Literal["MFS_CASHOUT"]
    customer: Customer
    account_id: str
    amount: int = Field(..., gt=0)
    agent_id: str
    geo: str
    memo: str | None = None


class PasswordResetEvent(Envelope):
    type: Literal["PASSWORD_RESET"]
    customer: Customer
    device_id: str
    method: str


class RemittanceInEvent(Envelope):
    type: Literal["REMITTANCE_IN"]
    customer: Customer
    account_id: str
    amount: int = Field(..., gt=0)
    source_country: str


class SalaryCreditEvent(Envelope):
    type: Literal["SALARY_CREDIT"]
    customer: Customer
    account_id: str
    amount: int = Field(..., gt=0)
    source: str


class SimSwapEvent(Envelope):
    type: Literal["SIM_SWAP"]
    customer: Customer


class TransferEvent(Envelope):
    type: Literal["TRANSFER"]
    customer: Customer
    account_id: str
    amount: int = Field(..., gt=0)
    rail: Rail
    device_id: str
    geo: str
    counterparty: Counterparty
    memo: str | None = None


EVENT_MODELS: list[type[BaseModel]] = [
    SessionStartEvent, SessionEndEvent, RulesUpdateEvent, AnalystVerdictEvent,
    BeneficiaryAddEvent, BillPayEvent, CardTxnEvent, DeviceChangeEvent, LoginEvent,
    MfsCashoutEvent, PasswordResetEvent, RemittanceInEvent, SalaryCreditEvent,
    SimSwapEvent, TransferEvent,
]


class FreezeAction(BaseModel):
    type: Literal["FREEZE"]
    account_id: str


class DecisionResponse(BaseModel):
    decision: Decision
    reason_codes: list[str] = Field(..., examples=[["NONE"]])
    matched_rules: list[str]
    actions: list[FreezeAction]
    balance_after: int | None = Field(None, description="Money events only")
    facts: dict[str, Any] | None = Field(None, description="Features/built-in facts read by enabled rules")
    explanation: str | None = Field(None, description="Money events only")


class ErrorResponse(BaseModel):
    error: Literal[
        "MALFORMED_JSON", "MISSING_FIELD", "INVALID_FIELD", "UNKNOWN_TYPE",
        "UNKNOWN_SESSION", "UNKNOWN_ACCOUNT", "PAYLOAD_MISMATCH", "STALE_SEQ",
        "COMPILATION_FAILED",
    ]


class HealthResponse(BaseModel):
    status: Literal["ok"]


# The example of PS section 7.8
TRANSFER_EXAMPLE: dict[str, Any] = {
    "session_id": "S-014", "seq": 6, "type": "TRANSFER",
    "ts": "2026-12-10T23:20:00+06:00", "received_at": "2026-12-10T23:20:03+06:00",
    "customer": {"id": "C-113", "segment": "SALARIED", "age_band": "26-35",
                 "account_age_days": 1460, "last_active_days": 1,
                 "avg_monthly_out": 30000, "home_geo": "Rajshahi"},
    "account_id": "A-113", "amount": 15000, "rail": "NPSB",
    "device_id": "D-ff02", "geo": "Dhaka",
    "counterparty": {"account_id": "X-771", "bank": "Eastern Bank",
                     "name": "Rakib Traders", "first_seen": None},
    "memo": "invest bonus",
}
