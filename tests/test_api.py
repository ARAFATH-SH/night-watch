import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.schemas import EVENT_MODELS, TRANSFER_EXAMPLE

client = TestClient(app)
STUB = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_health_rejects_post():
    assert client.post("/health").status_code == 405


def test_decide_stub_with_example_event():
    r = client.post("/decide", json=TRANSFER_EXAMPLE)
    assert r.status_code == 200
    assert r.json() == STUB


@pytest.mark.parametrize("body", [b"", b"not json", b"[1,2]", b'{"seq":"x"}', b"\xff\xfe"])
def test_decide_never_returns_fastapi_422(body):
    """The route reads the raw body itself, so no input may yield FastAPI's automatic 422."""
    r = client.post("/decide", content=body, headers={"content-type": "application/json"})
    assert r.status_code != 422
    assert r.headers["content-type"].startswith("application/json")


def test_decide_ignores_content_type():
    r = client.post("/decide", content=json.dumps(TRANSFER_EXAMPLE), headers={"content-type": "text/plain"})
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
