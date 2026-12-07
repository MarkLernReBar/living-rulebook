"""Immutable SHA-256 versioned bundle publisher, verifier, atomic pointer updater, and rollback."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from living_rulebook.ast_rules import RuleSet
from living_rulebook.feedback import ReviewerMarkup
from living_rulebook.logic_doc import render_logic_doc
from living_rulebook.scenarios import SanityGuardError, SanityPolicy, ScenarioFork, ScenarioPreview

_HEX64_RE = re.compile(r"^[a-f0-9]{64}$")
_REQUIRED_FILES = ("ruleset.json", "logic_doc.md")


class BundleVerificationError(ValueError):
    """Raised when an immutable bundle fails SHA-256, schema, or AST-doc consistency verification."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return cleaned or "rulebook"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def compute_bundle_sha256(
    *,
    ruleset_json_bytes: bytes,
    logic_doc_bytes: bytes,
    dataset_fingerprint: str,
) -> str:
    """Compute composite SHA-256 over (ruleset_json, logic_doc_md, dataset_fingerprint)."""
    payload = {
        "ruleset_json_sha256": _sha256_bytes(ruleset_json_bytes),
        "logic_doc_md_sha256": _sha256_bytes(logic_doc_bytes),
        "dataset_fingerprint": dataset_fingerprint,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(canonical)


@dataclass(frozen=True)
class FileDigestEntry:
    sha256: str
    size: int

    def to_dict(self) -> dict[str, object]:
        return {"sha256": self.sha256, "size": self.size}

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> FileDigestEntry:
        sha = str(raw["sha256"])
        size = int(cast(int, raw["size"]))
        if not _HEX64_RE.fullmatch(sha):
            raise BundleVerificationError(f"Invalid SHA-256 digest in manifest: {sha!r}")
        if size < 0:
            raise BundleVerificationError(f"Negative file size in manifest: {size}")
        return cls(sha256=sha, size=size)


@dataclass(frozen=True)
class BundleManifest:
    """Cryptographic manifest sealing a published rulebook version."""

    schema_version: int
    bundle_id: str
    ruleset_name: str
    version: int
    ruleset_digest: str
    dataset_fingerprint: str
    bundle_sha256: str
    published_at: str
    approved_by: str | None
    files: dict[str, FileDigestEntry]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "bundle_id": self.bundle_id,
            "ruleset_name": self.ruleset_name,
            "version": self.version,
            "ruleset_digest": self.ruleset_digest,
            "dataset_fingerprint": self.dataset_fingerprint,
            "bundle_sha256": self.bundle_sha256,
            "published_at": self.published_at,
            "approved_by": self.approved_by,
            "files": {name: entry.to_dict() for name, entry in sorted(self.files.items())},
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=2) + "\n"

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> BundleManifest:
        files_raw = raw.get("files")
        if not isinstance(files_raw, Mapping):
            raise BundleVerificationError("Manifest files field must be a mapping")
        files = {
            str(name): FileDigestEntry.from_dict(cast(Mapping[str, object], entry))
            for name, entry in files_raw.items()
        }
        bundle_sha = str(raw["bundle_sha256"])
        if not _HEX64_RE.fullmatch(bundle_sha):
            raise BundleVerificationError(f"Invalid bundle_sha256: {bundle_sha!r}")
        return cls(
            schema_version=int(cast(int, raw["schema_version"])),
            bundle_id=str(raw["bundle_id"]),
            ruleset_name=str(raw["ruleset_name"]),
            version=int(cast(int, raw["version"])),
            ruleset_digest=str(raw["ruleset_digest"]),
            dataset_fingerprint=str(raw["dataset_fingerprint"]),
            bundle_sha256=bundle_sha,
            published_at=str(raw["published_at"]),
            approved_by=str(raw["approved_by"]) if raw.get("approved_by") is not None else None,
            files=files,
        )

    @classmethod
    def from_json(cls, text: str) -> BundleManifest:
        parsed = json.loads(text)
        if not isinstance(parsed, Mapping):
            raise BundleVerificationError("Manifest JSON must decode to an object")
        return cls.from_dict(parsed)


@dataclass(frozen=True)
class CurrentPointer:
    """Atomic store pointer naming the active verified bundle and rollback target."""

    schema_version: int
    bundle_id: str
    ruleset_name: str
    version: int
    ruleset_digest: str
    bundle_sha256: str
    dataset_fingerprint: str
    published_at: str
    previous_bundle_id: str | None = None
    history: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "bundle_id": self.bundle_id,
            "ruleset_name": self.ruleset_name,
            "version": self.version,
            "ruleset_digest": self.ruleset_digest,
            "bundle_sha256": self.bundle_sha256,
            "dataset_fingerprint": self.dataset_fingerprint,
            "published_at": self.published_at,
            "previous_bundle_id": self.previous_bundle_id,
            "history": list(self.history),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=2) + "\n"

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> CurrentPointer:
        hist_raw = raw.get("history", [])
        if not isinstance(hist_raw, (list, tuple)):
            raise BundleVerificationError("Pointer history must be a list")
        prev = raw.get("previous_bundle_id")
        return cls(
            schema_version=int(cast(int, raw["schema_version"])),
            bundle_id=str(raw["bundle_id"]),
            ruleset_name=str(raw["ruleset_name"]),
            version=int(cast(int, raw["version"])),
            ruleset_digest=str(raw["ruleset_digest"]),
            bundle_sha256=str(raw["bundle_sha256"]),
            dataset_fingerprint=str(raw["dataset_fingerprint"]),
            published_at=str(raw["published_at"]),
            previous_bundle_id=str(prev) if prev is not None else None,
            history=tuple(str(item) for item in hist_raw),
        )

    @classmethod
    def from_json(cls, text: str) -> CurrentPointer:
        parsed = json.loads(text)
        if not isinstance(parsed, Mapping):
            raise BundleVerificationError("Current pointer JSON must decode to an object")
        return cls.from_dict(parsed)


@dataclass(frozen=True)
class BundleVerificationResult:
    """Outcome of cryptographic and AST-doc consistency verification for a bundle directory."""

    ok: bool
    bundle_dir: str
    bundle_id: str
    bundle_sha256: str
    errors: tuple[str, ...] = ()
    manifest: BundleManifest | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "bundle_dir": self.bundle_dir,
            "bundle_id": self.bundle_id,
            "bundle_sha256": self.bundle_sha256,
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class PromotionResult:
    """Published bundle manifest, updated pointer, and final scenario preview for a promoted fork."""

    manifest: BundleManifest
    pointer: CurrentPointer
    bundle_dir: Path
    preview: ScenarioPreview


def _read_existing_pointer(store_dir: Path) -> CurrentPointer | None:
    pointer_path = store_dir / "current.json"
    if not pointer_path.exists():
        return None
    return CurrentPointer.from_json(pointer_path.read_text(encoding="utf-8"))


def publish_bundle(
    ruleset: RuleSet,
    store_dir: str | Path,
    *,
    dataset_fingerprint: str,
    approved_by: str | None = None,
    published_at: str | None = None,
    update_current: bool = True,
) -> tuple[BundleManifest, Path, CurrentPointer | None]:
    """Publish an immutable versioned bundle and atomically update current.json."""
    if not dataset_fingerprint.strip():
        raise BundleVerificationError("dataset_fingerprint must be non-empty")

    root = Path(store_dir)
    bundles_root = root / "bundles"
    bundles_root.mkdir(parents=True, exist_ok=True)

    stamp = published_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    effective_ruleset = replace(
        ruleset,
        approved_by=approved_by if approved_by is not None else ruleset.approved_by,
        approved_at=ruleset.approved_at or (stamp if (approved_by or ruleset.approved_by) else None),
    )

    ruleset_bytes = effective_ruleset.to_json().encode("utf-8")
    logic_doc_bytes = render_logic_doc(effective_ruleset).encode("utf-8")
    bundle_sha = compute_bundle_sha256(
        ruleset_json_bytes=ruleset_bytes,
        logic_doc_bytes=logic_doc_bytes,
        dataset_fingerprint=dataset_fingerprint,
    )
    bundle_id = f"{_slug(effective_ruleset.name)}-v{effective_ruleset.version}-{bundle_sha[:12]}"

    manifest = BundleManifest(
        schema_version=1,
        bundle_id=bundle_id,
        ruleset_name=effective_ruleset.name,
        version=effective_ruleset.version,
        ruleset_digest=effective_ruleset.digest(),
        dataset_fingerprint=dataset_fingerprint,
        bundle_sha256=bundle_sha,
        published_at=stamp,
        approved_by=effective_ruleset.approved_by,
        files={
            "ruleset.json": FileDigestEntry(sha256=_sha256_bytes(ruleset_bytes), size=len(ruleset_bytes)),
            "logic_doc.md": FileDigestEntry(sha256=_sha256_bytes(logic_doc_bytes), size=len(logic_doc_bytes)),
        },
    )

    final_dir = bundles_root / bundle_id
    if final_dir.exists():
        existing = verify_bundle(final_dir, expected_bundle_sha256=bundle_sha, raise_on_error=True)
        assert existing.manifest is not None
        manifest = existing.manifest
    else:
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=str(bundles_root)))
        try:
            _atomic_write_text(staging / "ruleset.json", ruleset_bytes.decode("utf-8"))
            _atomic_write_text(staging / "logic_doc.md", logic_doc_bytes.decode("utf-8"))
            _atomic_write_text(staging / "manifest.json", manifest.to_json())
            os.replace(staging, final_dir)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        verify_bundle(final_dir, expected_bundle_sha256=bundle_sha, raise_on_error=True)

    pointer: CurrentPointer | None = None
    if update_current:
        prior = _read_existing_pointer(root)
        prev_id = prior.bundle_id if prior and prior.bundle_id != bundle_id else (prior.previous_bundle_id if prior else None)
        history_list = list(prior.history) if prior else []
        if not history_list or history_list[-1] != bundle_id:
            history_list.append(bundle_id)
        pointer = CurrentPointer(
            schema_version=1,
            bundle_id=bundle_id,
            ruleset_name=manifest.ruleset_name,
            version=manifest.version,
            ruleset_digest=manifest.ruleset_digest,
            bundle_sha256=manifest.bundle_sha256,
            dataset_fingerprint=manifest.dataset_fingerprint,
            published_at=manifest.published_at,
            previous_bundle_id=prev_id,
            history=tuple(history_list),
        )
        _atomic_write_text(root / "current.json", pointer.to_json())

    return manifest, final_dir, pointer


def verify_bundle(
    bundle_dir: str | Path,
    *,
    expected_bundle_sha256: str | None = None,
    expected_dataset_fingerprint: str | None = None,
    raise_on_error: bool = True,
) -> BundleVerificationResult:
    """Verify SHA-256 hashes, file inventory, and AST-to-doc byte equality for a bundle directory."""
    root = Path(bundle_dir)
    errors: list[str] = []
    manifest: BundleManifest | None = None
    bundle_id = root.name
    bundle_sha = ""

    if not root.is_dir():
        errors.append(f"Bundle directory does not exist: {root}")
    else:
        manifest_path = root / "manifest.json"
        if not manifest_path.is_file():
            errors.append("Missing manifest.json")
        else:
            try:
                manifest = BundleManifest.from_json(manifest_path.read_text(encoding="utf-8"))
                bundle_id = manifest.bundle_id
                bundle_sha = manifest.bundle_sha256
            except (json.JSONDecodeError, KeyError, ValueError) as exc:
                errors.append(f"Invalid manifest.json: {exc}")

    if manifest is not None:
        disk_files = sorted(
            str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and p.name != "manifest.json"
        )
        expected_files = sorted(manifest.files.keys())
        if set(_REQUIRED_FILES) - set(manifest.files.keys()):
            errors.append("Manifest missing required file entries (ruleset.json, logic_doc.md)")
        if disk_files != expected_files:
            errors.append(f"File inventory mismatch: expected {expected_files}, found {disk_files}")

        loaded_bytes: dict[str, bytes] = {}
        for name, entry in manifest.files.items():
            fpath = root / name
            if not fpath.is_file():
                errors.append(f"Missing bundle file: {name}")
                continue
            data = fpath.read_bytes()
            loaded_bytes[name] = data
            if len(data) != entry.size:
                errors.append(f"Size mismatch for {name}: expected {entry.size}, got {len(data)}")
            actual_sha = _sha256_bytes(data)
            if actual_sha != entry.sha256:
                errors.append(f"SHA-256 mismatch for {name}: expected {entry.sha256}, got {actual_sha}")

        if "ruleset.json" in loaded_bytes and "logic_doc.md" in loaded_bytes:
            recomputed_bundle_sha = compute_bundle_sha256(
                ruleset_json_bytes=loaded_bytes["ruleset.json"],
                logic_doc_bytes=loaded_bytes["logic_doc.md"],
                dataset_fingerprint=manifest.dataset_fingerprint,
            )
            if recomputed_bundle_sha != manifest.bundle_sha256:
                errors.append(
                    f"Composite bundle_sha256 mismatch: manifest={manifest.bundle_sha256}, "
                    f"recomputed={recomputed_bundle_sha}"
                )
            try:
                ruleset = RuleSet.from_json(loaded_bytes["ruleset.json"].decode("utf-8"))
                if ruleset.digest() != manifest.ruleset_digest:
                    errors.append(
                        f"RuleSet semantic digest mismatch: manifest={manifest.ruleset_digest}, "
                        f"actual={ruleset.digest()}"
                    )
                expected_doc = render_logic_doc(ruleset).encode("utf-8")
                if loaded_bytes["logic_doc.md"] != expected_doc:
                    errors.append(
                        "Logic doc drift detected: logic_doc.md does not match AST-compiled render_logic_doc(ruleset)"
                    )
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                errors.append(f"Invalid ruleset.json: {exc}")

        if expected_bundle_sha256 is not None and manifest.bundle_sha256 != expected_bundle_sha256:
            errors.append(
                f"Expected bundle_sha256 {expected_bundle_sha256}, found {manifest.bundle_sha256}"
            )
        if expected_dataset_fingerprint is not None and manifest.dataset_fingerprint != expected_dataset_fingerprint:
            errors.append(
                f"Expected dataset_fingerprint {expected_dataset_fingerprint}, found {manifest.dataset_fingerprint}"
            )

    result = BundleVerificationResult(
        ok=not errors,
        bundle_dir=str(root),
        bundle_id=bundle_id,
        bundle_sha256=bundle_sha,
        errors=tuple(errors),
        manifest=manifest,
    )
    if not result.ok and raise_on_error:
        raise BundleVerificationError("; ".join(errors))
    return result


def promote_fork(
    fork: ScenarioFork,
    store_dir: str | Path,
    *,
    approved_by: str,
    markups: Sequence[ReviewerMarkup] = (),
    sanity_policy: SanityPolicy | None = None,
    allow_blocking: bool = False,
    note: str = "",
    approved_at: str | None = None,
) -> PromotionResult:
    """Verify sanity guards on a ScenarioFork, publish an immutable bundle, and advance current.json."""
    if not approved_by.strip():
        raise BundleVerificationError("approved_by must be non-empty when promoting a scenario fork")

    final_preview = fork.preview(
        markups=markups,
        sanity_policy=sanity_policy,
        compare_against_base=True,
    )
    if final_preview.has_blocking_warnings and not allow_blocking:
        raise SanityGuardError(final_preview)

    stamp = approved_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    promoted_version = (
        fork.current_ruleset.version
        if fork.current_ruleset.version > fork.base_ruleset.version
        else fork.base_ruleset.version + 1
    )
    promoted_ruleset = replace(
        fork.current_ruleset,
        version=promoted_version,
        parent_version=fork.base_ruleset.version,
        approved_by=approved_by.strip(),
        approved_at=stamp,
        note=note or fork.current_ruleset.note,
    )
    manifest, bundle_dir, pointer = publish_bundle(
        promoted_ruleset,
        store_dir,
        dataset_fingerprint=fork.dataset_fingerprint,
        approved_by=approved_by.strip(),
        published_at=stamp,
        update_current=True,
    )
    assert pointer is not None
    return PromotionResult(
        manifest=manifest,
        pointer=pointer,
        bundle_dir=bundle_dir,
        preview=final_preview,
    )


def rollback_bundle(
    store_dir: str | Path,
    *,
    target_bundle_id: str | None = None,
) -> CurrentPointer:
    """Verify a previously published bundle and atomically roll current.json back to it."""
    root = Path(store_dir)
    current = _read_existing_pointer(root)
    if current is None:
        raise BundleVerificationError(f"No current.json found in store {root}")

    chosen_id = target_bundle_id or current.previous_bundle_id
    if not chosen_id:
        raise BundleVerificationError("No previous bundle recorded to roll back to")

    target_dir = root / "bundles" / chosen_id
    verified = verify_bundle(target_dir, raise_on_error=True)
    assert verified.manifest is not None
    manifest = verified.manifest

    history_list = [*current.history, chosen_id]
    updated = CurrentPointer(
        schema_version=1,
        bundle_id=manifest.bundle_id,
        ruleset_name=manifest.ruleset_name,
        version=manifest.version,
        ruleset_digest=manifest.ruleset_digest,
        bundle_sha256=manifest.bundle_sha256,
        dataset_fingerprint=manifest.dataset_fingerprint,
        published_at=manifest.published_at,
        previous_bundle_id=current.bundle_id,
        history=tuple(history_list),
    )
    _atomic_write_text(root / "current.json", updated.to_json())
    return updated


def read_current_bundle(store_dir: str | Path) -> tuple[CurrentPointer, BundleManifest, RuleSet, str]:
    """Load and cryptographically verify the active bundle referenced by current.json."""
    root = Path(store_dir)
    pointer = _read_existing_pointer(root)
    if pointer is None:
        raise BundleVerificationError(f"No current.json found in store {root}")
    bundle_dir = root / "bundles" / pointer.bundle_id
    verified = verify_bundle(
        bundle_dir,
        expected_bundle_sha256=pointer.bundle_sha256,
        expected_dataset_fingerprint=pointer.dataset_fingerprint,
        raise_on_error=True,
    )
    assert verified.manifest is not None
    ruleset = RuleSet.from_json((bundle_dir / "ruleset.json").read_text(encoding="utf-8"))
    logic_doc_md = (bundle_dir / "logic_doc.md").read_text(encoding="utf-8")
    return pointer, verified.manifest, ruleset, logic_doc_md
