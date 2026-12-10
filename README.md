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
