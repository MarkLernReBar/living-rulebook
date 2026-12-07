"""Behavioral tests for living_rulebook.scenarios."""

from __future__ import annotations

import pytest

from living_rulebook.ast_rules import Condition, Record, Rule, RuleSet, TierThreshold
from living_rulebook.feedback import parse_reviewer_csv
from living_rulebook.scenarios import SanityGuardError, SanityPolicy, ScenarioFork, preview_mutation


def _fixture_data() -> tuple[RuleSet, list[Record]]:
    rs = RuleSet(
        name="b2b-tiering",
        version=1,
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)),
        rules=(
            Rule.exclude(id="min-units", when=(Condition("units", "lt", 20),), reason="Min 20 units"),
            Rule.adjust_score(id="cold-bonus", delta=10.0, when=(Condition("segment", "eq", "cold_chain"),)),
        ),
    )
    records = [
        Record("a1", "Alpha Cold", {"segment": "cold_chain", "industry": "logistics", "signal": ["multi_site"], "units": 100}, base_score=78.0),
        Record("a2", "Beta Chill", {"segment": "refrigerated", "industry": "logistics", "signal": ["expansion"], "units": 85}, base_score=68.0),
        Record("a3", "Gamma Mold", {"segment": "cold_chain", "industry": "logistics", "signal": ["mold_only"], "units": 75}, base_score=76.0),
        Record("a4", "Delta Small", {"segment": "dry_van", "industry": "logistics", "signal": ["expansion"], "units": 35}, base_score=62.0),
        Record("a5", "Epsilon Gaming", {"segment": "dry_van", "industry": "gambling", "signal": ["multi_site"], "units": 90}, base_score=80.0),
        Record("a6", "Zeta Steady", {"segment": "dry_van", "industry": "logistics", "signal": ["expansion"], "units": 65}, base_score=64.0),
    ]
    return rs, records


def test_scenario_fork_isolation_preserves_base_and_snapshot() -> None:
    rs, records = _fixture_data()
    fork = ScenarioFork.create(name="isolation-test", base_ruleset=rs, records=records)
    records.append(Record("a99", "Mutated External", {}, base_score=99.0))

    assert len(fork.records) == 6
    advanced, preview = fork.commit("cap signal mold_only at C")
    assert fork.current_ruleset.version == 1
    assert advanced.current_ruleset.version == 2
    assert rs.tier_caps == ()
    assert len(advanced.current_ruleset.tier_caps) == 1
    assert preview.migration_matrix == {"A->C": 1}


def test_preview_mutation_migration_matrix_and_agreement_improvement() -> None:
    rs, records = _fixture_data()
    csv_text = """record_id,predicted_tier,expected_tier,reason
a1,A,A,Good fit
a2,B,A,Refrigerated is cold chain
a3,A,C,Mold-only caps at C
a4,B,D,Under 50 units too small
a5,A,D,Exclude gambling
a6,B,B,Accurate
"""
    batch = parse_reviewer_csv(csv_text, records=records)
    result = preview_mutation(
        rs,
        records,
        [
            "merge segment refrigerated and cold_chain into cold_chain",
            "cap signal mold_only at C",
            "raise min_units to 50",
            "exclude industry gambling",
        ],
        markups=batch.markups,
    )
    assert result.migration_matrix == {"A->C": 1, "A->D": 1, "B->A": 1, "B->D": 1}
    total_matrix_count = sum(sum(row.values()) for row in result.full_migration_matrix.values())
    assert total_matrix_count == len(records)
    assert result.agreement is not None
    assert result.agreement.agree_before == 2
    assert result.agreement.agree_after == 6
    assert result.agreement.delta == pytest.approx(4 / 6, abs=1e-3)
    assert result.agreement.newly_agreed == ("a2", "a3", "a4", "a5")
    assert result.agreement.newly_disagreed == ()
    assert not result.has_blocking_warnings
    table = result.format_migration_table()
    assert "A->C: 1" in table
    assert "100.0%" in table


def test_sanity_guard_blocks_catastrophic_tier_collapse() -> None:
    rs, records = _fixture_data()
    fork = ScenarioFork.create(name="collapse", base_ruleset=rs, records=records)
    # 5 of 6 records (83.3%) collapse into tier C while a5 stays in tier A (so top_tier_wipeout does NOT fire)
    policy = SanityPolicy(max_single_tier_collapse_ratio=0.80)
    with pytest.raises(SanityGuardError) as exc_info:
        fork.commit("cap industry logistics at C", sanity_policy=policy)
    codes = {w.code for w in exc_info.value.warnings}
    assert "catastrophic_tier_collapse" in codes
    assert "top_tier_wipeout" not in codes


def test_sanity_guard_blocks_top_tier_wipeout() -> None:
    rs, records = _fixture_data()
    fork = ScenarioFork.create(name="wipeout-a", base_ruleset=rs, records=records)
    with pytest.raises(SanityGuardError) as exc_info:
        fork.commit("raise A cutoff to 99")
    codes = {w.code for w in exc_info.value.warnings}
    assert "top_tier_wipeout" in codes


def test_sanity_guard_blocks_excessive_exclusions_and_collapse() -> None:
    rs, records = _fixture_data()
    fork = ScenarioFork.create(name="wipeout", base_ruleset=rs, records=records)
    with pytest.raises(SanityGuardError) as exc_info:
        fork.commit("exclude industry logistics")
    codes = {w.code for w in exc_info.value.warnings}
    assert "excessive_exclusions" in codes


def test_sanity_guard_warns_on_dead_rule_and_zero_effect() -> None:
    rs, records = _fixture_data()
    result = preview_mutation(rs, records, "exclude industry aerospace_nonexistent")
    codes = {w.code for w in result.warnings}
    assert "dead_rule" in codes
    assert "zero_effect_mutation" in codes
    assert not result.has_blocking_warnings


def test_sanity_guard_flags_agreement_regression() -> None:
    rs, records = _fixture_data()
    csv_text = """record_id,predicted_tier,expected_tier,reason
a1,A,A,Good
a2,B,B,Good
a3,A,A,Good
a4,B,B,Good
a6,B,B,Good
"""
    batch = parse_reviewer_csv(csv_text, records=records)
    result = preview_mutation(rs, records, "cap segment dry_van at C", markups=batch.markups)
    codes = {w.code for w in result.warnings}
    assert "agreement_regression" in codes
    assert result.agreement is not None
    assert result.agreement.delta < 0


def test_commit_allow_blocking_override_succeeds() -> None:
    rs, records = _fixture_data()
    fork = ScenarioFork.create(name="override", base_ruleset=rs, records=records)
    advanced, preview = fork.commit("exclude industry logistics", allow_blocking=True)
    assert preview.has_blocking_warnings
    assert advanced.current_ruleset.version == 2
