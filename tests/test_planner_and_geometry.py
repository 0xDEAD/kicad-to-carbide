"""Tests for board geometry normalization, mirroring, alignment pins, and CAM planning."""

from __future__ import annotations

from shapely.geometry import Polygon, box
from shapely.ops import unary_union

from kicad_to_carbide.config import (
    TOOL_DRILL_0_4,
    TOOL_DRILL_0_8,
    TOOL_DRILL_1_0,
    TOOL_ENDMILL_1_16,
    TOOL_ENDMILL_1_32,
    TOOL_VBIT_60,
    TOOL_VBIT_90,
    JobConfig,
)
from kicad_to_carbide.excellon import DrillData, DrillHole
from kicad_to_carbide.geometry import prepare_board_job
from kicad_to_carbide.gerber import EdgeCutsResult
from kicad_to_carbide.planner import plan_side


def _two_pads_with_gap(gap_mm: float, board_w: float = 30.0, board_h: float = 20.0):
    outline = box(0.0, 0.0, board_w, board_h)
    # Two 4x6 mm pads separated horizontally by exactly gap_mm
    pad1 = box(8.0, 7.0, 12.0, 13.0)
    pad2 = box(12.0 + gap_mm, 7.0, 16.0 + gap_mm, 13.0)
    copper = unary_union([pad1, pad2])
    return EdgeCutsResult(exterior=outline, cutouts=[]), copper


def test_finishing_tool_auto_selection_by_clearance() -> None:
    cfg = JobConfig(material="fr1", copper_cut_depth_mm=0.10)

    # 1.2 mm gap -> 1/32" endmill (#122, 0.794mm) fits cleanly -> no V-bit needed!
    edge, copper = _two_pads_with_gap(1.20)
    job = prepare_board_job(edge, copper, None, DrillData(), cfg)
    plan = plan_side(job.sides[0], cfg)
    assert plan.finishing_tool_id == TOOL_ENDMILL_1_32
    assert plan.unmillable_bridges.is_empty
    assert TOOL_VBIT_60 not in plan.tool_sequence
    assert TOOL_VBIT_90 not in plan.tool_sequence

    # 0.45 mm gap -> too tight for #122 (0.794mm), fits #301 90-deg V-bit (~0.30mm)
    edge, copper = _two_pads_with_gap(0.45)
    job = prepare_board_job(edge, copper, None, DrillData(), cfg)
    plan = plan_side(job.sides[0], cfg)
    assert plan.finishing_tool_id == TOOL_VBIT_90
    assert plan.unmillable_bridges.is_empty
    assert TOOL_VBIT_60 not in plan.tool_sequence  # Never both V-bits

    # 0.27 mm gap -> too tight for #301 (0.30mm), fits #302 60-deg V-bit (~0.215mm)
    edge, copper = _two_pads_with_gap(0.27)
    job = prepare_board_job(edge, copper, None, DrillData(), cfg)
    plan = plan_side(job.sides[0], cfg)
    assert plan.finishing_tool_id == TOOL_VBIT_60
    assert plan.unmillable_bridges.is_empty
    assert TOOL_VBIT_90 not in plan.tool_sequence

    # 0.12 mm gap -> narrower than #302 (0.215mm) -> flags UNMILLABLE_CLEARANCE + bridge geometry
    edge, copper = _two_pads_with_gap(0.12)
    job = prepare_board_job(edge, copper, None, DrillData(), cfg)
    plan = plan_side(job.sides[0], cfg)
    assert plan.finishing_tool_id == TOOL_VBIT_60
    assert not plan.unmillable_bridges.is_empty
    assert any(w.code == "UNMILLABLE_CLEARANCE" and w.severity == "error" for w in plan.warnings)


def test_drill_mapping_helical_substitution_vs_dedicated_drill() -> None:
    edge, copper = _two_pads_with_gap(0.45, board_w=50.0, board_h=40.0)
    cfg = JobConfig(material="fr1", helical_hole_threshold=6)

    # Few (2x 1.0mm + 2x 1.2mm) mid-size holes + small 0.4/0.8mm vias + 3.2mm mounting hole
    # Using #122 helical bore consolidates BOTH 1.0mm and 1.2mm into 1 tool instead of #410 + #412!
    drills_few = DrillData(
        holes=[
            DrillHole(5.0, 5.0, 0.4),
            DrillHole(6.0, 5.0, 0.8),
            DrillHole(10.0, 10.0, 1.0),
            DrillHole(12.54, 10.0, 1.0),
            DrillHole(15.08, 10.0, 1.2),
            DrillHole(17.62, 10.0, 1.2),
            DrillHole(45.0, 35.0, 3.2, plated=False),
        ]
    )
    job = prepare_board_job(edge, copper, None, drills_few, cfg)
    plan = plan_side(job.sides[0], cfg)

    # 0.4 -> #404, 0.8 -> #408, 3.2 -> #112 helical, 1.0 & 1.2 -> #122 helical
    by_nom = {}
    for op in plan.hole_ops:
        by_nom.setdefault(op.nominal_diameter_mm, []).append((op.tool_id, op.method))
    assert by_nom[0.4] == [(TOOL_DRILL_0_4, "peck_drill")]
    assert by_nom[0.8] == [(TOOL_DRILL_0_8, "peck_drill")]
    assert by_nom[3.2] == [(TOOL_ENDMILL_1_16, "helical_bore")]
    assert all(tid == TOOL_ENDMILL_1_32 and m == "helical_bore" for tid, m in by_nom[1.0])
    assert all(tid == TOOL_ENDMILL_1_32 and m == "helical_bore" for tid, m in by_nom[1.2])
    assert TOOL_DRILL_1_0 not in plan.tool_sequence

    # Now with 20x 1.0mm holes (> threshold 6) -> loads dedicated #410 drill bit
    many_1mm = [DrillHole(5.0 + i * 2.0, 15.0, 1.0) for i in range(20)]
    job_many = prepare_board_job(edge, copper, None, DrillData(holes=many_1mm), cfg)
    plan_many = plan_side(job_many.sides[0], cfg)
    assert all(op.tool_id == TOOL_DRILL_1_0 and op.method == "peck_drill" for op in plan_many.hole_ops)
    assert TOOL_DRILL_1_0 in plan_many.tool_sequence


def test_two_sided_mirroring_and_symmetric_pins() -> None:
    outline = box(10.0, 20.0, 50.0, 50.0)  # 40x30 mm offset from KiCad origin
    front = box(15.0, 25.0, 20.0, 30.0)     # Normalized: [5..10, 5..10]
    back = box(15.0, 25.0, 20.0, 30.0)      # Normalized: [5..10, 5..10] -> Mirrored across X=20: [30..35, 5..10]
    edge = EdgeCutsResult(exterior=outline, cutouts=[])
    drills = DrillData(holes=[DrillHole(17.5, 27.5, 0.8)])

    cfg = JobConfig(material="fr1")
    job = prepare_board_job(edge, front, back, drills, cfg)

    assert job.is_two_sided
    assert len(job.sides) == 2
    assert abs(job.width_mm - 40.0) < 1e-6
    assert abs(job.height_mm - 30.0) < 1e-6

    top, bottom = job.sides
    assert top.side == "top" and not top.mirrored and not top.perform_cutout
    assert bottom.side == "bottom" and bottom.mirrored and bottom.perform_cutout

    # Symmetric pins around X=20 at Y = 0.35 * 30 = 10.5
    assert len(top.alignment_pins_to_mill) == 2
    p0, p1 = top.alignment_pins_to_mill
    assert abs((p0.x + p1.x) / 2.0 - 20.0) < 1e-6
    assert abs(p0.y - 10.5) < 1e-6 and abs(p1.y - 10.5) < 1e-6
    assert p0.x < 0.0 and p1.x > 40.0
    assert bottom.alignment_pins_to_mill == []
    assert len(bottom.alignment_pins_reference) == 2

    # Top gets drills; bottom does not re-drill
    assert len(top.holes) == 1
    assert len(bottom.holes) == 0

    # Back copper mirrored across X=20 -> X bounds [30, 35], Y bounds [5, 10]
    bminx, bminy, bmaxx, bmaxy = bottom.copper.bounds
    assert abs(bminx - 30.0) < 1e-5 and abs(bmaxx - 35.0) < 1e-5
    assert abs(bminy - 5.0) < 1e-5 and abs(bmaxy - 10.0) < 1e-5

    # Tool ordering: #112 always last; each tool unique
    top_plan = plan_side(top, cfg)
    bot_plan = plan_side(bottom, cfg)
    assert len(top_plan.tool_sequence) == len(set(top_plan.tool_sequence))
    assert len(bot_plan.tool_sequence) == len(set(bot_plan.tool_sequence))
    assert top_plan.tool_sequence[-1] == TOOL_ENDMILL_1_16
    assert bot_plan.tool_sequence[-1] == TOOL_ENDMILL_1_16


def test_two_sided_no_pins_y_flip_and_single_sided_bottom_only() -> None:
    outline = box(0.0, 0.0, 40.0, 30.0)
    front = box(5.0, 5.0, 10.0, 10.0)
    back = box(5.0, 5.0, 10.0, 10.0)
    edge = EdgeCutsResult(exterior=outline, cutouts=[])

    # 2-sided with alignment=none and flip_axis=y
    cfg = JobConfig()
    cfg.alignment.mode = "none"
    cfg.alignment.flip_axis = "y"
    job = prepare_board_job(edge, front, back, DrillData(), cfg)
    top, bottom = job.sides
    assert top.alignment_pins_to_mill == []
    # Back mirrored across Y=15 -> Y bounds [20, 25], X unchanged [5, 10]
    bminx, bminy, bmaxx, bmaxy = bottom.copper.bounds
    assert abs(bminx - 5.0) < 1e-5 and abs(bmaxx - 10.0) < 1e-5
    assert abs(bminy - 20.0) < 1e-5 and abs(bmaxy - 25.0) < 1e-5

    # 1-sided bottom-only: mirrored in X, performs cutout + drills
    cfg1 = JobConfig()
    drills = DrillData(holes=[DrillHole(7.5, 7.5, 0.8)])
    job1 = prepare_board_job(edge, None, back, drills, cfg1)
    assert not job1.is_two_sided
    assert len(job1.sides) == 1
    b_only = job1.sides[0]
    assert b_only.side == "bottom" and b_only.mirrored and b_only.perform_cutout
    assert abs(b_only.holes[0].x - 32.5) < 1e-5  # mirrored across X=20
    assert abs(b_only.holes[0].y - 7.5) < 1e-5
