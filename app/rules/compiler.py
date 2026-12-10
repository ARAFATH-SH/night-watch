"""English -> rule AST (RL section 1.7, 1.8).

Outcome parts (decision, reason, freeze, stop) are parsed from the rule text by regex: deterministic and free.
The CONDITION is compiled by an LLM (Groq / OpenRouter free tiers, or Anthropic) from the rule TEXT ONLY (never event data), temperature 0,
validated strictly, and cached by sha256(text) in memory and in `.cache/rules.json` (so a restart or a repeated
ruleset costs nothing and always gives the same rule). Any rule that cannot be compiled raises CompilationError
for the whole ruleset (the caller answers 422 COMPILATION_FAILED, RL 1.8).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import unicodedata
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable

from app import config
from app.rules import keywords
from app.rules import llm as llm_layer
from app.rules.model import (
    DECISIONS, OPS, REASONS, AllOf, AnyOf, CompiledRuleset, Leaf, Not, Rule, Then,
    condition_from_dict, condition_to_dict,
)

log = logging.getLogger("nightwatch.compiler")

TOTAL_TIMEOUT_S = config.get_float("COMPILE_TIMEOUT_S", 6.0)  # the whole ruleset; compile time counts toward the 8 s limit of the request
MAX_NESTING = 5
CACHE_PATH = Path(config.get("NIGHTWATCH_RULE_CACHE", ".cache/rules.json"))
SEED_PATH = Path(__file__).with_name("seed_rules.json")


class CompilationError(Exception):
    pass


def default_only(raw: dict[str, Any]) -> CompiledRuleset:
    """A ruleset with no rules: every event reaching the engine gets the default (RL 1.8)."""
    default = raw.get("default") if isinstance(raw.get("default"), dict) else {}
    return CompiledRuleset(
        version=str(raw.get("version", "")),
        default_decision=str(default.get("decision", "APPROVE")),
        default_reason=str(default.get("reason", "NONE")),
    )


# ---------------------------------------------------------------- outcome: deterministic regex

_QUOTED = re.compile(r'"[^"]*"|“[^”]*”')


def _plain(text: str) -> str:
    """Lower-cased text with quoted values removed and apostrophes straightened (so a memo word cannot
    look like an outcome word)."""
    t = _QUOTED.sub(" ", unicodedata.normalize("NFC", text))
    t = t.replace("’", "'").replace("‘", "'").replace("`", "'").replace("´", "'")
    return re.sub(r"\s+", " ", t.lower())


_DECISION = {"APPROVE": r"\bapprove it\b", "HOLD": r"\bhold it\b", "DECLINE": r"\bdecline it\b"}
_REASON = {
    "ACCOUNT_TAKEOVER": r"\baccount takeover\b",
    "MULE_ACTIVITY": r"\bmule activity\b",
    "SOCIAL_ENGINEERING_SCAM": r"\bsocial engineering scam\b",
    "CARD_TESTING": r"\bcard testing\b",
    "DORMANT_REACTIVATION": r"\bdormant reactivation\b",
    "NONE": r"\bno fraud reason\b",
}
_FREEZE = re.compile(r"\bfreeze the account\b")
_STOP = re.compile(r"\b(?:don't|do not|dont) check any further rules\b")
_CONTINUE = re.compile(r"\bkeep checking the rest\b")


def _only(patterns: dict[str, str], t: str) -> str | None:
    hits = [k for k, p in patterns.items() if re.search(p, t)]
    return hits[0] if len(hits) == 1 else None


def parse_outcome(text: str) -> dict[str, Any]:
    """The outcome parts found in the text; a part that is absent or ambiguous is simply not in the result
    (the LLM then decides it). 'freeze' is always present: not said means false."""
    t = _plain(text)
    out: dict[str, Any] = {}
    decision = _only(_DECISION, t)
    if decision:
        out["decision"] = decision
    reason = _only(_REASON, t)
    if reason:
        out["reason"] = reason
    stop, cont = bool(_STOP.search(t)), bool(_CONTINUE.search(t))
    if stop != cont:
        out["stop"] = stop
    out["freeze"] = bool(_FREEZE.search(t))
    return out


# ---------------------------------------------------------------- validation of the model's answer

def _depth(c: Any) -> int:
    if isinstance(c, Leaf):
        return 0
    if isinstance(c, Not):
        return 1 + _depth(c.child)
    return 1 + max((_depth(x) for x in c.children), default=0)


def _check_leaf(leaf: Leaf) -> None:
    f = leaf.fact
    known = (f.startswith("event.") and f[6:] in keywords.EVENT_FIELDS) or f in keywords.BUILTIN_FACTS \
        or f in keywords.FEATURE_KEYWORDS or (f.startswith("undefined.") and len(f) > len("undefined."))
    if not known:
        raise ValueError(f"unknown keyword {f!r}")
    v, op = leaf.value, leaf.op
    if op in ("gt", "gte", "lt", "lte"):
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError(f"{op} needs an integer, got {v!r}")
    elif op in ("in", "not_in"):
        if not isinstance(v, list):
            raise ValueError(f"{op} needs an array, got {v!r}")
    elif op == "contains_any":
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ValueError("contains_any needs an array of strings")
    elif op in ("eq", "neq"):
        if isinstance(v, (list, dict)):
            raise ValueError(f"{op} needs a scalar, got {v!r}")


def _walk(c: Any) -> list[Leaf]:
    if isinstance(c, Leaf):
        return [c]
    if isinstance(c, Not):
        return _walk(c.child)
    return [x for ch in c.children for x in _walk(ch)]


def validate_when(d: Any) -> dict[str, Any]:
    """Raise ValueError unless d is a valid condition; returns it normalised (is_missing value -> null)."""
    cond = condition_from_dict(d)
    if _depth(cond) > MAX_NESTING:
        raise ValueError("nesting deeper than 5 levels")
    for leaf in _walk(cond):
        _check_leaf(leaf)
    return _normalise(condition_to_dict(cond))


def _normalise(d: dict[str, Any]) -> dict[str, Any]:
    if "fact" in d:
        return {"fact": d["fact"], "op": d["op"], "value": None if d["op"] == "is_missing" else d["value"]}
    if "not" in d:
        return {"not": _normalise(d["not"])}
    key = "all" if "all" in d else "any"
    return {key: [_normalise(x) for x in d[key]]}


def _extract_json(text: str) -> Any:
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j < i:
        raise ValueError("no JSON object in the answer")
    return json.loads(t[i:j + 1])


# ---------------------------------------------------------------- the model (LangChain, app/rules/llm.py)

LLMFn = Callable[[str, "list[str]"], Awaitable[str]]  # (rule text, outcome parts to decide) -> raw answer

system_prompt = llm_layer.system_prompt
user_message = llm_layer.user_message
provider_chain = llm_layer.chain_names
llm_configured = llm_layer.configured
llm_description = llm_layer.describe


async def call_llm(text: str, want: list[str]) -> str:
    try:
        return await llm_layer.ask(text, want)
    except llm_layer.LLMUnavailable as e:
        raise CompilationError(str(e)) from e


# the function used to ask the model; tests replace it
llm: LLMFn = call_llm


def warm_up() -> None:
    """Load the rule cache and build the LLM chain (importing the provider libraries) once, at startup."""
    _load_disk()
    llm_layer.system_prompt()
    if llm_layer.configured():
        llm_layer.get_chain()
    else:
        log.warning("no LLM configured: every ruleset with an uncached enabled rule will get 422")


# ---------------------------------------------------------------- cache

_memory: dict[str, dict[str, Any]] = {}
_disk_loaded = False
_inflight: dict[str, asyncio.Task] = {}


def text_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_disk() -> None:
    global _disk_loaded
    if _disk_loaded:
        return
    _disk_loaded = True
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        for k, v in data.items():
            _memory.setdefault(k, v)
    except (OSError, ValueError, AttributeError):
        pass
    try:  # reference compilations shipped with the code (Night 0), so they never need a provider
        for k, v in json.loads(SEED_PATH.read_text(encoding="utf-8")).items():
            _memory.setdefault(k, v)
    except (OSError, ValueError, AttributeError):
        pass


def _save_disk() -> None:
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(_memory, sort_keys=True, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CACHE_PATH)
    except OSError:
        log.warning("could not write %s", CACHE_PATH)


def clear_cache() -> None:
    """Forget everything in memory (the disk file is left alone). For tests."""
    global _disk_loaded
    _memory.clear()
    _inflight.clear()
    _disk_loaded = True


# ---------------------------------------------------------------- compiling one text

def _then_stop(parsed: dict[str, Any], from_llm: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    decision = parsed.get("decision", from_llm.get("decision"))
    reason = parsed.get("reason", from_llm.get("reason"))
    stop = parsed.get("stop", from_llm.get("stop"))
    if decision not in DECISIONS or reason not in REASONS or not isinstance(stop, bool):
        raise ValueError(f"outcome incomplete: {decision!r} {reason!r} {stop!r}")
    freeze = bool(parsed["freeze"]) if "freeze" in parsed else False
    if "decision" not in parsed and "freeze" in from_llm and not parsed["freeze"]:
        freeze = bool(from_llm["freeze"])
    return {"decision": decision, "reason": reason, "freeze": freeze and decision == "DECLINE"}, stop


ATTEMPTS = 3  # model calls per rule text; the ruleset's TOTAL_TIMEOUT_S still bounds them all


async def _compile_text(text: str) -> dict[str, Any]:
    parsed = parse_outcome(text)
    want = [p for p in ("decision", "reason", "stop") if p not in parsed]
    last: Exception | None = None
    for attempt in range(ATTEMPTS):  # retry invalid answers AND provider errors (rate limit, outage, ...)
        try:
            answer = _extract_json(await llm(text, want))
            if not isinstance(answer, dict) or "when" not in answer:
                raise ValueError("answer has no 'when'")
            when = validate_when(answer["when"])
            extra = answer.get("outcome") if isinstance(answer.get("outcome"), dict) else {}
            then, stop = _then_stop(parsed, extra)
            return {"when": when, "then": then, "stop": stop}
        except CompilationError:
            raise
        except (ValueError, TypeError, KeyError) as e:  # includes json.JSONDecodeError
            last = e
            log.warning("attempt %d: invalid answer: %s", attempt + 1, e)
        except Exception as e:  # every provider of the chain failed this time
            last = e
            log.warning("attempt %d: provider error: %s: %s", attempt + 1, type(e).__name__, e)
            await asyncio.sleep(0.2 * (attempt + 1))
    raise CompilationError(f"cannot compile rule text after {ATTEMPTS} attempts: {type(last).__name__}: {last}")


async def compile_text(text: str) -> dict[str, Any]:
    """{"when","then","stop"} for one rule text; cached by sha256(text); concurrent identical texts share one call."""
    _load_disk()
    key = text_key(text)
    hit = _memory.get(key)
    if hit is not None:
        return hit
    task = _inflight.get(key)
    if task is None:
        task = asyncio.ensure_future(_compile_and_store(key, text))
        _inflight[key] = task
        task.add_done_callback(lambda t: (_inflight.pop(key, None), t.cancelled() or t.exception()))
    return await asyncio.shield(task)


async def _compile_and_store(key: str, text: str) -> dict[str, Any]:
    result = await _compile_text(text)
    _memory[key] = result
    _save_disk()
    return result


# ---------------------------------------------------------------- a whole ruleset

async def _compile_rule(r: dict[str, Any]) -> Rule:
    try:
        rid, priority, enabled, text = r["id"], r["priority"], r["enabled"], r["text"]
    except (KeyError, TypeError) as e:
        raise CompilationError(f"malformed rule: {e}") from e
    if not (isinstance(rid, str) and isinstance(priority, int) and isinstance(enabled, bool)
            and isinstance(text, str)):
        raise CompilationError(f"malformed rule {rid!r}")
    if not enabled:  # skipped completely: nothing to translate
        return Rule(rid, priority, False, AllOf(()), Then("APPROVE", "NONE"), False)
    try:
        c = await compile_text(text)
    except CompilationError as e:
        raise CompilationError(f"rule {rid}: {e}") from e
    except Exception as e:
        raise CompilationError(f"rule {rid}: {type(e).__name__}: {e}") from e
    rule = Rule.from_dict({"id": rid, "priority": priority, "enabled": True, **c})
    log.info("compiled %s", json.dumps(rule.to_dict(), sort_keys=True, ensure_ascii=False))
    return rule


recent_failures: deque[dict[str, Any]] = deque(maxlen=50)  # for GET /debug/compile; never affects a decision


async def compile_ruleset(raw: dict[str, Any]) -> CompiledRuleset:
    """Compile every rule of a ruleset in parallel within TOTAL_TIMEOUT_S, or raise CompilationError."""
    started = time.perf_counter()
    try:
        return await _compile_ruleset(raw)
    except CompilationError as e:
        recent_failures.append({
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "version": raw.get("version") if isinstance(raw, dict) else None,
            "elapsed_ms": round((time.perf_counter() - started) * 1000),
            "reason": str(e)[:1000],
        })
        raise


async def _compile_ruleset(raw: dict[str, Any]) -> CompiledRuleset:
    if not isinstance(raw, dict) or not isinstance(raw.get("rules"), list):
        raise CompilationError("malformed ruleset")
    base = default_only(raw)
    if base.default_decision not in DECISIONS or base.default_reason not in REASONS:
        raise CompilationError("malformed default")
    jobs = [asyncio.ensure_future(_compile_rule(r)) for r in raw["rules"]]
    if not jobs:
        return base
    try:
        rules = await asyncio.wait_for(asyncio.shield(asyncio.gather(*jobs)), TOTAL_TIMEOUT_S)
    except asyncio.TimeoutError as e:
        raise CompilationError(f"compilation took longer than {TOTAL_TIMEOUT_S}s") from e
    except CompilationError:
        raise
    except Exception as e:  # network / API errors
        raise CompilationError(f"{type(e).__name__}: {e}") from e
    finally:
        for j in jobs:  # never leave an exception unretrieved
            j.add_done_callback(lambda t: t.cancelled() or t.exception())
    ids = [r.id for r in rules]
    if len(set(ids)) != len(ids):
        raise CompilationError("duplicate rule ids")
    return CompiledRuleset(base.version, base.default_decision, base.default_reason, tuple(rules))
