"""Drift-free plain-English Logic Doc and Diff generator compiled directly from the RuleSet AST."""

from __future__ import annotations

import difflib
from collections.abc import Sequence
from dataclasses import dataclass

from living_rulebook.ast_rules import RuleSet

_NONE_TOKEN = "none"
_REQUIRED_SECTIONS = (
    "Version and identity",
    "Tier thresholds",
    "Scoring components",
    "Value merges",
    "Tier caps",
    "Rules and exclusions",
    "Placeholder values",
)


def _fmt_num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


@dataclass(frozen=True)
class MergeFact:
    id: str
    field: str
    sources: tuple[str, ...]
    target: str
    priority: int
    reason: str


@dataclass(frozen=True)
class CapFact:
    id: str
    max_tier: str
    when: str
    priority: int
    reason: str


@dataclass(frozen=True)
class RuleFact:
    id: str
    kind: str
    action: str
    when: str
    priority: int
    reason: str


@dataclass(frozen=True)
class LogicDocFacts:
    """Structured facts represented in a rendered Logic Doc for lossless round-trip verification."""

    name: str
    version: int
    digest: str
    parent_version: int | None
    approved_by: str | None
    approved_at: str | None
    tier_order: tuple[str, ...]
    default_tier: str
    exclusion_tier: str
    cutoffs: tuple[tuple[str, float], ...]
    weights: tuple[tuple[str, float], ...]
    value_merges: tuple[MergeFact, ...]
    tier_caps: tuple[CapFact, ...]
    rules: tuple[RuleFact, ...]
    placeholders: tuple[str, ...]


def extract_facts(ruleset: RuleSet) -> LogicDocFacts:
    """Extract canonical LogicDocFacts directly from a RuleSet AST."""
    merges = tuple(
        MergeFact(
            id=m.id,
            field=m.field,
            sources=m.sources,
            target=m.target,
            priority=m.priority,
            reason=m.reason or _NONE_TOKEN,
        )
        for m in sorted(ruleset.value_merges, key=lambda x: (x.priority, x.id))
    )
    caps = tuple(
        CapFact(
            id=c.id,
            max_tier=c.max_tier,
            when=" AND ".join(cond.describe() for cond in c.when),
            priority=c.priority,
            reason=c.reason or _NONE_TOKEN,
        )
        for c in sorted(ruleset.tier_caps, key=lambda x: (x.priority, x.id))
    )
    rules = tuple(
        RuleFact(
            id=r.id,
            kind=r.kind,
            action=r.describe_action(ruleset.exclusion_tier),
            when=" AND ".join(cond.describe() for cond in r.when),
            priority=r.priority,
            reason=r.reason or _NONE_TOKEN,
        )
        for r in sorted(ruleset.rules, key=lambda x: (x.priority, x.id))
    )
    return LogicDocFacts(
        name=ruleset.name,
        version=ruleset.version,
        digest=ruleset.digest(),
        parent_version=ruleset.parent_version,
        approved_by=ruleset.approved_by,
        approved_at=ruleset.approved_at,
        tier_order=ruleset.tier_order,
        default_tier=ruleset.default_tier,
        exclusion_tier=ruleset.exclusion_tier,
        cutoffs=tuple((c.tier, c.min_score) for c in ruleset.cutoffs),
        weights=tuple(sorted(ruleset.weights, key=lambda kv: kv[0])),
        value_merges=merges,
        tier_caps=caps,
        rules=rules,
        placeholders=tuple(sorted(p.strip().lower() for p in ruleset.placeholders)),
    )


def render_logic_doc(ruleset: RuleSet) -> str:
    """Compile a RuleSet AST directly into deterministic, drift-free plain-English Markdown."""
    facts = extract_facts(ruleset)
    lines: list[str] = [
        f"# {facts.name} logic document (version {facts.version})",
        "",
        "This document is compiled directly from the executable RuleSet AST. "
        "Rebuilding the same RuleSet produces byte-identical text.",
        "",
        "## Version and identity",
        f"Name: {facts.name}",
        f"Version: {facts.version}",
        f"Digest: {facts.digest}",
        f"Parent version: {_NONE_TOKEN if facts.parent_version is None else facts.parent_version}",
        f"Approved by: {_NONE_TOKEN if facts.approved_by is None else facts.approved_by}",
        f"Approved at: {_NONE_TOKEN if facts.approved_at is None else facts.approved_at}",
        "",
        "## Tier thresholds",
        f"Tier order: {', '.join(facts.tier_order)}",
        f"Default tier: {facts.default_tier}",
        f"Exclusion tier: {facts.exclusion_tier}",
    ]

    for idx, (tier, min_score) in enumerate(facts.cutoffs):
        lines.append(f"Cutoff {tier}: {_fmt_num(min_score)}")
        if idx == 0:
            lines.append(
                f"Plain rule ({tier}): score of {_fmt_num(min_score)} points or more, "
                "unless a tier cap or exclusion rule lowers it."
            )
        else:
            prev_score = facts.cutoffs[idx - 1][1]
            lines.append(
                f"Plain rule ({tier}): score of {_fmt_num(min_score)} points or more and below "
                f"{_fmt_num(prev_score)} points, unless a tier cap or exclusion rule lowers it."
            )

    if facts.cutoffs:
        lowest = facts.cutoffs[-1][1]
        lines.append(f"Plain rule ({facts.default_tier}): score below {_fmt_num(lowest)} points.")
    lines.append(
        f"Plain rule ({facts.exclusion_tier}): assigned when an exclusion rule triggers."
    )
    lines.append("")

    lines.append("## Scoring components")
    if not facts.weights:
        lines.append("No weighted scoring components declared. Records are scored from base_score or raw components.")
    else:
        lines.append("| Component | Max points |")
        lines.append("| --- | --- |")
        for comp, weight in facts.weights:
            lines.append(f"| {comp} | {_fmt_num(weight)} |")
        total_weight = round(sum(w for _, w in facts.weights), 2)
        lines.append("")
        lines.append(f"Total max points: {_fmt_num(total_weight)}")
    lines.append("")

    lines.append("## Value merges")
    if not facts.value_merges:
        lines.append("None. Raw field values are evaluated without alias normalization.")
        lines.append("")
    else:
        for merge in facts.value_merges:
            lines.extend(
                [
                    f"### {merge.id}",
                    f"Field: {merge.field}",
                    f"Sources: {', '.join(merge.sources)}",
                    f"Target: {merge.target}",
                    f"Priority: {merge.priority}",
                    f"Reason: {merge.reason}",
                    "",
                ]
            )

    lines.append("## Tier caps")
    if not facts.tier_caps:
        lines.append("None. No tier ceilings are active.")
        lines.append("")
    else:
        for cap in facts.tier_caps:
            lines.extend(
                [
                    f"### {cap.id}",
                    f"Max tier: {cap.max_tier}",
                    f"When: {cap.when}",
                    f"Priority: {cap.priority}",
                    f"Reason: {cap.reason}",
                    "",
                ]
            )

    lines.append("## Rules and exclusions")
    if not facts.rules:
        lines.append("None. Only tier thresholds and caps apply.")
        lines.append("")
    else:
        for rule in facts.rules:
            lines.extend(
                [
                    f"### {rule.id}",
                    f"Kind: {rule.kind}",
                    f"Action: {rule.action}",
                    f"When: {rule.when}",
                    f"Priority: {rule.priority}",
                    f"Reason: {rule.reason}",
                    "",
                ]
            )

    lines.append("## Placeholder values")
    if not facts.placeholders:
        lines.append("None.")
    else:
        for token in facts.placeholders:
            lines.append(f"- {token}")
    lines.append("")

    return "\n".join(lines)


def _split_sections(markdown: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current = ""
    for line in markdown.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            sections.setdefault(current, [])
        elif current:
            sections[current].append(line)
    return sections


def _split_blocks(lines: Sequence[str]) -> list[tuple[str, list[str]]]:
    blocks: list[tuple[str, list[str]]] = []
    current_id = ""
    current_lines: list[str] = []
    for line in lines:
        if line.startswith("### "):
            if current_id:
                blocks.append((current_id, current_lines))
            current_id = line[4:].strip()
            current_lines = []
        elif current_id:
            current_lines.append(line)
    if current_id:
        blocks.append((current_id, current_lines))
    return blocks


def _kv(lines: Sequence[str], key: str) -> str | None:
    prefix = f"{key}: "
    for line in lines:
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return None


def _opt_str(value: str | None) -> str | None:
    if value is None or value == _NONE_TOKEN:
        return None
    return value


def _opt_int(value: str | None) -> int | None:
    if value is None or value == _NONE_TOKEN:
        return None
    return int(value)


def parse_logic_doc(markdown: str) -> LogicDocFacts:
    """Parse a rendered Logic Doc Markdown string back into LogicDocFacts."""
    sections = _split_sections(markdown)
    missing = [name for name in _REQUIRED_SECTIONS if name not in sections]
    if missing:
        raise ValueError(f"Logic document is missing required sections: {', '.join(missing)}")

    identity = sections["Version and identity"]
    name = _kv(identity, "Name")
    version_raw = _kv(identity, "Version")
    digest = _kv(identity, "Digest")
    if name is None or version_raw is None or digest is None:
        raise ValueError("Version and identity section must declare Name, Version, and Digest")

    thresholds = sections["Tier thresholds"]
    order_raw = _kv(thresholds, "Tier order")
    default_tier = _kv(thresholds, "Default tier")
    exclusion_tier = _kv(thresholds, "Exclusion tier")
    if order_raw is None or default_tier is None or exclusion_tier is None:
        raise ValueError("Tier thresholds section must declare Tier order, Default tier, and Exclusion tier")
    tier_order = tuple(tok.strip() for tok in order_raw.split(",") if tok.strip())

    cutoffs: list[tuple[str, float]] = []
    for line in thresholds:
        if line.startswith("Cutoff "):
            lhs, rhs = line[len("Cutoff ") :].split(": ", 1)
            cutoffs.append((lhs.strip(), float(rhs.strip())))

    weights: list[tuple[str, float]] = []
    for line in sections["Scoring components"]:
        if not line.startswith("| ") or line.startswith("| ---") or "Component" in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != 2:
            raise ValueError(f"Malformed scoring component table row: {line!r}")
        weights.append((cells[0], float(cells[1])))

    merges: list[MergeFact] = []
    for mid, block in _split_blocks(sections["Value merges"]):
        field_name = _kv(block, "Field") or ""
        sources_raw = _kv(block, "Sources") or ""
        target = _kv(block, "Target") or ""
        prio_raw = _kv(block, "Priority") or "100"
        reason = _kv(block, "Reason") or _NONE_TOKEN
        merges.append(
            MergeFact(
                id=mid,
                field=field_name,
                sources=tuple(s.strip() for s in sources_raw.split(",") if s.strip()),
                target=target,
                priority=int(prio_raw),
                reason=reason,
            )
        )

    caps: list[CapFact] = []
    for cid, block in _split_blocks(sections["Tier caps"]):
        caps.append(
            CapFact(
                id=cid,
                max_tier=_kv(block, "Max tier") or "",
                when=_kv(block, "When") or "",
                priority=int(_kv(block, "Priority") or "100"),
                reason=_kv(block, "Reason") or _NONE_TOKEN,
            )
        )

    rules: list[RuleFact] = []
    for rid, block in _split_blocks(sections["Rules and exclusions"]):
        rules.append(
            RuleFact(
                id=rid,
                kind=_kv(block, "Kind") or "",
                action=_kv(block, "Action") or "",
                when=_kv(block, "When") or "",
                priority=int(_kv(block, "Priority") or "100"),
                reason=_kv(block, "Reason") or _NONE_TOKEN,
            )
        )

    placeholders = tuple(
        line[2:].strip() for line in sections["Placeholder values"] if line.startswith("- ")
    )

    return LogicDocFacts(
        name=name,
        version=int(version_raw),
        digest=digest,
        parent_version=_opt_int(_kv(identity, "Parent version")),
        approved_by=_opt_str(_kv(identity, "Approved by")),
        approved_at=_opt_str(_kv(identity, "Approved at")),
        tier_order=tier_order,
        default_tier=default_tier,
        exclusion_tier=exclusion_tier,
        cutoffs=tuple(cutoffs),
        weights=tuple(weights),
        value_merges=tuple(merges),
        tier_caps=tuple(caps),
        rules=tuple(rules),
        placeholders=placeholders,
    )


def describe_ruleset_changes(before: RuleSet, after: RuleSet) -> list[str]:
    """Return a deterministic list of plain-English statements describing AST differences."""
    changes: list[str] = []

    b_cut = before.cutoff_map
    a_cut = after.cutoff_map
    for tier in dict.fromkeys((*before.tier_order, *after.tier_order)):
        if b_cut.get(tier) != a_cut.get(tier):
            if tier not in b_cut:
                changes.append(f"Added cutoff for tier {tier}: {_fmt_num(a_cut[tier])} points.")
            elif tier not in a_cut:
                changes.append(f"Removed cutoff for tier {tier} (was {_fmt_num(b_cut[tier])} points).")
            else:
                changes.append(
                    f"Changed tier {tier} cutoff from {_fmt_num(b_cut[tier])} to {_fmt_num(a_cut[tier])} points."
                )

    b_weights = before.weight_map
    a_weights = after.weight_map
    for comp in sorted(b_weights.keys() | a_weights.keys()):
        if b_weights.get(comp) != a_weights.get(comp):
            if comp not in b_weights:
                changes.append(f"Added component weight {comp}: {_fmt_num(a_weights[comp])} points.")
            elif comp not in a_weights:
                changes.append(f"Removed component weight {comp} (was {_fmt_num(b_weights[comp])} points).")
            else:
                changes.append(
                    f"Changed weight {comp} from {_fmt_num(b_weights[comp])} to {_fmt_num(a_weights[comp])} points."
                )

    b_merges = {m.id: m for m in before.value_merges}
    a_merges = {m.id: m for m in after.value_merges}
    for mid in sorted(a_merges.keys() | b_merges.keys()):
        if mid not in b_merges:
            m = a_merges[mid]
            changes.append(
                f"Added value merge {mid}: merge {', '.join(m.sources)} into {m.target} on field {m.field}."
            )
        elif mid not in a_merges:
            changes.append(f"Removed value merge {mid}.")
        elif b_merges[mid] != a_merges[mid]:
            m = a_merges[mid]
            changes.append(
                f"Changed value merge {mid}: merge {', '.join(m.sources)} into {m.target} on field {m.field}."
            )

    b_caps = {c.id: c for c in before.tier_caps}
    a_caps = {c.id: c for c in after.tier_caps}
    for cid in sorted(a_caps.keys() | b_caps.keys()):
        if cid not in b_caps:
            c = a_caps[cid]
            when_str = " AND ".join(cond.describe() for cond in c.when)
            changes.append(f"Added tier cap {cid}: cap at {c.max_tier} when {when_str}.")
        elif cid not in a_caps:
            changes.append(f"Removed tier cap {cid}.")
        elif b_caps[cid] != a_caps[cid]:
            c = a_caps[cid]
            when_str = " AND ".join(cond.describe() for cond in c.when)
            changes.append(f"Changed tier cap {cid}: cap at {c.max_tier} when {when_str}.")

    b_rules = {r.id: r for r in before.rules}
    a_rules = {r.id: r for r in after.rules}
    for rid in sorted(a_rules.keys() | b_rules.keys()):
        if rid not in b_rules:
            r = a_rules[rid]
            when_str = " AND ".join(cond.describe() for cond in r.when)
            changes.append(
                f"Added rule {rid}: {r.describe_action(after.exclusion_tier)} when {when_str}."
            )
        elif rid not in a_rules:
            changes.append(f"Removed rule {rid}.")
        elif b_rules[rid] != a_rules[rid]:
            r = a_rules[rid]
            when_str = " AND ".join(cond.describe() for cond in r.when)
            changes.append(
                f"Changed rule {rid}: {r.describe_action(after.exclusion_tier)} when {when_str}."
            )

    b_ph = sorted(p.strip().lower() for p in before.placeholders)
    a_ph = sorted(p.strip().lower() for p in after.placeholders)
    if b_ph != a_ph:
        added_ph = sorted(set(a_ph) - set(b_ph))
        removed_ph = sorted(set(b_ph) - set(a_ph))
        if added_ph:
            changes.append(f"Added placeholder values: {', '.join(added_ph)}.")
        if removed_ph:
            changes.append(f"Removed placeholder values: {', '.join(removed_ph)}.")

    return changes or ["No semantic rule changes."]


def render_logic_diff(before: RuleSet, after: RuleSet) -> str:
    """Render both a plain-English change summary and a deterministic unified diff of the AST docs."""
    summary = describe_ruleset_changes(before, after)
    before_doc = render_logic_doc(before)
    after_doc = render_logic_doc(after)
    unified = "".join(
        difflib.unified_diff(
            before_doc.splitlines(keepends=True),
            after_doc.splitlines(keepends=True),
            fromfile=f"{before.name}-v{before.version}.md",
            tofile=f"{after.name}-v{after.version}.md",
        )
    )
    lines: list[str] = [
        f"# Logic diff: {before.name} v{before.version} -> {after.name} v{after.version}",
        "",
        "## Summary of rule changes",
        *[f"- {item}" for item in summary],
        "",
        "## Unified document diff",
        "```diff",
        unified.rstrip("\n") if unified else "(no document diff)",
        "```",
        "",
    ]
    return "\n".join(lines)
