"""Behavioral tests for living_rulebook.bundles."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from living_rulebook.ast_rules import Condition, Record, Rule, RuleSet, TierThreshold, dataset_fingerprint
from living_rulebook.bundles import (
    BundleVerificationError,
    compute_bundle_sha256,
    promote_fork,
    publish_bundle,
    read_current_bundle,
    rollback_bundle,
    verify_bundle,
)
from living_rulebook.scenarios import SanityGuardError, ScenarioFork


def _sample_records() -> list[Record]:
    return [
        Record("r1", "Northwind", {"segment": "cold_chain", "industry": "logistics", "units": 90}, base_score=85.0),
        Record("r2", "Harbor", {"segment": "dry_van", "industry": "logistics", "units": 60}, base_score=65.0),
        Record("r3", "Cedar", {"segment": "dry_van", "industry": "gambling", "units": 70}, base_score=78.0),
        Record("r4", "Summit", {"segment": "last_mile", "industry": "logistics", "units": 30}, base_score=45.0),
    ]


def _base_ruleset() -> RuleSet:
    return RuleSet(
        name="account-tiering",
        version=1,
        cutoffs=(TierThreshold("A", 75.0), TierThreshold("B", 55.0)),
        rules=(Rule.exclude(id="min-units", when=(Condition("units", "lt", 15),), reason="Min 15"),),
    )


def test_publish_and_verify_bundle_with_composite_sha256(tmp_path: Path) -> None:
    rs = _base_ruleset()
    recs = _sample_records()
    fp = dataset_fingerprint(recs)

    manifest, bundle_dir, pointer = publish_bundle(rs, tmp_path, dataset_fingerprint=fp, approved_by="ops-lead")
    assert pointer is not None
    assert pointer.bundle_id == manifest.bundle_id
    assert (tmp_path / "current.json").is_file()

    expected_sha = compute_bundle_sha256(
        ruleset_json_bytes=(bundle_dir / "ruleset.json").read_bytes(),
        logic_doc_bytes=(bundle_dir / "logic_doc.md").read_bytes(),
        dataset_fingerprint=fp,
    )
    assert manifest.bundle_sha256 == expected_sha

    res = verify_bundle(bundle_dir, expected_bundle_sha256=expected_sha, expected_dataset_fingerprint=fp)
    assert res.ok
    loaded_ptr, loaded_manifest, loaded_rs, loaded_doc = read_current_bundle(tmp_path)
    assert loaded_ptr.bundle_id == manifest.bundle_id
    assert loaded_manifest.bundle_sha256 == expected_sha
    assert loaded_rs.digest() == rs.digest()
    assert "# account-tiering logic document (version 1)" in loaded_doc


def test_verify_bundle_detects_ruleset_json_tampering(tmp_path: Path) -> None:
    rs = _base_ruleset()
    fp = dataset_fingerprint(_sample_records())
    _manifest, bundle_dir, _ptr = publish_bundle(rs, tmp_path, dataset_fingerprint=fp, approved_by="ops-lead")

    rules_file = bundle_dir / "ruleset.json"
    rules_file.write_text(rules_file.read_text(encoding="utf-8").replace("75.0", "70.0"), encoding="utf-8")

    with pytest.raises(BundleVerificationError):
        verify_bundle(bundle_dir)

    non_raising = verify_bundle(bundle_dir, raise_on_error=False)
    assert not non_raising.ok
    assert any("SHA-256 mismatch" in err for err in non_raising.errors)


def test_verify_bundle_detects_hand_edited_logic_doc_even_if_rehashed(tmp_path: Path) -> None:
    rs = _base_ruleset()
    fp = dataset_fingerprint(_sample_records())
    _manifest, bundle_dir, _ptr = publish_bundle(rs, tmp_path, dataset_fingerprint=fp, approved_by="ops-lead")

    # Simulate an attacker editing logic_doc.md AND rewriting manifest.json hashes to match!
    doc_path = bundle_dir / "logic_doc.md"
    tampered_doc = (doc_path.read_text(encoding="utf-8") + "\nManual override note.\n").encode("utf-8")
    doc_path.write_bytes(tampered_doc)

    manifest_path = bundle_dir / "manifest.json"
    manifest_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_obj["files"]["logic_doc.md"] = {
        "sha256": hashlib.sha256(tampered_doc).hexdigest(),
        "size": len(tampered_doc),
    }
    manifest_obj["bundle_sha256"] = compute_bundle_sha256(
        ruleset_json_bytes=(bundle_dir / "ruleset.json").read_bytes(),
        logic_doc_bytes=tampered_doc,
        dataset_fingerprint=fp,
    )
    manifest_path.write_text(json.dumps(manifest_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    result = verify_bundle(bundle_dir, raise_on_error=False)
    assert not result.ok
    assert any("Logic doc drift detected" in err for err in result.errors)


def test_verify_bundle_detects_dataset_fingerprint_mismatch_and_stray_file(tmp_path: Path) -> None:
    rs = _base_ruleset()
    fp = dataset_fingerprint(_sample_records())
    _manifest, bundle_dir, _ptr = publish_bundle(rs, tmp_path, dataset_fingerprint=fp)

    with pytest.raises(BundleVerificationError):
        verify_bundle(bundle_dir, expected_dataset_fingerprint="0" * 64)

    (bundle_dir / "injected.txt").write_text("stray", encoding="utf-8")
    with pytest.raises(BundleVerificationError):
        verify_bundle(bundle_dir)


def test_promote_fork_and_rollback_atomic_pointer(tmp_path: Path) -> None:
    rs = _base_ruleset()
    recs = _sample_records()
    fork = ScenarioFork.create(name="release-2", base_ruleset=rs, records=recs)

    m1, _d1, ptr1 = publish_bundle(rs, tmp_path, dataset_fingerprint=fork.dataset_fingerprint, approved_by="ops")
    assert ptr1 is not None

    advanced, _prev = fork.commit("exclude industry gambling")
    promoted = promote_fork(advanced, tmp_path, approved_by="ops-lead")
    assert promoted.manifest.version == 2
    assert promoted.pointer.previous_bundle_id == m1.bundle_id
    assert promoted.pointer.history == (m1.bundle_id, promoted.manifest.bundle_id)

    # Roll back to v1
    rolled = rollback_bundle(tmp_path)
    assert rolled.bundle_id == m1.bundle_id
    assert rolled.version == 1
    assert rolled.previous_bundle_id == promoted.manifest.bundle_id

    active_ptr, _active_m, active_rs, _doc = read_current_bundle(tmp_path)
    assert active_ptr.bundle_id == m1.bundle_id
    assert active_rs.version == 1


def test_rollback_refuses_corrupted_previous_bundle(tmp_path: Path) -> None:
    rs = _base_ruleset()
    recs = _sample_records()
    fork = ScenarioFork.create(name="release-2", base_ruleset=rs, records=recs)
    _m1, d1, _ptr1 = publish_bundle(rs, tmp_path, dataset_fingerprint=fork.dataset_fingerprint, approved_by="ops")
    advanced, _ = fork.commit("exclude industry gambling")
    promoted = promote_fork(advanced, tmp_path, approved_by="ops")

    # Corrupt v1 bundle on disk
    (d1 / "ruleset.json").write_text("corrupted", encoding="utf-8")

    with pytest.raises(BundleVerificationError):
        rollback_bundle(tmp_path)

    # Active pointer must remain safely on v2
    active_ptr, _, _, _ = read_current_bundle(tmp_path)
    assert active_ptr.bundle_id == promoted.manifest.bundle_id


def test_promote_fork_refuses_blocking_sanity_guard(tmp_path: Path) -> None:
    rs = _base_ruleset()
    recs = _sample_records()
    fork = ScenarioFork.create(name="dangerous", base_ruleset=rs, records=recs)
    bad_fork, _ = fork.commit("exclude industry logistics", allow_blocking=True)

    with pytest.raises(SanityGuardError):
        promote_fork(bad_fork, tmp_path, approved_by="ops")
    assert not (tmp_path / "current.json").exists()


def test_idempotent_republish_preserves_existing_bundle(tmp_path: Path) -> None:
    rs = _base_ruleset()
    fp = dataset_fingerprint(_sample_records())
    m1, d1, _ = publish_bundle(rs, tmp_path, dataset_fingerprint=fp, approved_by="ops", published_at="2026-12-01T00:00:00Z")
    m2, d2, _ = publish_bundle(rs, tmp_path, dataset_fingerprint=fp, approved_by="ops", published_at="2026-12-01T00:00:00Z")
    assert m1.bundle_id == m2.bundle_id
    assert d1 == d2
    assert verify_bundle(d2).ok


def test_verify_bundle_detects_manifest_dataset_fingerprint_tampering(tmp_path: Path) -> None:
    rs = _base_ruleset()
    fp = dataset_fingerprint(_sample_records())
    _manifest, bundle_dir, _ptr = publish_bundle(rs, tmp_path, dataset_fingerprint=fp)

    manifest_path = bundle_dir / "manifest.json"
    obj = json.loads(manifest_path.read_text(encoding="utf-8"))
    obj["dataset_fingerprint"] = "f" * 64
    manifest_path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    result = verify_bundle(bundle_dir, raise_on_error=False)
    assert not result.ok
    assert any("Composite bundle_sha256 mismatch" in err for err in result.errors)

