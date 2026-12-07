"""Spreadsheet reviewer markup parsing and plain-English rule edit mutation compiler."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal, TypeAlias

from living_rulebook.ast_rules import (
    DEFAULT_TIER_ORDER,
    Condition,
    Record,
    Rule,
    RuleError,
    RuleSet,
    TierCap,
    TierThreshold,
    ValueMerge,
    evaluate_dataset,
    is_missing_value,
)


class FeedbackParseError(ValueError):
    """Raised when spreadsheet markups or plain-English edit commands are invalid or unsafe."""


_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}(?!\d)")

_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "record_id": ("record_id", "record id", "id", "account_id", "account id", "entity_id", "uid"),
    "label": ("label", "company", "company_name", "company name", "account", "account_name", "name"),
    "predicted_tier": ("predicted_tier", "predicted tier", "current_tier", "current tier", "model_tier", "tier"),
    "expected_tier": (
        "expected_tier",
        "expected tier",
        "suggested_tier",
        "suggested tier",
        "should_be",
        "should be",
        "target_tier",
        "target tier",
        "reviewer_tier",
        "reviewer tier",
    ),
    "verdict": ("verdict", "correct", "correct? y/n", "y/n", "agree", "ok"),
    "reason": ("reason", "reviewer_reason", "reviewer reason", "notes", "note", "comment", "why", "feedback"),
    "reviewer": ("reviewer", "rated_by", "rated by", "author", "analyst"),
}

_YES_VALUES = frozenset({"y", "yes", "true", "1", "agree", "correct", "right", "ok"})
_NO_VALUES = frozenset({"n", "no", "false", "0", "disagree", "wrong", "incorrect"})

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(llc|inc|incorporated|corp|corporation|ltd|limited|co|company|plc|holdings|group)\b"
)

_KNOWN_FIELD_HINTS = frozenset(
    {
        "segment",
        "industry",
        "vertical",
        "trade",
        "signal",
        "signals",
        "category",
        "region",
        "state",
        "country",
        "channel",
        "source",
        "risk_flag",
        "flag",
        "service",
        "services",
        "product",
        "tier",
        "status",
    }
)


def contains_pii(text: str) -> bool:
    """Return True if text appears to contain an email address or phone number."""
    return bool(_EMAIL_RE.search(text) or _PHONE_RE.search(text))


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return cleaned or "rule"


def _norm_header(text: object) -> str:
    return re.sub(r"[^a-z0-9?_/]+", " ", str(text).strip().lower()).strip()


def _norm_label(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    prev = None
    while prev != cleaned:
        prev = cleaned
        cleaned = re.sub(r"\s+", " ", _LEGAL_SUFFIX_RE.sub(" ", cleaned)).strip()
    return cleaned


def _detect_delimiter(text: str) -> str:
    first = next((line for line in text.splitlines() if line.strip()), "")
    for delim in ("\t", ",", ";"):
        if first and len(next(csv.reader([first], delimiter=delim))) > 1:
            return delim
    return ","


def _match_columns(header: Sequence[str]) -> dict[str, int]:
    normed = [_norm_header(col) for col in header]
    found: dict[str, int] = {}
    for canonical, aliases in _HEADER_ALIASES.items():
        norm_aliases = tuple(_norm_header(a) for a in aliases)
        idx = next((i for i, col in enumerate(normed) if col in norm_aliases), None)
        if idx is not None:
            found[canonical] = idx
    return found


def _parse_tier_token(raw: str, valid_tiers: Sequence[str]) -> str | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    tier_lookup = {t.lower(): t for t in valid_tiers}
    low = cleaned.lower()
    if low in tier_lookup:
        return tier_lookup[low]
    m = re.match(r"^(?:tier\s*)?([a-z0-9_-]+)\b", low)
    if m and m.group(1) in tier_lookup:
        return tier_lookup[m.group(1)]
    return None


def _direction_from_words(text: str) -> Literal["higher", "lower", "exclude"] | None:
    low = text.lower()
    if any(tok in low for tok in ("exclude", "disqualif", "not a fit", "not icp", "reject", "decline")):
        return "exclude"
    if any(tok in low for tok in ("lower", "too high", "downgrade", "cap", "overstated")):
        return "lower"
    if any(tok in low for tok in ("higher", "too low", "upgrade", "raise", "understated")):
        return "higher"
    return None


@dataclass(frozen=True)
class ReviewerMarkup:
    """Single parsed reviewer verdict comparing expected tier against predicted tier."""

    record_id: str
    label: str
    predicted_tier: str
    expected_tier: str | None
    verdict: Literal["agree", "disagree"]
    direction: Literal["keep", "higher", "lower", "exclude"] | None
    reason: str = ""
    reviewer: str = ""
    source_row: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "record_id": self.record_id,
            "label": self.label,
            "predicted_tier": self.predicted_tier,
            "expected_tier": self.expected_tier,
            "verdict": self.verdict,
            "direction": self.direction,
            "reason": self.reason,
            "reviewer": self.reviewer,
            "source_row": self.source_row,
        }


@dataclass(frozen=True)
class MarkupBatch:
    """Auditable result of parsing a spreadsheet or table of reviewer markups."""

    source: str
    markups: tuple[ReviewerMarkup, ...]
    unmatched: tuple[dict[str, str], ...] = ()
    unreadable: tuple[dict[str, str], ...] = ()
    conflicts: tuple[dict[str, str], ...] = ()
    blank_rows: int = 0
    content_digest: str = ""

    @property
    def agree_count(self) -> int:
        return sum(1 for m in self.markups if m.verdict == "agree")

    @property
    def disagree_count(self) -> int:
        return sum(1 for m in self.markups if m.verdict == "disagree")


def _batch_digest(source: str, markups: Sequence[ReviewerMarkup]) -> str:
    payload = {
        "source": source,
        "markups": [m.to_dict() for m in markups],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_reviewer_rows(
    rows: Sequence[Mapping[str, object]],
    *,
    records: Sequence[Record] | None = None,
    valid_tiers: Sequence[str] = DEFAULT_TIER_ORDER,
    exclusion_tier: str | None = None,
    source: str = "rows",
    reject_pii: bool = True,
) -> MarkupBatch:
    """Parse structured dict rows of reviewer markups into an auditable MarkupBatch."""
    if not valid_tiers:
        raise FeedbackParseError("valid_tiers must be non-empty")
    rank = {t: len(valid_tiers) - idx for idx, t in enumerate(valid_tiers)}
    excl_tier = exclusion_tier or valid_tiers[-1]

    by_id: dict[str, Record] = {}
    by_label: dict[str, list[Record]] = defaultdict(list)
    if records is not None:
        for rec in records:
            by_id[rec.record_id.strip().lower()] = rec
            if rec.label.strip():
                by_label[_norm_label(rec.label)].append(rec)

    resolved: dict[str, ReviewerMarkup] = {}
    unmatched: list[dict[str, str]] = []
    unreadable: list[dict[str, str]] = []
    conflicts: list[dict[str, str]] = []
    blank_rows = 0

    for row_idx, raw_row in enumerate(rows, start=1):
        where = f"{source} row {row_idx}"
        norm_row: dict[str, str] = {}
        for k, v in raw_row.items():
            norm_k = _norm_header(k)
            val_str = "" if v is None else str(v).strip()
            for canonical, aliases in _HEADER_ALIASES.items():
                if norm_k in tuple(_norm_header(a) for a in aliases):
                    norm_row.setdefault(canonical, val_str)
                    break

        if not any(norm_row.values()):
            blank_rows += 1
            continue

        if reject_pii and any(contains_pii(val) for val in norm_row.values()):
            raise FeedbackParseError(
                f"{where} contains email or phone contact data; remove contact details before importing markups"
            )

        rec_id_raw = norm_row.get("record_id", "")
        label_raw = norm_row.get("label", "")
        pred_raw = norm_row.get("predicted_tier", "")
        exp_raw = norm_row.get("expected_tier", "")
        verdict_raw = norm_row.get("verdict", "")
        reason = norm_row.get("reason", "")
        reviewer = norm_row.get("reviewer", "")

        if not exp_raw and not verdict_raw:
            blank_rows += 1
            continue

        matched_id = rec_id_raw
        matched_label = label_raw
        if records is not None:
            matched_rec: Record | None = None
            if rec_id_raw and rec_id_raw.lower() in by_id:
                matched_rec = by_id[rec_id_raw.lower()]
            elif label_raw:
                candidates = by_label.get(_norm_label(label_raw), [])
                if len(candidates) == 1:
                    matched_rec = candidates[0]
                elif len(candidates) > 1:
                    unmatched.append(
                        {
                            "where": where,
                            "record_id": rec_id_raw,
                            "label": label_raw,
                            "why": "matches multiple records by label",
                        }
                    )
                    continue
            if matched_rec is None:
                unmatched.append(
                    {
                        "where": where,
                        "record_id": rec_id_raw,
                        "label": label_raw,
                        "why": "matches no record in dataset",
                    }
                )
                continue
            matched_id = matched_rec.record_id
            matched_label = matched_rec.label or label_raw
        elif not matched_id:
            if matched_label:
                matched_id = _slug(matched_label)
            else:
                unreadable.append({"where": where, "why": "missing record_id and label"})
                continue

        predicted_tier = _parse_tier_token(pred_raw, valid_tiers)
        expected_tier = _parse_tier_token(exp_raw, valid_tiers) if exp_raw else None

        if exp_raw and expected_tier is None:
            unreadable.append({"where": where, "record_id": matched_id, "why": f"invalid expected_tier {exp_raw!r}"})
            continue
        if pred_raw and predicted_tier is None:
            unreadable.append({"where": where, "record_id": matched_id, "why": f"invalid predicted_tier {pred_raw!r}"})
            continue

        verdict: Literal["agree", "disagree"]
        direction: Literal["keep", "higher", "lower", "exclude"] | None = None

        if verdict_raw:
            v_low = verdict_raw.lower()
            if v_low in _YES_VALUES:
                verdict = "agree"
                direction = "keep"
                if expected_tier is None and predicted_tier is not None:
                    expected_tier = predicted_tier
            elif v_low in _NO_VALUES:
                verdict = "disagree"
            else:
                unreadable.append({"where": where, "record_id": matched_id, "why": f"invalid verdict {verdict_raw!r}"})
                continue
        else:
            assert expected_tier is not None
            if predicted_tier is not None and expected_tier == predicted_tier:
                verdict = "agree"
                direction = "keep"
            else:
                verdict = "disagree"

        if verdict == "disagree":
            if expected_tier is not None:
                if expected_tier == excl_tier:
                    direction = "exclude"
                elif predicted_tier is not None:
                    if rank[expected_tier] > rank[predicted_tier]:
                        direction = "higher"
                    elif rank[expected_tier] < rank[predicted_tier]:
                        direction = "lower"
                    else:
                        unreadable.append(
                            {
                                "where": where,
                                "record_id": matched_id,
                                "why": "marked disagree but expected_tier equals predicted_tier",
                            }
                        )
                        continue
            else:
                direction = _direction_from_words(f"{exp_raw} {reason}")
                if direction is None:
                    unreadable.append(
                        {
                            "where": where,
                            "record_id": matched_id,
                            "why": "marked disagree without expected_tier or direction",
                        }
                    )
                    continue

        markup = ReviewerMarkup(
            record_id=matched_id,
            label=matched_label,
            predicted_tier=predicted_tier or "",
            expected_tier=expected_tier,
            verdict=verdict,
            direction=direction,
            reason=reason,
            reviewer=reviewer,
            source_row=where,
        )
        prev = resolved.get(matched_id)
        if prev is not None and (prev.verdict, prev.expected_tier, prev.direction) != (
            markup.verdict,
            markup.expected_tier,
            markup.direction,
        ):
            conflicts.append(
                {
                    "where": where,
                    "record_id": matched_id,
                    "why": (
                        f"conflicting markup for {matched_id}: {prev.source_row} had "
                        f"{prev.verdict}/{prev.expected_tier}, replaced by {markup.verdict}/{markup.expected_tier}"
                    ),
                }
            )
        resolved[matched_id] = markup

    ordered = tuple(sorted(resolved.values(), key=lambda m: (m.record_id, m.source_row)))
    return MarkupBatch(
        source=source,
        markups=ordered,
        unmatched=tuple(unmatched),
        unreadable=tuple(unreadable),
        conflicts=tuple(conflicts),
        blank_rows=blank_rows,
        content_digest=_batch_digest(source, ordered),
    )


def parse_reviewer_csv(
    text: str,
    *,
    records: Sequence[Record] | None = None,
    valid_tiers: Sequence[str] = DEFAULT_TIER_ORDER,
    exclusion_tier: str | None = None,
    source: str = "inline.csv",
    reject_pii: bool = True,
) -> MarkupBatch:
    """Parse CSV, TSV, or semicolon-delimited spreadsheet reviewer markups."""
    if not text.strip():
        raise FeedbackParseError("Reviewer markup CSV is empty")
    delimiter = _detect_delimiter(text)
    parsed = list(csv.reader(io.StringIO(text.lstrip("\ufeff")), delimiter=delimiter))
    header_idx: int | None = None
    col_map: dict[str, int] = {}
    checked = 0
    for idx, line in enumerate(parsed):
        if not any(cell.strip() for cell in line):
            continue
        checked += 1
        candidate = _match_columns(line)
        has_id = "record_id" in candidate or "label" in candidate
        has_feedback = "expected_tier" in candidate or "verdict" in candidate
        if has_id and has_feedback:
            header_idx = idx
            col_map = candidate
            break
        if checked >= 3:
            break

    if header_idx is None:
        raise FeedbackParseError(
            f"{source}: missing required columns (need record_id or company/label, plus expected_tier or verdict)"
        )

    header = parsed[header_idx]
    dict_rows: list[dict[str, object]] = []
    for line in parsed[header_idx + 1 :]:
        if not any(cell.strip() for cell in line):
            continue
        row_obj: dict[str, object] = {}
        for canonical, col_idx in col_map.items():
            row_obj[header[col_idx]] = line[col_idx].strip() if col_idx < len(line) else ""
        dict_rows.append(row_obj)

    return parse_reviewer_rows(
        dict_rows,
        records=records,
        valid_tiers=valid_tiers,
        exclusion_tier=exclusion_tier,
        source=source,
        reject_pii=reject_pii,
    )


# ------------------------------------------------------------------ Typed Rule Mutations


@dataclass(frozen=True)
class MergeValuesMutation:
    """Combine two or more source field values into a single canonical target value."""

    field: str
    sources: tuple[str, ...]
    target: str
    rule_id: str
    reason: str
    raw_command: str
    kind: Literal["merge_values"] = "merge_values"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "rule_id": self.rule_id,
            "field": self.field,
            "sources": list(self.sources),
            "target": self.target,
            "reason": self.reason,
            "raw_command": self.raw_command,
        }


@dataclass(frozen=True)
class AddTierCapMutation:
    """Add a TierCap ceiling limiting matching records to at most max_tier."""

    cap: TierCap
    raw_command: str
    kind: Literal["add_tier_cap"] = "add_tier_cap"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "cap": self.cap.to_dict(),
            "raw_command": self.raw_command,
        }


@dataclass(frozen=True)
class AddRuleMutation:
    """Add a typed Rule (exclusion, score adjustment, component rule, or floor)."""

    rule: Rule
    raw_command: str
    kind: Literal["add_rule"] = "add_rule"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "rule": self.rule.to_dict(),
            "raw_command": self.raw_command,
        }


@dataclass(frozen=True)
class UpdateThresholdMutation:
    """Create or update a numeric threshold rule or cap (e.g. min_units >= 50)."""

    threshold_key: str
    field: str
    op: Literal["lt", "lte", "gt", "gte"]
    new_value: float
    direction: Literal["raise", "lower", "set"]
    tier: str | None
    rule_id: str
    reason: str
    raw_command: str
    kind: Literal["update_threshold"] = "update_threshold"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "threshold_key": self.threshold_key,
            "field": self.field,
            "op": self.op,
            "new_value": self.new_value,
            "direction": self.direction,
            "tier": self.tier,
            "rule_id": self.rule_id,
            "reason": self.reason,
            "raw_command": self.raw_command,
        }


@dataclass(frozen=True)
class SetCutoffMutation:
    """Update the minimum score cutoff for a tier."""

    tier: str
    min_score: float
    direction: Literal["raise", "lower", "set"]
    raw_command: str
    kind: Literal["set_cutoff"] = "set_cutoff"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "tier": self.tier,
            "min_score": self.min_score,
            "direction": self.direction,
            "raw_command": self.raw_command,
        }


@dataclass(frozen=True)
class SetWeightMutation:
    """Update the maximum weight of a scoring component."""

    component: str
    weight: float
    direction: Literal["raise", "lower", "set"]
    raw_command: str
    kind: Literal["set_weight"] = "set_weight"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "component": self.component,
            "weight": self.weight,
            "direction": self.direction,
            "raw_command": self.raw_command,
        }


@dataclass(frozen=True)
class RemoveRuleMutation:
    """Remove an existing Rule, TierCap, or ValueMerge by id."""

    target_id: str
    raw_command: str
    kind: Literal["remove_rule"] = "remove_rule"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "target_id": self.target_id,
            "raw_command": self.raw_command,
        }


RuleMutation: TypeAlias = (
    MergeValuesMutation
    | AddTierCapMutation
    | AddRuleMutation
    | UpdateThresholdMutation
    | SetCutoffMutation
    | SetWeightMutation
    | RemoveRuleMutation
)


def _strip_quotes(token: str) -> str:
    cleaned = token.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        return cleaned[1:-1].strip()
    return cleaned


def _split_reason(command: str) -> tuple[str, str]:
    match = re.search(r"\s+because\s+(.+)$", command.strip(), flags=re.IGNORECASE)
    if match:
        return command.strip()[: match.start()].strip(), match.group(1).strip()
    return command.strip(), ""


def _split_value_list(expr: str) -> tuple[str, ...]:
    pieces = re.split(r"\s*(?:,\s*and\s+|,\s*|\s+and\s+|\s+with\s+)\s*", expr.strip(), flags=re.IGNORECASE)
    cleaned = tuple(_strip_quotes(p) for p in pieces if _strip_quotes(p))
    return cleaned


def _validate_tier(tier_token: str, valid_tiers: Sequence[str], *, raw_command: str) -> str:
    found = _parse_tier_token(tier_token, valid_tiers)
    if found is None:
        raise FeedbackParseError(
            f"Unknown tier {tier_token!r} in command {raw_command!r}; valid tiers: {', '.join(valid_tiers)}"
        )
    return found


def parse_feedback_mutation(
    command: str,
    *,
    default_field: str = "segment",
    valid_tiers: Sequence[str] = DEFAULT_TIER_ORDER,
    exclusion_tier: str | None = None,
    reason: str = "",
    known_fields: Sequence[str] = (),
) -> RuleMutation:
    """Compile a plain-English rule edit command into a typed, auditable RuleMutation."""
    raw = command.strip()
    if not raw:
        raise FeedbackParseError("Feedback edit command must be non-empty")
    if contains_pii(raw):
        raise FeedbackParseError("Feedback edit command contains email or phone contact data")

    body, inline_reason = _split_reason(raw)
    final_reason = reason.strip() or inline_reason or raw
    excl = exclusion_tier or valid_tiers[-1]
    field_hints = _KNOWN_FIELD_HINTS | {f.strip().lower() for f in known_fields}

    # 1. Remove rule / cap / merge
    m = re.fullmatch(
        r"(?:remove|delete|drop)\s+(?:rule|cap|tier\s+cap|merge)\s+([A-Za-z0-9_.:-]+)",
        body,
        flags=re.IGNORECASE,
    )
    if m:
        return RemoveRuleMutation(target_id=m.group(1), raw_command=raw)

    # 2. Cutoff adjustment: "raise A cutoff to 78", "lower tier B cutoff to 55", "set A cutoff to 80"
    m = re.fullmatch(
        r"(raise|lower|set)\s+(?:tier\s+)?([A-Za-z0-9_-]+)\s+cutoff\s+to\s+(-?\d+(?:\.\d+)?)",
        body,
        flags=re.IGNORECASE,
    )
    if m:
        direction_str = m.group(1).lower()
        tier = _validate_tier(m.group(2), valid_tiers, raw_command=raw)
        score = float(m.group(3))
        if score < 0:
            raise FeedbackParseError(f"Tier cutoff must be non-negative in command {raw!r}")
        direction_lit: Literal["raise", "lower", "set"] = (
            "raise" if direction_str == "raise" else ("lower" if direction_str == "lower" else "set")
        )
        return SetCutoffMutation(tier=tier, min_score=score, direction=direction_lit, raw_command=raw)

    # 3. Component weight adjustment: "set weight license_cert to 20", "raise weight crew_size to 25"
    m = re.fullmatch(
        r"(raise|lower|set)\s+weight\s+([A-Za-z0-9_.-]+)\s+to\s+(-?\d+(?:\.\d+)?)",
        body,
        flags=re.IGNORECASE,
    )
    if m:
        direction_str = m.group(1).lower()
        comp = m.group(2).strip()
        weight = float(m.group(3))
        if weight < 0:
            raise FeedbackParseError(f"Component weight must be non-negative in command {raw!r}")
        direction_lit = "raise" if direction_str == "raise" else ("lower" if direction_str == "lower" else "set")
        return SetWeightMutation(component=comp, weight=weight, direction=direction_lit, raw_command=raw)

    # 4. Merge / combine values:
    #    "merge X and Y"
    #    "merge X and Y into Z"
    #    "merge segment: X and Y into Z"
    #    "merge segment X and Y into Z"
    #    "combine X, Y, and Z into W"
    m = re.fullmatch(
        r"(?:merge|combine)\s+(?:(?:field|on|in)\s+)?(?:([A-Za-z_][A-Za-z0-9_]*)\s*:\s*)?(.+?)(?:\s+(?:into|as|to)\s+(.+))?",
        body,
        flags=re.IGNORECASE,
    )
    if m and re.search(r"\b(?:and|with)\b|,", m.group(2), flags=re.IGNORECASE):
        explicit_field = m.group(1)
        lhs = m.group(2).strip()
        target_raw = m.group(3).strip() if m.group(3) else ""

        field_name = explicit_field.strip() if explicit_field else default_field
        if not explicit_field:
            # Handle "merge segment X and Y" when first token is a known field name
            head_match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s+(.+)$", lhs)
            if head_match and head_match.group(1).lower() in field_hints:
                candidate_rest = head_match.group(2).strip()
                if re.search(r"\b(?:and|with)\b|,", candidate_rest, flags=re.IGNORECASE):
                    field_name = head_match.group(1).strip()
                    lhs = candidate_rest

        sources = _split_value_list(lhs)
        if len(sources) < 2:
            raise FeedbackParseError(f"Merge command requires at least two values to merge: {raw!r}")
        target = _strip_quotes(target_raw) if target_raw else sources[0]
        rule_id = f"merge-{_slug(field_name)}-{_slug(target)}"
        return MergeValuesMutation(
            field=field_name,
            sources=sources,
            target=target,
            rule_id=rule_id,
            reason=final_reason,
            raw_command=raw,
        )

    # 5. Tier cap:
    #    "cap signal S at C"
    #    "cap signal S alone at C"
    #    "cap segment=residential at C"
    #    "cap residential at C"
    m = re.fullmatch(
        r"cap\s+(.+?)\s+(?:at|to)\s+(?:tier\s+)?([A-Za-z0-9_-]+)",
        body,
        flags=re.IGNORECASE,
    )
    if m:
        subject = m.group(1).strip()
        max_tier = _validate_tier(m.group(2), valid_tiers, raw_command=raw)
        alone = False
        alone_match = re.search(r"\s+(?:alone|only)$", subject, flags=re.IGNORECASE)
        if alone_match:
            alone = True
            subject = subject[: alone_match.start()].strip()
        field_name, values = _parse_field_and_values(subject, default_field=default_field, field_hints=field_hints)
        op: Literal["only_in", "in"] = "only_in" if alone else "in"
        cap_id = f"cap-{_slug(field_name)}-{_slug('-'.join(values))}-at-{_slug(max_tier)}"
        return AddTierCapMutation(
            cap=TierCap(
                id=cap_id,
                when=(Condition(field=field_name, op=op, value=values),),
                max_tier=max_tier,
                reason=final_reason,
            ),
            raw_command=raw,
        )

    # 5b. Natural phrasing tier cap: "signal S alone never above C", "mold_only never above C"
    m = re.fullmatch(
        r"(.+?)\s+(?:never\s+above|cannot\s+exceed|max\s+tier)\s+(?:tier\s+)?([A-Za-z0-9_-]+)",
        body,
        flags=re.IGNORECASE,
    )
    if m:
        subject = m.group(1).strip()
        max_tier = _validate_tier(m.group(2), valid_tiers, raw_command=raw)
        alone = False
        alone_match = re.search(r"\s+(?:alone|only)$", subject, flags=re.IGNORECASE)
        if alone_match:
            alone = True
            subject = subject[: alone_match.start()].strip()
        field_name, values = _parse_field_and_values(subject, default_field=default_field, field_hints=field_hints)
        op = "only_in" if alone else "in"
        cap_id = f"cap-{_slug(field_name)}-{_slug('-'.join(values))}-at-{_slug(max_tier)}"
        return AddTierCapMutation(
            cap=TierCap(
                id=cap_id,
                when=(Condition(field=field_name, op=op, value=values),),
                max_tier=max_tier,
                reason=final_reason,
            ),
            raw_command=raw,
        )

    # 6. Numeric threshold update:
    #    "raise min_units to 50"
    #    "raise min_units to 50 cap at C"
    #    "lower max_risk_score to 40"
    #    "set min_employees to 25"
    m = re.fullmatch(
        r"(raise|lower|set)\s+([A-Za-z_][A-Za-z0-9_]*)\s+to\s+(-?\d+(?:\.\d+)?)(?:\s+cap\s+at\s+(?:tier\s+)?([A-Za-z0-9_-]+))?",
        body,
        flags=re.IGNORECASE,
    )
    if m:
        direction_str = m.group(1).lower()
        key = m.group(2).strip()
        val = float(m.group(3))
        cap_tier_raw = m.group(4)
        cap_tier = _validate_tier(cap_tier_raw, valid_tiers, raw_command=raw) if cap_tier_raw else None

        low_key = key.lower()
        if low_key.startswith("max_"):
            target_field = key[4:]
            thresh_op: Literal["lt", "lte", "gt", "gte"] = "gt"
        elif low_key.startswith("min_"):
            target_field = key[4:]
            thresh_op = "lt"
        else:
            target_field = key
            thresh_op = "lt" if direction_str in ("raise", "set") else "gt"

        if not target_field:
            raise FeedbackParseError(f"Threshold name {key!r} is missing a field stem")

        direction_lit = "raise" if direction_str == "raise" else ("lower" if direction_str == "lower" else "set")
        return UpdateThresholdMutation(
            threshold_key=key,
            field=target_field,
            op=thresh_op,
            new_value=val,
            direction=direction_lit,
            tier=cap_tier,
            rule_id=f"threshold-{_slug(key)}",
            reason=final_reason,
            raw_command=raw,
        )

    # 6b. Explicit requirement syntax: "require units >= 50", "require risk <= 30 cap at C"
    m = re.fullmatch(
        r"require\s+([A-Za-z_][A-Za-z0-9_]*)\s*(>=|>|<=|<)\s*(-?\d+(?:\.\d+)?)(?:\s+cap\s+at\s+(?:tier\s+)?([A-Za-z0-9_-]+))?",
        body,
        flags=re.IGNORECASE,
    )
    if m:
        target_field = m.group(1).strip()
        cmp_op = m.group(2)
        val = float(m.group(3))
        cap_tier_raw = m.group(4)
        cap_tier = _validate_tier(cap_tier_raw, valid_tiers, raw_command=raw) if cap_tier_raw else None
        negated: dict[str, Literal["lt", "lte", "gt", "gte"]] = {">=": "lt", ">": "lte", "<=": "gt", "<": "gte"}
        prefix = "min" if cmp_op in (">=", ">") else "max"
        key = f"{prefix}_{target_field}"
        return UpdateThresholdMutation(
            threshold_key=key,
            field=target_field,
            op=negated[cmp_op],
            new_value=val,
            direction="set",
            tier=cap_tier,
            rule_id=f"threshold-{_slug(key)}",
            reason=final_reason,
            raw_command=raw,
        )

    # 7. Exclusion / disqualification:
    #    "exclude industry Z"
    #    "exclude segment=residential"
    #    "disqualify state AK, HI"
    m = re.fullmatch(r"(?:exclude|disqualify|reject)\s+(.+)", body, flags=re.IGNORECASE)
    if m:
        subject = m.group(1).strip()
        field_name, values = _parse_field_and_values(subject, default_field=default_field, field_hints=field_hints)
        rule_id = f"exclude-{_slug(field_name)}-{_slug('-'.join(values))}"
        return AddRuleMutation(
            rule=Rule.exclude(
                id=rule_id,
                when=(Condition(field=field_name, op="in", value=values),),
                tier=excl,
                reason=final_reason,
            ),
            raw_command=raw,
        )

    raise FeedbackParseError(
        f"Could not parse feedback mutation {raw!r}. Supported forms: "
        "'merge X and Y [into Z]', 'cap <field> <value> [alone] at <tier>', "
        "'raise|lower|set min_<field> to <number>', 'raise|lower|set <tier> cutoff to <number>', "
        "'set weight <component> to <number>', 'exclude <field> <value>', 'remove rule <id>'."
    )


def _parse_field_and_values(
    subject: str,
    *,
    default_field: str,
    field_hints: frozenset[str],
) -> tuple[str, tuple[str, ...]]:
    eq_match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(?:=|:)\s*(.+)$", subject)
    if eq_match:
        vals = _split_value_list(eq_match.group(2))
        if not vals:
            raise FeedbackParseError(f"Missing value in {subject!r}")
        return eq_match.group(1).strip(), vals

    parts = subject.split(None, 1)
    if len(parts) == 2 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", parts[0]):
        head = parts[0]
        rest = parts[1].strip()
        if head.lower() in field_hints or "_" in head:
            vals = _split_value_list(rest)
            if vals:
                return head, vals
        # If there are exactly two plain tokens ("industry gambling", "signal S"), treat token 0 as field
        if len(rest.split()) == 1 and not re.search(r",", rest):
            return head, (_strip_quotes(rest),)

    vals = _split_value_list(subject)
    if not vals:
        raise FeedbackParseError(f"Could not extract values from {subject!r}")
    return default_field, vals


def apply_mutation(
    ruleset: RuleSet,
    mutation: RuleMutation,
    *,
    bump_version: bool = False,
    note: str = "",
) -> RuleSet:
    """Apply a single typed RuleMutation purely, returning a new RuleSet."""
    next_version = ruleset.version + 1 if bump_version else ruleset.version
    next_parent = ruleset.version if bump_version else ruleset.parent_version
    next_note = note or ruleset.note

    if isinstance(mutation, MergeValuesMutation):
        merge = ValueMerge(
            id=mutation.rule_id,
            field=mutation.field,
            sources=mutation.sources,
            target=mutation.target,
            reason=mutation.reason,
        )
        kept_merges = tuple(m for m in ruleset.value_merges if m.id != merge.id)
        return replace(
            ruleset,
            version=next_version,
            parent_version=next_parent,
            value_merges=(*kept_merges, merge),
            note=next_note,
        )

    if isinstance(mutation, AddTierCapMutation):
        if any(c.id == mutation.cap.id for c in ruleset.tier_caps) or any(
            r.id == mutation.cap.id for r in ruleset.rules
        ):
            raise RuleError(f"Rule or cap id {mutation.cap.id!r} already exists in ruleset")
        return replace(
            ruleset,
            version=next_version,
            parent_version=next_parent,
            tier_caps=(*ruleset.tier_caps, mutation.cap),
            note=next_note,
        )

    if isinstance(mutation, AddRuleMutation):
        if any(r.id == mutation.rule.id for r in ruleset.rules) or any(
            c.id == mutation.rule.id for c in ruleset.tier_caps
        ):
            raise RuleError(f"Rule or cap id {mutation.rule.id!r} already exists in ruleset")
        return replace(
            ruleset,
            version=next_version,
            parent_version=next_parent,
            rules=(*ruleset.rules, mutation.rule),
            note=next_note,
        )

    if isinstance(mutation, SetCutoffMutation):
        existing = ruleset.cutoff_map
        if mutation.tier in existing:
            old_val = existing[mutation.tier]
            if mutation.direction == "raise" and mutation.min_score <= old_val:
                raise RuleError(
                    f"Cannot raise {mutation.tier} cutoff to {mutation.min_score:g}; current cutoff is {old_val:g}"
                )
            if mutation.direction == "lower" and mutation.min_score >= old_val:
                raise RuleError(
                    f"Cannot lower {mutation.tier} cutoff to {mutation.min_score:g}; current cutoff is {old_val:g}"
                )
        updated = [c for c in ruleset.cutoffs if c.tier != mutation.tier]
        updated.append(TierThreshold(tier=mutation.tier, min_score=mutation.min_score))
        return replace(
            ruleset,
            version=next_version,
            parent_version=next_parent,
            cutoffs=tuple(updated),
            note=next_note,
        )

    if isinstance(mutation, SetWeightMutation):
        wmap = ruleset.weight_map
        if mutation.component in wmap:
            old_w = wmap[mutation.component]
            if mutation.direction == "raise" and mutation.weight <= old_w:
                raise RuleError(
                    f"Cannot raise weight {mutation.component} to {mutation.weight:g}; current weight is {old_w:g}"
                )
            if mutation.direction == "lower" and mutation.weight >= old_w:
                raise RuleError(
                    f"Cannot lower weight {mutation.component} to {mutation.weight:g}; current weight is {old_w:g}"
                )
        wmap[mutation.component] = mutation.weight
        return replace(
            ruleset,
            version=next_version,
            parent_version=next_parent,
            weights=tuple(wmap.items()),
            note=next_note,
        )

    if isinstance(mutation, RemoveRuleMutation):
        new_rules = tuple(r for r in ruleset.rules if r.id != mutation.target_id)
        new_caps = tuple(c for c in ruleset.tier_caps if c.id != mutation.target_id)
        new_merges = tuple(m for m in ruleset.value_merges if m.id != mutation.target_id)
        if (
            len(new_rules) == len(ruleset.rules)
            and len(new_caps) == len(ruleset.tier_caps)
            and len(new_merges) == len(ruleset.value_merges)
        ):
            raise RuleError(f"No rule, tier cap, or value merge found with id {mutation.target_id!r}")
        return replace(
            ruleset,
            version=next_version,
            parent_version=next_parent,
            rules=new_rules,
            tier_caps=new_caps,
            value_merges=new_merges,
            note=next_note,
        )

    # UpdateThresholdMutation: update existing matching rule/cap in place, or add new threshold rule/cap.
    return _apply_threshold_mutation(
        ruleset,
        mutation,
        next_version=next_version,
        next_parent=next_parent,
        next_note=next_note,
    )


def _threshold_matches_when(when: Sequence[Condition], mutation: UpdateThresholdMutation) -> bool:
    if len(when) != 1:
        return False
    cond = when[0]
    field_matches = cond.field in (mutation.field, mutation.threshold_key)
    same_side = (cond.op in ("lt", "lte") and mutation.op in ("lt", "lte")) or (
        cond.op in ("gt", "gte") and mutation.op in ("gt", "gte")
    )
    return field_matches and same_side


def _validate_threshold_direction(mutation: UpdateThresholdMutation, old_value: float) -> None:
    if mutation.direction == "raise" and mutation.new_value <= old_value:
        raise RuleError(
            f"Cannot raise {mutation.threshold_key} to {mutation.new_value:g}; current value is {old_value:g}"
        )
    if mutation.direction == "lower" and mutation.new_value >= old_value:
        raise RuleError(
            f"Cannot lower {mutation.threshold_key} to {mutation.new_value:g}; current value is {old_value:g}"
        )


def _apply_threshold_mutation(
    ruleset: RuleSet,
    mutation: UpdateThresholdMutation,
    *,
    next_version: int,
    next_parent: int | None,
    next_note: str,
) -> RuleSet:
    target_ids = {mutation.rule_id, mutation.threshold_key, _slug(mutation.threshold_key)}

    # Check existing rules first
    for idx, rule in enumerate(ruleset.rules):
        if rule.id in target_ids or _threshold_matches_when(rule.when, mutation):
            cond = rule.when[0]
            if isinstance(cond.value, (int, float)) and not isinstance(cond.value, bool):
                _validate_threshold_direction(mutation, float(cond.value))
            updated_rule = replace(
                rule,
                when=(Condition(field=cond.field, op=cond.op, value=mutation.new_value), *rule.when[1:]),
                reason=mutation.reason or rule.reason,
            )
            new_rules = ruleset.rules[:idx] + (updated_rule,) + ruleset.rules[idx + 1 :]
            return replace(
                ruleset,
                version=next_version,
                parent_version=next_parent,
                rules=new_rules,
                note=next_note,
            )

    # Check existing tier caps
    for idx, cap in enumerate(ruleset.tier_caps):
        if cap.id in target_ids or _threshold_matches_when(cap.when, mutation):
            cond = cap.when[0]
            if isinstance(cond.value, (int, float)) and not isinstance(cond.value, bool):
                _validate_threshold_direction(mutation, float(cond.value))
            updated_cap = replace(
                cap,
                when=(Condition(field=cond.field, op=cond.op, value=mutation.new_value), *cap.when[1:]),
                max_tier=mutation.tier or cap.max_tier,
                reason=mutation.reason or cap.reason,
            )
            new_caps = ruleset.tier_caps[:idx] + (updated_cap,) + ruleset.tier_caps[idx + 1 :]
            return replace(
                ruleset,
                version=next_version,
                parent_version=next_parent,
                tier_caps=new_caps,
                note=next_note,
            )

    # Create a brand new threshold rule or tier cap
    cond = Condition(field=mutation.field, op=mutation.op, value=mutation.new_value)
    if mutation.tier is not None and mutation.tier != ruleset.exclusion_tier:
        new_cap = TierCap(
            id=mutation.rule_id,
            when=(cond,),
            max_tier=mutation.tier,
            reason=mutation.reason,
        )
        return replace(
            ruleset,
            version=next_version,
            parent_version=next_parent,
            tier_caps=(*ruleset.tier_caps, new_cap),
            note=next_note,
        )

    new_rule = Rule.exclude(
        id=mutation.rule_id,
        when=(cond,),
        tier=mutation.tier or ruleset.exclusion_tier,
        reason=mutation.reason,
    )
    return replace(
        ruleset,
        version=next_version,
        parent_version=next_parent,
        rules=(*ruleset.rules, new_rule),
        note=next_note,
    )


def apply_mutations(
    ruleset: RuleSet,
    mutations: Sequence[RuleMutation],
    *,
    version: int | None = None,
    note: str = "",
) -> RuleSet:
    """Apply a sequence of typed RuleMutations cleanly without mutating the base RuleSet."""
    current = ruleset
    for mutation in mutations:
        current = apply_mutation(current, mutation, bump_version=False)
    target_version = version if version is not None else ruleset.version + (1 if mutations else 0)
    target_parent = ruleset.version if target_version != ruleset.version else ruleset.parent_version
    return replace(
        current,
        version=target_version,
        parent_version=target_parent,
        note=note or "; ".join(m.raw_command for m in mutations) or ruleset.note,
    )


@dataclass(frozen=True)
class SuggestedMutation:
    """Candidate mutation inferred from clustered reviewer disagreements (never auto-applied)."""

    field: str
    value: str
    disagree_count: int
    total_matching: int
    sample_record_ids: tuple[str, ...]
    mutation: RuleMutation


def suggest_mutations_from_markups(
    markups: Sequence[ReviewerMarkup],
    records: Sequence[Record],
    ruleset: RuleSet,
    *,
    min_support: int = 2,
) -> list[SuggestedMutation]:
    """Group reviewer disagreements by shared field values and propose mutations to preview."""
    disagreements = {m.record_id: m for m in markups if m.verdict == "disagree"}
    if not disagreements:
        return []

    evaluation = evaluate_dataset(records, ruleset)
    group_verdicts: dict[tuple[str, str], list[ReviewerMarkup]] = defaultdict(list)
    group_totals: Counter[tuple[str, str]] = Counter()

    for rec in records:
        if rec.record_id not in evaluation.outcomes:
            continue
        seen_pairs: set[tuple[str, str]] = set()
        for fname, fval in rec.fields.items():
            if is_missing_value(fval, ruleset.placeholders):
                continue
            tokens: list[str] = []
            if isinstance(fval, str):
                tokens.append(fval.strip())
            elif isinstance(fval, (list, tuple)):
                tokens.extend(str(item).strip() for item in fval if isinstance(item, str) and item.strip())
            for tok in tokens:
                pair = (fname, tok)
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                group_totals[pair] += 1
                if rec.record_id in disagreements:
                    group_verdicts[pair].append(disagreements[rec.record_id])

    suggestions: list[SuggestedMutation] = []
    for (fname, val), verdicts in group_verdicts.items():
        if len(verdicts) < min_support:
            continue
        directions = Counter(v.direction for v in verdicts if v.direction and v.direction != "keep")
        if not directions:
            continue
        dominant = min(directions.items(), key=lambda item: (-item[1], item[0]))[0]
        reason = f"{len(verdicts)} reviewer markups flagged {fname}={val} ({dominant})"
        mutation: RuleMutation | None = None
        if dominant == "exclude":
            mutation = AddRuleMutation(
                rule=Rule.exclude(
                    id=f"exclude-{_slug(fname)}-{_slug(val)}",
                    when=(Condition(field=fname, op="in", value=(val,)),),
                    tier=ruleset.exclusion_tier,
                    reason=reason,
                ),
                raw_command=f"exclude {fname} {val}",
            )
        elif dominant == "lower":
            tier_votes = Counter(
                v.expected_tier for v in verdicts if v.expected_tier and v.expected_tier != ruleset.exclusion_tier
            )
            if tier_votes:
                target_tier = min(tier_votes.items(), key=lambda item: (-item[1], item[0]))[0]
                mutation = AddTierCapMutation(
                    cap=TierCap(
                        id=f"cap-{_slug(fname)}-{_slug(val)}-at-{_slug(target_tier)}",
                        when=(Condition(field=fname, op="in", value=(val,)),),
                        max_tier=target_tier,
                        reason=reason,
                    ),
                    raw_command=f"cap {fname} {val} at {target_tier}",
                )
        if mutation is not None:
            suggestions.append(
                SuggestedMutation(
                    field=fname,
                    value=val,
                    disagree_count=len(verdicts),
                    total_matching=group_totals[(fname, val)],
                    sample_record_ids=tuple(sorted(v.record_id for v in verdicts)[:10]),
                    mutation=mutation,
                )
            )

    suggestions.sort(key=lambda s: (-s.disagree_count, -(s.disagree_count / max(1, s.total_matching)), s.field, s.value))
    return suggestions
