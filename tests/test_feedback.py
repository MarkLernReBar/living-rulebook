"""Behavioral tests for living_rulebook.feedback."""

from __future__ import annotations

import pytest

from living_rulebook.ast_rules import Condition, Record, Rule, RuleError, RuleSet, TierThreshold
from living_rulebook.feedback import (
    AddRuleMutation,
    AddTierCapMutation,
    FeedbackParseError,
    MergeValuesMutation,
    RemoveRuleMutation,
    SetCutoffMutation,
    SetWeightMutation,
    UpdateThresholdMutation,
    apply_mutation,
    parse_feedback_mutation,
    parse_reviewer_csv,
    suggest_mutations_from_markups,
)


def _records() -> list[Record]:
    return [
        Record("r1", "Northwind Freight LLC", {"segment": "cold_chain", "industry": "logistics", "signal": ["mold_only"], "units": 60}, base_score=82.0),
        Record("r2", "Harbor Cold Storage Inc", {"segment": "cold_chain", "industry": "logistics", "signal": ["mold_only"], "units": 70}, base_score=80.0),
        Record("r3", "Silverline Gaming Co", {"segment": "dry_van", "industry": "gambling", "signal": ["multi_site"], "units": 95}, base_score=84.0),
        Record("r4", "Cedar Regional", {"segment": "dry_van", "industry": "logistics", "signal": ["multi_site"], "units": 85}, base_score=81.0),
    ]


def test_parse_reviewer_csv_expected_vs_predicted() -> None:
    csv_text = """record_id,company,predicted_tier,expected_tier,reason,reviewer
r1,Northwind Freight,A,C,Mold-only signal never above C,ops-1
r3,Silverline Gaming,A,D,Exclude gambling industry,ops-2
r4,Cedar Regional,A,A,Looks accurate,ops-1
"""
    batch = parse_reviewer_csv(csv_text, records=_records(), source="review.csv")
    assert len(batch.markups) == 3
    assert batch.agree_count == 1
    assert batch.disagree_count == 2
    by_id = {m.record_id: m for m in batch.markups}
    assert by_id["r1"].direction == "lower"
    assert by_id["r3"].direction == "exclude"
    assert by_id["r4"].direction == "keep"


def test_parse_reviewer_tsv_with_yn_verdict_and_multiline_notes() -> None:
    tsv_text = (
        "company\ttier\tverdict\tsuggested_tier\tnotes\n"
        'Northwind Freight\tA\tN\tC\t"Line one\nLine two detail"\n'
        "Harbor Cold Storage\tA\tY\t\tConfirmed fit\n"
    )
    batch = parse_reviewer_csv(tsv_text, records=_records(), source="review.tsv")
    assert len(batch.markups) == 2
    by_id = {m.record_id: m for m in batch.markups}
    assert by_id["r1"].expected_tier == "C"
    assert "Line two detail" in by_id["r1"].reason
    assert by_id["r2"].verdict == "agree"
    assert by_id["r2"].expected_tier == "A"


def test_parse_reviewer_csv_reports_unmatched_unreadable_and_conflicts() -> None:
    csv_text = """record_id,predicted_tier,expected_tier,verdict,reason
r1,A,B,N,First reviewer says B
r1,A,C,N,Second reviewer says C
r999,A,B,N,Unknown company
r2,A,,N,Missing direction and target
"""
    batch = parse_reviewer_csv(csv_text, records=_records(), source="mixed.csv")
    assert len(batch.markups) == 1
    assert batch.markups[0].expected_tier == "C"
    assert len(batch.conflicts) == 1
    assert len(batch.unmatched) == 1
    assert len(batch.unreadable) == 1


def test_pii_refusal_blocks_emails_and_phones() -> None:
    csv_with_email = """record_id,predicted_tier,expected_tier,reason
r1,A,C,Call alice@example.com for details
"""
    with pytest.raises(FeedbackParseError):
        parse_reviewer_csv(csv_with_email, records=_records())

    with pytest.raises(FeedbackParseError):
        parse_feedback_mutation("exclude industry retail because call 555-234-5678")


def test_parse_merge_mutations() -> None:
    m1 = parse_feedback_mutation("merge X and Y")
    assert isinstance(m1, MergeValuesMutation)
    assert m1.sources == ("X", "Y")
    assert m1.target == "X"
    assert m1.field == "segment"

    m2 = parse_feedback_mutation("combine segment refrigerated and cold_chain into cold_chain")
    assert isinstance(m2, MergeValuesMutation)
    assert m2.field == "segment"
    assert m2.sources == ("refrigerated", "cold_chain")
    assert m2.target == "cold_chain"


def test_parse_tier_cap_mutations() -> None:
    m1 = parse_feedback_mutation("cap signal S at C")
    assert isinstance(m1, AddTierCapMutation)
    assert m1.cap.max_tier == "C"
    assert m1.cap.when == (Condition("signal", "in", ("S",)),)

    m2 = parse_feedback_mutation("signal mold_only alone never above C because noisy indicator")
    assert isinstance(m2, AddTierCapMutation)
    assert m2.cap.max_tier == "C"
    assert m2.cap.when == (Condition("signal", "only_in", ("mold_only",)),)
    assert m2.cap.reason == "noisy indicator"


def test_parse_threshold_mutations() -> None:
    m1 = parse_feedback_mutation("raise min_units to 50")
    assert isinstance(m1, UpdateThresholdMutation)
    assert m1.field == "units"
    assert m1.op == "lt"
    assert m1.new_value == 50.0
    assert m1.direction == "raise"

    m2 = parse_feedback_mutation("lower max_risk_score to 35 cap at C")
    assert isinstance(m2, UpdateThresholdMutation)
    assert m2.field == "risk_score"
    assert m2.op == "gt"
    assert m2.new_value == 35.0
    assert m2.tier == "C"

    m3 = parse_feedback_mutation("require units >= 40")
    assert isinstance(m3, UpdateThresholdMutation)
    assert m3.field == "units"
    assert m3.op == "lt"
    assert m3.new_value == 40.0


def test_parse_exclude_cutoff_weight_and_remove_mutations() -> None:
    m_excl = parse_feedback_mutation("exclude industry gambling")
    assert isinstance(m_excl, AddRuleMutation)
    assert m_excl.rule.kind == "exclude"
    assert m_excl.rule.when == (Condition("industry", "in", ("gambling",)),)

    m_cut = parse_feedback_mutation("raise A cutoff to 82")
    assert isinstance(m_cut, SetCutoffMutation)
    assert m_cut.tier == "A"
    assert m_cut.min_score == 82.0

    m_w = parse_feedback_mutation("set weight fleet_size to 30")
    assert isinstance(m_w, SetWeightMutation)
    assert m_w.component == "fleet_size"
    assert m_w.weight == 30.0

    m_rm = parse_feedback_mutation("remove rule old-gate")
    assert isinstance(m_rm, RemoveRuleMutation)
    assert m_rm.target_id == "old-gate"


def test_parse_feedback_mutation_rejects_invalid_commands() -> None:
    with pytest.raises(FeedbackParseError):
        parse_feedback_mutation("")
    with pytest.raises(FeedbackParseError):
        parse_feedback_mutation("cap signal S at Z")
    with pytest.raises(FeedbackParseError):
        parse_feedback_mutation("make the scores better somehow")
    with pytest.raises(FeedbackParseError):
        parse_feedback_mutation("set A cutoff to -10")


def test_apply_mutation_updates_threshold_in_place_and_guards_direction() -> None:
    base = RuleSet(
        name="threshold-edit",
        version=1,
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)),
        rules=(Rule.exclude(id="min-units", when=(Condition("units", "lt", 25),), reason="Min 25"),),
    )
    raised = apply_mutation(base, parse_feedback_mutation("raise min_units to 50"), bump_version=True)
    assert raised.version == 2
    assert raised.rules[0].when[0].value == 50.0
    # Original is never mutated
    assert base.version == 1
    assert base.rules[0].when[0].value == 25.0

    # Raising to a lower value must fail closed
    with pytest.raises(RuleError):
        apply_mutation(base, parse_feedback_mutation("raise min_units to 10"))


def test_apply_mutation_cutoff_and_remove() -> None:
    base = RuleSet(
        name="cutoff-edit",
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)),
        rules=(Rule.exclude(id="drop-me", when=(Condition("industry", "in", ("test",)),)),),
    )
    updated = apply_mutation(base, parse_feedback_mutation("raise A cutoff to 80"))
    assert updated.cutoff_map["A"] == 80.0
    cleaned = apply_mutation(updated, parse_feedback_mutation("remove rule drop-me"))
    assert cleaned.rules == ()

    with pytest.raises(RuleError):
        apply_mutation(cleaned, parse_feedback_mutation("remove rule nonexistent"))


def test_suggest_mutations_from_markups_clusters_disagreements() -> None:
    rs = RuleSet(name="suggest", cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)))
    csv_text = """record_id,predicted_tier,expected_tier,reason
r1,A,C,Mold-only should cap at C
r2,A,C,Mold-only never above C
r4,A,A,Good fit
"""
    recs = _records()
    batch = parse_reviewer_csv(csv_text, records=recs)
    suggestions = suggest_mutations_from_markups(batch.markups, recs, rs, min_support=2)
    assert any(s.field == "signal" and s.value == "mold_only" for s in suggestions)
    mold_sug = next(s for s in suggestions if s.field == "signal" and s.value == "mold_only")
    assert isinstance(mold_sug.mutation, AddTierCapMutation)
    assert mold_sug.mutation.cap.max_tier == "C"


def test_parse_three_way_merge_and_new_threshold_creation() -> None:
    m = parse_feedback_mutation("combine industry saas, cloud, and paas into b2b_software")
    assert isinstance(m, MergeValuesMutation)
    assert m.field == "industry"
    assert m.sources == ("saas", "cloud", "paas")
    assert m.target == "b2b_software"

    base = RuleSet(name="fresh-threshold", cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)))
    created_cap = apply_mutation(base, parse_feedback_mutation("raise min_units to 50 cap at C"))
    assert len(created_cap.tier_caps) == 1
    assert created_cap.tier_caps[0].max_tier == "C"
    assert created_cap.tier_caps[0].when == (Condition("units", "lt", 50.0),)

    updated_cap = apply_mutation(created_cap, parse_feedback_mutation("raise min_units to 75 cap at C"))
    assert len(updated_cap.tier_caps) == 1
    assert updated_cap.tier_caps[0].when == (Condition("units", "lt", 75.0),)

