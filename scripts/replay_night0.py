"""Replay docs/Night_Watch_Night_0.json against a running server and diff every answer.

    .venv/bin/python scripts/replay_night0.py [--url http://127.0.0.1:8000] [--seed-cache PATH]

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
import sys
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


def diff(expected, got, path=""):
    if isinstance(expected, dict) and isinstance(got, dict):
        out = []
        for k in sorted(set(expected) | set(got)):
            if k == "explanation":
                continue
            out += diff(expected.get(k, "<absent>"), got.get(k, "<absent>"), f"{path}.{k}")
        return out
    return [] if expected == got and type(expected) is type(got) else [f"{path}: expected {expected!r}, got {got!r}"]


async def main(url: str) -> int:
    session = NIGHT["deliveries"][0]["event"]["session_id"]
    deliveries = NIGHT["deliveries"]
    wave_of = {d["event"]["seq"]: d for d in deliveries}
    problems = 0
    async with httpx.AsyncClient(base_url=url, timeout=10) as c:
        async def send(d):
            r = await c.post("/decide", json=d["event"])
            d_diffs = [] if r.status_code == d["status"] else [f"status: expected {d['status']}, got {r.status_code}"]
            d_diffs += diff(d["body"], r.json())
            return d, r.json(), d_diffs

        results = []
        i = 0
        while i < len(deliveries):
            d = deliveries[i]
            if d["wave"] == "ooo":
                group = [x for x in deliveries[i:] if x["wave"] == "ooo"]
                order = next(w["order"] for w in NIGHT["waves"] if w["kind"] == "ooo")
                results += await asyncio.gather(*(send(wave_of[s]) for s in order))
                i += len(group)
            else:
                results.append(await send(d))
                i += 1
    for d, body, d_diffs in results:
        ev = d["event"]
        print(f"seq {ev['seq']:>2} {ev['type']:<14} {'OK' if not d_diffs else 'DIFF'}")
        for line in d_diffs:
            print("     ", line)
        problems += bool(d_diffs)
    print(f"\nsession {session}: {len(results) - problems}/{len(results)} deliveries match")
    return 1 if problems else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--seed-cache")
    a = ap.parse_args()
    if a.seed_cache:
        seed_cache(Path(a.seed_cache))
        sys.exit(0)
    sys.exit(asyncio.run(main(a.url)))
