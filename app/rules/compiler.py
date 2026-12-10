"""English -> rule AST.

STUB: compiles no rules yet; it only carries the ruleset's version and default.
Raise CompilationError when a ruleset cannot be compiled (the caller answers 422, RL 1.8).
"""
from __future__ import annotations

from typing import Any

from app.rules.model import CompiledRuleset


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


def compile_ruleset(raw: dict[str, Any]) -> CompiledRuleset:
    return default_only(raw)  # TODO: compile each rule's text
