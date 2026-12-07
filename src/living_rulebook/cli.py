"""Command-line interface for living-rulebook."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from living_rulebook.ast_rules import (
    Condition,
    Record,
    Rule,
    RuleError,
    RuleSet,
    TierCap,
    TierThreshold,
    evaluate_dataset,
)
from living_rulebook.bundles import (
    BundleVerificationError,
    promote_fork,
    publish_bundle,
    read_current_bundle,
    rollback_bundle,
    verify_bundle,
)
from living_rulebook.feedback import (
    FeedbackParseError,
    ReviewerMarkup,
    parse_reviewer_csv,
)
from living_rulebook.logic_doc import render_logic_diff, render_logic_doc
from living_rulebook.scenarios import SanityGuardError, ScenarioFork, preview_mutation


def _load_ruleset(path: Path) -> RuleSet:
    return RuleSet.from_json(path.read_text(encoding="utf-8"))


def _load_dataset(path: Path) -> list[Record]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "records" in raw:
        raw = raw["records"]
    if not isinstance(raw, list):
        raise RuleError(f"Dataset file {path} must contain a JSON array of records")
    return [Record.from_dict(cast(dict[str, object], item)) for item in raw]


def _load_markups(path: Path | None, records: Sequence[Record], ruleset: RuleSet) -> tuple[ReviewerMarkup, ...]:
    if path is None:
        return ()
    batch = parse_reviewer_csv(
        path.read_text(encoding="utf-8"),
        records=records,
        valid_tiers=ruleset.tier_order,
        exclusion_tier=ruleset.exclusion_tier,
        source=path.name,
    )
    return batch.markups


def _cmd_evaluate(args: argparse.Namespace) -> int:
    ruleset = _load_ruleset(Path(args.ruleset))
    records = _load_dataset(Path(args.dataset))
    result = evaluate_dataset(records, ruleset)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        print(f"Ruleset: {result.ruleset_name} v{result.ruleset_version} ({result.ruleset_digest[:12]})")
        print(f"Dataset fingerprint: {result.dataset_fingerprint[:16]} ({len(result.outcomes)} records)")
        for tier in ruleset.tier_order:
            print(f"  Tier {tier}: {result.tier_counts.get(tier, 0)}")
    return 0


def _cmd_preview(args: argparse.Namespace) -> int:
    ruleset = _load_ruleset(Path(args.ruleset))
    records = _load_dataset(Path(args.dataset))
    markups = _load_markups(Path(args.markups) if args.markups else None, records, ruleset)
    result = preview_mutation(
        ruleset,
        records,
        args.edit,
        markups=markups,
        fork_name=args.fork_name,
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        print(result.format_migration_table())
    return 0


def _cmd_render_doc(args: argparse.Namespace) -> int:
    ruleset = _load_ruleset(Path(args.ruleset))
    doc = render_logic_doc(ruleset)
    if args.out:
        Path(args.out).write_text(doc, encoding="utf-8")
        print(f"Wrote logic document to {args.out}")
    else:
        print(doc, end="")
    return 0


def _cmd_diff_docs(args: argparse.Namespace) -> int:
    before = _load_ruleset(Path(args.before))
    after = _load_ruleset(Path(args.after))
    diff_text = render_logic_diff(before, after)
    if args.out:
        Path(args.out).write_text(diff_text, encoding="utf-8")
        print(f"Wrote logic diff to {args.out}")
    else:
        print(diff_text, end="")
    return 0


def _cmd_promote(args: argparse.Namespace) -> int:
    ruleset = _load_ruleset(Path(args.ruleset))
    records = _load_dataset(Path(args.dataset))
    markups = _load_markups(Path(args.markups) if args.markups else None, records, ruleset)
    fork = ScenarioFork.create(name=args.fork_name, base_ruleset=ruleset, records=records)
    if args.edit:
        fork, _ = fork.commit(args.edit, markups=markups, allow_blocking=args.allow_blocking)
    promoted = promote_fork(
        fork,
        Path(args.store),
        approved_by=args.approved_by,
        markups=markups,
        allow_blocking=args.allow_blocking,
    )
    payload = {
        "bundle_id": promoted.manifest.bundle_id,
        "version": promoted.manifest.version,
        "bundle_sha256": promoted.manifest.bundle_sha256,
        "dataset_fingerprint": promoted.manifest.dataset_fingerprint,
        "bundle_dir": str(promoted.bundle_dir),
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"Promoted {promoted.manifest.bundle_id}")
        print(f"  Version: v{promoted.manifest.version}")
        print(f"  Bundle SHA-256: {promoted.manifest.bundle_sha256}")
        print(f"  Directory: {promoted.bundle_dir}")
    return 0


def _cmd_verify_bundle(args: argparse.Namespace) -> int:
    if args.store:
        pointer, manifest, _ruleset, _doc = read_current_bundle(Path(args.store))
        result = verify_bundle(
            Path(args.store) / "bundles" / pointer.bundle_id,
            expected_bundle_sha256=pointer.bundle_sha256,
            raise_on_error=True,
        )
    else:
        result = verify_bundle(Path(args.bundle), raise_on_error=True)
        assert result.manifest is not None
        manifest = result.manifest

    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        print(f"VERIFIED: {manifest.bundle_id}")
        print(f"  Bundle SHA-256: {manifest.bundle_sha256}")
        print(f"  RuleSet digest: {manifest.ruleset_digest}")
        print(f"  Dataset fingerprint: {manifest.dataset_fingerprint}")
    return 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    pointer = rollback_bundle(Path(args.store), target_bundle_id=args.to)
    print(f"Rolled back current.json to {pointer.bundle_id} (v{pointer.version}, {pointer.bundle_sha256[:16]})")
    return 0


def run_demo() -> dict[str, object]:
    """Run a self-contained offline calibration demo and return structured metrics."""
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
        Record("acct-01", "Northwind Freight", {"segment": "cold_chain", "industry": "logistics", "signal": ["multi_site", "rfp_active"], "units": 120}, {"segment_fit": 26, "fleet_size": 22, "compliance_cert": 16, "growth_signal": 11, "geo_coverage": 7}),
        Record("acct-02", "Harbor Cold Storage", {"segment": "refrigerated_transport", "industry": "logistics", "signal": ["expansion"], "units": 85}, {"segment_fit": 22, "fleet_size": 19, "compliance_cert": 14, "growth_signal": 9, "geo_coverage": 6}),
        Record("acct-03", "Bayside Chill Logistics", {"segment": "refrigerated_transport", "industry": "logistics", "signal": ["multi_site"], "units": 72}, {"segment_fit": 21, "fleet_size": 18, "compliance_cert": 14, "growth_signal": 9, "geo_coverage": 6}),
        Record("acct-04", "Cedar Bulk Carriers", {"segment": "cold_chain", "industry": "logistics", "signal": ["mold_only"], "units": 90}, {"segment_fit": 26, "fleet_size": 21, "compliance_cert": 16, "growth_signal": 10, "geo_coverage": 7}),
        Record("acct-05", "Summit Regional Haul", {"segment": "dry_van", "industry": "logistics", "signal": ["mold_only"], "units": 65}, {"segment_fit": 24, "fleet_size": 20, "compliance_cert": 15, "growth_signal": 9, "geo_coverage": 8}),
        Record("acct-06", "Redwood Local Delivery", {"segment": "last_mile", "industry": "logistics", "signal": ["expansion"], "units": 32}, {"segment_fit": 22, "fleet_size": 18, "compliance_cert": 14, "growth_signal": 10, "geo_coverage": 6}),
        Record("acct-07", "Pinecrest Couriers", {"segment": "last_mile", "industry": "logistics", "signal": ["multi_site"], "units": 40}, {"segment_fit": 20, "fleet_size": 16, "compliance_cert": 14, "growth_signal": 8, "geo_coverage": 6}),
        Record("acct-08", "Valley Produce Express", {"segment": "cold_chain", "industry": "logistics", "signal": ["rfp_active"], "units": 58}, {"segment_fit": 20, "fleet_size": 15, "compliance_cert": 10, "growth_signal": 8, "geo_coverage": 6}),
        Record("acct-09", "Granite Micro Fleet", {"segment": "dry_van", "industry": "logistics", "signal": ["trial_only"], "units": 15}, {"segment_fit": 16, "fleet_size": 10, "compliance_cert": 10, "growth_signal": 6, "geo_coverage": 4}),
        Record("acct-10", "Cascade Regional Line", {"segment": "dry_van", "industry": "logistics", "signal": ["expansion"], "units": 78}, {"segment_fit": 20, "fleet_size": 17, "compliance_cert": 12, "growth_signal": 8, "geo_coverage": 6}),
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

        print("== 1. Reviewer markups parsed ==")
        print(
            f"  Source: {batch.source} | Verdicts: {len(batch.markups)} "
            f"(agree={batch.agree_count}, disagree={batch.disagree_count})"
        )
        print("")
        print("== 2. Frozen scenario fork preview ==")
        print(preview.format_migration_table())
        print("")
        print("== 3. AST-compiled plain-English logic diff ==")
        print(diff_md.strip())
        print("")
        print("== 4. Immutable SHA-256 bundle publish and verification ==")
        print(f"  Previous bundle: {base_manifest.bundle_id}")
        print(f"  Promoted bundle: {promoted.manifest.bundle_id}")
        print(f"  Bundle SHA-256:  {promoted.manifest.bundle_sha256}")
        print(f"  Verified OK:     {verified.ok} (AST logic_doc byte-exact, 0 drift)")

        return {
            "markups": len(batch.markups),
            "migrations": preview.migration_matrix,
            "agreement_before": preview.agreement.agree_before if preview.agreement else 0,
            "agreement_after": preview.agreement.agree_after if preview.agreement else 0,
            "bundle_id": promoted.manifest.bundle_id,
            "bundle_sha256": promoted.manifest.bundle_sha256,
            "verified": verified.ok,
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="living-rulebook",
        description="Human-in-the-loop rule calibration engine with frozen scenario forks and SHA-256 bundles.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_eval = sub.add_parser("evaluate", help="Evaluate a JSON dataset against a RuleSet JSON file.")
    p_eval.add_argument("--ruleset", required=True, help="Path to ruleset JSON file.")
    p_eval.add_argument("--dataset", required=True, help="Path to dataset JSON file.")
    p_eval.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_eval.set_defaults(func=_cmd_evaluate)

    p_prev = sub.add_parser("preview", help="Preview plain-English rule edits in a frozen scenario fork.")
    p_prev.add_argument("--ruleset", required=True, help="Path to ruleset JSON file.")
    p_prev.add_argument("--dataset", required=True, help="Path to dataset JSON file.")
    p_prev.add_argument("--edit", action="append", required=True, help="Plain-English rule edit command.")
    p_prev.add_argument("--markups", default=None, help="Optional reviewer markup CSV path.")
    p_prev.add_argument("--fork-name", default="cli-preview", help="Scenario fork name.")
    p_prev.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_prev.set_defaults(func=_cmd_preview)

    p_doc = sub.add_parser("render-doc", help="Compile a RuleSet JSON file into a plain-English Logic Doc.")
    p_doc.add_argument("--ruleset", required=True, help="Path to ruleset JSON file.")
    p_doc.add_argument("--out", default=None, help="Optional output Markdown path.")
    p_doc.set_defaults(func=_cmd_render_doc)

    p_diff = sub.add_parser("diff-docs", help="Render plain-English summary and unified diff between two RuleSets.")
    p_diff.add_argument("--before", required=True, help="Path to baseline ruleset JSON.")
    p_diff.add_argument("--after", required=True, help="Path to candidate ruleset JSON.")
    p_diff.add_argument("--out", default=None, help="Optional output Markdown path.")
    p_diff.set_defaults(func=_cmd_diff_docs)

    p_prom = sub.add_parser("promote", help="Promote a scenario fork to an immutable SHA-256 bundle.")
    p_prom.add_argument("--ruleset", required=True, help="Path to baseline ruleset JSON.")
    p_prom.add_argument("--dataset", required=True, help="Path to frozen dataset JSON.")
    p_prom.add_argument("--store", required=True, help="Bundle store directory.")
    p_prom.add_argument("--approved-by", required=True, help="Approver identifier.")
    p_prom.add_argument("--edit", action="append", default=[], help="Plain-English edit to apply before promotion.")
    p_prom.add_argument("--markups", default=None, help="Optional reviewer markup CSV path.")
    p_prom.add_argument("--fork-name", default="cli-promotion", help="Scenario fork name.")
    p_prom.add_argument("--allow-blocking", action="store_true", help="Override blocking sanity warnings.")
    p_prom.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_prom.set_defaults(func=_cmd_promote)

    p_ver = sub.add_parser("verify-bundle", help="Verify an immutable bundle or store current pointer.")
    group = p_ver.add_mutually_exclusive_group(required=True)
    group.add_argument("--bundle", help="Path to a bundle directory.")
    group.add_argument("--store", help="Path to a store directory containing current.json.")
    p_ver.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ver.set_defaults(func=_cmd_verify_bundle)

    p_rb = sub.add_parser("rollback", help="Roll current.json back to a previous verified bundle.")
    p_rb.add_argument("--store", required=True, help="Bundle store directory.")
    p_rb.add_argument("--to", default=None, help="Optional target bundle_id (defaults to previous_bundle_id).")
    p_rb.set_defaults(func=_cmd_rollback)

    p_demo = sub.add_parser("demo", help="Run the fast offline end-to-end calibration demonstration.")
    p_demo.set_defaults(func=lambda _args: (run_demo(), 0)[1])

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (
        RuleError,
        FeedbackParseError,
        SanityGuardError,
        BundleVerificationError,
        FileNotFoundError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
