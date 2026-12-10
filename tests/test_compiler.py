import asyncio
import json

import pytest

from app.rules import compiler


# ------------------------------------------------------------------ outcome by regex

@pytest.mark.parametrize("text,expected", [
    ("then decline it as an account takeover, freeze the account, and don't check any further rules.",
     {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True}),
    ("Hold it for the analysts as mule activity, and keep checking the rest.",
     {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}),
    ("approve it with no fraud reason and keep checking the rest",
     {"decision": "APPROVE", "reason": "NONE", "freeze": False, "stop": False}),
    ("Decline it as card testing and don’t check any further rules.",  # curly apostrophe
     {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": False, "stop": True}),
    ("hold it as a social engineering scam; keep checking the rest",
     {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False, "stop": False}),
    ("decline it as a dormant reactivation and freeze the account and don't check any further rules",
     {"decision": "DECLINE", "reason": "DORMANT_REACTIVATION", "freeze": True, "stop": True}),
])
def test_parse_outcome(text, expected):
    assert compiler.parse_outcome(text) == expected


def test_quoted_values_never_look_like_outcome_words():
    out = compiler.parse_outcome('If the memo contains any of these, ignoring case: "decline it", "freeze the account", '
                                 '"don\'t check any further rules", hold it as mule activity and keep checking the rest.')
    assert out == {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}


def test_missing_or_ambiguous_parts_are_left_to_the_model():
    assert compiler.parse_outcome("if the amount is 5 or more") == {"freeze": False}
    both = compiler.parse_outcome("approve it and decline it, don't check any further rules and keep checking the rest")
    assert "decision" not in both and "stop" not in both


def test_freeze_only_survives_on_decline():
    then, _ = compiler._then_stop({"decision": "HOLD", "reason": "NONE", "stop": False, "freeze": True}, {})
    assert then["freeze"] is False


# ------------------------------------------------------------------ validation

def leaf(f, op, v=None):
    return {"fact": f, "op": op, "value": v}


@pytest.mark.parametrize("bad", [
    leaf("f.nope", "gte", 1),                       # keyword not in the table
    leaf("event.nothing", "eq", 1),                 # event path not in the table
    leaf("f.out_count_12m", "gte", 1),              # a window the table does not have
    leaf("event.amount", "gte", "5"),               # numeric operator with a string
    leaf("event.amount", "gte", True),              # bool is not a number
    leaf("event.amount", "gte", 1.5),
    leaf("event.rail", "in", "NPSB"),               # in needs an array
    leaf("event.memo", "contains_any", [1]),
    leaf("event.rail", "between", 1),               # unknown operator
    {"all": "x"},
    {"fact": "event.amount"},
    {"all": [], "any": []},
    {"not": {"not": {"not": {"not": {"not": {"not": leaf("event.amount", "gt", 1)}}}}}},  # 6 levels
])
def test_invalid_conditions_are_rejected(bad):
    with pytest.raises(ValueError):
        compiler.validate_when(bad)


def test_valid_conditions_and_undefined_facts():
    ok = {"all": [leaf("undefined.risk_score", "gte", 80), leaf("f.mins_since_out", "is_missing", "x"),
                  {"not": leaf("event.rail", "in", [])}, {"any": []}]}
    out = compiler.validate_when(ok)
    assert out["all"][1] == leaf("f.mins_since_out", "is_missing", None)  # is_missing value normalised
    five = leaf("event.amount", "gt", 1)
    for _ in range(5):
        five = {"not": five}
    compiler.validate_when(five)  # exactly 5 levels is fine
    assert leaf("undefined.x", "eq", True) == compiler.validate_when(leaf("undefined.x", "eq", True))


# ------------------------------------------------------------------ one text: model, retry, cache

TEXT = "Decline it as an account takeover and don't check any further rules if the amount is 5 or more."
GOOD = json.dumps({"when": leaf("event.amount", "gte", 5)})


def counting(*answers):
    calls = []

    async def fn(text, want):
        calls.append((text, tuple(want)))
        a = answers[min(len(calls) - 1, len(answers) - 1)]
        return a(text, want) if callable(a) else a
    return fn, calls


async def test_compile_text_combines_regex_outcome_and_model_condition(monkeypatch):
    fn, calls = counting("```json\n" + GOOD + "\n```")
    monkeypatch.setattr(compiler, "llm", fn)
    got = await compiler.compile_text(TEXT)
    assert got == {"when": leaf("event.amount", "gte", 5),
                   "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": True}
    assert calls == [(TEXT, ())]  # nothing left for the model to decide besides the condition


async def test_model_decides_the_parts_the_regex_missed(monkeypatch):
    fn, calls = counting(json.dumps({"when": {"all": []},
                                     "outcome": {"reason": "MULE_ACTIVITY", "stop": True}}))
    monkeypatch.setattr(compiler, "llm", fn)
    got = await compiler.compile_text("Hold it for the analysts when nothing is required, flagged as the usual thing.")
    assert got["then"] == {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False} and got["stop"] is True
    assert calls[0][1] == ("reason", "stop")


async def test_retry_once_on_invalid_json_then_fail(monkeypatch):
    fn, calls = counting("not json at all", GOOD)
    monkeypatch.setattr(compiler, "llm", fn)
    assert (await compiler.compile_text(TEXT))["when"] == leaf("event.amount", "gte", 5)
    assert len(calls) == 2

    compiler.clear_cache()
    fn, calls = counting("nope", json.dumps({"when": leaf("f.invented", "gte", 1)}))
    monkeypatch.setattr(compiler, "llm", fn)
    with pytest.raises(compiler.CompilationError):
        await compiler.compile_text(TEXT)
    assert len(calls) == compiler.ATTEMPTS


async def test_provider_error_is_retried(monkeypatch):
    def boom(text, want):
        raise RuntimeError("429 rate limited")
    fn, calls = counting(boom, GOOD)
    monkeypatch.setattr(compiler, "llm", fn)
    assert (await compiler.compile_text(TEXT))["when"] == leaf("event.amount", "gte", 5)
    assert len(calls) == 2


async def test_failure_reason_is_recorded(monkeypatch):
    fn, _ = counting("nope")
    monkeypatch.setattr(compiler, "llm", fn)
    compiler.recent_failures.clear()
    with pytest.raises(compiler.CompilationError):
        await compiler.compile_ruleset(ruleset(("R-X", 1, True, TEXT)))
    assert "rule R-X" in compiler.recent_failures[-1]["reason"]


async def test_incomplete_outcome_is_an_error(monkeypatch):
    fn, _ = counting(json.dumps({"when": {"all": []}}))
    monkeypatch.setattr(compiler, "llm", fn)
    with pytest.raises(compiler.CompilationError):
        await compiler.compile_text("if the amount is 5 or more")  # no decision/reason/stop anywhere


async def test_api_failure_is_a_compilation_error(monkeypatch):
    async def down(text, want):
        raise RuntimeError("connection refused")
    monkeypatch.setattr(compiler, "llm", down)
    raw = {"version": "v", "default": {"decision": "APPROVE", "reason": "NONE"},
           "rules": [{"id": "A", "priority": 1, "enabled": True, "text": TEXT}]}
    with pytest.raises(compiler.CompilationError):
        await compiler.compile_ruleset(raw)


async def test_cache_by_text_in_memory_and_on_disk(monkeypatch, tmp_path):
    fn, calls = counting(GOOD)
    monkeypatch.setattr(compiler, "llm", fn)
    first = await compiler.compile_text(TEXT)
    again = await compiler.compile_text(TEXT)
    assert first == again and len(calls) == 1
    on_disk = json.loads(compiler.CACHE_PATH.read_text())
    assert list(on_disk) == [compiler.text_key(TEXT)]
    # a "restart": memory gone, the disk file is reused, no model call
    compiler.clear_cache()
    compiler._disk_loaded = False
    assert await compiler.compile_text(TEXT) == first and len(calls) == 1


async def test_identical_texts_in_flight_share_one_call(monkeypatch):
    gate = asyncio.Event()

    async def slow(text, want):
        await gate.wait()
        return GOOD
    calls = []

    async def fn(text, want):
        calls.append(1)
        return await slow(text, want)
    monkeypatch.setattr(compiler, "llm", fn)
    tasks = [asyncio.ensure_future(compiler.compile_text(TEXT)) for _ in range(5)]
    await asyncio.sleep(0.01)
    gate.set()
    results = await asyncio.gather(*tasks)
    assert len(calls) == 1 and all(r == results[0] for r in results)


# ------------------------------------------------------------------ a ruleset

def ruleset(*rules, version="R"):
    return {"version": version, "default": {"decision": "HOLD", "reason": "MULE_ACTIVITY"},
            "rules": [{"id": i, "priority": p, "enabled": e, "text": t} for i, p, e, t in rules]}


async def test_ruleset_compiles_all_rules_in_parallel_and_skips_disabled(monkeypatch):
    seen = []

    async def fn(text, want):
        seen.append(text)
        await asyncio.sleep(0.05)
        return json.dumps({"when": leaf("event.amount", "gte", len(text))})
    monkeypatch.setattr(compiler, "llm", fn)
    t1, t2, t3 = TEXT, TEXT + " ", "Hold it as mule activity and keep checking the rest if the amount is 1 or more."
    started = asyncio.get_running_loop().time()
    rs = await compiler.compile_ruleset(ruleset(("B", 2, True, t2), ("A", 1, True, t1), ("C", 3, False, t3)))
    assert asyncio.get_running_loop().time() - started < 0.12  # parallel, not 2 x 0.05 sequential + more
    assert seen.count(t3) == 0  # a disabled rule is never sent anywhere
    assert [r.id for r in rs.active_rules] == ["A", "B"]
    assert (rs.version, rs.default_decision, rs.default_reason) == ("R", "HOLD", "MULE_ACTIVITY")
    assert rs.rules[2].enabled is False


async def test_one_bad_rule_fails_the_whole_ruleset(monkeypatch):
    async def fn(text, want):
        return "garbage" if "BAD" in text else GOOD
    monkeypatch.setattr(compiler, "llm", fn)
    with pytest.raises(compiler.CompilationError):
        await compiler.compile_ruleset(ruleset(("A", 1, True, TEXT), ("B", 2, True, TEXT + " BAD")))


async def test_total_timeout(monkeypatch):
    async def hang(text, want):
        await asyncio.sleep(5)
        return GOOD
    monkeypatch.setattr(compiler, "llm", hang)
    monkeypatch.setattr(compiler, "TOTAL_TIMEOUT_S", 0.1)
    started = asyncio.get_running_loop().time()
    with pytest.raises(compiler.CompilationError):
        await compiler.compile_ruleset(ruleset(("A", 1, True, TEXT)))
    assert asyncio.get_running_loop().time() - started < 1


async def test_empty_and_malformed_rulesets():
    assert (await compiler.compile_ruleset(ruleset())).rules == ()
    with pytest.raises(compiler.CompilationError):
        await compiler.compile_ruleset({"version": "x", "default": {"decision": "APPROVE", "reason": "NONE"}})
    with pytest.raises(compiler.CompilationError):
        await compiler.compile_ruleset(ruleset(("A", 1, True, TEXT), ("A", 2, True, TEXT)))


async def test_no_api_key_means_compilation_failure(monkeypatch):
    monkeypatch.setattr(compiler, "llm", compiler.call_llm)
    clean_env(monkeypatch)
    with pytest.raises(compiler.CompilationError):
        await compiler.compile_ruleset(ruleset(("A", 1, True, TEXT)))


def test_prompt_renders_the_whole_keyword_table():
    p = compiler.system_prompt()
    assert "{{KEYWORD_TABLE}}" not in p
    for kw in ("f.out_count_10m", "f.failed_logins_45m", "f.card_cnt_5m", "counterparty.mins_since_beneficiary_add",
               "event.merchant.country", "account.balance"):
        assert f"- {kw} - " in p
    assert len([l for l in p.splitlines() if l.startswith("- ") and " - " in l]) >= 93


ENV_VARS = ("ANTHROPIC_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY", "LLM_PROVIDER", "LLM_MODEL",
            "GROQ_MODEL", "OPENROUTER_MODEL", "ANTHROPIC_MODEL")


def clean_env(monkeypatch, **keys):
    for v in ENV_VARS:
        monkeypatch.delenv(v, raising=False)
    for k, v in keys.items():
        monkeypatch.setenv(k, v)


def test_provider_chain_selection(monkeypatch):
    from app.rules import llm as layer
    clean_env(monkeypatch)
    assert layer.chain_names() == [] and not layer.configured()
    clean_env(monkeypatch, OPENROUTER_API_KEY="k", ANTHROPIC_API_KEY="k")
    assert layer.chain_names() == ["openrouter", "anthropic"]  # every provider with a key, default order
    clean_env(monkeypatch, GROQ_API_KEY="k", OPENROUTER_API_KEY="k", ANTHROPIC_API_KEY="k", LLM_PROVIDER="anthropic, groq")
    assert layer.chain_names() == ["anthropic", "groq"]  # explicit order wins; openrouter not asked
    clean_env(monkeypatch, GROQ_API_KEY="k", LLM_PROVIDER="openrouter,groq")
    assert layer.chain_names() == ["groq"]  # a provider without a key is skipped
    clean_env(monkeypatch, GROQ_API_KEY="k", LLM_MODEL="m-1", OPENROUTER_API_KEY="k", OPENROUTER_MODEL="m-2")
    assert layer.describe() == "groq:m-1 -> openrouter:m-2"  # LLM_MODEL is the primary's model only


def test_real_langchain_models_can_be_built(monkeypatch):
    from app.rules import llm as layer
    clean_env(monkeypatch, GROQ_API_KEY="k1", OPENROUTER_API_KEY="k2", ANTHROPIC_API_KEY="k3")
    for i, name in enumerate(("groq", "openrouter", "anthropic")):
        assert layer.build(name, primary=i == 0) is not None
    layer.get_chain()  # the fallback chain wires up with no network


async def test_fallback_chain_uses_the_next_model_when_one_fails(monkeypatch):
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    from app.rules import llm as layer

    class Broken(FakeListChatModel):
        def _generate(self, *a, **k):
            raise RuntimeError("429 rate limited")

        async def _agenerate(self, *a, **k):
            raise RuntimeError("429 rate limited")

    built = []

    def fake_build(name, primary=False):
        built.append(name)
        return Broken(responses=["x"]) if name == "groq" else FakeListChatModel(responses=[GOOD])
    clean_env(monkeypatch, GROQ_API_KEY="k", OPENROUTER_API_KEY="k")
    monkeypatch.setattr(layer, "build", fake_build)
    monkeypatch.setattr(layer, "_chain", None)
    monkeypatch.setattr(compiler, "llm", compiler.call_llm)
    got = await compiler.compile_text(TEXT)  # groq fails, openrouter answers
    assert got["when"] == leaf("event.amount", "gte", 5) and built == ["groq", "openrouter"]


async def test_all_providers_failing_is_a_compilation_error(monkeypatch):
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    from app.rules import llm as layer

    class Broken(FakeListChatModel):
        async def _agenerate(self, *a, **k):
            raise RuntimeError("down")
    clean_env(monkeypatch, GROQ_API_KEY="k", ANTHROPIC_API_KEY="k")
    monkeypatch.setattr(layer, "build", lambda name, primary=False: Broken(responses=["x"]))
    monkeypatch.setattr(layer, "_chain", None)
    monkeypatch.setattr(compiler, "llm", compiler.call_llm)
    with pytest.raises(compiler.CompilationError) as exc:
        await compiler.compile_ruleset(ruleset(("A", 1, True, TEXT)))
    assert "groq:" in str(exc.value) and "anthropic:" in str(exc.value)  # every provider's error is reported
