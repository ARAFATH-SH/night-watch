"""FastAPI app: routes and exception handlers."""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, Response

from app.rules import compiler
from app.sequencer import handle_event
from app.session import store
from app.validation import ValidationError, validate_event
from app.schemas import (
    EVENT_MODELS, TRANSFER_EXAMPLE, DecisionResponse, ErrorResponse, HealthResponse,
)

DESCRIPTION = """
**Night Watch** is Byte City Bank's real-time rule engine (RUET CSE Fest 2K27, Mission 01).

For every event of a simulated night it restores the order of the night, keeps balances/holds/freezes,
compiles the English ruleset into exact rules, runs the 7-step decision pipeline and returns exactly one
response synchronously.

* `GET /health` - readiness probe.
* `POST /decide` - one event in, one decision out (within 8 s). Errors use our own codes
  (`400`, `409`, `422`); FastAPI's automatic validation error is never returned.
"""

HARD_DEADLINE_S = 7.0  # no request may take longer (the grader's HTTP timeout is 8 s)

# One JSON object per line on stdout (Railway shows stdout as logs). Logs only these fields, never event data.
reqlog = logging.getLogger("nightwatch.request")
if not reqlog.handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(message)s"))
    reqlog.addHandler(_h)
    reqlog.setLevel(logging.INFO)
    reqlog.propagate = False


def _log_request(raw: bytes, status: int, body: bytes, started: float, event: dict[str, Any] | None = None) -> None:
    """Structured log line: session_id, seq, type, decision (or error code), status, latency_ms."""
    try:
        ev = event if event is not None else json.loads(raw)
        ev = ev if isinstance(ev, dict) else {}
    except Exception:
        ev = {}
    try:
        out = json.loads(body)
    except Exception:
        out = {}
    reqlog.info(json.dumps({
        "session_id": ev.get("session_id"), "seq": ev.get("seq"), "type": ev.get("type"),
        "decision": out.get("decision"), "error": out.get("error"), "status": status,
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
    }, default=str))


log = logging.getLogger("nightwatch.main")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Warm up BEFORE the first request: the LLM client libraries take seconds (tens of seconds on a cold
    # container) to import, and that import is synchronous, so done lazily inside the first compile it blocks
    # the event loop past the 8 s limit (the compile timeout cannot fire while the loop is blocked).
    compiler.warm_up()
    log.info("LLM chain: %s", compiler.llm_description())
    yield


app = FastAPI(title="Night Watch", version="0.1.0", description=DESCRIPTION, lifespan=lifespan)

_REQUEST_BODY = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {"oneOf": [{"$ref": f"#/components/schemas/{m.__name__}"} for m in EVENT_MODELS]},
            "example": TRANSFER_EXAMPLE,
        }
    },
}


@app.get("/health", response_model=HealthResponse, summary="Readiness probe")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/debug/compile", summary="Rule compiler status and recent compile failures (diagnostics only)")
async def debug_compile() -> dict[str, Any]:
    from app.rules import llm as llm_layer
    return {
        "llm_chain": compiler.llm_description(),
        "provider_timeout_s": llm_layer.provider_timeout(),
        "total_timeout_s": compiler.TOTAL_TIMEOUT_S,
        "cached_rule_texts": len(compiler._memory),
        "recent_failures": list(reversed(compiler.recent_failures)),
    }


@app.get("/debug/providers", summary="Test each LLM provider now (diagnostics only; sends no rule or event data)")
async def debug_providers() -> dict[str, Any]:
    from app.rules import llm as llm_layer
    return {"providers": await llm_layer.probe()}


@app.post(
    "/decide",
    response_model=DecisionResponse,
    response_model_exclude_none=True,
    summary="Decide one event",
    description="Send exactly one event of a night; the body is read raw and validated manually.",
    openapi_extra={"requestBody": _REQUEST_BODY},
    responses={
        200: {"model": DecisionResponse, "description": "Decision for a valid event"},
        400: {"model": ErrorResponse, "description": "MALFORMED_JSON, MISSING_FIELD, INVALID_FIELD, "
                                                      "UNKNOWN_TYPE, UNKNOWN_SESSION, UNKNOWN_ACCOUNT"},
        409: {"model": ErrorResponse, "description": "PAYLOAD_MISMATCH or STALE_SEQ"},
        422: {"model": ErrorResponse, "description": "COMPILATION_FAILED (SESSION_START / RULES_UPDATE only)"},
    },
)
async def decide(request: Request) -> Response:
    started = time.perf_counter()
    raw = await request.body()  # raw body: we own every error code
    try:
        event = validate_event(raw, store)
    except ValidationError as exc:
        status = 409 if exc.code in ("PAYLOAD_MISMATCH", "STALE_SEQ") else 400
        body = json.dumps({"error": exc.code}).encode()
        _log_request(raw, status, body, started)
        return Response(content=body, status_code=status, media_type="application/json")
    task = asyncio.ensure_future(handle_event(store, event))  # not cancelled on timeout: a half-applied event is worse
    try:
        status, body = await asyncio.wait_for(asyncio.shield(task), HARD_DEADLINE_S)
    except asyncio.TimeoutError:
        body = json.dumps({"error": "TIMEOUT"}).encode()
        _log_request(raw, 504, body, started, event)
        return Response(content=body, status_code=504, media_type="application/json")
    _log_request(raw, status, body, started, event)
    return Response(content=body, status_code=status, media_type="application/json")  # stored bytes, verbatim


@app.exception_handler(RequestValidationError)
async def _validation_safety_net(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)


def custom_openapi() -> dict[str, Any]:
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(title=app.title, version=app.version, description=app.description, routes=app.routes)
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    # Event models are referenced only from openapi_extra, so FastAPI does not register them itself.
    for model in EVENT_MODELS:
        js = model.model_json_schema(ref_template="#/components/schemas/{model}")
        for name, sub in js.pop("$defs", {}).items():
            components.setdefault(name, sub)
        components[model.__name__] = js
    # get_openapi() drops nulls, but `first_seen: null` is a required key of the example: set it afterwards.
    schema["paths"]["/decide"]["post"]["requestBody"]["content"]["application/json"]["example"] = TRANSFER_EXAMPLE
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi  # type: ignore[method-assign]
