"""Send docs/hold_check_payloads.json to a running server and check every answer.

    .venv/Scripts/python scripts/hold_check.py [--url http://localhost:8000]

Night 0 (failed logins + SIM swap -> the 15000 transfer is HELD, balance 80000 -> 65000), then a duplicate of the
held transfer, an analyst FRAUD verdict (the hold is released) and a bill payment that shows the balance (79000).
A fresh session_id is used on every run.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import httpx

PAYLOADS = Path(__file__).resolve().parent.parent / "docs" / "hold_check_payloads.json"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000")
    a = ap.parse_args()
    steps = json.loads(PAYLOADS.read_text(encoding="utf-8"))
    sid = f"S-HOLD-{int(time.time())}"
    all_ok = True
    with httpx.Client(base_url=a.url, timeout=10) as c:
        for s in steps:
            ev = dict(s["send"], session_id=sid)
            r = c.post("/decide", content=json.dumps(ev))
            body = r.json()
            bad = [k for k, v in s["expect"].items() if body.get(k, "<absent>") != v]
            if r.status_code != s["expect_status"]:
                bad.append("status")
            all_ok &= not bad
            got = body.get("decision", body.get("error"))
            print(f"seq {ev['seq']} {ev['type']:15} {r.status_code} {got:8} balance_after={body.get('balance_after')}"
                  f"  {'OK' if not bad else 'MISMATCH in ' + ', '.join(bad)}")
            for k in bad:
                if k != "status":
                    print(f"      {k}: expected {s['expect'][k]!r}, got {body.get(k, '<absent>')!r}")
    print(f"\nsession {sid}: " + ("ALL OK" if all_ok else "SOME MISMATCH"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
