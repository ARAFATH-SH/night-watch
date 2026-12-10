"""Rule evaluation (Rule Language sections 1.2 - 1.5). Deterministic, pure, and it never raises.

evaluate(ruleset, event, ctx) -> RuleOutcome
  * enabled rules only, priority ascending, ties by id (code-point order)
  * a matched rule with stop ends the run; an unmatched stop rule has no effect
  * facts: event.<path> are read from the event; every other keyword is asked of `ctx` (built-in facts
    and features); a keyword the table does not define is missing, whatever ctx could say
  * a leaf is FALSE when its fact is missing / null / of a type the operator or value does not accept
    (every operator except is_missing, neq and not_in included); `not` over such a leaf is true
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.rules import model
from app.rules.model import AllOf, AnyOf, CompiledRuleset, Leaf, Not, Rule

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


class FactContext(Protocol):
    def resolve(self, keyword: str) -> Any:
        """Value of a built-in fact or feature for the current event; None when missing."""


class NullContext:
    def resolve(self, keyword: str) -> Any:
        return None


@dataclass
class DictContext:
    """A context backed by a plain dict (tests, replays)."""
    values: dict[str, Any] = field(default_factory=dict)

    def resolve(self, keyword: str) -> Any:
        return self.values.get(keyword)


@dataclass
class RuleOutcome:
    decision: str  # APPROVE | HOLD | DECLINE
    reason_codes: list[str]
    matched_rules: list[str] = field(default_factory=list)  # ids, in evaluation order
    freeze: bool = False  # a matched DECLINE rule has freeze true (the pipeline uses it for a final DECLINE only)
    facts: dict[str, Any] = field(default_factory=dict)  # value (None if missing) of each KNOWN keyword in facts_read
    facts_read: list[str] = field(default_factory=list)  # every non-event.* keyword read by any enabled rule


# ---------------------------------------------------------------- strict types

def type_tag(x: Any) -> str:
    """bool, int, str, None (and anything else) are kept strictly apart: True is not 1, 1 is not 1.0."""
    if x is None:
        return "null"
    if isinstance(x, bool):  # before int: bool is a subclass of int in Python
        return "bool"
    if isinstance(x, int):
        return "int"
    if isinstance(x, str):
        return "str"
    if isinstance(x, float):
        return "float"
    if isinstance(x, list):
        return "list"
    return "other"


def same_type(a: Any, b: Any) -> bool:
    return type_tag(a) == type_tag(b)


def is_int(x: Any) -> bool:
    return type_tag(x) == "int"


def strict_equal(a: Any, b: Any) -> bool:
    """Equal AND of the same JSON type (so True != 1 even though Python says True == 1)."""
    return same_type(a, b) and a == b


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


# ---------------------------------------------------------------- operators

def apply_op(op: str, fact: Any, value: Any) -> bool:
    """One leaf comparison; `fact` is None when the fact is missing or null."""
    if op == "is_missing":
        return fact is None
    if fact is None:  # every other operator, neq and not_in included
        return False
    if op == "eq":
        return strict_equal(fact, value)
    if op == "neq":
        return same_type(fact, value) and fact != value  # a value of another type is not accepted: false
    if op in ("gt", "gte", "lt", "lte"):
        if not (is_int(fact) and is_int(value)):
            return False
        return {"gt": fact > value, "gte": fact >= value, "lt": fact < value, "lte": fact <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list) or type_tag(fact) not in ("bool", "int", "str"):
            return False
        found = any(strict_equal(fact, el) for el in value)
        return found if op == "in" else not found
    if op == "contains_any":
        if not isinstance(fact, str) or not isinstance(value, list):
            return False
        hay = _norm(fact)
        return any(_norm(el) in hay for el in value if isinstance(el, str))  # "" matches any present string
    return False  # unknown operator: nothing ever raises


# ---------------------------------------------------------------- facts and conditions

class _Facts:
    """Resolves keywords for one evaluation, each at most once."""

    def __init__(self, event: dict[str, Any], ctx: FactContext) -> None:
        self.event, self.ctx = event, ctx
        self.cache: dict[str, Any] = {}

    def get(self, keyword: str) -> Any:
        if keyword not in self.cache:
            self.cache[keyword] = self._lookup(keyword)
        return self.cache[keyword]

    def _lookup(self, keyword: str) -> Any:
        if keyword.startswith("event."):
            if not model.is_event_keyword(keyword):
                return None
            node: Any = self.event
            for part in keyword[len("event."):].split("."):
                if not isinstance(node, dict):
                    return None
                node = node.get(part)
            return node
        if keyword not in model.NON_EVENT_KEYWORDS:  # not in the keyword table: missing
            return None
        return self.ctx.resolve(keyword)


def eval_condition(c: model.Condition, facts: _Facts) -> bool:
    if isinstance(c, Leaf):
        return apply_op(c.op, facts.get(c.fact), c.value)
    if isinstance(c, AllOf):
        return all(eval_condition(x, facts) for x in c.children)  # empty all is true
    if isinstance(c, AnyOf):
        return any(eval_condition(x, facts) for x in c.children)  # empty any is false
    if isinstance(c, Not):
        return not eval_condition(c.child, facts)
    return False


# ---------------------------------------------------------------- combining matched rules

def combine(matched: list[Rule]) -> tuple[str, list[str]]:
    """(decision, reason_codes) of a non-empty list of matched rules, in evaluation order.

    PROVISIONAL - the Rule Language does not say how several matched rules combine (Night 0 never has two).
    Chosen reading, the one place to change it:
      * decision    = the most severe decision among the matched rules (DECLINE > HOLD > APPROVE);
      * reason_codes = the reasons of the matched rules that carry that decision, in evaluation order,
                      without duplicates; NONE is dropped when a real fraud reason is present.
    """
    decision = max((r.then.decision for r in matched), key=SEVERITY.__getitem__)
    reasons: list[str] = []
    for r in matched:
        if r.then.decision == decision and r.then.reason not in reasons:
            reasons.append(r.then.reason)
    real = [x for x in reasons if x != "NONE"]
    return decision, real or ["NONE"]


# ---------------------------------------------------------------- entry point

def evaluate(ruleset: CompiledRuleset, event: dict[str, Any], ctx: FactContext | None = None) -> RuleOutcome:
    facts = _Facts(event, ctx if ctx is not None else NullContext())
    matched: list[Rule] = []
    for rule in ruleset.active_rules:  # enabled only, (priority, id) order
        if eval_condition(rule.when, facts):
            matched.append(rule)
            if rule.stop:
                break  # an unmatched stop rule never gets here: no effect
    if matched:
        decision, reasons = combine(matched)
    else:
        decision, reasons = ruleset.default_decision, [ruleset.default_reason]
    facts_read = list(ruleset.facts_read)  # all enabled rules, also those a stop kept from being evaluated
    return RuleOutcome(
        decision=decision, reason_codes=reasons, matched_rules=[r.id for r in matched],
        freeze=any(r.then.decision == "DECLINE" and r.then.freeze for r in matched),
        facts={k: facts.get(k) for k in facts_read if model.is_known_keyword(k)},
        facts_read=facts_read,
    )
