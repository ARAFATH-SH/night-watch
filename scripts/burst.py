"""Rush hour: 30 concurrent money-out requests on ONE account. The bank must never approve one too many.

    .venv/bin/python scripts/burst.py [--url http://localhost:8000] [--n 30] [--seed 1]

Asserts: every request answered 200 within 8 s; in seq order each response is consistent with the running balance
(approved = debited, declined for funds only when the balance was lower); the balance never goes negative; the final
balance equals opening balance minus the sum of approved debits. The ruleset is empty (default APPROVE), so no LLM.
"""
from __future__ import annotations

import argparse
import asyncio
import random
import sys
import time

import httpx

OPENING = 100_000
TYPES = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")


def ts(seq: int) -> str:
    return f"2026-12-10T22:{seq // 60:02d}:{seq % 60:02d}+06:00"


def money_event(sid: str, seq: int, kind: str, amount: int) -> dict:
    cust = {"id": "C-1", "segment": "GENERAL", "age_band": "26-35", "account_age_days": 900, "last_active_days": 1,
            "avg_monthly_out": 50000, "home_geo": "Dhaka"}
    ev = {"session_id": sid, "seq": seq, "type": kind, "ts": ts(seq), "received_at": ts(seq),
          "customer": cust, "account_id": "A-1", "amount": amount}
    if kind == "TRANSFER":
        ev.update(rail="NPSB", device_id="D-1", geo="Dhaka",
                  counterparty={"account_id": "X-9", "bank": "B", "name": "N", "first_seen": "2026-01-01"})
    elif kind == "MFS_CASHOUT":
        ev.update(agent_id="AG-1", geo="Dhaka")
    elif kind == "CARD_TXN":
        ev.update(card_id="K-1", entry_mode="POS", merchant={"id": "M-1", "category": "GROCERY", "country": "BD"})
    else:
        ev.update(biller_category="ELECTRICITY")
    return ev


async def main(url: str, n: int, seed: int) -> int:
    rng = random.Random(seed)
    sid = f"S-burst-{int(time.time()) % 100000}-{seed}"
    start = {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
             "config": {"night_start": ts(0), "night_end": "2026-12-11T06:00:00+06:00", "hold_capacity_per_hour": 5,
                        "gap_timeout_ms": 1500, "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": OPENING}],
                        "rules": {"version": "R-0", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}}}
    events = [money_event(sid, seq, rng.choice(TYPES), rng.randrange(2000, 9000)) for seq in range(2, n + 2)]
    failures = []

    def check(ok, msg):
        print(("  ok   " if ok else "  FAIL ") + msg)
        if not ok:
            failures.append(msg)

    async with httpx.AsyncClient(base_url=url, timeout=10) as c:
        r = await c.post("/decide", json=start)
        check(r.status_code == 200, f"SESSION_START -> {r.status_code}")
        shuffled = events[:]
        rng.shuffle(shuffled)  # they all arrive at the same moment, in any order

        async def send(ev):
            t0 = time.monotonic()
            r = await c.post("/decide", json=ev)
            return ev, r, time.monotonic() - t0

        t0 = time.monotonic()
        results = await asyncio.gather(*(send(e) for e in shuffled))
        print(f"{n} concurrent money-out requests answered in {time.monotonic() - t0:.2f} s")
        check(all(r.status_code == 200 for _, r, _ in results), "every request answered 200")
        check(all(t < 8 for _, _, t in results), "every request answered within 8 s")

        results.sort(key=lambda x: x[0]["seq"])
        balance, approved_sum, approved, declined = OPENING, 0, 0, 0
        for ev, r, _ in results:
            body = r.json()
            amt = ev["amount"]
            if body["decision"] == "APPROVE":
                balance -= amt
                approved_sum += amt
                approved += 1
                ok = body["balance_after"] == balance and balance >= 0
            else:
                declined += 1
                ok = (body["decision"] == "DECLINE" and body["reason_codes"] == ["INSUFFICIENT_FUNDS"]
                      and balance < amt and body["balance_after"] == balance)
            if not ok:
                check(False, f"seq {ev['seq']}: {body['decision']} {body['reason_codes']} amount {amt} balance_after "
                             f"{body['balance_after']} but running balance is {balance}")
        check(balance >= 0, f"balance never negative (final {balance})")
        check(balance == OPENING - approved_sum, f"final balance {balance} == {OPENING} - approved debits {approved_sum}")
        print(f"  approved {approved}, declined for funds {declined}")
        last = results[-1][1].json()["balance_after"]
        check(last == balance, f"last response's balance_after {last} equals the running balance")
        end = {"session_id": sid, "seq": n + 2, "type": "SESSION_END", "ts": ts(n + 2), "received_at": ts(n + 2)}
        r = await c.post("/decide", json=end)
        check(r.status_code == 200, f"SESSION_END -> {r.status_code}")
    print(f"\n{'PASS' if not failures else 'FAIL'}: {len(failures)} failed check(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    sys.exit(asyncio.run(main(a.url, a.n, a.seed)))
