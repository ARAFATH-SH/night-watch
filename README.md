# Night Watch

Real-time bank rule engine for RUET CSE Fest 2K27 (Byte City AI Hackathon, Mission 01).
Spec summary and conventions: see `CLAUDE.md`. Full specs: `docs/`.

Endpoints: `GET /health`, `POST /decide`. Interactive docs at `/docs`, schema at `/openapi.json`.

## Run locally

```bash
uv venv --python 3.12 .venv        # or: python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --port 8000 --workers 1
```

Always run with ONE worker: all state is in memory, per `session_id`.

## Test

```bash
.venv/bin/pytest -q
```

## Docker

```bash
docker build -t night-watch .
docker run -p 8000:8000 night-watch      # honours $PORT
```

A `Procfile` is provided for Heroku-style hosts (Render, Railway, ...).

## Configuration (.env)

Copy `.env.example` to `.env` (git-ignored). Rule English is compiled by LLMs through LangChain
(`app/rules/llm.py`): `LLM_PROVIDER` lists providers in fallback order (`groq,openrouter,anthropic`), each with its
`*_API_KEY` and optional `*_MODEL`; if the first fails the next answers. Also `COMPILE_TIMEOUT_S`,
`NIGHTWATCH_RULE_CACHE`. Real environment variables override `.env`.

## How it works

**Architecture.** One FastAPI process, ONE uvicorn worker, all state in memory keyed by `session_id` (no database; nights
are fully isolated). `POST /decide` reads the raw body, `app/validation.py` returns our own 400 codes, then
`app/sequencer.py` orders the night and `app/pipeline.py` decides. Everything is deterministic: only event `ts` is
used, never the wall clock or `received_at`. Event text is data and is never sent to an LLM. Every request is capped at
7 s and logs one JSON line (`session_id, seq, type, decision, latency_ms`).

**Sequencer.** Events of a night may arrive out of order, duplicated or not at all. Each is parked until its seq is next,
then processed in seq order under a per-session lock. A missing seq is waited for at most `gap_timeout_ms` (1500 ms), then
given up; a late copy gets `409 STALE_SEQ`. A duplicate gets the stored response byte for byte (even a 422, even if the
rules changed); same seq with another payload gets `409 PAYLOAD_MISMATCH`. Invalid events (400) are never stored and do
not take a seq's turn; a 422 does.

**Compiler.** `app/rules/compiler.py` turns each rule's English into a rule AST (condition, decision, reason, freeze, stop)
using the keyword table, through an LLM fallback chain (Groq, OpenRouter, Anthropic) that only ever sees *rule text*. Output is
validated against the keyword table, cached by text hash and compiled in parallel inside a 6 s budget. Failure gives
`422 COMPILATION_FAILED` (SESSION_START: no rules, defaults only; RULES_UPDATE: previous ruleset stays). The engine
(`app/rules/engine.py`) sorts enabled rules by (priority, id), applies strict typed operators (missing facts are false), and
`combine()` merges matches. Features are computed lazily from the full per-night history (`app/rules/features.py`).

**Ledger.** `app/ledger.py` holds balances, reserved holds and freezes. Pipeline per money event: credit if money-in, else
frozen account -> DECLINE, insufficient funds -> DECLINE, rule engine, hold capacity per Dhaka hour (HOLD becomes APPROVE
with `HOLD_CAPACITY_EXCEEDED` when used up), freeze on a DECLINE rule with `freeze`, then apply and store. The check and
the apply run under the same per-session lock, so concurrent withdrawals on one account can never overspend. Analyst
verdicts release (FRAUD) or capture (LEGIT) an open hold; a FRAUD verdict also marks the payee `confirmed_fraud`.

## Deploy (Railway)

Single replica, single worker (`railway.json`, `Dockerfile`). Health check: `GET /health`. Set the LLM keys as service
variables (`GROQ_API_KEY`, `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, `LLM_PROVIDER`, ...). Missing keys never stop the
service from starting; rules that need an LLM would then fail to compile (422).

## Deploy (Render)

`render.yaml` is a Blueprint: Render dashboard -> New -> Blueprint -> pick this repo. It builds the `Dockerfile`
(one uvicorn worker on `$PORT`), one paid instance (free ones sleep), health check `/health`, auto-deploy off. Enter the
three API keys when prompted. Use ONE host per night: Railway and Render keep separate in-memory state.

## Test frontend (Next.js)

`frontend/` is a small Next.js + React console for poking the API by hand (not part of the graded service).

```bash
# terminal 1: backend
.venv/bin/uvicorn app.main:app --port 8000 --workers 1
# terminal 2: frontend
cd frontend && cp .env.example .env.local   # BACKEND_URL, default http://localhost:8000
npm install && npm run dev                   # http://localhost:3000
```

Two tabs: **Send events** (a template for every event type, editable raw JSON, auto-incrementing seq, duplicate re-send,
response and history) and **Replay Night 0** (the 7 deliveries incl. the out-of-order wave, diffed per scoring dimension).
The browser calls `/backend/*` on the Next.js server, which proxies to the backend, so no CORS setup is needed.
