"""Replay docs/Night_Watch_Night_0.json against a running server and diff every answer.

    .venv/bin/python scripts/replay_night0.py [--url http://localhost:8000] [--seed-cache PATH]

Deliveries are sent in the file's order; an `ooo` wave is sent concurrently in the wave's order (the first
request waits for the missing seq). `--seed-cache PATH` writes the official reference compilation of the Night 0
rule texts to PATH (a rules cache): start the server with NIGHTWATCH_RULE_CACHE=PATH and it needs no LLM.
Exit status 0 only if every delivery matches (status and every field; `explanation` is not graded and ignored).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
NIGHT = json.loads((ROOT / "docs" / "Night_Watch_Night_0.json").read_text())


def seed_cache(path: Path) -> None:
    ref = {1: "p03_r1.json", 5: "p03_r2.json"}
    cache = {}
    for d in NIGHT["deliveries"]:
        ev = d["event"]
        if ev["seq"] not in ref:
            continue
        rules = (ev["config"]["rules"] if ev["type"] == "SESSION_START" else ev["rules"])["rules"]
        compiled = {r["id"]: r for r in json.loads((ROOT / "tests/fixtures" / ref[ev["seq"]]).read_text())["rules"]}
        for r in rules:
            c = compiled[r["id"]]
            cache[hashlib.sha256(r["text"].encode()).hexdigest()] = {
                "when": c["when"], "then": c["then"], "stop": c["stop"]}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache, sort_keys=True))
    print(f"seeded {len(cache)} compiled rules into {path}")


def run_suffix() -> str:
    return time.strftime("%H%M%S") + f"-{os.getpid() % 1000}"


def compare(expected: dict, got: dict, status_exp: int, status_got: int, tally: dict) -> list[str]:
    """Field-by-field comparison. Updates tally[dimension] = [passed, total]; returns the compact diff lines."""
    lines = []

    def check(dim, exp, act):
        t = tally.setdefault(dim, [0, 0])
        t[1] += 1
        if exp == act and type(exp) is type(act):
            t[0] += 1
        else:
            lines.append(f"{dim}: expected {json.dumps(exp, ensure_ascii=False)}, got {json.dumps(act, ensure_ascii=False)}")

    check("status", status_exp, status_got)
    if status_exp != 200 or status_got != 200:
        check("error", expected.get("error"), got.get("error"))
        return lines
    for dim in ("decision", "reason_codes", "matched_rules", "actions"):
        check(dim, expected.get(dim), got.get(dim))
    if "balance_after" in expected:
        check("balance_after", expected["balance_after"], got.get("balance_after"))
    for name, value in (expected.get("facts") or {}).items():
        check(f"fact {name}", value, (got.get("facts") or {}).get(name, "<absent>"))
    return lines


async def main(url: str, suffix: str) -> int:
    deliveries = NIGHT["deliveries"]
    sid = f"{deliveries[0]['event']['session_id']}-{suffix}"  # fresh session per run: reruns never collide
    by_seq = {d["event"]["seq"]: d for d in deliveries}
    tally: dict[str, list[int]] = {}
    mismatches = 0

    async def send(c, d, delay=0.0):
        await asyncio.sleep(delay)
        ev = dict(d["event"], session_id=sid)
        t0 = time.monotonic()
        r = await c.post("/decide", json=ev)
        lines = compare(d["body"], r.json(), d["status"], r.status_code, tally)
        return d, lines, time.monotonic() - t0

    results = []
    async with httpx.AsyncClient(base_url=url, timeout=10) as c:
        i = 0
        while i < len(deliveries):
            d = deliveries[i]
            if d["wave"] == "ooo":
                group = [x for x in deliveries[i:] if x["wave"] == "ooo"]
                order = next(w["order"] for w in NIGHT["waves"] if w["kind"] == "ooo")
                # concurrent, in the wave's arrival order, staggered by at most 100 ms
                results += await asyncio.gather(*(send(c, by_seq[sq], min(0.1, 0.05 * k)) for k, sq in enumerate(order)))
                i += len(group)
            else:
                results.append(await send(c, d))
                i += 1
    for d, lines, secs in results:
        ev = d["event"]
        print(f"seq {ev['seq']:>2} {ev['type']:<14} {'OK  ' if not lines else 'DIFF'} {secs * 1000:6.0f} ms")
        for line in lines:
            print("        ", line)
        mismatches += bool(lines)
    print(f"\nsession {sid}: {len(results) - mismatches}/{len(results)} deliveries match\n")
    print("checks passed per dimension:")
    for dim, (ok, total) in tally.items():
        print(f"  {dim:<34} {ok}/{total}")
    return 1 if mismatches else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--seed-cache", help="write the reference compilation of the Night 0 rules to this cache file and exit")
    a = ap.parse_args()
    if a.seed_cache:
        seed_cache(Path(a.seed_cache))
        sys.exit(0)
    sys.exit(asyncio.run(main(a.url, run_suffix())))
