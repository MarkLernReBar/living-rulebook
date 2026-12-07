"""Behavioral tests for living_rulebook.ast_rules."""

from __future__ import annotations

import pytest

from living_rulebook.ast_rules import (
    Condition,
    Record,
    Rule,
    RuleError,
    RuleSet,
    TierCap,
    TierThreshold,
    ValueMerge,
    evaluate_dataset,
    evaluate_record,
)


def _sample_ruleset() -> RuleSet:
    return RuleSet(
        name="commercial-underwriting",
        version=1,
        cutoffs=(TierThreshold("A", 80.0), TierThreshold("B", 60.0)),
        weights=(("credit", 40.0), ("collateral", 35.0), ("tenure", 25.0)),
    )


def test_threshold_tiers_and_default_tier() -> None:
    rs = _sample_ruleset()
    high = Record("r1", "High Corp", {}, {"credit": 36, "collateral": 30, "tenure": 20})
    mid = Record("r2", "Mid Corp", {}, {"credit": 28, "collateral": 22, "tenure": 12})
    low = Record("r3", "Low Corp", {}, {"credit": 15, "collateral": 15, "tenure": 10})

    assert evaluate_record(high, rs).tier == "A"
    assert evaluate_record(mid, rs).tier == "B"
    assert evaluate_record(low, rs).tier == "C"


def test_custom_non_tam_tier_scale() -> None:
    rs = RuleSet(
        name="vendor-risk-screening",
        tier_order=("APPROVE", "REVIEW", "HOLD", "DECLINE"),
        cutoffs=(TierThreshold("APPROVE", 85.0), TierThreshold("REVIEW", 65.0)),
        default_tier="HOLD",
        exclusion_tier="DECLINE",
        rules=(
            Rule.exclude(
                id="sanctioned-country",
                when=(Condition("country", "in", ("XX", "YY")),),
                reason="Jurisdiction restricted",
            ),
        ),
    )
    ok = Record("v1", "Atlas Cloud", {"country": "US"}, base_score=90.0)
    blocked = Record("v2", "Shadow Host", {"country": "XX"}, base_score=95.0)

    assert evaluate_record(ok, rs).tier == "APPROVE"
    out = evaluate_record(blocked, rs)
    assert out.tier == "DECLINE"
    assert "sanctioned-country" in out.fired_rules


def test_component_weight_scaling_and_clamping() -> None:
    rs = RuleSet(
        name="weighted-rubric",
        cutoffs=(TierThreshold("A", 70.0), TierThreshold("B", 50.0)),
        weights=(("fit", 50.0), ("size", 50.0)),
    )
    # Original fit was 15/30 (50%), scaled to weight 50 -> 25.0; size 40/40 -> 50.0 => total 75.0 -> A
    rec = Record(
        "c1",
        "Scaled Co",
        {},
        components={"fit": 15.0, "size": 40.0},
        component_max={"fit": 30.0, "size": 40.0},
    )
    out = evaluate_record(rec, rs)
    assert out.score == 75.0
    assert out.tier == "A"


def test_value_merge_scalar_unlocks_downstream_rule() -> None:
    rs = RuleSet(
        name="merge-scalar",
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)),
        value_merges=(
            ValueMerge(
                id="merge-cloud",
                field="industry",
                sources=("cloud_software", "saas_platform"),
                target="b2b_saas",
                reason="Unify SaaS taxonomy",
            ),
        ),
        rules=(
            Rule.adjust_score(
                id="saas-boost",
                delta=15.0,
                when=(Condition("industry", "eq", "b2b_saas"),),
                reason="Core vertical bonus",
            ),
        ),
    )
    rec = Record("m1", "CloudPulse", {"industry": "Cloud_Software"}, base_score=65.0)
    out = evaluate_record(rec, rs)
    assert out.score == 80.0
    assert out.tier == "A"
    assert out.applied_merges == ("merge-cloud",)
    assert "saas-boost" in out.fired_rules


def test_value_merge_list_field_deduplicates_and_triggers_only_in() -> None:
    rs = RuleSet(
        name="merge-list",
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)),
        value_merges=(
            ValueMerge(
                id="merge-remediation",
                field="signals",
                sources=("water_damage", "mold_cleanup"),
                target="remediation_only",
            ),
        ),
        tier_caps=(
            TierCap(
                id="cap-remediation-only",
                when=(Condition("signals", "only_in", ("remediation_only",)),),
                max_tier="C",
                reason="Remediation-only accounts cap at C",
            ),
        ),
    )
    pure = Record("l1", "Pure Remediation", {"signals": ["water_damage", "mold_cleanup"]}, base_score=90.0)
    mixed = Record("l2", "Full Service", {"signals": ["water_damage", "structural_demo"]}, base_score=90.0)

    out_pure = evaluate_record(pure, rs)
    out_mixed = evaluate_record(mixed, rs)
    assert out_pure.tier == "C"
    assert out_pure.applied_merges == ("merge-remediation",)
    assert out_mixed.tier == "A"


def test_tier_cap_is_monotone_downward_only() -> None:
    rs = RuleSet(
        name="cap-monotone",
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)),
        tier_caps=(
            TierCap(
                id="cap-b",
                when=(Condition("flag", "eq", "limited"),),
                max_tier="B",
                reason="Cap at B",
            ),
        ),
    )
    a_rec = Record("a1", "Top", {"flag": "limited"}, base_score=90.0)
    c_rec = Record("c1", "Low", {"flag": "limited"}, base_score=40.0)

    assert evaluate_record(a_rec, rs).tier == "B"
    assert evaluate_record(c_rec, rs).tier == "C"


def test_precedence_exclusion_overrides_floor_and_cap() -> None:
    rs = RuleSet(
        name="precedence",
        cutoffs=(TierThreshold("A", 80.0), TierThreshold("B", 60.0)),
        rules=(
            Rule.floor(
                id="vip-floor",
                tier="A",
                when=(Condition("vip", "eq", True),),
                reason="VIP override",
            ),
            Rule.exclude(
                id="compliance-block",
                when=(Condition("sanctioned", "eq", True),),
                reason="Compliance hold",
            ),
        ),
        tier_caps=(
            TierCap(
                id="risk-cap",
                when=(Condition("risk", "eq", "elevated"),),
                max_tier="B",
                reason="Elevated risk cap",
            ),
        ),
    )
    vip_only = Record("p1", "VIP Clean", {"vip": True, "risk": "low", "sanctioned": False}, base_score=45.0)
    vip_capped = Record("p2", "VIP Risky", {"vip": True, "risk": "elevated", "sanctioned": False}, base_score=45.0)
    vip_excluded = Record("p3", "VIP Blocked", {"vip": True, "risk": "elevated", "sanctioned": True}, base_score=95.0)

    assert evaluate_record(vip_only, rs).tier == "A"
    assert evaluate_record(vip_capped, rs).tier == "B"
    assert evaluate_record(vip_excluded, rs).tier == "D"


def test_priority_orders_competing_component_rules_deterministically() -> None:
    rs = RuleSet(
        name="priority-order",
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 50.0)),
        weights=(("fit", 100.0),),
        rules=(
            Rule.set_component(
                id="r-later",
                component="fit",
                set_points=80.0,
                when=(Condition("tier_hint", "eq", "gold"),),
                priority=20,
            ),
            Rule.set_component(
                id="r-earlier",
                component="fit",
                set_points=30.0,
                when=(Condition("tier_hint", "eq", "gold"),),
                priority=10,
            ),
        ),
    )
    out = evaluate_record(Record("x1", "Gold Co", {"tier_hint": "gold"}, components={"fit": 10.0}), rs)
    assert out.score == 80.0
    assert out.fired_rules == ("r-earlier", "r-later")


def test_missing_and_placeholder_values_never_match_negation() -> None:
    rs = RuleSet(
        name="missing-semantics",
        cutoffs=(TierThreshold("A", 70.0), TierThreshold("B", 50.0)),
        rules=(
            Rule.exclude(
                id="exclude-non-us",
                when=(Condition("country", "ne", "US"),),
                reason="US only",
            ),
            Rule.adjust_score(
                id="penalize-missing",
                delta=-20.0,
                when=(Condition("country", "is_missing"),),
                reason="Missing jurisdiction",
            ),
        ),
    )
    unknown_rec = Record("u1", "Unknown Geo", {"country": "Not Specified"}, base_score=80.0)
    none_rec = Record("u2", "Null Geo", {"country": None}, base_score=80.0)
    ca_rec = Record("u3", "Canada Geo", {"country": "CA"}, base_score=80.0)

    # Placeholders and None must NOT match `country ne US`, so they are not excluded; they match `is_missing`.
    assert evaluate_record(unknown_rec, rs).tier == "B"
    assert evaluate_record(none_rec, rs).tier == "B"
    assert evaluate_record(ca_rec, rs).tier == "D"


def test_explicit_placeholder_match_still_works_when_named() -> None:
    rs = RuleSet(
        name="explicit-placeholder",
        cutoffs=(TierThreshold("A", 70.0), TierThreshold("B", 50.0)),
        tier_caps=(
            TierCap(
                id="cap-unknown-band",
                when=(Condition("size_band", "eq", "unknown"),),
                max_tier="C",
            ),
        ),
    )
    rec = Record("e1", "Unknown Size", {"size_band": "unknown"}, base_score=85.0)
    assert evaluate_record(rec, rs).tier == "C"


def test_boolean_and_numeric_condition_type_guards() -> None:
    rs_bad_bool = RuleSet(
        name="bad-bool",
        rules=(Rule.exclude(id="b1", when=(Condition("verified", "eq", "maybe"),)),),
    )
    with pytest.raises(RuleError):
        evaluate_record(Record("b1", "Co", {"verified": True}, base_score=80.0), rs_bad_bool)

    with pytest.raises(RuleError):
        Condition("units", "lt", "not-a-number")


def test_ruleset_validation_rejects_illegal_states() -> None:
    # Cutoffs not strictly decreasing
    with pytest.raises(RuleError):
        RuleSet(name="bad", cutoffs=(TierThreshold("A", 50.0), TierThreshold("B", 60.0)))

    # Duplicate id across rules and tier_caps
    with pytest.raises(RuleError):
        RuleSet(
            name="dup",
            rules=(Rule.exclude(id="same-id", when=(Condition("x", "eq", "1"),)),),
            tier_caps=(TierCap(id="same-id", when=(Condition("x", "eq", "1"),), max_tier="C"),),
        )

    # Unknown tier on cap
    with pytest.raises(RuleError):
        RuleSet(
            name="bad-tier",
            tier_caps=(TierCap(id="c1", when=(Condition("x", "eq", "1"),), max_tier="Z"),),
        )


def test_evaluate_dataset_refuses_duplicate_record_ids() -> None:
    rs = _sample_ruleset()
    recs = [
        Record("dup-1", "First", {}, base_score=80.0),
        Record("dup-1", "Second", {}, base_score=60.0),
    ]
    with pytest.raises(RuleError):
        evaluate_dataset(recs, rs)


def test_ruleset_digest_ignores_metadata_and_round_trips_json() -> None:
    rs1 = RuleSet(
        name="digest-test",
        version=1,
        note="first",
        approved_by=None,
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)),
        weights=(("fit", 50.0), ("size", 50.0)),
        value_merges=(ValueMerge("m1", "seg", ("x", "y"), "z"),),
        tier_caps=(TierCap("c1", (Condition("flag", "in", ("a",)),), "C", reason="cap"),),
        rules=(Rule.exclude(id="e1", when=(Condition("units", "lt", 10),), reason="small"),),
    )
    rs2 = RuleSet(
        name="digest-test",
        version=2,
        parent_version=1,
        note="metadata changed",
        approved_by="reviewer-1",
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)),
        weights=(("size", 50.0), ("fit", 50.0)),
        value_merges=(ValueMerge("m1", "seg", ("x", "y"), "z"),),
        tier_caps=(TierCap("c1", (Condition("flag", "in", ("a",)),), "C", reason="cap"),),
        rules=(Rule.exclude(id="e1", when=(Condition("units", "lt", 10),), reason="small"),),
    )
    rs3 = RuleSet(
        name="digest-test",
        version=2,
        cutoffs=(TierThreshold("A", 76.0), TierThreshold("B", 55.0)),
        weights=(("fit", 50.0), ("size", 50.0)),
        value_merges=(ValueMerge("m1", "seg", ("x", "y"), "z"),),
        tier_caps=(TierCap("c1", (Condition("flag", "in", ("a",)),), "C", reason="cap"),),
        rules=(Rule.exclude(id="e1", when=(Condition("units", "lt", 10),), reason="small"),),
    )

    assert rs1.digest() == rs2.digest()
    assert rs1.digest() != rs3.digest()
    reloaded = RuleSet.from_json(rs1.to_json())
    assert reloaded.digest() == rs1.digest()
    assert reloaded == rs1


def test_multiply_component_and_component_score_conditions() -> None:
    rs = RuleSet(
        name="component-cond",
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)),
        weights=(("credit", 50.0), ("collateral", 50.0)),
        rules=(
            Rule.multiply_component(
                id="halve-unverified-credit",
                component="credit",
                multiply=0.5,
                when=(Condition("tags", "contains_any", ("unverified", "stale")),),
                reason="Unverified credit halved",
            ),
        ),
        tier_caps=(
            TierCap(
                id="cap-low-credit",
                when=(Condition("component.credit", "lt", 25.0),),
                max_tier="B",
                reason="Credit below 25 caps at B",
            ),
        ),
    )
    rec = Record(
        "comp-1",
        "Unverified Co",
        {"tags": ["unverified", "iso9001"]},
        components={"credit": 40.0, "collateral": 50.0},
    )
    out = evaluate_record(rec, rs)
    # credit becomes 20.0 + collateral 50.0 = 70.0 (B); plus component.credit < 25 cap fires
    assert out.score == 70.0
    assert out.tier == "B"
    assert "halve-unverified-credit" in out.fired_rules
    assert "cap-low-credit" in out.fired_rules


def test_string_and_list_operators_startswith_contains_not_in() -> None:
    rs = RuleSet(
        name="ops-test",
        cutoffs=(TierThreshold("A", 70.0), TierThreshold("B", 50.0)),
        rules=(
            Rule.adjust_score(
                id="b2b-prefix-bonus",
                delta=15.0,
                when=(
                    Condition("industry", "startswith", "b2b_"),
                    Condition("certs", "contains", "soc2"),
                    Condition("region", "not_in", ("APAC", "LATAM")),
                ),
            ),
        ),
    )
    hit = Record("o1", "Match Co", {"industry": "b2b_logistics", "certs": ["soc2_type2"], "region": "NA"}, base_score=60.0)
    miss = Record("o2", "Miss Co", {"industry": "b2b_logistics", "certs": ["soc2_type2"], "region": "APAC"}, base_score=60.0)
    assert evaluate_record(hit, rs).tier == "A"
    assert evaluate_record(miss, rs).tier == "B"

