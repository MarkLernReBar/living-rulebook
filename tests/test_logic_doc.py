"""Behavioral tests for living_rulebook.logic_doc."""

from __future__ import annotations

import pytest

from living_rulebook.ast_rules import Condition, Rule, RuleSet, TierCap, TierThreshold, ValueMerge
from living_rulebook.feedback import apply_mutations, parse_feedback_mutation
from living_rulebook.logic_doc import (
    describe_ruleset_changes,
    extract_facts,
    parse_logic_doc,
    render_logic_diff,
    render_logic_doc,
)


def _rich_ruleset() -> RuleSet:
    return RuleSet(
        name="commercial-risk",
        version=2,
        parent_version=1,
        approved_by="ops-reviewer",
        approved_at="2026-12-01T14:00:00Z",
        cutoffs=(TierThreshold("A", 80.0), TierThreshold("B", 60.0)),
        weights=(("credit", 45.0), ("collateral", 35.0), ("tenure", 20.0)),
        value_merges=(
            ValueMerge(
                id="merge-fleet",
                field="segment",
                sources=("reefer", "cold_chain"),
                target="cold_chain",
                reason="Unified cold chain segment",
            ),
        ),
        tier_caps=(
            TierCap(
                id="cap-signal-mold",
                when=(Condition("signal", "only_in", ("mold_only",)),),
                max_tier="C",
                reason="Mold-only never exceeds C",
            ),
        ),
        rules=(
            Rule.exclude(
                id="min-units",
                when=(Condition("units", "lt", 50),),
                reason="Fleet size floor",
            ),
            Rule.adjust_score(
                id="multi-site-bonus",
                delta=5.0,
                when=(Condition("signal", "contains", "multi_site"),),
                reason="Multi-site operations bonus",
            ),
        ),
    )


def test_render_logic_doc_is_byte_identical_across_runs() -> None:
    rs = _rich_ruleset()
    first = render_logic_doc(rs)
    second = render_logic_doc(rs)
    assert first == second
    assert "Version: 2" in first
    assert f"Digest: {rs.digest()}" in first


def test_render_and_parse_logic_doc_lossless_round_trip() -> None:
    rs = _rich_ruleset()
    markdown = render_logic_doc(rs)
    parsed = parse_logic_doc(markdown)
    expected = extract_facts(rs)
    assert parsed == expected


def test_parse_logic_doc_rejects_missing_sections() -> None:
    with pytest.raises(ValueError):
        parse_logic_doc("# Incomplete doc\n\n## Version and identity\nName: x\n")


def test_describe_ruleset_changes_and_render_logic_diff() -> None:
    before = _rich_ruleset()
    after = apply_mutations(
        before,
        [
            parse_feedback_mutation("raise A cutoff to 85"),
            parse_feedback_mutation("set weight tenure to 25"),
            parse_feedback_mutation("exclude industry gambling"),
            parse_feedback_mutation("remove rule multi-site-bonus"),
        ],
        version=3,
    )
    changes = describe_ruleset_changes(before, after)
    assert any("Changed tier A cutoff from 80 to 85" in c for c in changes)
    assert any("Changed weight tenure from 20 to 25" in c for c in changes)
    assert any("Added rule exclude-industry-gambling" in c for c in changes)
    assert any("Removed rule multi-site-bonus" in c for c in changes)

    diff = render_logic_diff(before, after)
    assert "# Logic diff: commercial-risk v2 -> commercial-risk v3" in diff
    assert "--- commercial-risk-v2.md" in diff
    assert "+++ commercial-risk-v3.md" in diff
    assert "-Cutoff A: 80" in diff
    assert "+Cutoff A: 85" in diff


def test_identical_rulesets_produce_no_semantic_change_summary() -> None:
    rs = _rich_ruleset()
    assert describe_ruleset_changes(rs, rs) == ["No semantic rule changes."]
    diff = render_logic_diff(rs, rs)
    assert "(no document diff)" in diff


def test_custom_underwriting_domain_doc_round_trip() -> None:
    rs = RuleSet(
        name="loan-underwriting",
        version=1,
        tier_order=("APPROVE", "MANUAL_REVIEW", "DECLINE"),
        cutoffs=(TierThreshold("APPROVE", 720.0),),
        default_tier="MANUAL_REVIEW",
        exclusion_tier="DECLINE",
        rules=(Rule.exclude(id="high-dti", when=(Condition("dti", "gt", 0.45),), reason="DTI cap"),),
    )
    doc = render_logic_doc(rs)
    assert "Tier order: APPROVE, MANUAL_REVIEW, DECLINE" in doc
    assert parse_logic_doc(doc) == extract_facts(rs)
