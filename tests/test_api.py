import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.schemas import EVENT_MODELS, TRANSFER_EXAMPLE

from app.session import store

client = TestClient(app)


@pytest.fixture(autouse=True)
def night():
    """Session S-014 of the PS 7.8 example, with its account A-113."""
    store.clear()
    start = {"session_id": "S-014", "seq": 1, "type": "SESSION_START",
             "ts": "2026-12-10T22:00:00+06:00", "received_at": "2026-12-10T22:00:00+06:00",
             "config": {"night_start": "2026-12-10T22:00:00+06:00", "night_end": "2026-12-11T06:00:00+06:00",
                        "hold_capacity_per_hour": 2, "gap_timeout_ms": 1500,
                        "accounts": [{"account_id": "A-113", "customer_id": "C-113", "balance": 80000}],
                        "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"},
                                  "rules": []}}}
    assert client.post("/decide", json=start).status_code == 200
    yield
    store.clear()
STUB = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_health_rejects_post():
    assert client.post("/health").status_code == 405


def test_decide_stub_with_example_event():
    r = client.post("/decide", json={**TRANSFER_EXAMPLE, "seq": 2})
    assert r.status_code == 200
    body = r.json()  # real pipeline: 80000 - 15000
    assert (body["decision"], body["reason_codes"], body["balance_after"]) == ("APPROVE", ["NONE"], 65000)


@pytest.mark.parametrize("body", [b"", b"not json", b"[1,2]", b'{"seq":"x"}', b"\xff\xfe"])
def test_decide_never_returns_fastapi_422(body):
    """The route reads the raw body itself, so no input may yield FastAPI's automatic 422."""
    r = client.post("/decide", content=body, headers={"content-type": "application/json"})
    assert r.status_code != 422
    assert r.headers["content-type"].startswith("application/json")


def test_decide_ignores_content_type():
    r = client.post("/decide", content=json.dumps({**TRANSFER_EXAMPLE, "seq": 2}),
                    headers={"content-type": "text/plain"})
    assert r.status_code == 200


def test_unknown_route_404():
    assert client.get("/nope").status_code == 404


def test_openapi_metadata_and_responses():
    spec = client.get("/openapi.json").json()
    assert spec["info"]["title"] == "Night Watch"
    assert spec["info"]["version"]
    assert spec["info"]["description"]
    post = spec["paths"]["/decide"]["post"]
    assert {"200", "400", "409", "422"} <= set(post["responses"])
    # FastAPI's auto-generated 422 validation response must not be documented
    assert "HTTPValidationError" not in json.dumps(spec)


def test_openapi_request_body_oneof_and_example():
    spec = client.get("/openapi.json").json()
    content = spec["paths"]["/decide"]["post"]["requestBody"]["content"]["application/json"]
    refs = [o["$ref"].rsplit("/", 1)[1] for o in content["schema"]["oneOf"]]
    assert refs == [m.__name__ for m in EVENT_MODELS]
    assert len(refs) == 15
    for name in refs:
        assert name in spec["components"]["schemas"]  # every $ref resolves
    assert content["example"] == TRANSFER_EXAMPLE
