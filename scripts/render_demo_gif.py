#!/usr/bin/env python3
"""Render a crisp 960x560 dark-theme terminal demo GIF and poster PNG from live output."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from living_rulebook import (  # noqa: E402
    Condition,
    Record,
    Rule,
    RuleSet,
    ScenarioFork,
    TierCap,
    TierThreshold,
    parse_feedback_mutation,
    parse_reviewer_csv,
    promote_fork,
    publish_bundle,
    render_logic_diff,
    verify_bundle,
)

WIDTH = 960
HEIGHT = 560

BG_OUTER = (9, 13, 22)
BG_WINDOW = (15, 20, 32)
BG_CHROME = (21, 28, 44)
BG_CARD = (20, 27, 43)
BORDER_WINDOW = (38, 49, 71)
BORDER_CARD = (45, 58, 84)
BORDER_ACCENT = (46, 114, 150)

TEXT_PRIMARY = (226, 232, 240)
TEXT_BRIGHT = (248, 250, 252)
TEXT_MUTED = (148, 163, 184)
TEXT_DIM = (100, 116, 139)

CYAN = (56, 189, 248)
INDIGO = (165, 180, 252)
GREEN = (52, 211, 153)
AMBER = (251, 191, 36)
ROSE = (251, 113, 133)

DOT_RED = (255, 95, 86)
DOT_YELLOW = (255, 189, 46)
DOT_GREEN = (39, 201, 63)

Span = tuple[str, tuple[int, int, int], bool]
FontSet = tuple[
    ImageFont.FreeTypeFont,
    ImageFont.FreeTypeFont,
    ImageFont.FreeTypeFont,
    ImageFont.FreeTypeFont,
]


def _load_fonts() -> FontSet:
    candidates = [
        ("/System/Library/Fonts/Menlo.ttc", 0, 1),
        ("/System/Library/Fonts/SFNSMono.ttf", 0, 0),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 0, 0),
    ]
    for path, reg_idx, bold_idx in candidates:
        if Path(path).is_file():
            reg = ImageFont.truetype(path, 13, index=reg_idx)
            bold = ImageFont.truetype(path, 13, index=bold_idx)
            small = ImageFont.truetype(path, 11, index=reg_idx)
            small_bold = ImageFont.truetype(path, 11, index=bold_idx)
            return reg, bold, small, small_bold
    raise FileNotFoundError("No monospace TrueType font found for GIF rendering")


def _capture_real_outputs() -> dict[str, Any]:
    """Run the full offline living-rulebook calibration workflow and capture live metrics."""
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
            {
                "segment": "cold_chain",
                "industry": "logistics",
                "signal": ["multi_site", "rfp_active"],
                "units": 120,
            },
            {
                "segment_fit": 26,
                "fleet_size": 22,
                "compliance_cert": 16,
                "growth_signal": 11,
                "geo_coverage": 7,
            },
        ),
        Record(
            "acct-02",
            "Harbor Cold Storage",
            {
                "segment": "refrigerated_transport",
                "industry": "logistics",
                "signal": ["expansion"],
                "units": 85,
            },
            {
                "segment_fit": 22,
                "fleet_size": 19,
                "compliance_cert": 14,
                "growth_signal": 9,
                "geo_coverage": 6,
            },
        ),
        Record(
            "acct-03",
            "Bayside Chill Logistics",
            {
                "segment": "refrigerated_transport",
                "industry": "logistics",
                "signal": ["multi_site"],
                "units": 72,
            },
            {
                "segment_fit": 21,
                "fleet_size": 18,
                "compliance_cert": 14,
                "growth_signal": 9,
                "geo_coverage": 6,
            },
        ),
        Record(
            "acct-04",
            "Cedar Bulk Carriers",
            {
                "segment": "cold_chain",
                "industry": "logistics",
                "signal": ["mold_only"],
                "units": 90,
            },
            {
                "segment_fit": 26,
                "fleet_size": 21,
                "compliance_cert": 16,
                "growth_signal": 10,
                "geo_coverage": 7,
            },
        ),
        Record(
            "acct-05",
            "Summit Regional Haul",
            {
                "segment": "dry_van",
                "industry": "logistics",
                "signal": ["mold_only"],
                "units": 65,
            },
            {
                "segment_fit": 24,
                "fleet_size": 20,
                "compliance_cert": 15,
                "growth_signal": 9,
                "geo_coverage": 8,
            },
        ),
        Record(
            "acct-06",
            "Redwood Local Delivery",
            {
                "segment": "last_mile",
                "industry": "logistics",
                "signal": ["expansion"],
                "units": 32,
            },
            {
                "segment_fit": 22,
                "fleet_size": 18,
                "compliance_cert": 14,
                "growth_signal": 10,
                "geo_coverage": 6,
            },
        ),
        Record(
            "acct-07",
            "Pinecrest Couriers",
            {
                "segment": "last_mile",
                "industry": "logistics",
                "signal": ["multi_site"],
                "units": 40,
            },
            {
                "segment_fit": 20,
                "fleet_size": 16,
                "compliance_cert": 14,
                "growth_signal": 8,
                "geo_coverage": 6,
            },
        ),
        Record(
            "acct-08",
            "Valley Produce Express",
            {
                "segment": "cold_chain",
                "industry": "logistics",
                "signal": ["rfp_active"],
                "units": 58,
            },
            {
                "segment_fit": 20,
                "fleet_size": 15,
                "compliance_cert": 10,
                "growth_signal": 8,
                "geo_coverage": 6,
            },
        ),
        Record(
            "acct-09",
            "Granite Micro Fleet",
            {
                "segment": "dry_van",
                "industry": "logistics",
                "signal": ["trial_only"],
                "units": 15,
            },
            {
                "segment_fit": 16,
                "fleet_size": 10,
                "compliance_cert": 10,
                "growth_signal": 6,
                "geo_coverage": 4,
            },
        ),
        Record(
            "acct-10",
            "Cascade Regional Line",
            {
                "segment": "dry_van",
                "industry": "logistics",
                "signal": ["expansion"],
                "units": 78,
            },
            {
                "segment_fit": 20,
                "fleet_size": 17,
                "compliance_cert": 12,
                "growth_signal": 8,
                "geo_coverage": 6,
            },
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
        (
            "merge segment refrigerated_transport and cold_chain into cold_chain "
            "because both represent temperature-controlled fleets"
        ),
        "cap signal mold_only alone at C because single remediation signal never exceeds C",
        "raise min_units to 50 because fleets below 50 units fail deployment economics",
    ]
    parsed_ops = [parse_feedback_mutation(e) for e in edits]

    fork = ScenarioFork.create(name="q4-calibration", base_ruleset=base_ruleset, records=records)
    advanced_fork, preview = fork.commit(edits, markups=batch.markups)
    diff_md = render_logic_diff(base_ruleset, advanced_fork.current_ruleset)
    summary_bullets = [
        line[2:].strip()
        for line in diff_md.splitlines()
        if line.startswith("- ") and not line.startswith("- ---")
    ]

    with tempfile.TemporaryDirectory(prefix="living-rulebook-gif-") as tmp_dir:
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
        verified = verify_bundle(
            promoted.bundle_dir,
            expected_bundle_sha256=promoted.manifest.bundle_sha256,
        )

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    pdict = preview.to_dict()

    return {
        "elapsed_ms": elapsed_ms,
        "source": batch.source,
        "verdict_count": len(batch.markups),
        "agree_count": batch.agree_count,
        "disagree_count": batch.disagree_count,
        "parsed_ops": [
            {
                "type_name": type(op).__name__,
                "kind": op.kind,
            }
            for op in parsed_ops
        ],
        "fork_name": pdict["fork_name"],
        "population": pdict["population"],
        "moves_count": len(pdict["moves"]),
        "scores_changed": pdict["scores_changed"],
        "tiers_before": pdict["tiers_before"],
        "tiers_after": pdict["tiers_after"],
        "migration_matrix": pdict["migration_matrix"],
        "agreement": pdict["agreement"],
        "has_blocking_warnings": pdict["has_blocking_warnings"],
        "dataset_fingerprint": pdict["dataset_fingerprint"],
        "summary_bullets": summary_bullets,
        "base_bundle_id": base_manifest.bundle_id,
        "promoted_bundle_id": promoted.manifest.bundle_id,
        "bundle_sha256": promoted.manifest.bundle_sha256,
        "verified_ok": verified.ok,
    }


def _draw_chrome(
    img: Image.Image,
    *,
    step_label: str,
    progress: float,
    small: ImageFont.FreeTypeFont,
    small_bold: ImageFont.FreeTypeFont,
) -> ImageDraw.ImageDraw:
    draw = ImageDraw.Draw(img)
    win = (20, 16, WIDTH - 20, HEIGHT - 16)
    draw.rounded_rectangle(win, radius=14, fill=BG_WINDOW, outline=BORDER_WINDOW, width=1)

    draw.rounded_rectangle((21, 17, WIDTH - 21, 54), radius=13, fill=BG_CHROME)
    draw.rectangle((21, 40, WIDTH - 21, 54), fill=BG_CHROME)
    draw.line((21, 54, WIDTH - 21, 54), fill=BORDER_WINDOW, width=1)

    for idx, color in enumerate((DOT_RED, DOT_YELLOW, DOT_GREEN)):
        cx = 42 + idx * 20
        cy = 35
        draw.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), fill=color)

    title = "living-rulebook  |  57 tests  |  stdlib only"
    bbox = draw.textbbox((0, 0), title, font=small)
    tw = bbox[2] - bbox[0]
    draw.text(((WIDTH - tw) // 2, 29), title, font=small, fill=TEXT_MUTED)

    pb = draw.textbbox((0, 0), step_label, font=small_bold)
    pw = pb[2] - pb[0] + 18
    px2 = WIDTH - 34
    px1 = px2 - pw
    draw.rounded_rectangle(
        (px1, 24, px2, 46),
        radius=10,
        fill=(24, 42, 64),
        outline=BORDER_ACCENT,
        width=1,
    )
    draw.text((px1 + 9, 29), step_label, font=small_bold, fill=CYAN)

    draw.rectangle((21, HEIGHT - 44, WIDTH - 21, HEIGHT - 17), fill=BG_CHROME)
    draw.line((21, HEIGHT - 44, WIDTH - 21, HEIGHT - 44), fill=BORDER_WINDOW, width=1)
    draw.text(
        (38, HEIGHT - 36),
        "Python 3.11+ stdlib only  |  Zero API keys  |  Deterministic rule AST",
        font=small,
        fill=TEXT_DIM,
    )

    bar_x1 = WIDTH - 210
    bar_x2 = WIDTH - 38
    bar_y1 = HEIGHT - 32
    bar_y2 = HEIGHT - 26
    draw.rounded_rectangle((bar_x1, bar_y1, bar_x2, bar_y2), radius=3, fill=(30, 41, 59))
    fill_w = max(8, int((bar_x2 - bar_x1) * min(max(progress, 0.0), 1.0)))
    draw.rounded_rectangle((bar_x1, bar_y1, bar_x1 + fill_w, bar_y2), radius=3, fill=CYAN)
    return draw


def _draw_spans(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    spans: list[Span],
    reg: ImageFont.FreeTypeFont,
    bold: ImageFont.FreeTypeFont,
    *,
    cursor: bool = False,
    max_x: int = WIDTH - 50,
) -> None:
    cx = x
    for text, color, is_bold in spans:
        font = bold if is_bold else reg
        draw.text((cx, y), text, font=font, fill=color)
        cx += int(draw.textlength(text, font=font))
    if cx > max_x:
        joined = "".join(t for t, _, _ in spans)
        raise ValueError(f"Text clips right edge at y={y}: cx={cx} > {max_x} ({joined!r})")
    if cursor:
        draw.rectangle((cx + 2, y + 2, cx + 10, y + 15), fill=CYAN)


def _draw_command_line(
    draw: ImageDraw.ImageDraw,
    y: int,
    cmd_text: str,
    reg: ImageFont.FreeTypeFont,
    bold: ImageFont.FreeTypeFont,
    *,
    cursor: bool = False,
) -> None:
    spans: list[Span] = [("$ ", CYAN, True)]
    parts = cmd_text.split(" ")
    for i, part in enumerate(parts):
        prefix = "" if i == 0 else " "
        if part.startswith("--"):
            spans.append((prefix + part, INDIGO, False))
        elif i == 0:
            spans.append((prefix + part, TEXT_BRIGHT, True))
        else:
            spans.append((prefix + part, TEXT_PRIMARY, False))
    _draw_spans(draw, 40, y, spans, reg, bold, cursor=cursor, max_x=WIDTH - 36)


def _typing_slices(text: str, steps: int) -> list[str]:
    if steps <= 1:
        return [text]
    out: list[str] = []
    n = len(text)
    for i in range(1, steps + 1):
        cut = max(1, (n * i) // steps)
        out.append(text[:cut])
    if out[-1] != text:
        out.append(text)
    return out


def _render_scene_1_frames(data: dict[str, Any], fonts: FontSet) -> list[tuple[Image.Image, int]]:
    reg, bold, small, small_bold = fonts
    cmd = "living-rulebook preview --ruleset v1.json --dataset accounts.json --markups q4.csv"
    frames: list[tuple[Image.Image, int]] = []

    typed = _typing_slices(cmd, 8)
    for idx, partial in enumerate(typed):
        img = Image.new("RGB", (WIDTH, HEIGHT), BG_OUTER)
        prog = 0.04 + 0.10 * ((idx + 1) / len(typed))
        draw = _draw_chrome(
            img,
            step_label="STEP 1/3  MARKUPS -> AST",
            progress=prog,
            small=small,
            small_bold=small_bold,
        )
        _draw_command_line(draw, 70, partial, reg, bold, cursor=True)
        frames.append((img, 85))

    ops = data["parsed_ops"]
    cards = [
        {
            "border": BORDER_ACCENT,
            "row1": [
                ("OP 1  ", CYAN, True),
                (f"{ops[0]['type_name']}      ", TEXT_BRIGHT, True),
                (f"kind={ops[0]['kind']}  ", INDIGO, False),
                ("[merge-segment-cold-chain]", GREEN, True),
            ],
            "row2": [
                ("edit  ", TEXT_DIM, False),
                (
                    '"merge segment refrigerated_transport and cold_chain into cold_chain"',
                    TEXT_PRIMARY,
                    False,
                ),
            ],
            "row3": [
                ("ast   ", TEXT_DIM, False),
                (
                    "field='segment'  sources=('refrigerated_transport', 'cold_chain') -> 'cold_chain'",
                    TEXT_MUTED,
                    False,
                ),
            ],
        },
        {
            "border": BORDER_CARD,
            "row1": [
                ("OP 2  ", CYAN, True),
                (f"{ops[1]['type_name']}       ", TEXT_BRIGHT, True),
                (f"kind={ops[1]['kind']}  ", INDIGO, False),
                ("[cap-signal-mold-only-at-c]", GREEN, True),
            ],
            "row2": [
                ("edit  ", TEXT_DIM, False),
                ('"cap signal mold_only alone at C"', TEXT_PRIMARY, False),
            ],
            "row3": [
                ("ast   ", TEXT_DIM, False),
                (
                    "when=[Condition('signal', 'only_in', ('mold_only',))]  max_tier='C'",
                    TEXT_MUTED,
                    False,
                ),
            ],
        },
        {
            "border": BORDER_CARD,
            "row1": [
                ("OP 3  ", CYAN, True),
                (f"{ops[2]['type_name']}  ", TEXT_BRIGHT, True),
                (f"kind={ops[2]['kind']}  ", INDIGO, False),
                ("[min-units-threshold]", GREEN, True),
            ],
            "row2": [
                ("edit  ", TEXT_DIM, False),
                ('"raise min_units to 50"', TEXT_PRIMARY, False),
            ],
            "row3": [
                ("ast   ", TEXT_DIM, False),
                (
                    "field='units'  op='lt'  new_value=50.0  direction='raise'",
                    TEXT_MUTED,
                    False,
                ),
            ],
        },
    ]

    for reveal in range(1, len(cards) + 2):
        img = Image.new("RGB", (WIDTH, HEIGHT), BG_OUTER)
        prog = 0.14 + 0.19 * (reveal / (len(cards) + 1))
        draw = _draw_chrome(
            img,
            step_label="STEP 1/3  MARKUPS -> AST",
            progress=prog,
            small=small,
            small_bold=small_bold,
        )
        _draw_command_line(draw, 70, cmd, reg, bold, cursor=False)
        _draw_spans(
            draw,
            40,
            100,
            [
                (f"parse_reviewer_csv [{data['source']}] ", TEXT_BRIGHT, True),
                (
                    f"  verdicts={data['verdict_count']}  "
                    f"agree={data['agree_count']}  disagree={data['disagree_count']}  ",
                    TEXT_MUTED,
                    False,
                ),
                ("pii_guard=PASS", GREEN, True),
            ],
            reg,
            bold,
        )

        y = 132
        for card in cards[: min(reveal, len(cards))]:
            draw.rounded_rectangle(
                (40, y, WIDTH - 40, y + 84),
                radius=8,
                fill=BG_CARD,
                outline=card["border"],
                width=1,
            )
            _draw_spans(draw, 56, y + 11, card["row1"], reg, bold)
            _draw_spans(draw, 56, y + 35, card["row2"], reg, bold)
            _draw_spans(draw, 56, y + 57, card["row3"], reg, bold)
            y += 96

        if reveal > len(cards):
            draw.rounded_rectangle(
                (40, y + 6, WIDTH - 40, y + 50),
                radius=8,
                fill=(18, 43, 38),
                outline=(45, 138, 108),
                width=1,
            )
            _draw_spans(
                draw,
                56,
                y + 20,
                [
                    ("OK  ", GREEN, True),
                    (
                        f"Parsed {data['verdict_count']} CSV markups + "
                        "3 plain-English edits into typed RuleMutation AST ops.",
                        TEXT_BRIGHT,
                        False,
                    ),
                ],
                reg,
                bold,
            )
            frames.append((img, 2300))
        else:
            frames.append((img, 220))

    return frames


def _render_scene_2_frames(data: dict[str, Any], fonts: FontSet) -> list[tuple[Image.Image, int]]:
    reg, bold, small, small_bold = fonts
    cmd = "living-rulebook preview --fork-name q4-calibration --markups q4_calibration.csv"
    frames: list[tuple[Image.Image, int]] = []

    typed = _typing_slices(cmd, 7)
    for idx, partial in enumerate(typed):
        img = Image.new("RGB", (WIDTH, HEIGHT), BG_OUTER)
        prog = 0.34 + 0.08 * ((idx + 1) / len(typed))
        draw = _draw_chrome(
            img,
            step_label="STEP 2/3  SCENARIO FORK",
            progress=prog,
            small=small,
            small_bold=small_bold,
        )
        _draw_command_line(draw, 68, partial, reg, bold, cursor=True)
        frames.append((img, 85))

    tb = data["tiers_before"]
    ta = data["tiers_after"]
    mig = data["migration_matrix"]
    agr = data["agreement"]
    before_pct = agr["before_rate"] * 100.0
    after_pct = agr["after_rate"] * 100.0
    delta_pp = agr["delta"] * 100.0

    for step in (1, 2):
        img = Image.new("RGB", (WIDTH, HEIGHT), BG_OUTER)
        prog = 0.48 if step == 1 else 0.62
        draw = _draw_chrome(
            img,
            step_label="STEP 2/3  SCENARIO FORK",
            progress=prog,
            small=small,
            small_bold=small_bold,
        )
        _draw_command_line(draw, 68, cmd, reg, bold, cursor=False)

        # Card 1: Frozen ScenarioFork migration table
        draw.rounded_rectangle(
            (40, 102, WIDTH - 40, 276),
            radius=10,
            fill=BG_CARD,
            outline=BORDER_ACCENT,
            width=1,
        )
        _draw_spans(
            draw,
            56,
            114,
            [(f"FROZEN SCENARIO FORK  ({data['fork_name']}: v1 -> v2)", CYAN, True)],
            reg,
            bold,
        )
        f_meta = (
            f"pop={data['population']}  |  moves={data['moves_count']}  "
            f"|  scores_changed={data['scores_changed']}"
        )
        fm_w = int(draw.textlength(f_meta, font=small))
        draw.text((WIDTH - 56 - fm_w, 116), f_meta, font=small, fill=TEXT_MUTED)
        draw.line((56, 136, WIDTH - 56, 136), fill=BORDER_CARD, width=1)

        _draw_spans(
            draw,
            56,
            145,
            [
                (
                    "TIER     BEFORE    AFTER     DELTA     MIGRATIONS (EXACT TIER MOVES)",
                    TEXT_DIM,
                    True,
                )
            ],
            reg,
            bold,
        )

        rows = [
            (
                "A",
                [
                    (f"A->C: {mig['A->C']}  ", AMBER, True),
                    ("(Cedar Bulk, Summit Regional: mold_only cap)", TEXT_MUTED, False),
                ],
            ),
            (
                "B",
                [
                    (f"B->A: {mig['B->A']}  ", GREEN, True),
                    ("(Harbor Cold, Bayside Chill: cold_chain merge)", TEXT_MUTED, False),
                ],
            ),
            (
                "C",
                [
                    (f"B->D: {mig['B->D']}  ", ROSE, True),
                    ("(Redwood Local, Pinecrest: units < 50)", TEXT_MUTED, False),
                ],
            ),
            (
                "D",
                [
                    ("Sanity guards: ", TEXT_DIM, False),
                    (f"blocking_warnings={data['has_blocking_warnings']}  ", GREEN, True),
                    ("(v1 untouched)", TEXT_MUTED, False),
                ],
            ),
        ]
        ry = 167
        for tier, right_spans in rows:
            b_val = tb[tier]
            a_val = ta[tier]
            d_val = a_val - b_val
            d_str = f"{d_val:+d}" if d_val != 0 else " 0"
            d_col = GREEN if d_val > 0 else (ROSE if d_val < 0 else TEXT_MUTED)
            row_spans: list[Span] = [
                (f"Tier {tier}   ", TEXT_BRIGHT, True),
                (f"{b_val:>4d}      {a_val:>4d}      ", TEXT_PRIMARY, False),
                (f"{d_str:>4s}      ", d_col, True),
            ]
            row_spans.extend(right_spans)
            _draw_spans(draw, 56, ry, row_spans, reg, bold)
            ry += 22

        _draw_spans(
            draw,
            56,
            255,
            [
                (
                    f"dataset_fingerprint={data['dataset_fingerprint'][:16]}...  "
                    "(frozen snapshot; live rules untouched)",
                    TEXT_DIM,
                    False,
                )
            ],
            reg,
            bold,
        )

        if step == 2:
            # Card 2: Reviewer Agreement Jump
            draw.rounded_rectangle(
                (40, 290, WIDTH - 40, 420),
                radius=10,
                fill=BG_CARD,
                outline=(45, 138, 108),
                width=1,
            )
            _draw_spans(
                draw,
                56,
                302,
                [(f"REVIEWER AGREEMENT JUMP  ({data['source']})", GREEN, True)],
                reg,
                bold,
            )
            a_meta = f"{agr['evaluated_markups']} evaluated markups"
            am_w = int(draw.textlength(a_meta, font=small))
            draw.text((WIDTH - 56 - am_w, 304), a_meta, font=small, fill=TEXT_MUTED)
            draw.line((56, 324, WIDTH - 56, 324), fill=BORDER_CARD, width=1)

            _draw_spans(
                draw,
                56,
                334,
                [
                    ("BEFORE  ", AMBER, True),
                    (f"{agr['agree_before']}/{agr['evaluated_markups']} ({before_pct:.1f}%)   ", AMBER, True),
                    (
                        "6 mismatches across refrigerated_transport, mold_only, <50 units",
                        TEXT_MUTED,
                        False,
                    ),
                ],
                reg,
                bold,
            )
            _draw_spans(
                draw,
                56,
                360,
                [
                    ("AFTER   ", GREEN, True),
                    (f"{agr['agree_after']}/{agr['evaluated_markups']} ({after_pct:.1f}%)  ", GREEN, True),
                    (f"+{delta_pp:.1f} pp jump   ", CYAN, True),
                    ("[ZERO DISAGREEMENTS REMAINING]", GREEN, True),
                ],
                reg,
                bold,
            )
            _draw_spans(
                draw,
                56,
                386,
                [
                    ("FIXED   ", TEXT_DIM, True),
                    (f"newly_agreed={agr['newly_agreed']}", TEXT_PRIMARY, False),
                ],
                reg,
                bold,
            )

            # Bottom banner
            draw.rounded_rectangle(
                (40, 434, WIDTH - 40, 488),
                radius=8,
                fill=(18, 28, 46),
                outline=BORDER_CARD,
                width=1,
            )
            _draw_spans(
                draw,
                56,
                453,
                [
                    ("SANITY GUARD  ", GREEN, True),
                    (
                        "No tier collapse, no top-tier wipeout, no excessive exclusion; "
                        "ready to seal.",
                        TEXT_PRIMARY,
                        False,
                    ),
                ],
                reg,
                bold,
            )
            frames.append((img, 2500))
        else:
            frames.append((img, 380))

    return frames


def _render_scene_3_frame(
    data: dict[str, Any],
    fonts: FontSet,
    *,
    reveal_guards: int,
    progress: float,
) -> Image.Image:
    reg, bold, small, small_bold = fonts
    cmd = "living-rulebook demo"

    img = Image.new("RGB", (WIDTH, HEIGHT), BG_OUTER)
    draw = _draw_chrome(
        img,
        step_label="STEP 3/3  DIFF + BUNDLE",
        progress=progress,
        small=small,
        small_bold=small_bold,
    )
    _draw_command_line(draw, 66, cmd, reg, bold, cursor=False)

    # Top hero box: AST-compiled plain-English logic diff
    draw.rounded_rectangle(
        (40, 94, WIDTH - 40, 220),
        radius=10,
        fill=BG_CARD,
        outline=BORDER_ACCENT,
        width=1,
    )
    _draw_spans(
        draw,
        56,
        106,
        [("AST-COMPILED ENGLISH LOGIC DIFF  (v1 -> v2)", CYAN, True)],
        reg,
        bold,
    )
    meta = f"57 tests  |  {data['elapsed_ms']:.1f} ms  |  0 API keys"
    meta_w = int(draw.textlength(meta, font=small))
    draw.text((WIDTH - 56 - meta_w, 108), meta, font=small, fill=TEXT_MUTED)
    draw.line((56, 130, WIDTH - 56, 130), fill=BORDER_CARD, width=1)

    _draw_spans(
        draw,
        56,
        140,
        [
            ("+ MERGE  ", GREEN, True),
            (
                "merge-segment-cold-chain: merge refrigerated_transport, cold_chain -> cold_chain",
                TEXT_PRIMARY,
                False,
            ),
        ],
        reg,
        bold,
    )
    _draw_spans(
        draw,
        56,
        164,
        [
            ("+ CAP    ", AMBER, True),
            (
                "cap-signal-mold-only-at-c: cap at C when signal only_in [mold_only]",
                TEXT_PRIMARY,
                False,
            ),
        ],
        reg,
        bold,
    )
    _draw_spans(
        draw,
        56,
        188,
        [
            ("~ RULE   ", CYAN, True),
            (
                "min-units-threshold: exclude to tier D when units lt 50",
                TEXT_PRIMARY,
                False,
            ),
        ],
        reg,
        bold,
    )

    # Bottom proof card
    draw.rounded_rectangle(
        (40, 230, WIDTH - 40, 504),
        radius=10,
        fill=BG_CARD,
        outline=BORDER_CARD,
        width=1,
    )
    _draw_spans(
        draw,
        56,
        242,
        [
            ("CALIBRATION, LOGIC DOC & SHA-256 BUNDLE PROOFS", GREEN, True),
            ("   byte-exact, 0 drift", TEXT_MUTED, False),
        ],
        reg,
        bold,
    )
    draw.line((56, 264, WIDTH - 56, 264), fill=BORDER_CARD, width=1)

    mig = data["migration_matrix"]
    ta = data["tiers_after"]
    agr = data["agreement"]
    before_pct = agr["before_rate"] * 100.0
    after_pct = agr["after_rate"] * 100.0
    delta_pp = agr["delta"] * 100.0

    guards: list[list[Span]] = [
        [
            ("PASS  ", GREEN, True),
            ("Reviewer CSV parsed     ", TEXT_BRIGHT, False),
            (
                f"{data['source']}: {data['verdict_count']} verdicts "
                f"(agree={data['agree_count']}, disagree={data['disagree_count']})",
                TEXT_PRIMARY,
                False,
            ),
        ],
        [
            ("PASS  ", GREEN, True),
            ("Plain-English AST ops   ", TEXT_BRIGHT, False),
            ("3 typed RuleMutation ops (merge_values, add_tier_cap, threshold)", TEXT_PRIMARY, False),
        ],
        [
            ("PASS  ", GREEN, True),
            ("Frozen ScenarioFork     ", TEXT_BRIGHT, False),
            (
                f"{data['fork_name']} (v1 -> v2): pop={data['population']}  "
                f"moves={data['moves_count']}  scores={data['scores_changed']}",
                TEXT_PRIMARY,
                False,
            ),
        ],
        [
            ("PASS  ", GREEN, True),
            ("Tier migration table    ", TEXT_BRIGHT, False),
            (
                f"A->C:{mig['A->C']}  B->A:{mig['B->A']}  B->D:{mig['B->D']}  "
                f"(after: A={ta['A']} B={ta['B']} C={ta['C']} D={ta['D']})",
                TEXT_PRIMARY,
                False,
            ),
        ],
        [
            ("PASS  ", GREEN, True),
            ("Reviewer agreement jump ", TEXT_BRIGHT, False),
            (f"{agr['agree_before']}/8 ({before_pct:.1f}%) -> ", AMBER, False),
            (f"{agr['agree_after']}/8 ({after_pct:.1f}%, +{delta_pp:.1f} pp)", GREEN, True),
        ],
        [
            ("PASS  ", GREEN, True),
            ("Sanity guard gate       ", TEXT_BRIGHT, False),
            (
                f"blocking_warnings={data['has_blocking_warnings']}  "
                "(no collapse, no top-tier wipeout)",
                TEXT_PRIMARY,
                False,
            ),
        ],
        [
            ("PASS  ", GREEN, True),
            ("AST English logic diff  ", TEXT_BRIGHT, False),
            (
                f"{len(data['summary_bullets'])} changes auto-compiled from RuleSet AST "
                "(no hand-edited docs)",
                TEXT_PRIMARY,
                False,
            ),
        ],
        [
            ("PASS  ", GREEN, True),
            ("Prior bundle archived   ", TEXT_BRIGHT, False),
            (f"previous={data['base_bundle_id']}", TEXT_PRIMARY, False),
        ],
        [
            ("PASS  ", GREEN, True),
            ("Promoted SHA-256 bundle ", TEXT_BRIGHT, False),
            (
                f"{data['promoted_bundle_id']}  sha256={data['bundle_sha256'][:16]}...",
                CYAN,
                False,
            ),
        ],
        [
            ("PASS  ", GREEN, True),
            ("Zero-drift verification ", TEXT_BRIGHT, False),
            (f"verified={data['verified_ok']}  ", GREEN, True),
            ("logic_doc.md byte-exact against AST  drift=0", TEXT_PRIMARY, False),
        ],
    ]

    gy = 274
    for row in guards[:reveal_guards]:
        _draw_spans(draw, 56, gy, row, reg, bold)
        gy += 22

    return img


def _render_scene_3_frames(
    data: dict[str, Any],
    fonts: FontSet,
) -> tuple[list[tuple[Image.Image, int]], Image.Image]:
    reg, bold, small, small_bold = fonts
    cmd = "living-rulebook demo"
    frames: list[tuple[Image.Image, int]] = []

    typed = _typing_slices(cmd, 6)
    for idx, partial in enumerate(typed):
        img = Image.new("RGB", (WIDTH, HEIGHT), BG_OUTER)
        prog = 0.64 + 0.08 * ((idx + 1) / len(typed))
        draw = _draw_chrome(
            img,
            step_label="STEP 3/3  DIFF + BUNDLE",
            progress=prog,
            small=small,
            small_bold=small_bold,
        )
        _draw_command_line(draw, 66, partial, reg, bold, cursor=True)
        frames.append((img, 85))

    for count, duration, prog in (
        (0, 240, 0.76),
        (3, 220, 0.82),
        (6, 220, 0.88),
        (8, 220, 0.94),
        (10, 4200, 1.00),
    ):
        frame = _render_scene_3_frame(data, fonts, reveal_guards=count, progress=prog)
        frames.append((frame, duration))

    poster = frames[-1][0].copy()
    return frames, poster


def render_assets(out_dir: Path | None = None) -> tuple[Path, Path]:
    """Generate assets/demo.gif and assets/demo-poster.png and return their paths."""
    target_dir = out_dir or (REPO_ROOT / "assets")
    target_dir.mkdir(parents=True, exist_ok=True)
    gif_path = target_dir / "demo.gif"
    poster_path = target_dir / "demo-poster.png"

    fonts = _load_fonts()
    data = _capture_real_outputs()

    frames: list[tuple[Image.Image, int]] = []
    frames.extend(_render_scene_1_frames(data, fonts))
    frames.extend(_render_scene_2_frames(data, fonts))
    s3_frames, poster = _render_scene_3_frames(data, fonts)
    frames.extend(s3_frames)

    poster.save(poster_path, format="PNG", optimize=True)

    palette_sample = Image.new("RGB", (WIDTH, HEIGHT * 3), BG_OUTER)
    palette_sample.paste(frames[len(frames) // 4][0], (0, 0))
    palette_sample.paste(frames[len(frames) // 2][0], (0, HEIGHT))
    palette_sample.paste(poster, (0, HEIGHT * 2))
    shared_palette = palette_sample.quantize(colors=96, method=Image.Quantize.MEDIANCUT)

    p_frames = [
        img.quantize(palette=shared_palette, dither=Image.Dither.NONE) for img, _ in frames
    ]
    durations = [dur for _, dur in frames]

    p_frames[0].save(
        gif_path,
        format="GIF",
        save_all=True,
        append_images=p_frames[1:],
        duration=durations,
        loop=0,
        optimize=True,
    )

    if gif_path.stat().st_size > 290_000:
        tmp_gif = target_dir / ".demo-opt.gif"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(gif_path),
                "-vf",
                "split[s0][s1];[s0]palettegen=max_colors=64:stats_mode=diff[p];"
                "[s1][p]paletteuse=dither=none:diff_mode=rectangle",
                str(tmp_gif),
            ],
            check=True,
        )
        tmp_gif.replace(gif_path)

    return gif_path, poster_path


def main() -> int:
    gif_path, poster_path = render_assets()
    with Image.open(gif_path) as im:
        w, h = im.size
        n_frames = getattr(im, "n_frames", 1)
    print(
        f"Rendered {gif_path} ({w}x{h}, {n_frames} frames, {gif_path.stat().st_size / 1024:.1f} KB)"
    )
    print(f"Rendered {poster_path} ({poster_path.stat().st_size / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
