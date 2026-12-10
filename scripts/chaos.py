"""Night 0 under chaos: shuffle within small windows, duplicate ~20% of the events, drop one event.

    .venv/bin/python scripts/chaos.py [--url http://localhost:8000] [--seed 7] [--drop 3]

Checks (the service must answer every request within 8 s, and consistently):
  * every non-dropped event gets its answer (200), SESSION_START answered alone first;
  * every duplicate is byte-for-byte the first answer;
  * the dropped seq is given up after gap_timeout_ms (the events behind it are still answered), and its late copy,
    sent >= 4 s after the slot was given up, is 409 STALE_SEQ.
Needs a server that can compile the Night 0 rules (an LLM key, or a cache seeded with replay_night0.py --seed-cache).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
NIGHT = json.loads((ROOT / "docs" / "Night_Watch_Night_0.json").read_text())


async def main(url: str, seed: int, drop: int) -> int:
    rng = random.Random(seed)
    sid = f"S-014-chaos-{int(time.time()) % 100000}-{seed}"
    events = {d["event"]["seq"]: dict(d["event"], session_id=sid) for d in NIGHT["deliveries"]}
    last = max(events)
    gap_ms = events[1]["config"]["gap_timeout_ms"]
    failures: list[str] = []

    def check(ok: bool, msg: str) -> None:
        print(("  ok   " if ok else "  FAIL ") + msg)
        if not ok:
            failures.append(msg)

    seqs = [s for s in range(2, last + 1) if s != drop]
    # shuffle inside windows of 3 (neighbours swap, nothing travels far)
    order = []
    for i in range(0, len(seqs), 3):
        w = seqs[i:i + 3]
        rng.shuffle(w)
        order += w
    dups = rng.sample(order, max(1, round(0.2 * len(order))))
    print(f"session {sid}: drop seq {drop}, arrival order {order}, duplicated {sorted(dups)}")

    answers: dict[int, list[tuple[int, bytes, float]]] = {}
    async with httpx.AsyncClient(base_url=url, timeout=10) as c:
        async def send(seq, delay):
            await asyncio.sleep(delay)
            t0 = time.monotonic()
            r = await c.post("/decide", json=events[seq])
            answers.setdefault(seq, []).append((r.status_code, r.content, time.monotonic() - t0))

        r = await c.post("/decide", json=events[1])
        check(r.status_code == 200, f"SESSION_START alone -> {r.status_code}")
        t_start = time.monotonic()
        # the rush: everything at once, staggered by at most 100 ms, duplicates right behind their originals
        tasks, k = [], 0
        for seq in order:
            tasks.append(send(seq, min(0.1, 0.012 * k)))
            if seq in dups:
                tasks.append(send(seq, min(0.1, 0.012 * k + 0.02)))
            k += 1
        await asyncio.gather(*tasks)
        elapsed = time.monotonic() - t_start

        print("\nresults:")
        check(elapsed < 8, f"the whole rush answered in {elapsed:.2f} s (< 8 s)")
        for seq in order:
            got = answers.get(seq, [])
            check(bool(got) and all(s == 200 for s, _, _ in got), f"seq {seq}: answered 200 ({len(got)} request(s))")
            check(all(t < 8 for _, _, t in got), f"seq {seq}: every answer within 8 s")
            if len(got) > 1:
                check(len({b for _, b, _ in got}) == 1, f"seq {seq}: duplicate is byte-identical to the first answer")
        waited = max((t for g in answers.values() for _, _, t in g), default=0)
        check(waited >= gap_ms / 1000 * 0.9, f"held-back requests waited {waited:.2f} s for the gap (>= ~{gap_ms} ms)")

        # a late copy of the dropped event, >= 4 s after its slot was given up
        print(f"\nwaiting 4.2 s, then sending the late copy of seq {drop} ...")
        await asyncio.sleep(4.2)
        r = await c.post("/decide", json=events[drop])
        check((r.status_code, r.json()) == (409, {"error": "STALE_SEQ"}), f"late copy of seq {drop} -> {r.status_code} {r.text.strip()}")
        mutated = dict(events[drop], ts="2030-01-01T00:00:00+06:00")
        r = await c.post("/decide", json=mutated)
        check(r.status_code == 409 and r.json() == {"error": "STALE_SEQ"}, "late copy with another payload -> STALE_SEQ (nothing stored to compare)")
        # a duplicate of an answered event now still replays the stored answer
        first = answers[order[0]][0][1]
        r = await c.post("/decide", json=events[order[0]])
        check(r.content == first, f"re-sent seq {order[0]} still returns the stored answer")
        r = await c.post("/decide", json=dict(events[order[0]], ts="2030-01-01T00:00:00+06:00"))
        check(r.status_code == 409 and r.json() == {"error": "PAYLOAD_MISMATCH"}, "same seq, other payload -> PAYLOAD_MISMATCH")
    print(f"\n{'PASS' if not failures else 'FAIL'}: {len(failures)} failed check(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--drop", type=int, default=3, help="seq to drop (2..6)")
    a = ap.parse_args()
    sys.exit(asyncio.run(main(a.url, a.seed, a.drop)))
