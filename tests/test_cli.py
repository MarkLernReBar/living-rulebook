"""End-to-end behavioral tests for the living-rulebook CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from living_rulebook.ast_rules import Condition, Record, Rule, RuleSet, TierThreshold
from living_rulebook.cli import main


def _write_cli_fixtures(tmp_path: Path) -> tuple[Path, Path, Path]:
    ruleset = RuleSet(
        name="cli-tiering",
        version=1,
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)),
        rules=(Rule.exclude(id="min-units", when=(Condition("units", "lt", 20),), reason="Min 20"),),
    )
    records = [
        Record("c1", "Northwind", {"segment": "cold_chain", "industry": "logistics", "signal": ["multi_site"], "units": 90}, base_score=82.0),
        Record("c2", "Harbor", {"segment": "cold_chain", "industry": "logistics", "signal": ["mold_only"], "units": 70}, base_score=80.0),
        Record("c3", "Silverline", {"segment": "dry_van", "industry": "gambling", "signal": ["multi_site"], "units": 85}, base_score=79.0),
        Record("c4", "Summit", {"segment": "dry_van", "industry": "logistics", "signal": ["expansion"], "units": 60}, base_score=64.0),
    ]
    rs_path = tmp_path / "ruleset.json"
    ds_path = tmp_path / "dataset.json"
    csv_path = tmp_path / "markups.csv"
    rs_path.write_text(ruleset.to_json(), encoding="utf-8")
    ds_path.write_text(json.dumps([r.to_dict() for r in records], indent=2), encoding="utf-8")
    csv_path.write_text(
        "record_id,predicted_tier,expected_tier,reason\n"
        "c1,A,A,Good fit\n"
        "c2,A,C,Mold-only caps at C\n"
        "c3,A,D,Exclude gambling\n"
        "c4,B,B,Accurate\n",
        encoding="utf-8",
    )
    return rs_path, ds_path, csv_path


def test_cli_evaluate_and_preview(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rs_path, ds_path, csv_path = _write_cli_fixtures(tmp_path)

    rc = main(["evaluate", "--ruleset", str(rs_path), "--dataset", str(ds_path), "--json"])
    assert rc == 0
    eval_payload = json.loads(capsys.readouterr().out)
    assert eval_payload["tier_counts"]["A"] == 3
    assert eval_payload["tier_counts"]["B"] == 1

    rc = main(
        [
            "preview",
            "--ruleset",
            str(rs_path),
            "--dataset",
            str(ds_path),
            "--markups",
            str(csv_path),
            "--edit",
            "cap signal mold_only at C",
            "--edit",
            "exclude industry gambling",
            "--json",
        ]
    )
    assert rc == 0
    prev_payload = json.loads(capsys.readouterr().out)
    assert prev_payload["migration_matrix"] == {"A->C": 1, "A->D": 1}
    assert prev_payload["agreement"]["agree_before"] == 2
    assert prev_payload["agreement"]["agree_after"] == 4


def test_cli_render_doc_and_diff_docs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rs_path, _ds_path, _csv_path = _write_cli_fixtures(tmp_path)
    out_doc = tmp_path / "logic.md"
    rc = main(["render-doc", "--ruleset", str(rs_path), "--out", str(out_doc)])
    assert rc == 0
    assert out_doc.is_file()
    assert "# cli-tiering logic document (version 1)" in out_doc.read_text(encoding="utf-8")

    rs_v2 = tmp_path / "ruleset_v2.json"
    obj = json.loads(rs_path.read_text(encoding="utf-8"))
    obj["version"] = 2
    obj["cutoffs"][0]["min_score"] = 80.0
    rs_v2.write_text(json.dumps(obj, indent=2), encoding="utf-8")

    capsys.readouterr()
    rc = main(["diff-docs", "--before", str(rs_path), "--after", str(rs_v2)])
    assert rc == 0
    diff_out = capsys.readouterr().out
    assert "Changed tier A cutoff from 75 to 80" in diff_out


def test_cli_promote_verify_tamper_and_rollback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rs_path, ds_path, csv_path = _write_cli_fixtures(tmp_path)
    store = tmp_path / "store"

    # Promote v1 baseline
    assert main(["promote", "--ruleset", str(rs_path), "--dataset", str(ds_path), "--store", str(store), "--approved-by", "ops", "--json"]) == 0
    p1 = json.loads(capsys.readouterr().out)

    # Promote v2 with edit
    assert (
        main(
            [
                "promote",
                "--ruleset",
                str(rs_path),
                "--dataset",
                str(ds_path),
                "--store",
                str(store),
                "--approved-by",
                "ops",
                "--markups",
                str(csv_path),
                "--edit",
                "cap signal mold_only at C",
                "--json",
            ]
        )
        == 0
    )
    p2 = json.loads(capsys.readouterr().out)
    assert p2["bundle_id"] != p1["bundle_id"]

    # Verify via store pointer
    assert main(["verify-bundle", "--store", str(store), "--json"]) == 0
    ver = json.loads(capsys.readouterr().out)
    assert ver["ok"] is True

    # Rollback to p1
    assert main(["rollback", "--store", str(store)]) == 0
    rb_out = capsys.readouterr().out
    assert p1["bundle_id"] in rb_out

    # Tamper with p2 and confirm verify-bundle fails closed with exit code 1
    p2_doc = Path(p2["bundle_dir"]) / "logic_doc.md"
    p2_doc.write_text(p2_doc.read_text(encoding="utf-8") + "\nTAMPER\n", encoding="utf-8")
    assert main(["verify-bundle", "--bundle", p2["bundle_dir"]]) == 1
    assert "error:" in capsys.readouterr().err


def test_cli_fails_closed_on_unparseable_edit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rs_path, ds_path, _ = _write_cli_fixtures(tmp_path)
    rc = main(["preview", "--ruleset", str(rs_path), "--dataset", str(ds_path), "--edit", "gibberish command"])
    assert rc == 1
    assert "error:" in capsys.readouterr().err


def test_cli_demo_runs_offline(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["demo"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Verified OK:     True" in out
    assert "Reviewer agreement:" in out
