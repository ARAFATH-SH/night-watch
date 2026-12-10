"""Tests never call the Anthropic API: the compiler's model function is replaced by a deterministic fake,
and its cache is isolated (memory cleared, disk file in a temp dir)."""
import json

import pytest

from app.rules import compiler


async def fake_llm(text: str, want: list[str]) -> str:
    """Every condition compiles to 'always true'; any outcome part the regex did not find is NONE/APPROVE/false."""
    defaults = {"decision": "APPROVE", "reason": "NONE", "stop": False, "freeze": False}
    return json.dumps({"when": {"all": []}, "outcome": {k: defaults[k] for k in want}})


@pytest.fixture(autouse=True)
def isolated_compiler(monkeypatch, tmp_path):
    monkeypatch.setattr(compiler, "llm", fake_llm)
    monkeypatch.setattr(compiler, "CACHE_PATH", tmp_path / "rules.json")
    compiler.clear_cache()
    yield
    compiler.clear_cache()
