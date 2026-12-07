#!/usr/bin/env python3
"""Fast offline demo: synthetic B2B account dataset + reviewer spreadsheet markups ->
3 plain-English mutations in a frozen scenario fork -> migration table & agreement jump ->
AST-compiled English logic diff -> immutable SHA-256 bundle publish & verification.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path

from living_rulebook import (
    Condition,
    Record,
    Rule,
    RuleSet,
    ScenarioFork,
    TierCap,
    TierThreshold,
    parse_reviewer_csv,
    promote_fork,
    publish_bundle,
    render_logic_diff,
    verify_bundle,
)


def main() -> int:
    started = time.perf_counter()

    base_ruleset = RuleSet(
        name="b2b-account-tiering",
        version=1,
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)),
        weights=(
            ("segment_fit", 30.0),
            ("fleet_size", 25.0),
            ("compliance_cert", 20.0),
            ("growth_signal", 15.0),
            ("geo_coverage", 10.0),
        ),
        rules=(
            Rule.exclude(
                id="min-units-threshold",
                when=(Condition("units", "lt", 20),),
                reason="Minimum active fleet size of 20 units",
            ),
            Rule.adjust_score(
                id="cold-chain-bonus",
                delta=10.0,
                when=(Condition("segment", "eq", "cold_chain"),),
                reason="Core cold chain accounts receive priority weight",
            ),
        ),
        tier_caps=(
            TierCap(
                id="cap-trial-only",
                when=(Condition("signal", "in", ("trial_only",)),),
                max_tier="C",
                reason="Trial-only signal never exceeds tier C",
            ),
        ),
        note="Initial production rubric",
    )

    records = [
        Record(
            "acct-01",
            "Northwind Freight",
            {"segment": "cold_chain", "industry": "logistics", "signal": ["multi_site", "rfp_active"], "units": 120},
            {"segment_fit": 26, "fleet_size": 22, "compliance_cert": 16, "growth_signal": 11, "geo_coverage": 7},
        ),
        Record(
            "acct-02",
            "Harbor Cold Storage",
            {"segment": "refrigerated_transport", "industry": "logistics", "signal": ["expansion"], "units": 85},
            {"segment_fit": 22, "fleet_size": 19, "compliance_cert": 14, "growth_signal": 9, "geo_coverage": 6},
        ),
        Record(
            "acct-03",
            "Bayside Chill Logistics",
            {"segment": "refrigerated_transport", "industry": "logistics", "signal": ["multi_site"], "units": 72},
            {"segment_fit": 21, "fleet_size": 18, "compliance_cert": 14, "growth_signal": 9, "geo_coverage": 6},
        ),
        Record(
            "acct-04",
            "Cedar Bulk Carriers",
            {"segment": "cold_chain", "industry": "logistics", "signal": ["mold_only"], "units": 90},
            {"segment_fit": 26, "fleet_size": 21, "compliance_cert": 16, "growth_signal": 10, "geo_coverage": 7},
        ),
        Record(
            "acct-05",
            "Summit Regional Haul",
            {"segment": "dry_van", "industry": "logistics", "signal": ["mold_only"], "units": 65},
            {"segment_fit": 24, "fleet_size": 20, "compliance_cert": 15, "growth_signal": 9, "geo_coverage": 8},
        ),
        Record(
            "acct-06",
            "Redwood Local Delivery",
            {"segment": "last_mile", "industry": "logistics", "signal": ["expansion"], "units": 32},
            {"segment_fit": 22, "fleet_size": 18, "compliance_cert": 14, "growth_signal": 10, "geo_coverage": 6},
        ),
        Record(
            "acct-07",
            "Pinecrest Couriers",
            {"segment": "last_mile", "industry": "logistics", "signal": ["multi_site"], "units": 40},
            {"segment_fit": 20, "fleet_size": 16, "compliance_cert": 14, "growth_signal": 8, "geo_coverage": 6},
        ),
        Record(
            "acct-08",
            "Valley Produce Express",
            {"segment": "cold_chain", "industry": "logistics", "signal": ["rfp_active"], "units": 58},
            {"segment_fit": 20, "fleet_size": 15, "compliance_cert": 10, "growth_signal": 8, "geo_coverage": 6},
        ),
        Record(
            "acct-09",
            "Granite Micro Fleet",
            {"segment": "dry_van", "industry": "logistics", "signal": ["trial_only"], "units": 15},
            {"segment_fit": 16, "fleet_size": 10, "compliance_cert": 10, "growth_signal": 6, "geo_coverage": 4},
        ),
        Record(
            "acct-10",
            "Cascade Regional Line",
            {"segment": "dry_van", "industry": "logistics", "signal": ["expansion"], "units": 78},
            {"segment_fit": 20, "fleet_size": 17, "compliance_cert": 12, "growth_signal": 8, "geo_coverage": 6},
        ),
    ]

    markup_csv = """record_id,company,predicted_tier,expected_tier,reason,reviewer
acct-01,Northwind Freight,A,A,Core multi-site cold chain carrier,analyst-1
acct-02,Harbor Cold Storage,B,A,Refrigerated transport is cold chain,analyst-1
acct-03,Bayside Chill Logistics,B,A,Refrigerated transport should merge with cold chain,analyst-1
acct-04,Cedar Bulk Carriers,A,C,Mold-only signal never above C,analyst-1
acct-05,Summit Regional Haul,A,C,Mold-only signal should cap at C,analyst-1
acct-06,Redwood Local Delivery,B,D,Under 50 units too small for rollout,analyst-2
acct-07,Pinecrest Couriers,B,D,Under 50 units fails unit economics,analyst-2
acct-10,Cascade Regional Line,B,B,Accurate dry van tier B,analyst-2
"""
    batch = parse_reviewer_csv(markup_csv, records=records, source="q4_calibration.csv")

    edits = [
        "merge segment refrigerated_transport and cold_chain into cold_chain because both represent temperature-controlled fleets",
        "cap signal mold_only alone at C because single remediation signal never exceeds C",
        "raise min_units to 50 because fleets below 50 units fail deployment economics",
    ]

    fork = ScenarioFork.create(name="q4-calibration", base_ruleset=base_ruleset, records=records)
    advanced_fork, preview = fork.commit(edits, markups=batch.markups)
    diff_md = render_logic_diff(base_ruleset, advanced_fork.current_ruleset)

    with tempfile.TemporaryDirectory(prefix="living-rulebook-demo-") as tmp_dir:
        store = Path(tmp_dir)
        base_manifest, _, _ = publish_bundle(
            base_ruleset,
            store,
            dataset_fingerprint=fork.dataset_fingerprint,
            approved_by="ops-lead",
        )
        promoted = promote_fork(
            advanced_fork,
            store,
            approved_by="ops-lead",
            markups=batch.markups,
        )
        verified = verify_bundle(promoted.bundle_dir, expected_bundle_sha256=promoted.manifest.bundle_sha256)

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    print("== 1. Reviewer markups parsed ==")
    print(
        f"  Source: {batch.source} | Verdicts: {len(batch.markups)} "
        f"(agree={batch.agree_count}, disagree={batch.disagree_count})"
    )
    print("")
    print("== 2. Frozen scenario fork preview (3 plain-English mutations) ==")
    print(preview.format_migration_table())
    print("")
    print("== 3. AST-compiled plain-English logic diff ==")
    for line in diff_md.splitlines():
        if line.startswith("## Unified document diff"):
            break
        print(line)
    print("")
    print("== 4. Immutable SHA-256 bundle publish and verification ==")
    print(f"  Previous bundle: {base_manifest.bundle_id}")
    print(f"  Promoted bundle: {promoted.manifest.bundle_id}")
    print(f"  Bundle SHA-256:  {promoted.manifest.bundle_sha256}")
    print(f"  Verified OK:     {verified.ok} (AST logic_doc byte-exact, 0 drift)")
    print(f"  Completed in:    {elapsed_ms:.1f} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
