"""Rule AST (Rule Language section 1.1) and the keyword table (section 2).

Compiled rule, exactly this JSON shape (to_dict / from_dict round-trip it):

    {"id": str, "priority": int, "enabled": bool,
     "when": condition,
     "then": {"decision": ..., "reason": ..., "freeze": bool},
     "stop": bool}
    condition = {"fact": keyword, "op": op, "value": v} | {"all": [..]} | {"any": [..]} | {"not": c}
    ruleset   = {"version": str, "default": {"decision", "reason"}, "rules": [compiled rule]}

Internally conditions are small frozen dataclasses; the engine never sees raw dicts.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from typing import Any

from app.rules import keywords

DECISIONS = ("APPROVE", "HOLD", "DECLINE")
REASONS = ("ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE")
OPS = ("eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing")

# ---------------------------------------------------------------- keyword table (RL section 2)

# The sets are derived from app/rules/keywords.py (the keyword table with its meanings).
# event.<path>: only the fields the table defines; any other path counts as missing.
EVENT_FIELDS = keywords.EVENT_FIELDS
BUILTIN_FACTS = keywords.BUILTIN_FACTS
# {N} keywords stand for one feature per listed window and no other.
FEATURES = keywords.FEATURE_KEYWORDS

NON_EVENT_KEYWORDS = BUILTIN_FACTS | FEATURES


def is_event_keyword(keyword: str) -> bool:
    return keyword.startswith("event.") and keyword[len("event."):] in EVENT_FIELDS


def is_known_keyword(keyword: str) -> bool:
    return is_event_keyword(keyword) or keyword in NON_EVENT_KEYWORDS


# ---------------------------------------------------------------- conditions

@dataclass(frozen=True)
class Leaf:
    fact: str
    op: str
    value: Any = None


@dataclass(frozen=True)
class AllOf:
    children: tuple[Condition, ...]


@dataclass(frozen=True)
class AnyOf:
    children: tuple[Condition, ...]


@dataclass(frozen=True)
class Not:
    child: Condition


Condition = Leaf | AllOf | AnyOf | Not


def condition_from_dict(d: Any) -> Condition:
    if not isinstance(d, dict):
        raise ValueError(f"condition must be an object: {d!r}")
    forms = [k for k in ("fact", "all", "any", "not") if k in d]
    if len(forms) != 1:
        raise ValueError(f"condition must have exactly one of fact/all/any/not: {d!r}")
    form = forms[0]
    if form == "fact":
        if not isinstance(d["fact"], str) or d.get("op") not in OPS:
            raise ValueError(f"bad leaf: {d!r}")
        return Leaf(d["fact"], d["op"], d.get("value"))
    if form == "not":
        return Not(condition_from_dict(d["not"]))
    if not isinstance(d[form], list):
        raise ValueError(f"{form} needs a list: {d!r}")
    children = tuple(condition_from_dict(c) for c in d[form])
    return AllOf(children) if form == "all" else AnyOf(children)


def condition_to_dict(c: Condition) -> dict[str, Any]:
    if isinstance(c, Leaf):
        return {"fact": c.fact, "op": c.op, "value": c.value}
    if isinstance(c, AllOf):
        return {"all": [condition_to_dict(x) for x in c.children]}
    if isinstance(c, AnyOf):
        return {"any": [condition_to_dict(x) for x in c.children]}
    return {"not": condition_to_dict(c.child)}


def leaves(c: Condition) -> list[Leaf]:
    """Every leaf, depth first, left to right (the order facts are first read in)."""
    if isinstance(c, Leaf):
        return [c]
    if isinstance(c, Not):
        return leaves(c.child)
    return [leaf for child in c.children for leaf in leaves(child)]


# ---------------------------------------------------------------- rules and rulesets

@dataclass(frozen=True)
class Then:
    decision: str
    reason: str
    freeze: bool = False


@dataclass(frozen=True)
class Rule:
    id: str
    priority: int
    enabled: bool
    when: Condition
    then: Then
    stop: bool

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Rule:
        then = d["then"]
        if then["decision"] not in DECISIONS or then["reason"] not in REASONS:
            raise ValueError(f"bad outcome: {then!r}")
        return cls(id=d["id"], priority=d["priority"], enabled=d["enabled"],
                   when=condition_from_dict(d["when"]),
                   then=Then(then["decision"], then["reason"], bool(then.get("freeze", False))),
                   stop=bool(d["stop"]))

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "priority": self.priority, "enabled": self.enabled,
                "when": condition_to_dict(self.when),
                "then": {"decision": self.then.decision, "reason": self.then.reason, "freeze": self.then.freeze},
                "stop": self.stop}


@dataclass(frozen=True)
class CompiledRuleset:
    version: str
    default_decision: str
    default_reason: str
    rules: tuple[Rule, ...] = ()

    @cached_property
    def active_rules(self) -> tuple[Rule, ...]:
        """Enabled rules in evaluation order: priority ascending, ties by id in code-point order."""
        return tuple(sorted((r for r in self.rules if r.enabled), key=lambda r: (r.priority, r.id)))

    @cached_property
    def facts_read(self) -> tuple[str, ...]:
        """Every non-event.* keyword read by any ENABLED rule: rule evaluation order, then first appearance."""
        seen: dict[str, None] = {}
        for rule in self.active_rules:
            for leaf in leaves(rule.when):
                if not leaf.fact.startswith("event."):
                    seen.setdefault(leaf.fact)
        return tuple(seen)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> CompiledRuleset:
        default = d["default"]
        if default["decision"] not in DECISIONS or default["reason"] not in REASONS:
            raise ValueError(f"bad default: {default!r}")
        return cls(d["version"], default["decision"], default["reason"],
                   tuple(Rule.from_dict(r) for r in d["rules"]))

    def to_dict(self) -> dict[str, Any]:
        return {"version": self.version,
                "default": {"decision": self.default_decision, "reason": self.default_reason},
                "rules": [r.to_dict() for r in self.rules]}
