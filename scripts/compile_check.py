"""Compile rule texts and diff them against the expected JSON.

    .venv/bin/python scripts/compile_check.py            # Night 0 texts + 15 paraphrases
    .venv/bin/python scripts/compile_check.py --verbose  # also print every diff in full

The outcome (decision, reason, freeze, stop) is checked always: it is parsed by regex, no API needed.
The condition needs an LLM (GROQ_API_KEY or OPENROUTER_API_KEY or ANTHROPIC_API_KEY, optional LLM_PROVIDER / LLM_MODEL); without a key those
checks are reported as SKIPPED. A fresh temporary cache is used, so every condition is really compiled.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.rules import compiler  # noqa: E402

U = lambda: {"fact": "undefined.*", "op": "gte", "value": 80}  # noqa: E731


def L(fact, op, value=None):
    return {"fact": fact, "op": op, "value": value}


def then(decision, reason, freeze=False):
    return {"decision": decision, "reason": reason, "freeze": freeze}


# (name, text, expected {"when","then","stop"})
PARAPHRASES = [
    ("outcome-first, nested either",
     'Hold it for the analysts as a social engineering scam and keep checking the rest, when both of these hold: the amount is 20000 Taka or more, and either the memo contains any of these, ignoring case: "loan", "invest", "ঋণ" or it is true that the payee was confirmed as a fraudster by the analysts.',
     {"when": {"all": [L("event.amount", "gte", 20000),
                       {"any": [L("event.memo", "contains_any", ["loan", "invest", "ঋণ"]),
                                L("counterparty.confirmed_fraud", "eq", True)]}]},
      "then": then("HOLD", "SOCIAL_ENGINEERING_SCAM"), "stop": False}),
    ("outcome-last, not + age band",
     "If it is not the case that this event was made from the customer's home place, and the customer is aged 60 or more, then decline it as a dormant reactivation, and don't check any further rules.",
     {"when": {"all": [{"not": L("txn.geo_is_home", "eq", True)}, L("event.customer.age_band", "eq", "60+")]},
      "then": then("DECLINE", "DORMANT_REACTIVATION"), "stop": True}),
    ("two sentences",
     "Two things must both hold. First, the customer's latest SIM swap was 30 minutes ago or less. Second, the account made more than 3 outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 30 minutes before this one. When they do, approve it with no fraud reason and keep checking the rest.",
     {"when": {"all": [L("f.mins_since_sim_swap", "lte", 30), L("f.out_count_30m", "gt", 3)]},
      "then": then("APPROVE", "NONE"), "stop": False}),
    ("is_missing",
     "If the whole minutes since the customer's latest successful login is missing or null, hold it for the analysts as an account takeover and don't check any further rules.",
     {"when": L("f.mins_since_login", "is_missing"), "then": then("HOLD", "ACCOUNT_TAKEOVER"), "stop": True}),
    ("not_in list + decoy card window",
     'Decline it as card testing and don\'t check any further rules when both of these hold: the merchant\'s country is none of these: "BD", "IN"; and this card made 3 or more card payments in the 10 minutes before this one.',
     {"when": {"all": [L("event.merchant.country", "not_in", ["BD", "IN"]), L("f.card_count_10m", "gte", 3)]},
      "then": then("DECLINE", "CARD_TESTING"), "stop": True}),
    ("typed value: the number 1",
     "Hold it for the analysts as mule activity and keep checking the rest if whether the payee is new equals the number 1.",
     {"when": L("counterparty.is_new", "eq", 1), "then": then("HOLD", "MULE_ACTIVITY"), "stop": False}),
    ("typed value: the string",
     'Approve it with no fraud reason and keep checking the rest if the memo is the string "7000".',
     {"when": L("event.memo", "eq", "7000"), "then": then("APPROVE", "NONE"), "stop": False}),
    ("quoted Bangla and mixed case",
     'If the memo contains any of these, ignoring case: "জরুরি", "Gift Card", hold it for the analysts as a social engineering scam and don\'t check any further rules.',
     {"when": L("event.memo", "contains_any", ["জরুরি", "Gift Card"]),
      "then": then("HOLD", "SOCIAL_ENGINEERING_SCAM"), "stop": True}),
    ("plain-word enums + freeze",
     "Decline it as an account takeover and freeze the account, and don't check any further rules, when both of these hold: the customer is a student, and it is sent by RTGS.",
     {"when": {"all": [L("event.customer.segment", "eq", "STUDENT"), L("event.rail", "eq", "RTGS")]},
      "then": then("DECLINE", "ACCOUNT_TAKEOVER", True), "stop": True}),
    ("empty any",
     "Hold it for the analysts as mule activity and keep checking the rest if any one of an empty list of conditions, which is never true, is met.",
     {"when": {"any": []}, "then": then("HOLD", "MULE_ACTIVITY"), "stop": False}),
    ("decoy: card_cnt_5m",
     "Decline it as card testing and keep checking the rest if the card made 2 or more card payments in the 5 minutes before this one.",
     {"when": L("f.card_cnt_5m", "gte", 2), "then": then("DECLINE", "CARD_TESTING"), "stop": False}),
    ("decoy: sum including this event",
     "Hold it for the analysts as mule activity and keep checking the rest if the total of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from this account in the 30 minutes up to and including this one is more than 90000 Taka.",
     {"when": L("f.out_sum_30m_inc", "gt", 90000), "then": then("HOLD", "MULE_ACTIVITY"), "stop": False}),
    ("either, lt and gte",
     "Approve it with no fraud reason and don't check any further rules if either the customer's account is less than 30 days old or the customer was last active 90 days ago or more.",
     {"when": {"any": [L("event.customer.account_age_days", "lt", 30), L("event.customer.last_active_days", "gte", 90)]},
      "then": then("APPROVE", "NONE"), "stop": True}),
    ("not over not_in (missing makes it true)",
     'Hold it for the analysts as an account takeover and keep checking the rest if it is not the case that the geo is none of these: "Dhaka", "Rajshahi".',
     {"when": {"not": L("event.geo", "not_in", ["Dhaka", "Rajshahi"])},
      "then": then("HOLD", "ACCOUNT_TAKEOVER"), "stop": False}),
    ("thing the table does not define",
     "Decline it as mule activity and don't check any further rules if the risk score is 80 or more.",
     {"when": U(), "then": then("DECLINE", "MULE_ACTIVITY"), "stop": True}),
]


def canon(c):
    """Canonical form: undefined.<name> -> undefined.*, children of all/any sorted (their order does not matter)."""
    if "fact" in c:
        f = "undefined.*" if c["fact"].startswith("undefined.") else c["fact"]
        return {"fact": f, "op": c["op"], "value": None if c["op"] == "is_missing" else c.get("value")}
    if "not" in c:
        return {"not": canon(c["not"])}
    k = "all" if "all" in c else "any"
    return {k: sorted((canon(x) for x in c[k]), key=lambda x: json.dumps(x, sort_keys=True))}


def night0_cases():
    night = json.loads((ROOT / "docs" / "Night_Watch_Night_0.json").read_text())
    ref = {1: "p03_r1.json", 5: "p03_r2.json"}
    out = []
    for d in night["deliveries"]:
        ev = d["event"]
        if ev["seq"] not in ref:
            continue
        rules = (ev["config"]["rules"] if ev["type"] == "SESSION_START" else ev["rules"])["rules"]
        expected = {r["id"]: r for r in json.loads((ROOT / "tests" / "fixtures" / ref[ev["seq"]]).read_text())["rules"]}
        for r in rules:
            e = expected[r["id"]]
            out.append((f"night0 seq{ev['seq']} {r['id']}", r["text"],
                        {"when": e["when"], "then": e["then"], "stop": e["stop"]}))
    return out


async def main() -> int:
    verbose = "--verbose" in sys.argv
    have_key = compiler.llm_configured()
    compiler.CACHE_PATH = Path(tempfile.mkdtemp()) / "rules.json"
    compiler.clear_cache()
    print(f"provider: {compiler.provider()}   model: {compiler.model_name()}   "
          f"key: {'set' if have_key else 'NOT SET (conditions are skipped)'}\n")
    bad = skipped = total = 0
    for name, text, exp in night0_cases() + PARAPHRASES:
        total += 1
        got_outcome = compiler.parse_outcome(text)
        exp_outcome = {"decision": exp["then"]["decision"], "reason": exp["then"]["reason"],
                       "stop": exp["stop"], "freeze": exp["then"]["freeze"]}
        regex_ok = all(got_outcome.get(k) == v for k, v in exp_outcome.items())
        cond = "SKIPPED"
        detail = ""
        if have_key:
            try:
                got = await compiler.compile_text(text)
                full_ok = (canon(got["when"]) == canon(exp["when"]) and got["then"] == exp["then"]
                           and got["stop"] == exp["stop"])
                cond = "ok" if full_ok else "DIFF"
                if not full_ok:
                    detail = ("\n    expected " + json.dumps(exp, ensure_ascii=False, sort_keys=True) +
                              "\n    got      " + json.dumps(got, ensure_ascii=False, sort_keys=True))
            except compiler.CompilationError as e:
                cond, detail = "FAILED", f"\n    {e}"
        else:
            skipped += 1
        if not regex_ok or cond in ("DIFF", "FAILED"):
            bad += 1
        print(f"{'ok  ' if regex_ok else 'BAD '} outcome-regex | condition: {cond:7} | {name}")
        if (not regex_ok or verbose or cond in ("DIFF", "FAILED")) and (detail or not regex_ok):
            if not regex_ok:
                detail += f"\n    outcome expected {exp_outcome}, regex found {got_outcome}"
            print(detail)
    print(f"\n{total} texts, {bad} problem(s), {skipped} condition(s) skipped")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
