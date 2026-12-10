"""Rule AST.

Only the ruleset shell exists so far; conditions and compiled rules arrive with the compiler.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CompiledRuleset:
    version: str
    default_decision: str
    default_reason: str
    rules: tuple[Any, ...] = ()  # compiled rules, sorted by (priority, id); empty until the compiler exists
