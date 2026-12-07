"""Deterministic typed rule AST for scoring, tiering, value merges, caps, and exclusions."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, TypeAlias, cast

Scalar: TypeAlias = str | int | float | bool
ConditionValue: TypeAlias = Scalar | tuple[Scalar, ...] | None
ConditionOp: TypeAlias = Literal[
    "eq",
    "ne",
    "gt",
    "gte",
    "lt",
    "lte",
    "in",
    "not_in",
    "contains",
    "contains_any",
    "only_in",
    "startswith",
    "is_missing",
    "is_present",
]
RuleKind: TypeAlias = Literal[
    "set_component",
    "multiply_component",
    "adjust_score",
    "floor",
    "cap",
    "exclude",
]

DEFAULT_TIER_ORDER: tuple[str, ...] = ("A", "B", "C", "D")
DEFAULT_PLACEHOLDERS: tuple[str, ...] = (
    "unknown",
    "n/a",
    "none",
    "null",
    "not specified",
    "tbd",
    "unlisted",
)

_LIST_OPS = frozenset({"in", "not_in", "contains_any", "only_in"})
_NUMERIC_OPS = frozenset({"gt", "gte", "lt", "lte"})
_PRESENCE_OPS = frozenset({"is_missing", "is_present"})
_TEXT_PREFIX_OPS = frozenset({"contains", "startswith"})
_YES_TOKENS = frozenset({"true", "yes", "1"})
_NO_TOKENS = frozenset({"false", "no", "0"})
_VALID_OPS = frozenset(
    {
        "eq",
        "ne",
        "gt",
        "gte",
        "lt",
        "lte",
        "in",
        "not_in",
        "contains",
        "contains_any",
        "only_in",
        "startswith",
        "is_missing",
        "is_present",
    }
)
_VALID_RULE_KINDS = frozenset(
    {"set_component", "multiply_component", "adjust_score", "floor", "cap", "exclude"}
)


class RuleError(ValueError):
    """Raised when a rule AST node, ruleset, or evaluation input violates a contract."""


def _is_scalar(value: object) -> bool:
    return isinstance(value, (str, int, float, bool))


def _coerce_scalar_tuple(value: object, *, label: str) -> tuple[Scalar, ...]:
    if isinstance(value, (list, tuple)):
        items: list[Scalar] = []
        for item in value:
            if not _is_scalar(item):
                raise RuleError(f"{label} must contain scalar values, got {type(item).__name__}")
            items.append(cast(Scalar, item))
        return tuple(items)
    if _is_scalar(value):
        return (cast(Scalar, value),)
    raise RuleError(f"{label} must be a scalar or sequence of scalars, got {type(value).__name__}")


def _to_float(value: object, *, label: str) -> float:
    if isinstance(value, bool):
        raise RuleError(f"{label} requires a numeric value, got bool")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError as exc:
            raise RuleError(f"{label} requires a numeric value, got {value!r}") from exc
    raise RuleError(f"{label} requires a numeric value, got {type(value).__name__}")


def is_placeholder(value: str, placeholders: Sequence[str] = DEFAULT_PLACEHOLDERS) -> bool:
    """Return True if a string is blank or starts with a configured placeholder token."""
    cleaned = value.strip().lower()
    if not cleaned:
        return True
    for token in placeholders:
        norm = token.strip().lower()
        if not norm:
            continue
        if cleaned == norm:
            return True
        if cleaned.startswith(norm) and len(cleaned) > len(norm) and cleaned[len(norm)] in " -:/(|;,.":
            return True
    return False


def is_missing_value(value: object, placeholders: Sequence[str] = DEFAULT_PLACEHOLDERS) -> bool:
    """Return True when a field value carries no real stored data."""
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        return is_placeholder(value, placeholders)
    if isinstance(value, (list, tuple, set)):
        return all(
            item is None or (isinstance(item, str) and is_placeholder(item, placeholders))
            for item in value
        )
    return False


@dataclass(frozen=True)
class Condition:
    """Single predicate evaluated against a record field, component, or computed score."""

    field: str
    op: ConditionOp
    value: ConditionValue = None

    def __post_init__(self) -> None:
        if not self.field.strip():
            raise RuleError("Condition field must be non-empty")
        if self.op not in _VALID_OPS:
            raise RuleError(f"Unsupported condition operator: {self.op!r}")
        if self.op in _PRESENCE_OPS:
            if self.value is not None:
                raise RuleError(f"Operator {self.op!r} takes no value")
            return
        if self.value is None:
            raise RuleError(f"Condition {self.field} {self.op} requires a non-null value")
        if self.op in _LIST_OPS:
            coerced = _coerce_scalar_tuple(self.value, label=f"{self.field} {self.op}")
            if not coerced:
                raise RuleError(f"Condition {self.field} {self.op} requires at least one value")
            object.__setattr__(self, "value", coerced)
        elif self.op in _NUMERIC_OPS:
            if isinstance(self.value, tuple):
                if len(self.value) != 1:
                    raise RuleError(f"Condition {self.field} {self.op} requires a single number")
                number = _to_float(self.value[0], label=f"{self.field} {self.op}")
            else:
                number = _to_float(self.value, label=f"{self.field} {self.op}")
            object.__setattr__(self, "value", number)
        elif self.op in _TEXT_PREFIX_OPS:
            if isinstance(self.value, tuple):
                if len(self.value) != 1:
                    raise RuleError(f"Condition {self.field} {self.op} requires a single string")
                text = str(self.value[0]).strip()
            else:
                text = str(self.value).strip()
            if not text:
                raise RuleError(f"Condition {self.field} {self.op} requires non-empty text")
            object.__setattr__(self, "value", text)
        elif isinstance(self.value, list):
            object.__setattr__(self, "value", _coerce_scalar_tuple(self.value, label=f"{self.field} {self.op}"))

    def describe(self) -> str:
        """Render a concise deterministic representation of this condition."""
        if self.op == "is_missing":
            return f"{self.field} is missing"
        if self.op == "is_present":
            return f"{self.field} is present"
        if isinstance(self.value, tuple):
            joined = ", ".join(str(item) for item in self.value)
            return f"{self.field} {self.op} [{joined}]"
        if isinstance(self.value, float) and self.value.is_integer():
            return f"{self.field} {self.op} {int(self.value)}"
        return f"{self.field} {self.op} {self.value}"

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"field": self.field, "op": self.op}
        if self.value is not None:
            payload["value"] = list(self.value) if isinstance(self.value, tuple) else self.value
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> Condition:
        field_name = str(raw["field"])
        op = cast(ConditionOp, str(raw["op"]))
        value = raw.get("value")
        if isinstance(value, list):
            value = tuple(value)
        return cls(field=field_name, op=op, value=cast(ConditionValue, value))


@dataclass(frozen=True)
class ValueMerge:
    """Canonicalizes one or more source field values into a single target value before matching."""

    id: str
    field: str
    sources: tuple[str, ...]
    target: str
    reason: str = ""
    priority: int = 100

    def __post_init__(self) -> None:
        if not self.id.strip():
            raise RuleError("ValueMerge id must be non-empty")
        if not self.field.strip():
            raise RuleError(f"ValueMerge {self.id}: field must be non-empty")
        cleaned = tuple(str(s).strip() for s in self.sources if str(s).strip())
        if not cleaned:
            raise RuleError(f"ValueMerge {self.id}: sources must be non-empty")
        if not self.target.strip():
            raise RuleError(f"ValueMerge {self.id}: target must be non-empty")
        object.__setattr__(self, "sources", cleaned)
        object.__setattr__(self, "target", self.target.strip())

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "field": self.field,
            "sources": list(self.sources),
            "target": self.target,
            "reason": self.reason,
            "priority": self.priority,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> ValueMerge:
        sources_raw = raw["sources"]
        if not isinstance(sources_raw, (list, tuple)):
            raise RuleError("ValueMerge sources must be a list")
        return cls(
            id=str(raw["id"]),
            field=str(raw["field"]),
            sources=tuple(str(item) for item in sources_raw),
            target=str(raw["target"]),
            reason=str(raw.get("reason", "")),
            priority=int(cast(int, raw.get("priority", 100))),
        )


@dataclass(frozen=True)
class TierCap:
    """Monotone tier ceiling: matching records never rank above max_tier."""

    id: str
    when: tuple[Condition, ...]
    max_tier: str
    reason: str = ""
    priority: int = 100

    def __post_init__(self) -> None:
        if not self.id.strip():
            raise RuleError("TierCap id must be non-empty")
        if not self.when:
            raise RuleError(f"TierCap {self.id}: when conditions must be non-empty")
        if not self.max_tier.strip():
            raise RuleError(f"TierCap {self.id}: max_tier must be non-empty")

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "when": [cond.to_dict() for cond in self.when],
            "max_tier": self.max_tier,
            "reason": self.reason,
            "priority": self.priority,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> TierCap:
        when_raw = raw["when"]
        if not isinstance(when_raw, (list, tuple)):
            raise RuleError("TierCap when must be a list")
        return cls(
            id=str(raw["id"]),
            when=tuple(Condition.from_dict(cast(Mapping[str, object], c)) for c in when_raw),
            max_tier=str(raw["max_tier"]),
            reason=str(raw.get("reason", "")),
            priority=int(cast(int, raw.get("priority", 100))),
        )


@dataclass(frozen=True)
class Rule:
    """Typed executable rule for component scoring, score adjustment, floors, caps, or exclusions."""

    id: str
    kind: RuleKind
    when: tuple[Condition, ...]
    reason: str = ""
    priority: int = 100
    component: str | None = None
    set_points: float | None = None
    multiply: float | None = None
    delta: float | None = None
    tier: str | None = None

    def __post_init__(self) -> None:
        if not self.id.strip():
            raise RuleError("Rule id must be non-empty")
        if self.kind not in _VALID_RULE_KINDS:
            raise RuleError(f"Unsupported rule kind: {self.kind!r}")
        if not self.when:
            raise RuleError(f"Rule {self.id}: when conditions must be non-empty")
        if self.kind == "set_component":
            if not self.component or self.set_points is None:
                raise RuleError(f"Rule {self.id}: set_component requires component and set_points")
            if self.set_points < 0:
                raise RuleError(f"Rule {self.id}: set_points must be non-negative")
        elif self.kind == "multiply_component":
            if not self.component or self.multiply is None:
                raise RuleError(f"Rule {self.id}: multiply_component requires component and multiply")
            if self.multiply < 0:
                raise RuleError(f"Rule {self.id}: multiply must be non-negative")
        elif self.kind == "adjust_score":
            if self.delta is None:
                raise RuleError(f"Rule {self.id}: adjust_score requires delta")
        elif self.kind in ("cap", "floor"):
            if not self.tier:
                raise RuleError(f"Rule {self.id}: {self.kind} requires tier")

    @classmethod
    def exclude(
        cls,
        *,
        id: str,
        when: Sequence[Condition],
        reason: str = "",
        tier: str | None = None,
        priority: int = 100,
    ) -> Rule:
        return cls(id=id, kind="exclude", when=tuple(when), reason=reason, tier=tier, priority=priority)

    @classmethod
    def set_component(
        cls,
        *,
        id: str,
        component: str,
        set_points: float,
        when: Sequence[Condition],
        reason: str = "",
        priority: int = 100,
    ) -> Rule:
        return cls(
            id=id,
            kind="set_component",
            component=component,
            set_points=float(set_points),
            when=tuple(when),
            reason=reason,
            priority=priority,
        )

    @classmethod
    def multiply_component(
        cls,
        *,
        id: str,
        component: str,
        multiply: float,
        when: Sequence[Condition],
        reason: str = "",
        priority: int = 100,
    ) -> Rule:
        return cls(
            id=id,
            kind="multiply_component",
            component=component,
            multiply=float(multiply),
            when=tuple(when),
            reason=reason,
            priority=priority,
        )

    @classmethod
    def adjust_score(
        cls,
        *,
        id: str,
        delta: float,
        when: Sequence[Condition],
        reason: str = "",
        priority: int = 100,
    ) -> Rule:
        return cls(
            id=id,
            kind="adjust_score",
            delta=float(delta),
            when=tuple(when),
            reason=reason,
            priority=priority,
        )

    @classmethod
    def floor(
        cls,
        *,
        id: str,
        tier: str,
        when: Sequence[Condition],
        reason: str = "",
        priority: int = 100,
    ) -> Rule:
        return cls(id=id, kind="floor", tier=tier, when=tuple(when), reason=reason, priority=priority)

    def describe_action(self, exclusion_tier: str = "D") -> str:
        if self.kind == "set_component":
            assert self.set_points is not None
            return f"set component {self.component} to {self.set_points:g} points"
        if self.kind == "multiply_component":
            assert self.multiply is not None
            return f"multiply component {self.component} by {self.multiply:g}"
        if self.kind == "adjust_score":
            assert self.delta is not None
            sign = "+" if self.delta >= 0 else ""
            return f"adjust score by {sign}{self.delta:g} points"
        if self.kind == "floor":
            return f"raise tier to at least {self.tier}"
        if self.kind == "cap":
            return f"cap tier at {self.tier}"
        target = self.tier or exclusion_tier
        return f"exclude to tier {target}"

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "id": self.id,
            "kind": self.kind,
            "when": [cond.to_dict() for cond in self.when],
            "reason": self.reason,
            "priority": self.priority,
        }
        if self.component is not None:
            payload["component"] = self.component
        if self.set_points is not None:
            payload["set_points"] = self.set_points
        if self.multiply is not None:
            payload["multiply"] = self.multiply
        if self.delta is not None:
            payload["delta"] = self.delta
        if self.tier is not None:
            payload["tier"] = self.tier
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> Rule:
        when_raw = raw["when"]
        if not isinstance(when_raw, (list, tuple)):
            raise RuleError("Rule when must be a list")
        return cls(
            id=str(raw["id"]),
            kind=cast(RuleKind, str(raw["kind"])),
            when=tuple(Condition.from_dict(cast(Mapping[str, object], c)) for c in when_raw),
            reason=str(raw.get("reason", "")),
            priority=int(cast(int, raw.get("priority", 100))),
            component=str(raw["component"]) if raw.get("component") is not None else None,
            set_points=float(cast(float, raw["set_points"])) if raw.get("set_points") is not None else None,
            multiply=float(cast(float, raw["multiply"])) if raw.get("multiply") is not None else None,
            delta=float(cast(float, raw["delta"])) if raw.get("delta") is not None else None,
            tier=str(raw["tier"]) if raw.get("tier") is not None else None,
        )


@dataclass(frozen=True)
class TierThreshold:
    """Minimum score threshold required to qualify for a tier."""

    tier: str
    min_score: float

    def __post_init__(self) -> None:
        if not self.tier.strip():
            raise RuleError("TierThreshold tier must be non-empty")

    def to_dict(self) -> dict[str, object]:
        return {"tier": self.tier, "min_score": self.min_score}

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> TierThreshold:
        return cls(tier=str(raw["tier"]), min_score=float(cast(float, raw["min_score"])))


@dataclass(frozen=True)
class RuleSet:
    """Immutable, content-addressed rulebook AST."""

    name: str
    version: int = 0
    parent_version: int | None = None
    tier_order: tuple[str, ...] = DEFAULT_TIER_ORDER
    cutoffs: tuple[TierThreshold, ...] = (
        TierThreshold(tier="A", min_score=75.0),
        TierThreshold(tier="B", min_score=55.0),
    )
    default_tier: str = "C"
    exclusion_tier: str = "D"
    weights: tuple[tuple[str, float], ...] = ()
    value_merges: tuple[ValueMerge, ...] = ()
    tier_caps: tuple[TierCap, ...] = ()
    rules: tuple[Rule, ...] = ()
    placeholders: tuple[str, ...] = DEFAULT_PLACEHOLDERS
    note: str = ""
    approved_by: str | None = None
    approved_at: str | None = None

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise RuleError("RuleSet name must be non-empty")
        if self.version < 0:
            raise RuleError("RuleSet version must be non-negative")
        if len(self.tier_order) < 2:
            raise RuleError("RuleSet tier_order must declare at least two tiers")
        if len(set(self.tier_order)) != len(self.tier_order):
            raise RuleError("RuleSet tier_order must not contain duplicate tiers")
        if self.default_tier not in self.tier_order:
            raise RuleError(f"default_tier {self.default_tier!r} is not in tier_order {self.tier_order}")
        if self.exclusion_tier not in self.tier_order:
            raise RuleError(f"exclusion_tier {self.exclusion_tier!r} is not in tier_order {self.tier_order}")

        rank = {tier: len(self.tier_order) - idx for idx, tier in enumerate(self.tier_order)}
        seen_cutoff_tiers: set[str] = set()
        ordered_cutoffs = sorted(self.cutoffs, key=lambda c: -rank.get(c.tier, -1))
        for cutoff in ordered_cutoffs:
            if cutoff.tier not in rank:
                raise RuleError(f"Cutoff tier {cutoff.tier!r} is not in tier_order")
            if cutoff.tier in seen_cutoff_tiers:
                raise RuleError(f"Duplicate cutoff for tier {cutoff.tier!r}")
            seen_cutoff_tiers.add(cutoff.tier)
        for higher, lower in zip(ordered_cutoffs, ordered_cutoffs[1:]):
            if higher.min_score <= lower.min_score:
                raise RuleError(
                    f"Cutoffs must strictly decrease by tier rank: {higher.tier}={higher.min_score} "
                    f"must exceed {lower.tier}={lower.min_score}"
                )
        object.__setattr__(self, "cutoffs", tuple(ordered_cutoffs))

        normalized_weights: list[tuple[str, float]] = []
        seen_weights: set[str] = set()
        for key, weight in self.weights:
            if not key.strip():
                raise RuleError("Weight key must be non-empty")
            if key in seen_weights:
                raise RuleError(f"Duplicate weight key {key!r}")
            if weight < 0:
                raise RuleError(f"Weight for {key!r} must be non-negative")
            seen_weights.add(key)
            normalized_weights.append((key, float(weight)))
        object.__setattr__(self, "weights", tuple(normalized_weights))

        merge_ids: set[str] = set()
        for merge in self.value_merges:
            if merge.id in merge_ids:
                raise RuleError(f"Duplicate ValueMerge id {merge.id!r}")
            merge_ids.add(merge.id)

        rule_and_cap_ids: set[str] = set()
        for cap in self.tier_caps:
            if cap.max_tier not in rank:
                raise RuleError(f"TierCap {cap.id}: unknown max_tier {cap.max_tier!r}")
            if cap.id in rule_and_cap_ids:
                raise RuleError(f"Duplicate rule/cap id {cap.id!r}")
            rule_and_cap_ids.add(cap.id)

        for rule in self.rules:
            if rule.tier is not None and rule.tier not in rank:
                raise RuleError(f"Rule {rule.id}: unknown tier {rule.tier!r}")
            if rule.id in rule_and_cap_ids:
                raise RuleError(f"Duplicate rule/cap id {rule.id!r}")
            rule_and_cap_ids.add(rule.id)

    @property
    def weight_map(self) -> dict[str, float]:
        return dict(self.weights)

    @property
    def cutoff_map(self) -> dict[str, float]:
        return {c.tier: c.min_score for c in self.cutoffs}

    def tier_rank(self, tier: str) -> int:
        if tier not in self.tier_order:
            raise RuleError(f"Unknown tier {tier!r}; valid tiers: {self.tier_order}")
        return len(self.tier_order) - self.tier_order.index(tier)

    def semantic_payload(self) -> dict[str, object]:
        """Return only the executable rule semantics used for content hashing."""
        return {
            "tier_order": list(self.tier_order),
            "cutoffs": [c.to_dict() for c in self.cutoffs],
            "default_tier": self.default_tier,
            "exclusion_tier": self.exclusion_tier,
            "weights": {k: v for k, v in sorted(self.weights)},
            "value_merges": [m.to_dict() for m in sorted(self.value_merges, key=lambda x: (x.priority, x.id))],
            "tier_caps": [c.to_dict() for c in sorted(self.tier_caps, key=lambda x: (x.priority, x.id))],
            "rules": [r.to_dict() for r in sorted(self.rules, key=lambda x: (x.priority, x.id))],
            "placeholders": sorted(p.strip().lower() for p in self.placeholders),
        }

    def digest(self) -> str:
        """Full SHA-256 hex digest over executable rule semantics."""
        raw = json.dumps(self.semantic_payload(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @property
    def short_digest(self) -> str:
        return self.digest()[:16]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "name": self.name,
            "version": self.version,
            "parent_version": self.parent_version,
            "digest": self.digest(),
            "tier_order": list(self.tier_order),
            "cutoffs": [c.to_dict() for c in self.cutoffs],
            "default_tier": self.default_tier,
            "exclusion_tier": self.exclusion_tier,
            "weights": {k: v for k, v in self.weights},
            "value_merges": [m.to_dict() for m in self.value_merges],
            "tier_caps": [c.to_dict() for c in self.tier_caps],
            "rules": [r.to_dict() for r in self.rules],
            "placeholders": list(self.placeholders),
            "note": self.note,
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=2) + "\n"

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> RuleSet:
        weights_raw = raw.get("weights", {})
        weights: list[tuple[str, float]] = []
        if isinstance(weights_raw, Mapping):
            for key, val in weights_raw.items():
                weights.append((str(key), float(cast(float, val))))
        elif isinstance(weights_raw, (list, tuple)):
            for pair in weights_raw:
                weights.append((str(pair[0]), float(pair[1])))
        else:
            raise RuleError("RuleSet weights must be a mapping or list of [key, value] pairs")

        cutoffs_raw = raw.get("cutoffs", [])
        if not isinstance(cutoffs_raw, (list, tuple)):
            raise RuleError("RuleSet cutoffs must be a list")

        tier_order_raw = raw.get("tier_order", DEFAULT_TIER_ORDER)
        if not isinstance(tier_order_raw, (list, tuple)):
            raise RuleError("RuleSet tier_order must be a list")

        placeholders_raw = raw.get("placeholders", DEFAULT_PLACEHOLDERS)
        if not isinstance(placeholders_raw, (list, tuple)):
            raise RuleError("RuleSet placeholders must be a list")

        merges_raw = raw.get("value_merges", [])
        caps_raw = raw.get("tier_caps", [])
        rules_raw = raw.get("rules", [])
        if not isinstance(merges_raw, (list, tuple)):
            raise RuleError("RuleSet value_merges must be a list")
        if not isinstance(caps_raw, (list, tuple)):
            raise RuleError("RuleSet tier_caps must be a list")
        if not isinstance(rules_raw, (list, tuple)):
            raise RuleError("RuleSet rules must be a list")

        parent_ver = raw.get("parent_version")
        return cls(
            name=str(raw["name"]),
            version=int(cast(int, raw.get("version", 0))),
            parent_version=int(cast(int, parent_ver)) if parent_ver is not None else None,
            tier_order=tuple(str(t) for t in tier_order_raw),
            cutoffs=tuple(TierThreshold.from_dict(cast(Mapping[str, object], c)) for c in cutoffs_raw),
            default_tier=str(raw.get("default_tier", "C")),
            exclusion_tier=str(raw.get("exclusion_tier", "D")),
            weights=tuple(weights),
            value_merges=tuple(ValueMerge.from_dict(cast(Mapping[str, object], m)) for m in merges_raw),
            tier_caps=tuple(TierCap.from_dict(cast(Mapping[str, object], c)) for c in caps_raw),
            rules=tuple(Rule.from_dict(cast(Mapping[str, object], r)) for r in rules_raw),
            placeholders=tuple(str(p) for p in placeholders_raw),
            note=str(raw.get("note", "")),
            approved_by=str(raw["approved_by"]) if raw.get("approved_by") is not None else None,
            approved_at=str(raw["approved_at"]) if raw.get("approved_at") is not None else None,
        )

    @classmethod
    def from_json(cls, text: str) -> RuleSet:
        parsed = json.loads(text)
        if not isinstance(parsed, Mapping):
            raise RuleError("RuleSet JSON must decode to an object")
        return cls.from_dict(parsed)


@dataclass(frozen=True)
class Record:
    """Single entity evaluated by a RuleSet (account, applicant, vendor, or claim)."""

    record_id: str
    label: str = ""
    fields: Mapping[str, object] = field(default_factory=dict)
    components: Mapping[str, float] = field(default_factory=dict)
    component_max: Mapping[str, float] = field(default_factory=dict)
    base_score: float | None = None

    def __post_init__(self) -> None:
        if not self.record_id.strip():
            raise RuleError("Record record_id must be non-empty")
        frozen_fields: dict[str, object] = {}
        for k, v in self.fields.items():
            frozen_fields[str(k)] = tuple(v) if isinstance(v, list) else v
        object.__setattr__(self, "fields", frozen_fields)
        object.__setattr__(self, "components", {str(k): float(v) for k, v in self.components.items()})
        object.__setattr__(self, "component_max", {str(k): float(v) for k, v in self.component_max.items()})

    def to_dict(self) -> dict[str, object]:
        serialized_fields: dict[str, object] = {
            k: list(v) if isinstance(v, tuple) else v for k, v in sorted(self.fields.items())
        }
        payload: dict[str, object] = {
            "record_id": self.record_id,
            "label": self.label,
            "fields": serialized_fields,
            "components": dict(sorted(self.components.items())),
        }
        if self.component_max:
            payload["component_max"] = dict(sorted(self.component_max.items()))
        if self.base_score is not None:
            payload["base_score"] = self.base_score
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> Record:
        fields_raw = raw.get("fields", {})
        if not isinstance(fields_raw, Mapping):
            raise RuleError("Record fields must be a mapping")
        comps_raw = raw.get("components", {})
        if not isinstance(comps_raw, Mapping):
            raise RuleError("Record components must be a mapping")
        cmax_raw = raw.get("component_max", {})
        if not isinstance(cmax_raw, Mapping):
            raise RuleError("Record component_max must be a mapping")
        base_score_raw = raw.get("base_score")
        return cls(
            record_id=str(raw["record_id"]),
            label=str(raw.get("label", "")),
            fields=dict(fields_raw),
            components={str(k): float(cast(float, v)) for k, v in comps_raw.items()},
            component_max={str(k): float(cast(float, v)) for k, v in cmax_raw.items()},
            base_score=float(cast(float, base_score_raw)) if base_score_raw is not None else None,
        )


@dataclass(frozen=True)
class EvaluationOutcome:
    """Deterministic score, tier, and explanation trace for a single record."""

    record_id: str
    label: str
    score: float
    base_tier: str
    tier: str
    component_scores: tuple[tuple[str, float], ...]
    applied_merges: tuple[str, ...]
    fired_rules: tuple[str, ...]
    why: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "record_id": self.record_id,
            "label": self.label,
            "score": self.score,
            "base_tier": self.base_tier,
            "tier": self.tier,
            "component_scores": dict(self.component_scores),
            "applied_merges": list(self.applied_merges),
            "fired_rules": list(self.fired_rules),
            "why": list(self.why),
        }


@dataclass(frozen=True)
class DatasetEvaluation:
    """Deterministic aggregate evaluation across a dataset snapshot."""

    ruleset_name: str
    ruleset_version: int
    ruleset_digest: str
    dataset_fingerprint: str
    outcomes: dict[str, EvaluationOutcome]
    tier_counts: dict[str, int]
    rule_hit_counts: dict[str, int]

    def to_dict(self) -> dict[str, object]:
        return {
            "ruleset_name": self.ruleset_name,
            "ruleset_version": self.ruleset_version,
            "ruleset_digest": self.ruleset_digest,
            "dataset_fingerprint": self.dataset_fingerprint,
            "population": len(self.outcomes),
            "tier_counts": dict(self.tier_counts),
            "rule_hit_counts": dict(self.rule_hit_counts),
            "outcomes": {rid: outcome.to_dict() for rid, outcome in self.outcomes.items()},
        }


def dataset_fingerprint(records: Sequence[Record]) -> str:
    """Compute a deterministic SHA-256 fingerprint over a dataset snapshot."""
    canonical = [record.to_dict() for record in sorted(records, key=lambda r: r.record_id)]
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _apply_value_merges(
    fields: Mapping[str, object],
    merges: Sequence[ValueMerge],
) -> tuple[dict[str, object], list[str], list[str]]:
    merged = dict(fields)
    applied_ids: list[str] = []
    notes: list[str] = []
    ordered = sorted(merges, key=lambda m: (m.priority, m.id))
    for merge in ordered:
        if merge.field not in merged:
            continue
        raw = merged[merge.field]
        source_set = {s.lower() for s in merge.sources}
        changed = False
        if isinstance(raw, str):
            if raw.strip().lower() in source_set and raw != merge.target:
                merged[merge.field] = merge.target
                changed = True
        elif isinstance(raw, (list, tuple)):
            new_items: list[object] = []
            seen_lower: set[str] = set()
            for item in raw:
                if isinstance(item, str) and item.strip().lower() in source_set:
                    changed = True
                    replacement = merge.target
                    key = replacement.lower()
                    if key not in seen_lower:
                        seen_lower.add(key)
                        new_items.append(replacement)
                else:
                    key = item.strip().lower() if isinstance(item, str) else repr(item)
                    if key not in seen_lower:
                        seen_lower.add(key)
                        new_items.append(item)
            if changed:
                merged[merge.field] = tuple(new_items)
        if changed:
            applied_ids.append(merge.id)
            suffix = f" ({merge.reason})" if merge.reason else ""
            notes.append(f"{merge.id}: merged {merge.field} into {merge.target!r}{suffix}")
    return merged, applied_ids, notes


def _lookup_field(
    fields: Mapping[str, object],
    components: Mapping[str, float],
    score: float,
    field_name: str,
) -> object:
    if field_name == "score":
        return score
    if field_name.startswith("component."):
        comp_key = field_name.split(".", 1)[1]
        return components.get(comp_key)
    return fields.get(field_name)


def condition_matches(
    fields: Mapping[str, object],
    cond: Condition,
    *,
    components: Mapping[str, float] | None = None,
    score: float = 0.0,
    placeholders: Sequence[str] = DEFAULT_PLACEHOLDERS,
) -> bool:
    """Evaluate a single Condition with strict missing/placeholder semantics."""
    raw = _lookup_field(fields, components or {}, score, cond.field)
    if cond.op == "is_missing":
        return is_missing_value(raw, placeholders)
    if cond.op == "is_present":
        return not is_missing_value(raw, placeholders)

    if raw is None:
        return False

    if isinstance(raw, str) and is_placeholder(raw, placeholders):
        if cond.op in ("eq", "in"):
            wants = [str(w).strip().lower() for w in (cond.value if isinstance(cond.value, tuple) else (cond.value,))]
            return raw.strip().lower() in wants
        return False

    if isinstance(raw, (list, tuple)):
        wants = [str(w).strip().lower() for w in (cond.value if isinstance(cond.value, tuple) else (cond.value,))]
        items: list[str] = []
        dropped: list[str] = []
        for entry in raw:
            if entry is None:
                continue
            text = str(entry).strip().lower()
            if is_placeholder(text, placeholders):
                if text:
                    dropped.append(text)
            else:
                items.append(text)
        if not items:
            return cond.op in ("eq", "in", "contains", "contains_any") and any(w in dropped for w in wants)
        if cond.op == "in":
            return any(item in wants for item in items)
        if cond.op == "not_in":
            return all(item not in wants for item in items)
        if cond.op == "only_in":
            return all(item in wants for item in items)
        if cond.op == "contains":
            return any(wants[0] in item for item in items)
        if cond.op == "contains_any":
            return any(w in item for w in wants for item in items)
        if cond.op == "startswith":
            return any(item.startswith(wants[0]) for item in items)
        if cond.op == "eq":
            return items == wants
        if cond.op == "ne":
            return items != wants
        raise RuleError(f"Operator {cond.op!r} is not valid on list field {cond.field!r}")

    if isinstance(raw, bool):
        if cond.op not in ("eq", "ne"):
            raise RuleError(f"Operator {cond.op!r} is not valid on boolean field {cond.field!r}")
        if isinstance(cond.value, tuple):
            raise RuleError(f"Boolean field {cond.field!r} takes a single boolean, not a list")
        if isinstance(cond.value, bool):
            truth = cond.value
        elif isinstance(cond.value, str) and cond.value.strip().lower() in _YES_TOKENS:
            truth = True
        elif isinstance(cond.value, str) and cond.value.strip().lower() in _NO_TOKENS:
            truth = False
        else:
            raise RuleError(f"Boolean field {cond.field!r} requires a boolean value, got {cond.value!r}")
        return (raw == truth) if cond.op == "eq" else (raw != truth)

    if isinstance(raw, (int, float)):
        if cond.op in ("eq", "ne", "gt", "gte", "lt", "lte"):
            target = (
                _to_float(cond.value[0], label=cond.field)
                if isinstance(cond.value, tuple) and len(cond.value) == 1
                else _to_float(cond.value, label=cond.field)
            )
            num = float(raw)
            if cond.op == "eq":
                return num == target
            if cond.op == "ne":
                return num != target
            if cond.op == "gt":
                return num > target
            if cond.op == "gte":
                return num >= target
            if cond.op == "lt":
                return num < target
            return num <= target
        raise RuleError(f"Operator {cond.op!r} is not valid on numeric field {cond.field!r}")

    text = str(raw).strip().lower()
    wants = [str(w).strip().lower() for w in (cond.value if isinstance(cond.value, tuple) else (cond.value,))]
    if cond.op == "eq":
        return text == wants[0]
    if cond.op == "ne":
        return text != wants[0]
    if cond.op in ("in", "only_in"):
        return text in wants
    if cond.op == "not_in":
        return text not in wants
    if cond.op == "contains":
        return wants[0] in text
    if cond.op == "contains_any":
        return any(w in text for w in wants)
    if cond.op == "startswith":
        return text.startswith(wants[0])
    raise RuleError(f"Operator {cond.op!r} is not valid on text field {cond.field!r}")


def _all_match(
    fields: Mapping[str, object],
    when: Sequence[Condition],
    *,
    components: Mapping[str, float],
    score: float,
    placeholders: Sequence[str],
) -> bool:
    return all(
        condition_matches(fields, cond, components=components, score=score, placeholders=placeholders)
        for cond in when
    )


def assign_base_tier(score: float, ruleset: RuleSet) -> str:
    """Map a numeric score to a tier using descending RuleSet cutoffs."""
    for threshold in ruleset.cutoffs:
        if score >= threshold.min_score:
            return threshold.tier
    return ruleset.default_tier


def evaluate_record(record: Record, ruleset: RuleSet) -> EvaluationOutcome:
    """Evaluate a single Record through all deterministic RuleSet stages."""
    # Stage 1: Canonical value merges
    merged_fields, applied_merges, why = _apply_value_merges(record.fields, ruleset.value_merges)

    # Stage 2: Base component scoring and score/component rules
    weights = ruleset.weight_map
    comp_scores: dict[str, float] = {}
    if record.components:
        for comp_key, raw_pts in record.components.items():
            weight = weights.get(comp_key, record.component_max.get(comp_key, raw_pts))
            orig_max = record.component_max.get(comp_key)
            if orig_max is not None and orig_max > 0:
                scaled = (raw_pts / orig_max) * weight
            else:
                scaled = raw_pts
            comp_scores[comp_key] = round(max(0.0, min(scaled, weight)), 2)

    score_delta = 0.0
    fired_rules: list[str] = []
    scoring_rules = sorted(
        (r for r in ruleset.rules if r.kind in ("set_component", "multiply_component", "adjust_score")),
        key=lambda r: (r.priority, r.id),
    )

    def _current_score() -> float:
        base = sum(comp_scores.values()) if comp_scores else (record.base_score or 0.0)
        return round(base + score_delta, 2)

    for rule in scoring_rules:
        if not _all_match(
            merged_fields,
            rule.when,
            components=comp_scores,
            score=_current_score(),
            placeholders=ruleset.placeholders,
        ):
            continue
        fired_rules.append(rule.id)
        suffix = f" ({rule.reason})" if rule.reason else ""
        if rule.kind == "set_component":
            assert rule.component is not None and rule.set_points is not None
            cap_val = weights.get(rule.component, rule.set_points)
            comp_scores[rule.component] = round(max(0.0, min(rule.set_points, cap_val)), 2)
            why.append(f"{rule.id}: {rule.component} set to {comp_scores[rule.component]:g}{suffix}")
        elif rule.kind == "multiply_component":
            assert rule.component is not None and rule.multiply is not None
            current = comp_scores.get(rule.component, 0.0)
            cap_val = weights.get(rule.component, current * rule.multiply)
            comp_scores[rule.component] = round(max(0.0, min(current * rule.multiply, cap_val)), 2)
            why.append(f"{rule.id}: {rule.component} scaled to {comp_scores[rule.component]:g}{suffix}")
        elif rule.kind == "adjust_score":
            assert rule.delta is not None
            score_delta += rule.delta
            sign = "+" if rule.delta >= 0 else ""
            why.append(f"{rule.id}: score adjusted {sign}{rule.delta:g}{suffix}")

    final_score = _current_score()
    base_tier = assign_base_tier(final_score, ruleset)
    tier = base_tier

    # Stage 3: Tier floor rules (monotone upward)
    floor_rules = sorted((r for r in ruleset.rules if r.kind == "floor"), key=lambda r: (r.priority, r.id))
    for rule in floor_rules:
        if _all_match(
            merged_fields,
            rule.when,
            components=comp_scores,
            score=final_score,
            placeholders=ruleset.placeholders,
        ):
            assert rule.tier is not None
            fired_rules.append(rule.id)
            if ruleset.tier_rank(tier) < ruleset.tier_rank(rule.tier):
                tier = rule.tier
                suffix = f" ({rule.reason})" if rule.reason else ""
                why.append(f"{rule.id}: raised to floor tier {rule.tier}{suffix}")

    # Stage 4: Tier caps (TierCap nodes and Rule(kind="cap")), monotone downward
    cap_entries: list[tuple[int, str, tuple[Condition, ...], str, str]] = [
        (c.priority, c.id, c.when, c.max_tier, c.reason) for c in ruleset.tier_caps
    ]
    cap_entries.extend(
        (r.priority, r.id, r.when, r.tier, r.reason)
        for r in ruleset.rules
        if r.kind == "cap" and r.tier is not None
    )
    for _prio, cap_id, cap_when, max_tier, cap_reason in sorted(cap_entries, key=lambda x: (x[0], x[1])):
        if _all_match(
            merged_fields,
            cap_when,
            components=comp_scores,
            score=final_score,
            placeholders=ruleset.placeholders,
        ):
            fired_rules.append(cap_id)
            if ruleset.tier_rank(tier) > ruleset.tier_rank(max_tier):
                tier = max_tier
                suffix = f" ({cap_reason})" if cap_reason else ""
                why.append(f"{cap_id}: capped at {max_tier}{suffix}")

    # Stage 5: Exclusion rules (hard gates)
    exclude_rules = sorted((r for r in ruleset.rules if r.kind == "exclude"), key=lambda r: (r.priority, r.id))
    for rule in exclude_rules:
        if _all_match(
            merged_fields,
            rule.when,
            components=comp_scores,
            score=final_score,
            placeholders=ruleset.placeholders,
        ):
            target_tier = rule.tier or ruleset.exclusion_tier
            fired_rules.append(rule.id)
            if tier != target_tier:
                tier = target_tier
                suffix = f" ({rule.reason})" if rule.reason else ""
                why.append(f"{rule.id}: excluded to {target_tier}{suffix}")

    return EvaluationOutcome(
        record_id=record.record_id,
        label=record.label,
        score=final_score,
        base_tier=base_tier,
        tier=tier,
        component_scores=tuple(sorted(comp_scores.items())),
        applied_merges=tuple(applied_merges),
        fired_rules=tuple(fired_rules),
        why=tuple(why),
    )


def evaluate_dataset(records: Sequence[Record], ruleset: RuleSet) -> DatasetEvaluation:
    """Evaluate all records deterministically, refusing duplicate record IDs."""
    outcomes: dict[str, EvaluationOutcome] = {}
    tier_counts: dict[str, int] = {t: 0 for t in ruleset.tier_order}
    hit_counts: Counter[str] = Counter()

    for record in records:
        if record.record_id in outcomes:
            raise RuleError(f"Duplicate record_id {record.record_id!r} in dataset")
        outcome = evaluate_record(record, ruleset)
        outcomes[record.record_id] = outcome
        tier_counts[outcome.tier] = tier_counts.get(outcome.tier, 0) + 1
        for merge_id in outcome.applied_merges:
            hit_counts[merge_id] += 1
        for rule_id in outcome.fired_rules:
            hit_counts[rule_id] += 1

    return DatasetEvaluation(
        ruleset_name=ruleset.name,
        ruleset_version=ruleset.version,
        ruleset_digest=ruleset.digest(),
        dataset_fingerprint=dataset_fingerprint(records),
        outcomes=outcomes,
        tier_counts=tier_counts,
        rule_hit_counts=dict(sorted(hit_counts.items())),
    )
