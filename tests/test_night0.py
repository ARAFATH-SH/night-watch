"""Night 0 end to end through the app: ordering wave, RULES_UPDATE, and the seq 6 facts of PS/RL 1.7.

The model is faked with the reference compilation of each Night 0 rule text (tests/fixtures/p03_r*.json),
so this checks the engine, the features and the pipeline, not the model."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.main import app
from app.rules import compiler
from app.session import store

ROOT = Path(__file__).resolve().parent.parent
NIGHT = json.loads((ROOT / "docs" / "Night_Watch_Night_0.json").read_text())


def reference_conditions():
    ref = {1: "p03_r1.json", 5: "p03_r2.json"}
    out = {}
    for d in NIGHT["deliveries"]:
        ev = d["event"]
        if ev["seq"] in ref:
            rules = (ev["config"]["rules"] if ev["type"] == "SESSION_START" else ev["rules"])["rules"]
            compiled = {r["id"]: r for r in json.loads((ROOT / "tests/fixtures" / ref[ev["seq"]]).read_text())["rules"]}
            for r in rules:
                out[r["text"]] = compiled[r["id"]]["when"]
    return out


@pytest.fixture(autouse=True)
def reference_model(monkeypatch):
    conds = reference_conditions()

    async def fn(text, want):
        return json.dumps({"when": conds[text]})
    monkeypatch.setattr(compiler, "llm", fn)
    store.clear()
    yield
    store.clear()


async def test_night_zero_replay():
    by_seq = {d["event"]["seq"]: d for d in NIGHT["deliveries"]}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        async def send(seq):
            r = await c.post("/decide", json=by_seq[seq]["event"])
            expected = by_seq[seq]["body"]
            got = r.json()
            assert r.status_code == by_seq[seq]["status"], seq
            got.pop("explanation", None)
            expected = {k: v for k, v in expected.items() if k != "explanation"}
            assert got == expected, seq
            return got

        await send(1)
        await send(2)
        await asyncio.gather(send(4), send(3))  # the out-of-order wave: 4 waits for 3
        await send(5)
        body = await send(6)
        assert body["facts"] == {"f.mins_since_sim_swap": 15, "counterparty.is_new": True,
                                 "f.out_count_10m": 0, "f.failed_logins_45m": 2}
        await send(7)
