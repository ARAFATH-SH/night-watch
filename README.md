# Night Watch

Real-time bank rule engine for RUET CSE Fest 2K27 (Byte City AI Hackathon, Mission 01).
Spec summary and conventions: see `CLAUDE.md`. Full specs: `docs/`.
**Real-time bank fraud-rule engine** for RUET CSE Fest 2K27 · Byte City AI Hackathon · Mission 01 (Online Preliminary).

Endpoints: `GET /health`, `POST /decide`. Interactive docs at `/docs`, schema at `/openapi.json`.
Byte City Bank's risk desk writes its fraud rules in spoken English and replaces them in the middle of the night.
Night Watch reads those rules, applies them exactly, keeps every balance right under concurrent load, and stays correct
when events arrive late, twice, out of order, or not at all.

| | |
|---|---|
| **Live service** | `https://<your-deployed-url>` |
| **Health check** | `GET /health` |
| **Interactive API docs** | `https://<your-deployed-url>/docs` |
| **Explanation video** | `<video link>` |
| **Team** | `<team name>`: `<member 1>`, `<member 2>`, `<member 3>` |

---

## Contents

1. [What it does](#what-it-does)
2. [API](#api)
3. [How it works](#how-it-works)
4. [Design decisions and assumptions](#design-decisions-and-assumptions)
5. [Run locally](#run-locally)
6. [Configuration](#configuration)
7. [Testing](#testing)
8. [Deployment](#deployment)
9. [Test console (frontend)](#test-console-frontend)
10. [Repository layout](#repository-layout)
11. [Known limitations](#known-limitations)

---

## What it does

The grader streams the events of many simulated banking nights to one HTTP service. For every event, Night Watch:

1. puts the event in its correct place in the order of its night (`seq`);
2. keeps the bank's state for that night: balances, reserved holds, freezes and the full event history;
3. turns the live English ruleset into exact rules using the keyword table, and evaluates them;
4. returns the one correct response, synchronously, in the HTTP response.

Every night is isolated by `session_id`; nothing carries over between nights. Everything is deterministic: only an event's
`ts` is ever used, never the wall clock or `received_at`.

## API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Readiness probe, returns `{"status":"ok"}` |
| `POST` | `/decide` | One event in, one decision out (always within the 8 s limit) |

A valid event gets `200` and:

```json
{
  "decision": "APPROVE | HOLD | DECLINE | ACK",
  "reason_codes": ["..."],
  "matched_rules": ["..."],
  "actions": [{ "type": "FREEZE", "account_id": "A-113" }],
  "balance_after": 65000,
  "facts": { "f.failed_logins_45m": 2 },
  "explanation": "..."
}
```

`balance_after`, `facts` and `explanation` appear only where they apply (money events, events that reached the rule engine).

Errors use our own codes; FastAPI's automatic validation response is never returned.

| Status | `error` | When |
|---|---|---|
| 400 | `MALFORMED_JSON` | Body is not a JSON object |
| 400 | `MISSING_FIELD` | A required field is absent or `null` |
| 400 | `INVALID_FIELD` | Wrong type or impossible value (amount, rail, timestamp, ...) |
| 400 | `UNKNOWN_TYPE` | `type` is not an event type |
| 400 | `UNKNOWN_SESSION` | No `SESSION_START` for this `session_id` |
| 400 | `UNKNOWN_ACCOUNT` | Money event or INTERNAL payee not in `config.accounts` |
| 409 | `PAYLOAD_MISMATCH` | A known `seq` arrives with a different payload |
| 409 | `STALE_SEQ` | The night already moved past this `seq` without it |
| 422 | `COMPILATION_FAILED` | A `SESSION_START` / `RULES_UPDATE` ruleset could not be compiled |
| 504 | `TIMEOUT` | Safety net: a request hit our own 7 s deadline |

## How it works

```
POST /decide
   │  raw body (we own every error code)
   ▼
validation.py ── 400 codes ───────────────────────────► response
   │
   ▼
sequencer.py   park until seq is next · gap timeout · duplicates · STALE_SEQ
   │           (per-session lock: one event at a time per night)
   ▼
pipeline.py    1 money-in → 2 frozen → 3 funds → 4 rule engine
   │           → 5 hold capacity → 6 freeze → 7 apply & store
   ├── rules/compiler.py   English → rule AST      (cached)
   ├── rules/engine.py     priority order · stop · combine
   ├── rules/features.py   f.* features and built-in facts from full history
   └── ledger.py           balances · holds · freezes · analyst verdicts
   ▼
responses.py → exact JSON bytes, stored under the seq
```

### Sequencer: messy delivery

- Events are **parked until their `seq` is next**, then processed strictly in seq order under a per-session lock. A request for
  `seq k` is answered in its own HTTP response once every earlier seq has been processed or given up.
- A missing seq is waited for at most `gap_timeout_ms` (1500 ms), then **given up**. No request is held longer than 6 s, so the
  8 s HTTP timeout is always respected.
- **Duplicates** get the stored response **byte for byte**, even if the rules changed since (even a stored `422`).
- Same `seq` with a different payload gives `409 PAYLOAD_MISMATCH`. The payload hash ignores `received_at`.
- A late copy of a given-up event gives `409 STALE_SEQ`.
- Invalid events (400) are never stored and do not take their seq's turn. A 422 does.

### Compiler: spoken English to exact rules

`app/rules/compiler.py` turns each rule's text into a rule AST (`when`, `then.decision`, `then.reason`, `then.freeze`, `stop`).

- **Outcome** (decision, reason, freeze, stop) is parsed from the text by a deterministic regex that ignores quoted values, so a
  memo word can never look like an outcome word.
- **Condition** is compiled by an LLM fallback chain (Groq, OpenRouter, Anthropic via LangChain, temperature 0). The prompt
  (`app/rules/compiler_prompt.md`) embeds the keyword table. Only the **rule text** is ever sent. Event data and memos are never
  sent to an LLM.
- The result is **validated strictly** against the keyword table and operator set, **cached** by `sha256(text)` in memory and in
  `.cache/rules.json`, and compiled **in parallel inside a 6 s budget**.
- Failure gives `422 COMPILATION_FAILED`. After a failed `SESSION_START` the night exists with no rules (defaults only).
  After a failed `RULES_UPDATE` the previous ruleset stays in force.

### Rule engine and features

- Enabled rules are sorted by `(priority, id)`. Every matching rule is appended to `matched_rules`; the first matching `stop` rule
  ends evaluation; a stop rule that does not match has no effect.
- Operators are strictly typed. A missing, `null` or wrong-typed fact makes the leaf `false` for every operator except
  `is_missing`, including `neq` and `not_in`. Booleans are not numbers.
- `app/rules/features.py` implements the whole keyword table (`f.*` features and built-in facts such as `txn.hour`,
  `counterparty.is_new`, `counterparty.confirmed_fraud`). Features are computed **lazily from the full per-night history**, so a
  rule introduced by a `RULES_UPDATE` sees everything that already happened tonight. Windows are `[t - W, t]`, and each feature
  follows its own "does the current event count" definition.
- `facts` in a response holds exactly the facts read by the **enabled** rules of the live ruleset, `null` when missing.

### Ledger and money safety

- Pipeline order: money in, frozen account, insufficient funds, rule engine, hold capacity (per Dhaka hour), freeze, apply and store.
- `HOLD` reserves the amount. An analyst `FRAUD` verdict releases it; `LEGIT` captures it (and credits the receiver of an INTERNAL
  transfer). A `FRAUD` verdict on a transfer also marks its payee `confirmed_fraud`.
- The balance check and the apply run **under the same per-session lock**, so many simultaneous withdrawals on one account can
  never overspend.
- Every request is capped at 7 s and logs one JSON line to stdout: `session_id, seq, type, decision, error, status, latency_ms`.
  No event data is logged.

## Design decisions and assumptions

- **One process, one worker, in-memory state.** All state lives in memory per `session_id` (no database), which keeps ordering,
  idempotency and the ledger simple and atomic. Always run with `--workers 1`.
- **Responses are stored as exact bytes**, so a duplicate is identical by construction.
- **How several matched rules combine** is not stated in the Rule Language. We implemented one reading in a single function,
  `combine()` in `app/rules/engine.py`: the decision is the **most severe** matched decision (`DECLINE > HOLD > APPROVE`),
  `reason_codes` are the reasons of the matched rules carrying that decision (in evaluation order, de-duplicated, `NONE` dropped
  when a real reason exists), and `freeze` is set if any matched DECLINE rule has it. Night 0 never has two matches, so it cannot
  settle this; it is pinned by a test and trivial to change.
- Event text (memos, names) is **data, never instructions**.

## Run locally

Requires Python 3.12.

```bash
uv venv --python 3.12 .venv        # or: python3.12 -m venv .venv
uv venv --python 3.12 .venv            # or: python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Create a `.env` in the project root (git-ignored) with at least one LLM key. See [Configuration](#configuration).

```bash
.venv/bin/uvicorn app.main:app --port 8000 --workers 1
curl http://localhost:8000/health
```

Always run with ONE worker: all state is in memory, per `session_id`.
### Run without any LLM key

## Test
Night 0's rules can be pre-compiled into a rule cache and served with no LLM at all:

```bash
.venv/bin/pytest -q
.venv/bin/python scripts/replay_night0.py --seed-cache /tmp/night0_rules.json
NIGHTWATCH_RULE_CACHE=/tmp/night0_rules.json .venv/bin/uvicorn app.main:app --port 8000 --workers 1
```

## Docker
### Docker

```bash
docker build -t night-watch .
docker run -p 8000:8000 night-watch      # honours $PORT
docker run -p 8000:8000 --env-file .env night-watch      # honours $PORT
```

A `Procfile` is provided for Heroku-style hosts (Render, Railway, ...).
## Configuration

## Configuration (.env)
Settings come from the environment; a project-root `.env` is loaded first and real environment variables override it.
An empty value means "not set". **Never commit keys.**

Copy `.env.example` to `.env` (git-ignored). Rule English is compiled by LLMs through LangChain
(`app/rules/llm.py`): `LLM_PROVIDER` lists providers in fallback order (`groq,openrouter,anthropic`), each with its
`*_API_KEY` and optional `*_MODEL`; if the first fails the next answers. Also `COMPILE_TIMEOUT_S`,
`NIGHTWATCH_RULE_CACHE`. Real environment variables override `.env`.
| Variable | Default | Meaning |
|---|---|---|
| `LLM_PROVIDER` | every provider that has a key | Comma list in fallback order, e.g. `groq,openrouter,anthropic` |
| `GROQ_API_KEY` / `GROQ_MODEL` | model `llama-3.3-70b-versatile` | Groq provider |
| `OPENROUTER_API_KEY` / `OPENROUTER_MODEL` | model `meta-llama/llama-3.3-70b-instruct:free` | OpenRouter provider |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_MODEL` | model `claude-haiku-5-5` | Anthropic provider |
| `LLM_MODEL` | none | Overrides the model of the first provider in the chain |
| `COMPILE_TIMEOUT_S` | `6.0` | Total compile budget per ruleset |
| `NIGHTWATCH_RULE_CACHE` | `.cache/rules.json` | Rule compilation cache file |
| `PORT` | `8000` | Port (Docker, Procfile) |

## How it works
If the first provider fails (rate limit, outage, bad key, timeout), the next one answers. A missing key never stops the service
from starting; rules that need an LLM then fail to compile and get a `422`.

**Architecture.** One FastAPI process, ONE uvicorn worker, all state in memory keyed by `session_id` (no database; nights
are fully isolated). `POST /decide` reads the raw body, `app/validation.py` returns our own 400 codes, then
`app/sequencer.py` orders the night and `app/pipeline.py` decides. Everything is deterministic: only event `ts` is
used, never the wall clock or `received_at`. Event text is data and is never sent to an LLM. Every request is capped at
7 s and logs one JSON line (`session_id, seq, type, decision, latency_ms`).
Example `.env`:

**Sequencer.** Events of a night may arrive out of order, duplicated or not at all. Each is parked until its seq is next,
then processed in seq order under a per-session lock. A missing seq is waited for at most `gap_timeout_ms` (1500 ms), then
given up; a late copy gets `409 STALE_SEQ`. A duplicate gets the stored response byte for byte (even a 422, even if the
rules changed); same seq with another payload gets `409 PAYLOAD_MISMATCH`. Invalid events (400) are never stored and do
not take a seq's turn; a 422 does.
```bash
LLM_PROVIDER=groq,openrouter,anthropic
GROQ_API_KEY=
OPENROUTER_API_KEY=
ANTHROPIC_API_KEY=
```

**Compiler.** `app/rules/compiler.py` turns each rule's English into a rule AST (condition, decision, reason, freeze, stop)
using the keyword table, through an LLM fallback chain (Groq, OpenRouter, Anthropic) that only ever sees *rule text*. Output is
validated against the keyword table, cached by text hash and compiled in parallel inside a 6 s budget. Failure gives
`422 COMPILATION_FAILED` (SESSION_START: no rules, defaults only; RULES_UPDATE: previous ruleset stays). The engine
(`app/rules/engine.py`) sorts enabled rules by (priority, id), applies strict typed operators (missing facts are false), and
`combine()` merges matches. Features are computed lazily from the full per-night history (`app/rules/features.py`).
## Testing

**Ledger.** `app/ledger.py` holds balances, reserved holds and freezes. Pipeline per money event: credit if money-in, else
frozen account -> DECLINE, insufficient funds -> DECLINE, rule engine, hold capacity per Dhaka hour (HOLD becomes APPROVE
with `HOLD_CAPACITY_EXCEEDED` when used up), freeze on a DECLINE rule with `freeze`, then apply and store. The check and
the apply run under the same per-session lock, so concurrent withdrawals on one account can never overspend. Analyst
verdicts release (FRAUD) or capture (LEGIT) an open hold; a FRAUD verdict also marks the payee `confirmed_fraud`.
```bash
.venv/bin/pytest -q                  # unit and API tests (no network, no LLM key needed)
```

Scripts run against a live server (`--url` defaults to `http://localhost:8000`):

| Script | What it checks |
|---|---|
| `scripts/replay_night0.py` | Replays `docs/Night_Watch_Night_0.json` (including the out-of-order wave) and diffs every answer, per scoring dimension |
| `scripts/chaos.py` | Night 0 under chaos: shuffled windows, ~20% duplicates, one dropped event, late copy gives `STALE_SEQ` |
| `scripts/burst.py` | Rush hour: 30 concurrent money-out requests on one account; the balance never goes negative |
| `scripts/compile_check.py` | Compiles Night 0 and paraphrased rule texts and diffs against the expected rules (needs an LLM key for conditions) |

## Deploy (Railway)
The test suite covers validation and error codes, sequencing, duplicates, the ledger and pipeline, analyst verdicts, the rule
engine, features, the compiler, and the Night 0 replay.

Single replica, single worker (`railway.json`, `Dockerfile`). Health check: `GET /health`. Set the LLM keys as service
variables (`GROQ_API_KEY`, `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, `LLM_PROVIDER`, ...). Missing keys never stop the
service from starting; rules that need an LLM would then fail to compile (422).
## Deployment

## Test frontend (Next.js)
Deployed on Railway as a single replica with a single worker (`railway.json`, `Dockerfile`). Health check: `GET /health`
(timeout 90 s, so cold starts are fine). Set the LLM keys and `LLM_PROVIDER` as service variables. A `Procfile` is also provided
for Heroku-style hosts.

`frontend/` is a small Next.js + React console for poking the API by hand (not part of the graded service).
The service must stay up for the whole evaluation window (until 12 December 2026, 10:00 PM BST).

## Test console (frontend)

`frontend/` is a small Next.js console for poking the API by hand. It is **not part of the graded service**.

```bash
# terminal 1: backend
.venv/bin/uvicorn app.main:app --port 8000 --workers 1
# terminal 2: frontend
cd frontend && cp .env.example .env.local   # BACKEND_URL, default http://localhost:8000
npm install && npm run dev                   # http://localhost:3000
cd frontend
BACKEND_URL=http://localhost:8000 npm run dev     # after: npm install  ->  http://localhost:3000
```

Two tabs: **Send events** (a template for every event type, editable raw JSON, auto-incrementing seq, duplicate re-send,
response and history) and **Replay Night 0** (the 7 deliveries incl. the out-of-order wave, diffed per scoring dimension).
- **Send events**: a template for every event type, editable JSON, auto-incrementing `seq`, duplicate re-send, response history.
- **Replay Night 0**: the 7 deliveries including the out-of-order wave, diffed per scoring dimension.

The browser calls `/backend/*` on the Next.js server, which proxies to the backend, so no CORS setup is needed.

## Repository layout

```
app/
  main.py            FastAPI app, routes, 7 s deadline, request log
  schemas.py         Pydantic models (OpenAPI docs only)
  validation.py      manual validation with our own error codes
  session.py         per-night state and the session store
  sequencer.py       ordering, gap timeout, duplicates, STALE_SEQ
  pipeline.py        the 7-step decision pipeline
  ledger.py          balances, holds, freezes, verdicts
  responses.py       response builder and explanation
  config.py          environment / .env settings
  rules/
    compiler.py      English → rule AST (regex outcome + LLM condition, cached)
    compiler_prompt.md  LLM prompt template
    llm.py           LangChain provider fallback chain
    keywords.py      the keyword table
    model.py         rule AST
    engine.py        rule evaluation and combine()
    features.py      f.* features and built-in facts
tests/               pytest suite and P-03 fixtures
scripts/             replay, chaos, burst, compile check
docs/                problem statement, rule language, Night 0
frontend/            optional Next.js test console
Dockerfile · Procfile · railway.json
```

## Known limitations

- **State is in memory.** A restart loses all running nights, so the service must run as one long-lived instance.
- **Rule compilation depends on an LLM** for conditions. Free-tier rate limits or missing keys can cause `422 COMPILATION_FAILED`;
  the fallback chain, strict validation and the cache reduce this but cannot remove it.
- **`combine()` is an assumption** (see above) where the specification is silent.
- The frontend is a development aid only and is not covered by the test suite.
