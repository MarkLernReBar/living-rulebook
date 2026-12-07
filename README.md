# living-rulebook

**Deterministic human-in-the-loop rule calibration that turns spreadsheet markups and plain-English edits into frozen scenario forks, drift-free English logic docs, and SHA-256 bundles.**
It compiles a closed rule AST (`RuleSet`, `Condition`, `ValueMerge`, `TierCap`, `Rule`) with zero third-party runtime dependencies on Python 3.11+ so business rules for tiering, risk scoring, underwriting, or eligibility never drift from their documentation or collapse production tiers unchecked.

[![CI](https://github.com/MarkLernReBar/living-rulebook/actions/workflows/ci.yml/badge.svg)](https://github.com/MarkLernReBar/living-rulebook/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Tests](https://img.shields.io/badge/tests-57%20passed-brightgreen.svg)](#verify-in-30-seconds)
[![Dependencies](https://img.shields.io/badge/deps-stdlib%20only-brightgreen.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

![living-rulebook terminal walkthrough](assets/demo.gif)

## Why standard approaches break

| Failure mode | What naive setups do | What living-rulebook guarantees mechanically |
| --- | --- | --- |
| Logic docs drift out of sync with code | Teams maintain scoring thresholds in code and explain them in a separate wiki page that lags behind every edit. | `render_logic_doc()` compiles plain-English Markdown directly from the executable `RuleSet` AST, `parse_logic_doc()` round-trips every fact back, and `verify_bundle()` fails closed if `logic_doc.md` differs by one byte from the AST output. |
| Unchecked rule edits collapse live tiers | Editing a cutoff or exclusion rule directly in production can wipe out top-tier accounts or exclude most of a portfolio before anyone notices. | `ScenarioFork` evaluates mutations on a deep-copied rulebook against a frozen dataset snapshot, prints the exact tier migration matrix (`A->C`, `B->A`, `B->D`) and reviewer agreement delta, and blocks commits or promotions via `SanityGuardError` on tier collapse, top-tier wipeout, or excessive exclusions. |
| Reviewer feedback turns into ad-hoc patches | Domain reviewers mark expected tiers in a spreadsheet and describe fixes in chat, while engineers translate those notes manually with inconsistent precedence. | `parse_reviewer_csv()` parses CSV or TSV reviewer markups with conflict reporting and email/phone PII refusal, and `parse_feedback_mutation()` compiles plain-English commands (`merge`, `cap`, `raise min_*`, `exclude`, `set weight`) into typed `RuleMutation` records. |
| Missing values trigger false exclusions | Checking `country != "US"` on `None`, blank text, or `"Not Specified"` silently disqualifies incomplete records. | `condition_matches()` treats `None`, blank strings, empty lists, and configured placeholder words as missing data that never match negation operators (`ne`, `not_in`, `lt`, `gt`). |
| Mutable rule configs lack provenance or safe rollback | Overwriting a single JSON file leaves no cryptographic proof of which rules, logic doc, and dataset snapshot shipped together. | `publish_bundle()` seals `(ruleset.json, logic_doc.md, dataset_fingerprint)` under a composite SHA-256 hash inside an immutable directory, advances `current.json` via `fsync` + `os.replace()`, and verifies the prior bundle before `rollback_bundle()` switches back. |

## Verify in 30 seconds

Install the package and development tools:

```sh
python3 -m pip install -e ".[dev]"
```

Run the offline test suite (57 tests, zero network calls, zero API keys):

```sh
PYTHONPATH=src pytest -q
```

Run the end-to-end offline demonstration:

```sh
PYTHONPATH=src python3 examples/demo.py
```

Observed output from `examples/demo.py`:

```text
== 1. Reviewer markups parsed ==
  Source: q4_calibration.csv | Verdicts: 8 (agree=2, disagree=6)

== 2. Frozen scenario fork preview (3 plain-English mutations) ==
Scenario fork: q4-calibration (v1 -> v2)
Population: 10 | Tier moves: 6 | Scores changed: 2

| Tier | Before | After | Delta |
| --- | ---: | ---: | ---: |
| A | 3 | 3 | 0 |
| B | 6 | 2 | -4 |
| C | 0 | 2 | +2 |
| D | 1 | 3 | +2 |

Migrations:
  A->C: 2
  B->A: 2
  B->D: 2

Reviewer agreement: 2/8 (25.0%) -> 8/8 (100.0%, +75.0 pp)

== 3. AST-compiled plain-English logic diff ==
# Logic diff: b2b-account-tiering v1 -> b2b-account-tiering v2

## Summary of rule changes
- Added value merge merge-segment-cold-chain: merge refrigerated_transport, cold_chain into cold_chain on field segment.
- Added tier cap cap-signal-mold-only-at-c: cap at C when signal only_in [mold_only].
- Changed rule min-units-threshold: exclude to tier D when units lt 50.

== 4. Immutable SHA-256 bundle publish and verification ==
  Previous bundle: b2b-account-tiering-v1-12e212f524a0
  Promoted bundle: b2b-account-tiering-v2-08d99b9afdda
  Bundle SHA-256:  08d99b9afdda52b8cadfc5036d975549f575678c46863ee5ac7a909cdb0885cf
  Verified OK:     True (AST logic_doc byte-exact, 0 drift)
  Completed in:    10.6 ms
```

## Architecture

```mermaid
flowchart LR
  CSV["Reviewer spreadsheet CSV/TSV"] --> FB["feedback.parse_reviewer_csv (PII guard + conflicts)"]
  CMD["Plain-English edit commands"] --> MUT["feedback.parse_feedback_mutation (typed RuleMutation)"]
  AST["ast_rules.RuleSet + frozen Records"] --> FORK["scenarios.ScenarioFork (deep copy + fingerprint)"]
  FB --> FORK
  MUT --> FORK
  FORK --> PREV["ScenarioPreview (migration matrix + agreement + sanity guards)"]
  PREV --> DOC["logic_doc.render_logic_doc + render_logic_diff (AST compiler)"]
  DOC --> BUNDLE["bundles.promote_fork (SHA-256 bundle + atomic current.json)"]
  BUNDLE --> VER["bundles.verify_bundle + rollback_bundle"]
```

## Core mechanics

### Deterministic rule AST (`living_rulebook.ast_rules`)

`evaluate_record()` runs every record through five explicit stages in deterministic `(priority, id)` order:

1. `ValueMerge` normalizes alias values on scalar and list fields before any predicate runs, deduplicating merged lists while preserving order.
2. Component scoring scales raw component points by `RuleSet.weights` (or starts from `base_score`), then executes `set_component`, `multiply_component`, and `adjust_score` rules before mapping the score through descending `TierThreshold` cutoffs.
3. `floor` rules apply monotone upward tier adjustments.
4. `TierCap` rules apply monotone downward ceilings (a cap can lower tier `A` to `C`, never raise `D` to `C`).
5. `exclude` rules assign the configured `exclusion_tier` (default `D`, or custom scales such as `APPROVE`, `REVIEW`, `HOLD`, `DECLINE`).

`evaluate_dataset()` refuses duplicate `record_id` values and returns a deterministic SHA-256 `dataset_fingerprint`.

### Spreadsheet markups and plain-English mutations (`living_rulebook.feedback`)

`parse_reviewer_csv()` reads comma, tab, or semicolon spreadsheets with quoted multiline notes, matches records by `record_id` or normalized label, tracks unmatched, unreadable, and conflicting duplicate ratings, and rejects rows containing email addresses or phone numbers.

`parse_feedback_mutation()` compiles plain-English edit commands without an LLM into immutable `RuleMutation` variants:

- Value merges, such as `merge segment refrigerated_transport and cold_chain into cold_chain` or `combine X and Y`.
- Tier ceilings, such as `cap signal mold_only at C` or `signal mold_only alone never above C` (which compiles to `only_in`).
- Numeric thresholds, such as `raise min_units to 50`, `lower max_risk to 35 cap at C`, or `require units >= 50`.
- Exclusions, cutoffs, weights, and removals, such as `exclude industry gambling`, `raise A cutoff to 80`, `set weight fleet_size to 30`, or `remove rule old-gate`.

`suggest_mutations_from_markups()` groups disagreeing markups by shared field values and proposes ready-to-preview `RuleMutation` candidates without modifying any rulebook.

### Frozen scenario forks and sanity guards (`living_rulebook.scenarios`)

`ScenarioFork.create()` freezes both a deep copy of the baseline `RuleSet` and the dataset snapshot. Calling `preview()` or `commit()` computes the compact `migration_matrix`, full tier transition grid, per-record `RecordMove` trace, `AgreementReport`, and `SanityWarning` checks:

- `catastrophic_tier_collapse` (blocking) triggers when a single tier absorbs `>= 85%` of records that it did not already hold.
- `top_tier_wipeout` (blocking) triggers when the top tier drops from positive count to zero.
- `excessive_exclusions` (blocking) triggers when exclusions exceed `50%` of the snapshot.
- `dead_rule` and `zero_effect_mutation` (warning) flag newly added rules that hit zero records on the frozen snapshot.
- `agreement_regression` flags edits that reduce agreement against reviewer markups.

### Drift-free logic docs and immutable SHA-256 bundles (`living_rulebook.logic_doc`, `living_rulebook.bundles`)

`render_logic_doc()` compiles a `RuleSet` directly into byte-identical Markdown with zero wall-clock timestamps, and `render_logic_diff()` pairs a plain-English changelog with a unified diff.

`publish_bundle()` and `promote_fork()` write `ruleset.json`, `logic_doc.md`, and `manifest.json` into a staged directory, compute the composite SHA-256 over `(ruleset_json_sha256, logic_doc_md_sha256, dataset_fingerprint)`, atomically move the immutable directory into `bundles/<bundle_id>/`, and atomically update `current.json` with `previous_bundle_id` for verified `rollback_bundle()`. Even if an attacker edits `logic_doc.md` and rewrites `manifest.json` hashes to match, `verify_bundle()` recompiles `render_logic_doc(ruleset)` and fails closed with a logic doc drift error.

### Command-line interface (`living-rulebook`)

```sh
living-rulebook evaluate --ruleset ruleset.json --dataset dataset.json
living-rulebook preview --ruleset ruleset.json --dataset dataset.json --markups markups.csv --edit "cap signal mold_only at C"
living-rulebook render-doc --ruleset ruleset.json --out logic.md
living-rulebook diff-docs --before ruleset_v1.json --after ruleset_v2.json
living-rulebook promote --ruleset ruleset.json --dataset dataset.json --store ./store --approved-by ops --edit "raise min_units to 50"
living-rulebook verify-bundle --store ./store
living-rulebook rollback --store ./store
living-rulebook demo
```

### Repository layout

```text
src/living_rulebook/
  ast_rules.py    typed RuleSet AST, ValueMerge, TierCap, Rule, deterministic evaluation
  feedback.py     CSV/TSV reviewer markup parser, PII guard, plain-English RuleMutation compiler
  scenarios.py    frozen ScenarioFork, tier migration matrix, agreement delta, sanity guards
  logic_doc.py    AST-compiled plain-English Logic Doc, round-trip parser, and diff renderer
  bundles.py      immutable SHA-256 bundle publisher, drift-checking verifier, atomic rollback
  cli.py          living-rulebook CLI entry point
examples/
  demo.py         offline calibration walkthrough (<15 ms)
tests/            57 behavioral tests covering all modules, tamper checks, and CLI
```

## License

MIT. See [LICENSE](LICENSE).

<!-- PORTFOLIO_STACK_START -->
## Part of the Proof-Carrying Agents stack

This repository belongs to **Layer 3. Governed memory, proactive loops, and operator workspaces** in Mark Lerner's open-source [Proof-Carrying Agents portfolio](https://github.com/MarkLernReBar). Every repository replaces prompt guesswork with a mechanical check you can verify offline.

| Repository | Mechanical guarantee |
| --- | --- |
| [proactive-agent-loop](https://github.com/MarkLernReBar/proactive-agent-loop) | Self-hosted proactive agent runtime with quiet attention budgets, nightly dreaming, 2-hop procedural graphs, and skill ablation linting |
| **living-rulebook** (this repo) | Human-in-the-loop rule calibration from spreadsheet and English edits to frozen scenario forks, AST logic docs, and SHA-256 bundles |
| [binah](https://github.com/MarkLernReBar/binah) | Full-stack RLS organizational memory engine with pairwise Trainer and nightly consolidation |
| [langgraph-tenant-memory](https://github.com/MarkLernReBar/langgraph-tenant-memory) | PgBouncer-safe SET LOCAL LangGraph pools and grant-monotonic 4-window memory mounts |
| [scoped-agent-kg](https://github.com/MarkLernReBar/scoped-agent-kg) | Transactional Neo4j agent KG with NodeIndexSeek tenant lenses and canonical edge dedup |
| [decisions-harness](https://github.com/MarkLernReBar/decisions-harness) | 19-ADR operator agent workspace with live source-backed artifacts and step rewind |

Explore all 6 layers and the complete 50-repository architecture map on the [MarkLernReBar profile](https://github.com/MarkLernReBar).
<!-- PORTFOLIO_STACK_END -->
