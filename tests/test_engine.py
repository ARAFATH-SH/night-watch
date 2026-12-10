"""Rule engine: operators, missing/null, strict types, ordering, stop, facts_read (RL sections 1.1 - 1.6)."""
import json
from pathlib import Path

import pytest

from app.rules import engine, model
from app.rules.engine import DictContext, apply_op, combine, evaluate, same_type
from app.rules.model import CompiledRuleset, Rule

FIX = Path(__file__).parent / "fixtures"
DOCS = Path(__file__).parent.parent / "docs"


def leaf(fact, op, value=None):
    return {"fact": fact, "op": op, "value": value}


def rule(rid="R", when=None, decision="DECLINE", reason="NONE", freeze=False, stop=False, priority=10, enabled=True):
    return {"id": rid, "priority": priority, "enabled": enabled, "when": when if when is not None else {"all": []},
            "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}


def rs(*rules, default=("APPROVE", "NONE")):
    return CompiledRuleset.from_dict({"version": "T", "default": {"decision": default[0], "reason": default[1]},
                                      "rules": list(rules)})


def run(*rules, event=None, facts=None, **kw):
    return evaluate(rs(*rules, **kw), event or {"type": "TRANSFER"}, DictContext(facts or {}))


def matches(cond, event=None, facts=None) -> bool:
    return run(rule("X", when=cond), event=event, facts=facts).matched_rules == ["X"]


# ================================================================== the P-03 fixtures (RL 1.7)

def load(name):
    return CompiledRuleset.from_dict(json.loads((FIX / name).read_text()))


def test_fixtures_round_trip_and_have_the_documented_shape():
    for name in ("p03_r1.json", "p03_r2.json"):
        raw = json.loads((FIX / name).read_text())
        assert load(name).to_dict() == raw
        for r in raw["rules"]:
            assert set(r) == {"id", "priority", "enabled", "when", "then", "stop"}
            assert set(r["then"]) == {"decision", "reason", "freeze"}
    assert [r.id for r in load("p03_r1.json").rules] == ["R-ATO-02"]
    assert [r.id for r in load("p03_r2.json").rules] == ["R-ATO-02", "R-ATO-03"]


NIGHT0_EVENT = {"type": "TRANSFER", "amount": 15000}
NIGHT0_FACTS = {"f.mins_since_sim_swap": 15, "counterparty.is_new": True, "f.out_count_10m": 0, "f.failed_logins_45m": 2}


def test_night0_seq6_under_r2_holds_with_r_ato_03_and_the_documented_facts():
    out = evaluate(load("p03_r2.json"), NIGHT0_EVENT, DictContext(NIGHT0_FACTS))
    assert (out.decision, out.reason_codes, out.matched_rules, out.freeze) == ("HOLD", ["ACCOUNT_TAKEOVER"], ["R-ATO-03"], False)
    expected = next(d for d in json.loads((DOCS / "Night_Watch_Night_0.json").read_text())["deliveries"]
                    if d["event"]["seq"] == 6)["body"]["facts"]
    assert out.facts == expected and list(out.facts) == list(expected)  # same values, same order
    assert out.facts_read == ["f.mins_since_sim_swap", "counterparty.is_new", "f.out_count_10m", "f.failed_logins_45m"]


def test_night0_seq6_under_r1_alone_is_the_default_approve():
    out = evaluate(load("p03_r1.json"), NIGHT0_EVENT, DictContext(NIGHT0_FACTS))
    assert (out.decision, out.reason_codes, out.matched_rules) == ("APPROVE", ["NONE"], [])
    assert out.facts_read == ["f.mins_since_sim_swap", "counterparty.is_new", "f.out_count_10m"]  # no failed_logins


@pytest.mark.parametrize("event,facts", [
    ({"type": "TRANSFER", "amount": 50000}, {"f.mins_since_sim_swap": 60, "counterparty.is_new": True, "f.out_count_10m": 0}),
    ({"type": "TRANSFER", "amount": 10}, {"f.mins_since_sim_swap": 0, "counterparty.is_new": True, "f.out_count_10m": 1}),
])
def test_r_ato_02_declines_freezes_and_stops_so_r_ato_03_is_not_matched(event, facts):
    facts = {**facts, "f.failed_logins_45m": 9}  # R-ATO-03 would match too, but R-ATO-02 stops first
    out = evaluate(load("p03_r2.json"), event, DictContext(facts))
    assert (out.decision, out.reason_codes, out.matched_rules, out.freeze) == ("DECLINE", ["ACCOUNT_TAKEOVER"], ["R-ATO-02"], True)
    assert out.facts_read[-1] == "f.failed_logins_45m"  # still reported although it was never evaluated


@pytest.mark.parametrize("facts", [
    {"f.mins_since_sim_swap": 61, "counterparty.is_new": True, "f.out_count_10m": 5},  # swap too old
    {"f.mins_since_sim_swap": 5, "counterparty.is_new": False, "f.out_count_10m": 5},  # known payee
    {"f.mins_since_sim_swap": None, "counterparty.is_new": True, "f.out_count_10m": 5},  # never swapped: missing
    {},
])
def test_r_ato_02_does_not_match(facts):
    assert evaluate(load("p03_r1.json"), {"type": "TRANSFER", "amount": 99999}, DictContext(facts)).matched_rules == []


# ================================================================== operators

@pytest.mark.parametrize("op,fact,value,expected", [
    # eq / neq: same JSON type, strings exact
    ("eq", 5, 5, True), ("eq", 5, 6, False), ("eq", "a", "a", True), ("eq", "a", "A", False),
    ("eq", "a", "a ", False), ("eq", " a", "a", False), ("eq", True, True, True), ("eq", True, False, False),
    ("eq", 5, "5", False), ("eq", "5", 5, False), ("eq", 2**40, 2**40, True),
    ("neq", 5, 6, True), ("neq", 5, 5, False), ("neq", "a", "A", True), ("neq", "a", "a", False),
    ("neq", True, False, True), ("neq", True, True, False),
    # gt / gte / lt / lte
    ("gt", 5, 4, True), ("gt", 5, 5, False), ("gte", 5, 5, True), ("gte", 4, 5, False),
    ("lt", 4, 5, True), ("lt", 5, 5, False), ("lte", 5, 5, True), ("lte", 6, 5, False),
    ("gt", -3, -5, True), ("gte", 2**40, 2**33, True), ("lt", 2**40, 2**33, False),
    # in / not_in
    ("in", "a", ["b", "a"], True), ("in", "a", ["b", "c"], False), ("in", 5, [1, 5], True),
    ("not_in", "a", ["b", "c"], True), ("not_in", "a", ["b", "a"], False), ("not_in", 5, [1, 2], True),
    ("in", "a", [], False), ("not_in", "a", [], True), ("in", True, [True], True),
    # contains_any
    ("contains_any", "Send CASH now", ["cash"], True), ("contains_any", "send cash", ["CASH", "x"], True),
    ("contains_any", "hello", ["x", "y"], False), ("contains_any", "hello", [], False),
    ("contains_any", "hello", [""], True), ("contains_any", "", [""], True), ("contains_any", "", ["a"], False),
    ("contains_any", "টাকা পাঠাও", ["পাঠাও"], True), ("contains_any", "abc", ["abcd"], False),
    # is_missing: a present value, even "" / 0 / false, is not missing
    ("is_missing", "", None, False), ("is_missing", 0, None, False), ("is_missing", False, None, False),
    ("is_missing", None, None, True), ("is_missing", None, "ignored", True), ("is_missing", "x", "ignored", False),
])
def test_operator_table(op, fact, value, expected):
    assert apply_op(op, fact, value) is expected


def test_contains_any_normalises_nfc_and_lowercases_both_sides():
    composed, decomposed = "café", "café"
    assert composed != decomposed
    assert apply_op("contains_any", f"Visit {composed.upper()}", [decomposed])
    assert apply_op("contains_any", f"Visit {decomposed}", [composed.upper()])
    assert apply_op("contains_any", "ǅ", ["ǆ"])  # titlecase vs lowercase digraph


@pytest.mark.parametrize("op", ["eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any"])
@pytest.mark.parametrize("value", [1, "x", True, [1], ["x"], None])
def test_missing_or_null_fact_makes_every_operator_but_is_missing_false(op, value):
    assert apply_op(op, None, value) is False  # including neq and not_in


# ================================================================== strict types

def test_same_type_keeps_bool_int_str_null_apart():
    assert same_type(1, 2) and same_type("a", "b") and same_type(True, False) and same_type(None, None)
    assert not same_type(True, 1) and not same_type(1, True) and not same_type(0, False)
    assert not same_type(1, "1") and not same_type(None, 0) and not same_type(None, "") and not same_type(1, 1.0)


def test_booleans_are_not_numbers_for_eq():
    assert apply_op("eq", True, 1) is False and apply_op("eq", 1, True) is False
    assert apply_op("eq", False, 0) is False and apply_op("eq", 0, False) is False
    assert (True == 1) is True  # Python's leak that must not reach the engine
    assert apply_op("neq", True, 1) is False  # types differ: not accepted, so false (not "not equal")


def test_payee_is_new_equals_the_number_1_never_matches():
    assert matches(leaf("counterparty.is_new", "eq", 1), facts={"counterparty.is_new": True}) is False
    assert matches(leaf("counterparty.is_new", "eq", True), facts={"counterparty.is_new": True}) is True


@pytest.mark.parametrize("op", ["gt", "gte", "lt", "lte"])
def test_ordering_operators_reject_bools_and_strings_on_either_side(op):
    assert apply_op(op, True, 0) is False and apply_op(op, 1, False) is False
    assert apply_op(op, False, True) is False and apply_op(op, True, True) is False
    assert apply_op(op, "7", 5) is False and apply_op(op, 7, "5") is False
    assert apply_op(op, 7, 5.0) is False and apply_op(op, 7.0, 5) is False


def test_in_and_not_in_elements_of_another_type_never_equal_the_fact():
    assert apply_op("in", 1, [True]) is False and apply_op("in", True, [1]) is False
    assert apply_op("in", 1, ["1"]) is False and apply_op("in", "1", [1]) is False
    assert apply_op("not_in", 1, [True, "1"]) is True and apply_op("not_in", True, [1]) is True
    assert apply_op("in", 5, ["x", 5]) is True


def test_in_with_a_non_list_value_is_false_for_both():
    assert apply_op("in", "a", "a") is False and apply_op("not_in", "a", "b") is False
    assert apply_op("in", "a", None) is False and apply_op("not_in", "a", None) is False


def test_neq_with_a_value_of_another_type_is_false_not_true():
    assert apply_op("neq", 5, "5") is False and apply_op("neq", "5", 5) is False
    assert apply_op("neq", 5, None) is False and apply_op("neq", "a", None) is False


def test_contains_any_on_a_non_string_fact_is_false():
    for fact in (5, True, 0):
        assert apply_op("contains_any", fact, [""]) is False and apply_op("contains_any", fact, ["5"]) is False


def test_contains_any_ignores_elements_that_are_not_strings():
    assert apply_op("contains_any", "a1", [1, None, True]) is False
    assert apply_op("contains_any", "a1", [1, "a"]) is True


def test_numbers_beyond_32_bits_compare_exactly():
    big = 2**63 + 1
    assert apply_op("gt", big, big - 1) and apply_op("eq", big, big) and not apply_op("eq", big, big - 1)


def test_unknown_operator_is_false_and_never_raises():
    assert apply_op("bogus", 1, 1) is False


# ================================================================== conditions

T, F = leaf("event.amount", "gte", 0), leaf("event.amount", "lt", 0)


@pytest.mark.parametrize("cond,expected", [
    ({"all": []}, True), ({"any": []}, False),
    ({"all": [T, T]}, True), ({"all": [T, F]}, False), ({"any": [F, T]}, True), ({"any": [F, F]}, False),
    ({"not": T}, False), ({"not": F}, True), ({"not": {"all": []}}, False), ({"not": {"any": []}}, True),
    ({"all": [T, {"any": [F, {"not": F}]}]}, True), ({"any": [F, {"all": [T, {"not": T}]}]}, False),
])
def test_condition_forms(cond, expected):
    assert matches(cond, event={"amount": 10}) is expected


def test_empty_all_rule_always_matches_and_empty_any_rule_never():
    assert run(rule("A", when={"all": []})).matched_rules == ["A"]
    assert run(rule("B", when={"any": []})).matched_rules == []


def test_deeply_nested_conditions_up_to_five_levels():
    cond = T
    for _ in range(5):
        cond = {"all": [{"not": {"not": cond}}]}
    assert matches(cond, event={"amount": 1})


# ================================================================== missing facts, not over missing

def test_not_over_a_leaf_on_a_missing_fact_is_true_for_every_operator():
    for op, value in [("eq", 1), ("neq", 1), ("gt", 1), ("in", [1]), ("not_in", [1]), ("contains_any", ["a"])]:
        assert matches(leaf("f.mins_since_sim_swap", op, value), facts={}) is False
        assert matches({"not": leaf("f.mins_since_sim_swap", op, value)}, facts={}) is True


def test_is_missing_on_missing_null_and_present_facts():
    cond = leaf("f.last_memo", "is_missing")
    assert matches(cond, facts={}) and matches(cond, facts={"f.last_memo": None})
    assert not matches(cond, facts={"f.last_memo": ""})  # an empty string is present
    assert matches({"not": cond}, facts={"f.last_memo": ""})


def test_event_fields_absent_or_null_are_missing_and_empty_string_is_present():
    ev = {"type": "TRANSFER", "memo": None, "geo": ""}
    assert matches(leaf("event.memo", "is_missing"), event=ev)
    assert matches(leaf("event.rail", "is_missing"), event=ev)
    assert not matches(leaf("event.geo", "is_missing"), event=ev)
    assert matches(leaf("event.geo", "eq", ""), event=ev)
    assert not matches(leaf("event.memo", "neq", "x"), event=ev)  # null: false even for neq
    assert matches({"not": leaf("event.memo", "neq", "x")}, event=ev)


def test_event_paths_are_dotted_and_nested():
    ev = {"type": "CARD_TXN", "customer": {"segment": "ELDERLY", "avg_monthly_out": 0}, "merchant": {"country": "BD"},
          "counterparty": {"first_seen": None}, "success": False}
    assert matches(leaf("event.customer.segment", "eq", "ELDERLY"), event=ev)
    assert matches(leaf("event.customer.avg_monthly_out", "eq", 0), event=ev)
    assert matches(leaf("event.merchant.country", "in", ["BD", "IN"]), event=ev)
    assert matches(leaf("event.counterparty.first_seen", "is_missing"), event=ev)
    assert matches(leaf("event.success", "eq", False), event=ev)
    assert not matches(leaf("event.success", "eq", 0), event=ev)  # a bool is not a number
    assert matches(leaf("event.type", "eq", "CARD_TXN"), event=ev)


def test_a_path_through_a_non_object_is_missing():
    assert matches(leaf("event.customer.segment", "is_missing"), event={"customer": "C-1"})
    assert matches(leaf("event.merchant.id", "is_missing"), event={"merchant": None})


@pytest.mark.parametrize("keyword", [
    "event.foo", "event.customer", "event.customer.name", "event.surprise.x", "risk.score", "f.risk_score",
    "f.out_count_11m", "f.failed_logins_10m", "f.out_sum_45m", "txn.nonsense", "account.credit_limit", "", "f.",
])
def test_keywords_outside_the_table_are_missing_whatever_the_context_says(keyword):
    ev = {"type": "TRANSFER", "foo": 1, "customer": {"name": "x"}, "surprise": {"x": 1}}
    ctx = DictContext({keyword: 99})
    out = evaluate(rs(rule("X", when=leaf(keyword, "is_missing"))), ev, ctx)
    assert out.matched_rules == ["X"]
    assert evaluate(rs(rule("Y", when=leaf(keyword, "gte", 0))), ev, ctx).matched_rules == []


def test_context_values_are_used_for_every_table_builtin_and_feature():
    for kw in sorted(model.NON_EVENT_KEYWORDS):
        out = evaluate(rs(rule("X", when=leaf(kw, "eq", 7))), {"type": "TRANSFER"}, DictContext({kw: 7}))
        assert out.matched_rules == ["X"], kw
    assert len(model.FEATURES) == 36 + 4 + 5 + 4 and len(model.BUILTIN_FACTS) == 8


# ================================================================== order, ties, stop, enabled

def test_priority_ascending_then_id_by_code_point():
    out = run(rule("b", priority=5), rule("a", priority=5), rule("Z", priority=5), rule("c", priority=1),
              rule("A1", priority=5), rule("a1", priority=5), rule("é", priority=5), rule("B", priority=9))
    assert out.matched_rules == ["c", "A1", "Z", "a", "a1", "b", "é", "B"]  # not locale / case-insensitive


def test_ties_do_not_depend_on_the_order_rules_were_listed():
    a = run(rule("R-2", priority=3), rule("R-1", priority=3), rule("R-10", priority=3))
    b = run(rule("R-10", priority=3), rule("R-1", priority=3), rule("R-2", priority=3))
    assert a.matched_rules == b.matched_rules == ["R-1", "R-10", "R-2"]  # "R-10" < "R-2" as plain strings


def test_negative_and_huge_priorities_sort_numerically():
    out = run(rule("x", priority=2**40), rule("y", priority=-5), rule("z", priority=0))
    assert out.matched_rules == ["y", "z", "x"]


def test_a_matched_stop_rule_ends_evaluation():
    out = run(rule("A", priority=1, stop=True), rule("B", priority=2), rule("C", priority=3))
    assert out.matched_rules == ["A"]


def test_a_stop_rule_that_does_not_match_has_no_effect():
    never = leaf("event.amount", "lt", 0)
    out = run(rule("A", when=never, stop=True, priority=1), rule("B", priority=2), rule("C", priority=3),
              event={"amount": 5})
    assert out.matched_rules == ["B", "C"]


def test_non_stop_rules_keep_checking_the_rest():
    assert run(rule("A", stop=False, priority=1), rule("B", priority=2)).matched_rules == ["A", "B"]


def test_stop_in_the_middle_skips_only_later_rules():
    out = run(rule("A", priority=1), rule("B", priority=2, stop=True), rule("C", priority=3))
    assert out.matched_rules == ["A", "B"]


def test_disabled_rules_are_skipped_completely():
    out = run(rule("A", priority=1, enabled=False, stop=True, when=leaf("f.mins_since_out", "lte", 5)),
              rule("B", priority=2, when=leaf("f.cashouts_10m", "gte", 0)),
              facts={"f.mins_since_out": 1, "f.cashouts_10m": 0})
    assert out.matched_rules == ["B"]
    assert out.facts_read == ["f.cashouts_10m"] and out.facts == {"f.cashouts_10m": 0}  # A's fact is not reported


def test_only_disabled_rules_means_the_default_and_no_facts():
    out = run(rule("A", enabled=False, when=leaf("f.mins_since_out", "lte", 5)), default=("HOLD", "CARD_TESTING"))
    assert (out.decision, out.reason_codes, out.matched_rules, out.facts, out.facts_read) == \
        ("HOLD", ["CARD_TESTING"], [], {}, [])


# ================================================================== default, freeze, combine

@pytest.mark.parametrize("dec,reason", [("APPROVE", "NONE"), ("HOLD", "MULE_ACTIVITY"), ("DECLINE", "ACCOUNT_TAKEOVER")])
def test_nothing_matched_gives_the_default(dec, reason):
    out = run(rule("A", when=leaf("event.amount", "lt", 0)), event={"amount": 1}, default=(dec, reason))
    assert (out.decision, out.reason_codes, out.matched_rules, out.freeze) == (dec, [reason], [], False)


def test_empty_ruleset_gives_the_default():
    out = run(default=("DECLINE", "NONE"))
    assert (out.decision, out.reason_codes, out.matched_rules) == ("DECLINE", ["NONE"], [])


def test_a_single_matched_rule_gives_its_decision_and_reason_even_if_it_equals_the_default():
    out = run(rule("A", decision="APPROVE", reason="NONE"))
    assert (out.decision, out.reason_codes, out.matched_rules) == ("APPROVE", ["NONE"], ["A"])
    out = run(rule("A", decision="HOLD", reason="CARD_TESTING"))
    assert (out.decision, out.reason_codes) == ("HOLD", ["CARD_TESTING"])


def test_freeze_is_true_when_any_matched_decline_rule_has_freeze():
    assert run(rule("A", decision="DECLINE", freeze=True)).freeze is True
    assert run(rule("A", decision="DECLINE", freeze=False)).freeze is False
    out = run(rule("A", priority=1, decision="DECLINE", freeze=False), rule("B", priority=2, decision="DECLINE", freeze=True))
    assert out.freeze is True and out.matched_rules == ["A", "B"]


def test_freeze_ignores_unmatched_rules_and_non_decline_rules():
    never = leaf("event.amount", "lt", 0)
    assert run(rule("A", decision="DECLINE", freeze=True, when=never), event={"amount": 1}).freeze is False
    assert run(rule("A", decision="HOLD", freeze=True)).freeze is False
    assert run(rule("A", decision="APPROVE", freeze=True)).freeze is False


def test_freeze_is_reported_even_if_another_matched_rule_is_more_severe_or_equal():
    out = run(rule("A", priority=1, decision="DECLINE", freeze=True), rule("B", priority=2, decision="HOLD"))
    assert out.decision == "DECLINE" and out.freeze is True


def mk(decision, reason):
    return Rule.from_dict(rule("r", decision=decision, reason=reason))


@pytest.mark.parametrize("matched,expected", [
    ([("HOLD", "ACCOUNT_TAKEOVER")], ("HOLD", ["ACCOUNT_TAKEOVER"])),
    ([("HOLD", "CARD_TESTING"), ("DECLINE", "MULE_ACTIVITY")], ("DECLINE", ["MULE_ACTIVITY"])),
    ([("DECLINE", "MULE_ACTIVITY"), ("HOLD", "CARD_TESTING")], ("DECLINE", ["MULE_ACTIVITY"])),
    ([("APPROVE", "NONE"), ("HOLD", "CARD_TESTING")], ("HOLD", ["CARD_TESTING"])),
    ([("DECLINE", "MULE_ACTIVITY"), ("DECLINE", "ACCOUNT_TAKEOVER")], ("DECLINE", ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"])),
    ([("DECLINE", "MULE_ACTIVITY"), ("DECLINE", "MULE_ACTIVITY")], ("DECLINE", ["MULE_ACTIVITY"])),
    ([("DECLINE", "NONE"), ("DECLINE", "CARD_TESTING")], ("DECLINE", ["CARD_TESTING"])),
    ([("APPROVE", "NONE"), ("APPROVE", "NONE")], ("APPROVE", ["NONE"])),
])
def test_combine_provisional_rule(matched, expected):
    """PROVISIONAL: pins the current combine() so a change to it is deliberate (see combine's docstring)."""
    assert combine([mk(d, r) for d, r in matched]) == expected


def test_evaluate_uses_combine_for_several_matches():
    out = run(rule("A", priority=1, decision="HOLD", reason="CARD_TESTING"),
              rule("B", priority=2, decision="DECLINE", reason="MULE_ACTIVITY"))
    assert (out.decision, out.reason_codes, out.matched_rules) == ("DECLINE", ["MULE_ACTIVITY"], ["A", "B"])


# ================================================================== facts_read / facts

def test_facts_read_order_is_rule_order_then_first_appearance_deduplicated_without_event_fields():
    r_late = rule("L", priority=9, when={"all": [leaf("f.b", "gt", 0), leaf("f.c", "gt", 0)]})
    r_early = rule("E", priority=1, when={"any": [leaf("event.amount", "gt", 1), leaf("f.out_count_10m", "gt", 0),
                                                  {"not": leaf("counterparty.is_new", "eq", True)},
                                                  leaf("f.out_count_10m", "lt", 9)]})
    r_mid = rule("M", priority=5, when=leaf("account.balance", "gt", 0))
    out = run(r_late, r_early, r_mid)
    assert out.facts_read == ["f.out_count_10m", "counterparty.is_new", "account.balance", "f.b", "f.c"]


def test_facts_read_covers_enabled_rules_after_a_stop_and_ones_that_never_matched():
    out = run(rule("A", priority=1, stop=True, when=leaf("f.cashouts_10m", "gte", 0)),
              rule("B", priority=2, when=leaf("f.cash_count_60m", "gte", 5)),
              facts={"f.cashouts_10m": 0, "f.cash_count_60m": 3})
    assert out.matched_rules == ["A"] and out.facts_read == ["f.cashouts_10m", "f.cash_count_60m"]
    assert out.facts == {"f.cashouts_10m": 0, "f.cash_count_60m": 3}


def test_facts_have_null_for_missing_values_and_omit_event_fields_and_unknown_names():
    out = run(rule("A", when={"all": [leaf("f.mins_since_sim_swap", "lte", 60), leaf("event.amount", "gt", 0),
                                      leaf("risk.score", "gt", 1)]}),
              event={"type": "TRANSFER", "amount": 5}, facts={})
    assert out.facts == {"f.mins_since_sim_swap": None}  # null for missing; no event.amount; unknown name left out
    assert out.facts_read == ["f.mins_since_sim_swap", "risk.score"]


def test_a_value_the_context_computes_is_reported_as_is():
    out = run(rule("A", when=leaf("f.last_memo", "contains_any", ["cash"])), facts={"f.last_memo": "Cash out"})
    assert out.facts == {"f.last_memo": "Cash out"} and out.matched_rules == ["A"]


def test_evaluation_is_deterministic_and_does_not_mutate_its_inputs():
    ruleset = load("p03_r2.json")
    event = dict(NIGHT0_EVENT)
    facts = dict(NIGHT0_FACTS)
    first = evaluate(ruleset, event, DictContext(facts))
    for _ in range(5):
        assert evaluate(ruleset, event, DictContext(facts)) == first
    assert event == NIGHT0_EVENT and facts == NIGHT0_FACTS


def test_each_fact_is_resolved_at_most_once_per_evaluation():
    calls: list[str] = []

    class Counting:
        def resolve(self, keyword):
            calls.append(keyword)
            return 1
    evaluate(rs(rule("A", priority=1, when=leaf("f.out_count_10m", "gte", 1)),
                rule("B", priority=2, when=leaf("f.out_count_10m", "gte", 1))), {"type": "TRANSFER"}, Counting())
    assert calls == ["f.out_count_10m"]


def test_engine_without_a_context_treats_every_non_event_fact_as_missing():
    out = evaluate(rs(rule("A", when=leaf("f.out_count_10m", "is_missing"))), {"type": "TRANSFER"})
    assert out.matched_rules == ["A"] and out.facts == {"f.out_count_10m": None}


# ================================================================== model

def test_model_rejects_malformed_compiled_rules():
    with pytest.raises(ValueError):
        model.condition_from_dict({"fact": "event.amount", "op": "nope", "value": 1})
    with pytest.raises(ValueError):
        model.condition_from_dict({"all": [], "any": []})
    with pytest.raises(ValueError):
        Rule.from_dict(rule("A", decision="BLOCK"))
    with pytest.raises(ValueError):
        Rule.from_dict(rule("A", reason="FRAUD"))


def test_keyword_table_sizes():
    assert len(model.EVENT_FIELDS) == 36
    assert "f.out_count_10m" in model.FEATURES and "f.out_count_35m" not in model.FEATURES
    assert model.is_known_keyword("event.merchant.country") and not model.is_known_keyword("event.merchant")
