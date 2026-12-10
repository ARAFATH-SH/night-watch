"""The keyword table of the Rule Language (section 2): every keyword a rule can use, with its meaning.

Single source of truth: app/rules/model.py derives its keyword sets from here and the compiler prompt
renders it for the model. Meanings are written to make ONE keyword fit exactly (event types counted,
the key shared with the current event, the window, whether the current event counts, the empty value).
"""
from __future__ import annotations

# ---------------------------------------------------------------- event.<path>
EVENT: dict[str, str] = {
    "type": "The event type, one of LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, SALARY_CREDIT, REMITTANCE_IN, ANALYST_VERDICT (\"a transfer\" = TRANSFER, \"an MFS cash-out\" = MFS_CASHOUT, \"a card payment\" = CARD_TXN, \"a bill payment\" = BILL_PAY, \"a login\" = LOGIN, ...)",
    "amount": "The amount in whole Taka (money events)",
    "account_id": "The customer's own account at the bank (money events)",
    "customer.id": "The customer",
    "customer.segment": "STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL",
    "customer.age_band": "18-25, 26-35, 36-45, 46-59 or 60+ (a STRING; \"aged 60 or more\" is \"60+\")",
    "customer.account_age_days": "Days since the customer's account was opened",
    "customer.last_active_days": "Days since the customer was last active before tonight",
    "customer.avg_monthly_out": "The customer's average monthly outgoing amount in Taka",
    "customer.home_geo": "The customer's usual city or district",
    "geo": "Where this event was made (transfer, MFS cash-out, login)",
    "device_id": "The device used (transfer, login, password reset)",
    "rail": "The transfer rail: NPSB, BEFTN, RTGS or INTERNAL",
    "memo": "Free text the customer wrote on a transfer or MFS cash-out; may be absent or null",
    "counterparty.account_id": "The payee's account (transfer)",
    "counterparty.bank": "The payee's bank (transfer)",
    "counterparty.name": "The payee's name (transfer)",
    "counterparty.first_seen": "The date this customer first paid this payee, or null if never (transfer)",
    "agent_id": "The MFS agent who paid the cash out",
    "card_id": "The card used (card payment)",
    "merchant.id": "The merchant (card payment)",
    "merchant.category": "What the merchant sells, e.g. GROCERY (card payment)",
    "merchant.country": "The merchant's country, e.g. BD (card payment)",
    "entry_mode": "How the card was used: ONLINE or POS",
    "biller_category": "What kind of bill, e.g. ELECTRICITY (bill payment)",
    "source": "Who paid the salary (salary credit)",
    "source_country": "Where the remittance came from (incoming remittance)",
    "success": "Whether the login worked (login); a boolean",
    "old_device_id": "The device before the change (device change)",
    "new_device_id": "The device after the change (device change)",
    "method": "How the password was reset, e.g. SMS_OTP or CALL_CENTER (password reset)",
    "beneficiary.account_id": "The account saved as a payee (beneficiary add)",
    "beneficiary.bank": "The saved payee's bank (beneficiary add)",
    "beneficiary.name": "The saved payee's name (beneficiary add)",
    "ref_seq": "The seq of the earlier event the verdict is about (analyst verdict)",
    "verdict": "FRAUD or LEGIT (analyst verdict)",
}

# ---------------------------------------------------------------- built-in facts
BUILTIN: dict[str, str] = {
    "account.balance": "integer: what the customer could still spend from the account just before this event (money-out events only)",
    "txn.hour": "integer 0-23: the hour a clock in Dhaka showed when the event happened (money-out events only)",
    "txn.geo_is_home": "boolean: the event's geo is exactly the customer's home geo (money-out events that carry a geo)",
    "txn.amount_pct_of_monthly_avg": "integer: floor(amount x 100 / max(1, avg_monthly_out)), i.e. the amount as a percentage of the customer's average monthly outgoing (money-out events only)",
    "counterparty.is_new": "boolean: this is a transfer to a payee this customer has never paid before (first_seen is null); transfers only",
    "counterparty.first_seen_days": "integer: how many days ago, on a Dhaka calendar, the customer first paid this payee; missing if never; transfers only",
    "counterparty.confirmed_fraud": "boolean: the bank's analysts have confirmed this payee as a fraudster; transfers only",
    "counterparty.mins_since_beneficiary_add": "integer: full minutes since this customer last added this payee as a beneficiary; missing if never; transfers only",
}

# ---------------------------------------------------------------- features f.<name>
_OUT = "transfers, MFS cash-outs, card payments or bill payments (the four outgoing kinds)"
FEATURES: dict[str, str] = {
    "agents_90m": "number of DIFFERENT MFS agents (agent_id) among earlier MFS cash-outs of the same ACCOUNT in the 90 minutes before this event; the CURRENT event ALSO counts",
    "bills_20m": "number of earlier BILL payments of the same ACCOUNT in the 20 minutes before this event; current event does not count",
    "card_30m": "number of earlier CARD payments of the same CARD in the 30 minutes before this event; current event does not count",
    "card_cnt_5m": "number of earlier CARD payments of the same CARD in the 5 minutes before this event; current event does not count",
    "card_count_10m": "number of earlier CARD payments of the same CARD in the 10 minutes before this event; current event does not count",
    "card_max_120m": "LARGEST amount among earlier CARD payments of the same CARD in the 120 minutes before this event; the CURRENT event ALSO counts; missing if none",
    "card_max_30m": "LARGEST amount among earlier CARD payments of the same CARD in the 30 minutes before this event; current event does not count; missing if none",
    "card_txn_15m": "number of earlier CARD payments of the same CARD in the 15 minutes before this event; current event does not count",
    "cash_count_60m": "number of earlier MFS cash-outs of the same CUSTOMER in the 60 minutes before this event; current event does not count",
    "cash_max_45m": "LARGEST amount among earlier MFS cash-outs of the same ACCOUNT in the 45 minutes before this event; current event does not count; missing if none",
    "cashouts_10m": "number of earlier MFS cash-outs of the same ACCOUNT in the 10 minutes before this event; current event does not count",
    "cp_senders_30m": "number of DIFFERENT sending accounts (account_id) among earlier transfers to the same PAYEE account in the 30 minutes before this event; the CURRENT event ALSO counts",
    "cust_amt_60m": "SUM of amounts over earlier transfers or LOGINS (events without an amount are skipped) of the same CUSTOMER in the 60 minutes before this event; current event does not count",
    "dev_big_60m": "number of earlier transfers or MFS cash-outs of the same DEVICE whose amount is at least 10000, in the 60 minutes before this event; current event does not count",
    "dev_fail_30m": "number of earlier FAILED logins of the same DEVICE in the 30 minutes before this event; current event does not count",
    "dev_people_60m": "number of DIFFERENT customers (customer id) among earlier logins or transfers of the same DEVICE in the 60 minutes before this event; current event does not count",
    "devices_60m": "number of DIFFERENT devices among earlier logins of the same CUSTOMER in the 60 minutes before this event; current event does not count",
    "failed_25m": "number of earlier FAILED logins of the same CUSTOMER in the 25 minutes before this event; current event does not count (the other windows are f.failed_logins_{20,30,45,60}m)",
    "last_memo": "the memo of the latest earlier TRANSFER of the same account; missing if none or no memo",
    "last_out_memo": "the memo of the latest earlier TRANSFER or MFS cash-out of the same account; missing if none or no memo",
    "last_reset_method": "the method of the latest earlier PASSWORD RESET of the same customer; missing if none",
    "mins_since_device_change": "whole minutes since the latest earlier DEVICE CHANGE of the same customer; missing if none",
    "mins_since_fail": "whole minutes since the latest earlier FAILED login of the same customer; missing if none",
    "mins_since_login": "whole minutes since the latest earlier SUCCESSFUL login of the same customer; missing if none",
    "mins_since_out": f"whole minutes since the latest earlier outgoing payment ({_OUT}) of the same ACCOUNT; missing if none",
    "mins_since_reset": "whole minutes since the latest earlier PASSWORD RESET of the same customer; missing if none",
    "mins_since_sim_swap": "whole minutes since the latest earlier SIM SWAP of the same customer; missing if none",
    "new_device": "the new device id of the latest earlier DEVICE CHANGE of the same customer; missing if none",
    "out_cnt_60m": f"number of earlier outgoing payments ({_OUT}) of the same ACCOUNT in the 60 minutes before this event; current event does not count (the other windows are f.out_count_{{10,15,20,25,30}}m)",
    "out_new_sum_90m": "SUM of amounts of earlier TRANSFERS to payees the customer had never paid before (first_seen null) from the same ACCOUNT in the 90 minutes before this event; current event does not count",
    "out_sum_30m_inc": f"SUM of amounts over earlier outgoing payments ({_OUT}) of the same ACCOUNT in the 30 minutes before this event INCLUDING the CURRENT event (the version that excludes it is f.out_sum_30m)",
    "payers_60m": "number of DIFFERENT sending accounts among earlier transfers to the same PAYEE account in the 60 minutes before this event; the current event does NOT count (the version that counts it is f.senders_to_cp_60m)",
    "senders_15m": "number of DIFFERENT sending accounts among earlier transfers to the same PAYEE account in the 15 minutes before this event; the CURRENT event ALSO counts",
    "senders_to_cp_60m": "number of DIFFERENT sending accounts among earlier transfers to the same PAYEE account in the 60 minutes before this event; the CURRENT event ALSO counts (the version that does not is f.payers_60m)",
    "small_card_10m": "number of earlier CARD payments of the same CARD whose amount is at most 100, in the 10 minutes before this event; current event does not count",
    "tr_max_60m": "LARGEST amount among earlier TRANSFERS of the same ACCOUNT in the 60 minutes before this event; current event does not count; missing if none",
}
for _n in (20, 30, 45, 60):
    FEATURES[f"failed_logins_{_n}m"] = (
        f"number of earlier FAILED logins of the same CUSTOMER in the {_n} minutes before this event; current event does not count")
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"out_count_{_n}m"] = (
        f"number of earlier outgoing payments ({_OUT}) of the same ACCOUNT in the {_n} minutes before this event; current event does not count")
for _n in (15, 30, 60, 90):
    FEATURES[f"out_sum_{_n}m"] = (
        f"SUM of amounts over earlier outgoing payments ({_OUT}) of the same ACCOUNT in the {_n} minutes before this event; current event does not count")

# ---------------------------------------------------------------- derived sets
EVENT_FIELDS = frozenset(EVENT)
BUILTIN_FACTS = frozenset(BUILTIN)
FEATURE_KEYWORDS = frozenset(f"f.{n}" for n in FEATURES)


def table() -> list[tuple[str, str]]:
    """(keyword, meaning) for every keyword, as a rule would name it."""
    rows = [(f"event.{k}", v) for k, v in EVENT.items()]
    rows += list(BUILTIN.items())
    rows += [(f"f.{k}", v) for k, v in FEATURES.items()]
    return rows


ALL_KEYWORDS = frozenset(kw for kw, _ in table())
MEANING = dict(table())
