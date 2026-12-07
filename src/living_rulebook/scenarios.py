"""Frozen scenario fork engine with tier migration matrices, reviewer agreement deltas, and sanity guards."""

from __future__ import annotations

import copy
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Literal

from living_rulebook.ast_rules import (
    DatasetEvaluation,
    Record,
    RuleSet,
    dataset_fingerprint,
    evaluate_dataset,
)
from living_rulebook.feedback import (
    ReviewerMarkup,
    RuleMutation,
    apply_mutations,
    parse_feedback_mutation,
)

WarningCode = Literal[
    "catastrophic_tier_collapse",
    "top_tier_wipeout",
    "excessive_exclusions",
    "dead_rule",
    "zero_effect_mutation",
    "agreement_regression",
]
WarningSeverity = Literal["warning", "blocking"]


@dataclass(frozen=True)
class SanityPolicy:
    """Thresholds controlling scenario sanity-guard warnings and promotion blocks."""

    max_single_tier_collapse_ratio: float = 0.85
    max_exclusion_rate: float = 0.50
    block_top_tier_wipeout: bool = True
    flag_dead_rules: bool = True
    max_agreement_regression: float = 0.05
    block_agreement_regression: float = 0.25
    min_population_for_collapse: int = 3


@dataclass(frozen=True)
class SanityWarning:
    """Diagnostic warning or blocking failure produced by scenario sanity guards."""

    code: WarningCode
    severity: WarningSeverity
    message: str
    details: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class RecordMove:
    """Observable tier or score movement for a single record between base and candidate rulesets."""

    record_id: str
    label: str
    from_tier: str
    to_tier: str
    from_score: float
    to_score: float
    new_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "record_id": self.record_id,
            "label": self.label,
            "from_tier": self.from_tier,
            "to_tier": self.to_tier,
            "from_score": self.from_score,
            "to_score": self.to_score,
            "new_reasons": list(self.new_reasons),
        }


@dataclass(frozen=True)
class AgreementReport:
    """Before-vs-after reviewer agreement metrics over a markup batch."""

    evaluated_markups: int
    agree_before: int
    agree_after: int
    before_rate: float
    after_rate: float
    delta: float
    newly_agreed: tuple[str, ...]
    newly_disagreed: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "evaluated_markups": self.evaluated_markups,
            "agree_before": self.agree_before,
            "agree_after": self.agree_after,
            "before_rate": self.before_rate,
            "after_rate": self.after_rate,
            "delta": self.delta,
            "newly_agreed": list(self.newly_agreed),
            "newly_disagreed": list(self.newly_disagreed),
        }


@dataclass(frozen=True)
class ScenarioPreview:
    """Complete diff, migration matrix, agreement delta, and sanity checks for a scenario fork."""

    fork_name: str
    base_version: int
    candidate_version: int
    base_digest: str
    candidate_digest: str
    dataset_fingerprint: str
    population: int
    tiers_before: dict[str, int]
    tiers_after: dict[str, int]
    migration_matrix: dict[str, int]
    full_migration_matrix: dict[str, dict[str, int]]
    moves: tuple[RecordMove, ...]
    scores_changed: int
    agreement: AgreementReport | None
    warnings: tuple[SanityWarning, ...]
    mutations_applied: tuple[RuleMutation, ...]
    candidate_ruleset: RuleSet

    @property
    def has_blocking_warnings(self) -> bool:
        return any(w.severity == "blocking" for w in self.warnings)

    @property
    def blocking_warnings(self) -> tuple[SanityWarning, ...]:
        return tuple(w for w in self.warnings if w.severity == "blocking")

    def format_migration_table(self) -> str:
        """Render a concise plain-text table of tier distributions, migrations, and agreement."""
        tiers = list(self.candidate_ruleset.tier_order)
        lines: list[str] = [
            f"Scenario fork: {self.fork_name} (v{self.base_version} -> v{self.candidate_version})",
            f"Population: {self.population} | Tier moves: {len(self.moves)} | Scores changed: {self.scores_changed}",
            "",
            "| Tier | Before | After | Delta |",
            "| --- | ---: | ---: | ---: |",
        ]
        for tier in tiers:
            b = self.tiers_before.get(tier, 0)
            a = self.tiers_after.get(tier, 0)
            diff = a - b
            sign = "+" if diff > 0 else ""
            lines.append(f"| {tier} | {b} | {a} | {sign}{diff} |")

        if self.migration_matrix:
            lines.append("")
            lines.append("Migrations:")
            for edge, count in self.migration_matrix.items():
                lines.append(f"  {edge}: {count}")

        if self.agreement is not None:
            ag = self.agreement
            sign = "+" if ag.delta >= 0 else ""
            lines.append("")
            lines.append(
                f"Reviewer agreement: {ag.agree_before}/{ag.evaluated_markups} ({ag.before_rate * 100:.1f}%) "
                f"-> {ag.agree_after}/{ag.evaluated_markups} ({ag.after_rate * 100:.1f}%, {sign}{ag.delta * 100:.1f} pp)"
            )

        if self.warnings:
            lines.append("")
            lines.append("Sanity warnings:")
            for w in self.warnings:
                lines.append(f"  [{w.severity.upper()}] {w.code}: {w.message}")

        return "\n".join(lines)

    def to_dict(self) -> dict[str, object]:
        return {
            "fork_name": self.fork_name,
            "base_version": self.base_version,
            "candidate_version": self.candidate_version,
            "base_digest": self.base_digest,
            "candidate_digest": self.candidate_digest,
            "dataset_fingerprint": self.dataset_fingerprint,
            "population": self.population,
            "tiers_before": dict(self.tiers_before),
            "tiers_after": dict(self.tiers_after),
            "migration_matrix": dict(self.migration_matrix),
            "full_migration_matrix": {k: dict(v) for k, v in self.full_migration_matrix.items()},
            "moves": [m.to_dict() for m in self.moves],
            "scores_changed": self.scores_changed,
            "agreement": self.agreement.to_dict() if self.agreement is not None else None,
            "warnings": [w.to_dict() for w in self.warnings],
            "has_blocking_warnings": self.has_blocking_warnings,
            "mutations_applied": [m.to_dict() for m in self.mutations_applied],
        }


class SanityGuardError(ValueError):
    """Raised when a scenario commit or promotion is blocked by sanity-guard checks."""

    def __init__(self, preview: ScenarioPreview) -> None:
        self.preview = preview
        self.warnings = preview.blocking_warnings
        summary = "; ".join(f"{w.code}: {w.message}" for w in self.warnings)
        super().__init__(f"Scenario blocked by sanity guards: {summary}")


def _markup_agrees(markup: ReviewerMarkup, actual_tier: str, ruleset: RuleSet) -> bool | None:
    if markup.expected_tier is not None:
        return actual_tier == markup.expected_tier
    if markup.verdict == "agree" and markup.predicted_tier:
        return actual_tier == markup.predicted_tier
    if markup.direction == "exclude":
        return actual_tier == ruleset.exclusion_tier
    if markup.direction == "lower" and markup.predicted_tier:
        return ruleset.tier_rank(actual_tier) < ruleset.tier_rank(markup.predicted_tier)
    if markup.direction == "higher" and markup.predicted_tier:
        return ruleset.tier_rank(actual_tier) > ruleset.tier_rank(markup.predicted_tier)
    return None


def compute_agreement(
    markups: Sequence[ReviewerMarkup],
    before: DatasetEvaluation,
    after: DatasetEvaluation,
    ruleset: RuleSet,
) -> AgreementReport:
    """Measure before-vs-after agreement with reviewer markups on the frozen dataset."""
    evaluated = 0
    agree_before = 0
    agree_after = 0
    newly_agreed: list[str] = []
    newly_disagreed: list[str] = []

    for markup in markups:
        b_out = before.outcomes.get(markup.record_id)
        a_out = after.outcomes.get(markup.record_id)
        if b_out is None or a_out is None:
            continue
        b_ok = _markup_agrees(markup, b_out.tier, ruleset)
        a_ok = _markup_agrees(markup, a_out.tier, ruleset)
        if b_ok is None or a_ok is None:
            continue
        evaluated += 1
        agree_before += int(b_ok)
        agree_after += int(a_ok)
        if a_ok and not b_ok:
            newly_agreed.append(markup.record_id)
        elif b_ok and not a_ok:
            newly_disagreed.append(markup.record_id)

    before_rate = round(agree_before / evaluated, 4) if evaluated else 0.0
    after_rate = round(agree_after / evaluated, 4) if evaluated else 0.0
    delta = round(after_rate - before_rate, 4)
    return AgreementReport(
        evaluated_markups=evaluated,
        agree_before=agree_before,
        agree_after=agree_after,
        before_rate=before_rate,
        after_rate=after_rate,
        delta=delta,
        newly_agreed=tuple(sorted(newly_agreed)),
        newly_disagreed=tuple(sorted(newly_disagreed)),
    )


def _changed_rule_ids(base: RuleSet, candidate: RuleSet) -> list[str]:
    changed: list[str] = []
    base_rules = {r.id: r for r in base.rules}
    for r in candidate.rules:
        if base_rules.get(r.id) != r:
            changed.append(r.id)
    base_caps = {c.id: c for c in base.tier_caps}
    for c in candidate.tier_caps:
        if base_caps.get(c.id) != c:
            changed.append(c.id)
    base_merges = {m.id: m for m in base.value_merges}
    for m in candidate.value_merges:
        if base_merges.get(m.id) != m:
            changed.append(m.id)
    return changed


def _run_sanity_guards(
    base: RuleSet,
    candidate: RuleSet,
    before: DatasetEvaluation,
    after: DatasetEvaluation,
    moves: Sequence[RecordMove],
    scores_changed: int,
    agreement: AgreementReport | None,
    policy: SanityPolicy,
) -> tuple[SanityWarning, ...]:
    warnings: list[SanityWarning] = []
    pop = len(after.outcomes)
    if pop == 0:
        return ()

    # 1. Catastrophic tier collapse
    if pop >= policy.min_population_for_collapse:
        for tier in candidate.tier_order:
            before_ratio = before.tier_counts.get(tier, 0) / pop
            after_ratio = after.tier_counts.get(tier, 0) / pop
            if (
                after_ratio >= policy.max_single_tier_collapse_ratio
                and before_ratio < policy.max_single_tier_collapse_ratio
            ):
                warnings.append(
                    SanityWarning(
                        code="catastrophic_tier_collapse",
                        severity="blocking",
                        message=(
                            f"Tier {tier} collapsed to {after.tier_counts[tier]}/{pop} "
                            f"({after_ratio * 100:.1f}%, threshold {policy.max_single_tier_collapse_ratio * 100:.0f}%)"
                        ),
                        details={
                            "tier": tier,
                            "before_count": before.tier_counts.get(tier, 0),
                            "after_count": after.tier_counts.get(tier, 0),
                            "population": pop,
                            "after_ratio": round(after_ratio, 4),
                        },
                    )
                )

    # 2. Top-tier wipeout
    top_tier = candidate.tier_order[0]
    if policy.block_top_tier_wipeout and before.tier_counts.get(top_tier, 0) > 0 and after.tier_counts.get(top_tier, 0) == 0:
        warnings.append(
            SanityWarning(
                code="top_tier_wipeout",
                severity="blocking",
                message=f"Top tier {top_tier} dropped from {before.tier_counts[top_tier]} to 0 records",
                details={
                    "tier": top_tier,
                    "before_count": before.tier_counts[top_tier],
                    "after_count": 0,
                },
            )
        )

    # 3. Excessive exclusions
    excl = candidate.exclusion_tier
    before_excl_ratio = before.tier_counts.get(excl, 0) / pop
    after_excl_ratio = after.tier_counts.get(excl, 0) / pop
    if after_excl_ratio > policy.max_exclusion_rate and before_excl_ratio <= policy.max_exclusion_rate:
        warnings.append(
            SanityWarning(
                code="excessive_exclusions",
                severity="blocking",
                message=(
                    f"Exclusion tier {excl} rose to {after.tier_counts[excl]}/{pop} "
                    f"({after_excl_ratio * 100:.1f}%, max allowed {policy.max_exclusion_rate * 100:.0f}%)"
                ),
                details={
                    "exclusion_tier": excl,
                    "before_count": before.tier_counts.get(excl, 0),
                    "after_count": after.tier_counts.get(excl, 0),
                    "after_ratio": round(after_excl_ratio, 4),
                },
            )
        )

    # 4. Dead rules (newly added or modified rule/cap/merge matches 0 records)
    if policy.flag_dead_rules:
        for rid in _changed_rule_ids(base, candidate):
            if after.rule_hit_counts.get(rid, 0) == 0:
                warnings.append(
                    SanityWarning(
                        code="dead_rule",
                        severity="warning",
                        message=f"Added or edited rule {rid!r} matched 0 of {pop} records on the frozen snapshot",
                        details={"rule_id": rid, "population": pop},
                    )
                )

    # 5. Zero-effect mutation
    if base.digest() != candidate.digest() and not moves and scores_changed == 0:
        warnings.append(
            SanityWarning(
                code="zero_effect_mutation",
                severity="warning",
                message="Candidate ruleset differs from base but moved 0 tiers and changed 0 scores",
                details={"base_digest": base.short_digest, "candidate_digest": candidate.short_digest},
            )
        )

    # 6. Reviewer agreement regression
    if agreement is not None and agreement.evaluated_markups > 0 and agreement.delta < -policy.max_agreement_regression:
        severity: WarningSeverity = (
            "blocking" if agreement.delta <= -policy.block_agreement_regression else "warning"
        )
        warnings.append(
            SanityWarning(
                code="agreement_regression",
                severity=severity,
                message=(
                    f"Reviewer agreement dropped by {abs(agreement.delta) * 100:.1f} percentage points "
                    f"({agreement.agree_before}/{agreement.evaluated_markups} -> "
                    f"{agreement.agree_after}/{agreement.evaluated_markups})"
                ),
                details={
                    "agree_before": agreement.agree_before,
                    "agree_after": agreement.agree_after,
                    "evaluated_markups": agreement.evaluated_markups,
                    "delta": agreement.delta,
                },
            )
        )

    return tuple(warnings)


def _normalize_mutations(
    mutations: RuleMutation | str | Sequence[RuleMutation | str],
    ruleset: RuleSet,
    *,
    default_field: str = "segment",
) -> tuple[RuleMutation, ...]:
    items: Sequence[RuleMutation | str] = (mutations,) if isinstance(mutations, (str, RuleMutation)) else mutations
    parsed: list[RuleMutation] = []
    for item in items:
        if isinstance(item, str):
            parsed.append(
                parse_feedback_mutation(
                    item,
                    default_field=default_field,
                    valid_tiers=ruleset.tier_order,
                    exclusion_tier=ruleset.exclusion_tier,
                )
            )
        else:
            parsed.append(item)
    return tuple(parsed)


@dataclass(frozen=True)
class ScenarioFork:
    """Isolated, immutable scenario fork bound to a deep-copied RuleSet and frozen dataset snapshot."""

    name: str
    base_ruleset: RuleSet
    current_ruleset: RuleSet
    records: tuple[Record, ...]
    dataset_fingerprint: str
    mutations: tuple[RuleMutation, ...] = ()
    created_at: str = ""

    @classmethod
    def create(
        cls,
        *,
        name: str,
        base_ruleset: RuleSet,
        records: Sequence[Record],
        created_at: str | None = None,
    ) -> ScenarioFork:
        """Fork a RuleSet and freeze the evaluation dataset snapshot."""
        if not name.strip():
            raise ValueError("ScenarioFork name must be non-empty")
        frozen_ruleset = copy.deepcopy(base_ruleset)
        frozen_records = tuple(copy.deepcopy(r) for r in records)
        fp = dataset_fingerprint(frozen_records)
        stamp = created_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
        return cls(
            name=name.strip(),
            base_ruleset=frozen_ruleset,
            current_ruleset=frozen_ruleset,
            records=frozen_records,
            dataset_fingerprint=fp,
            mutations=(),
            created_at=stamp,
        )

    def preview(
        self,
        mutations: RuleMutation | str | Sequence[RuleMutation | str] = (),
        *,
        markups: Sequence[ReviewerMarkup] = (),
        sanity_policy: SanityPolicy | None = None,
        default_field: str = "segment",
        compare_against_base: bool = False,
    ) -> ScenarioPreview:
        """Preview candidate mutations on a deep copy without mutating this fork or the base RuleSet."""
        baseline = self.base_ruleset if compare_against_base else self.current_ruleset
        parsed = _normalize_mutations(mutations, self.current_ruleset, default_field=default_field)
        candidate = (
            apply_mutations(self.current_ruleset, parsed, version=self.current_ruleset.version + 1)
            if parsed
            else self.current_ruleset
        )
        return _evaluate_preview(
            fork_name=self.name,
            base=baseline,
            candidate=candidate,
            records=self.records,
            mutations=(*self.mutations, *parsed) if compare_against_base else parsed,
            markups=markups,
            sanity_policy=sanity_policy or SanityPolicy(),
        )

    def commit(
        self,
        mutations: RuleMutation | str | Sequence[RuleMutation | str],
        *,
        markups: Sequence[ReviewerMarkup] = (),
        sanity_policy: SanityPolicy | None = None,
        default_field: str = "segment",
        allow_blocking: bool = False,
    ) -> tuple[ScenarioFork, ScenarioPreview]:
        """Apply mutations to produce an advanced immutable ScenarioFork if sanity guards pass."""
        parsed = _normalize_mutations(mutations, self.current_ruleset, default_field=default_field)
        result = self.preview(parsed, markups=markups, sanity_policy=sanity_policy, default_field=default_field)
        if result.has_blocking_warnings and not allow_blocking:
            raise SanityGuardError(result)
        updated = replace(
            self,
            current_ruleset=result.candidate_ruleset,
            mutations=(*self.mutations, *parsed),
        )
        return updated, result


def _evaluate_preview(
    *,
    fork_name: str,
    base: RuleSet,
    candidate: RuleSet,
    records: Sequence[Record],
    mutations: tuple[RuleMutation, ...],
    markups: Sequence[ReviewerMarkup],
    sanity_policy: SanityPolicy,
) -> ScenarioPreview:
    before = evaluate_dataset(records, base)
    after = evaluate_dataset(records, candidate)

    full_matrix: dict[str, dict[str, int]] = {
        from_t: {to_t: 0 for to_t in candidate.tier_order} for from_t in base.tier_order
    }
    edge_counts: Counter[tuple[str, str]] = Counter()
    moves: list[RecordMove] = []
    scores_changed = 0

    for rec in records:
        b = before.outcomes[rec.record_id]
        a = after.outcomes[rec.record_id]
        full_matrix.setdefault(b.tier, {to_t: 0 for to_t in candidate.tier_order})
        full_matrix[b.tier][a.tier] = full_matrix[b.tier].get(a.tier, 0) + 1
        score_moved = abs(b.score - a.score) >= 0.005
        if score_moved:
            scores_changed += 1
        if b.tier != a.tier:
            edge_counts[(b.tier, a.tier)] += 1
            moves.append(
                RecordMove(
                    record_id=rec.record_id,
                    label=rec.label,
                    from_tier=b.tier,
                    to_tier=a.tier,
                    from_score=b.score,
                    to_score=a.score,
                    new_reasons=tuple(w for w in a.why if w not in b.why),
                )
            )

    tier_index = {t: i for i, t in enumerate(candidate.tier_order)}
    ordered_edges = sorted(edge_counts.items(), key=lambda kv: (tier_index.get(kv[0][0], 99), tier_index.get(kv[0][1], 99)))
    migration_matrix = {f"{src}->{dst}": count for (src, dst), count in ordered_edges}
    moves.sort(key=lambda m: (tier_index.get(m.from_tier, 99), tier_index.get(m.to_tier, 99), m.record_id))

    agreement = compute_agreement(markups, before, after, candidate) if markups else None
    warnings = _run_sanity_guards(
        base,
        candidate,
        before,
        after,
        moves,
        scores_changed,
        agreement,
        sanity_policy,
    )

    return ScenarioPreview(
        fork_name=fork_name,
        base_version=base.version,
        candidate_version=candidate.version,
        base_digest=base.digest(),
        candidate_digest=candidate.digest(),
        dataset_fingerprint=after.dataset_fingerprint,
        population=len(records),
        tiers_before=dict(before.tier_counts),
        tiers_after=dict(after.tier_counts),
        migration_matrix=migration_matrix,
        full_migration_matrix=full_matrix,
        moves=tuple(moves),
        scores_changed=scores_changed,
        agreement=agreement,
        warnings=warnings,
        mutations_applied=mutations,
        candidate_ruleset=candidate,
    )


def preview_mutation(
    ruleset: RuleSet,
    records: Sequence[Record],
    mutations: RuleMutation | str | Sequence[RuleMutation | str],
    *,
    markups: Sequence[ReviewerMarkup] = (),
    sanity_policy: SanityPolicy | None = None,
    fork_name: str = "preview",
    default_field: str = "segment",
) -> ScenarioPreview:
    """Apply one or more mutations inside a frozen scenario fork and return the full preview."""
    fork = ScenarioFork.create(name=fork_name, base_ruleset=ruleset, records=records)
    return fork.preview(
        mutations,
        markups=markups,
        sanity_policy=sanity_policy,
        default_field=default_field,
    )
