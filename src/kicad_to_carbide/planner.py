"""CAM planner: clearance analysis, finishing tool selection, rest-machining & drill optimization."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from shapely import STRtree
from shapely.geometry import Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from kicad_to_carbide.config import (
    TOOL_DRILL_0_4,
    TOOL_DRILL_0_8,
    TOOL_DRILL_1_0,
    TOOL_DRILL_1_2,
    TOOL_ENDMILL_1_16,
    TOOL_ENDMILL_1_32,
    TOOL_VBIT_60,
    TOOL_VBIT_90,
    JobConfig,
    ToolDef,
)
from kicad_to_carbide.excellon import DrillHole
from kicad_to_carbide.geometry import AlignmentPin, SideGeometry, SideName, iter_polygons

WarningSeverity = Literal["warning", "error"]


@dataclass
class CAMWarning:
    """A structured CAM diagnostic warning or error."""

    severity: WarningSeverity
    code: str
    side: SideName
    message: str


@dataclass
class PlannedHoleOp:
    """A single planned hole operation mapped to a specific tool and method."""

    x: float
    y: float
    nominal_diameter_mm: float
    actual_diameter_mm: float
    tool_id: int
    method: Literal["peck_drill", "helical_bore"]


@dataclass
class PlannedSlotOp:
    """A single planned routed slot mapped to an endmill."""

    x1: float
    y1: float
    x2: float
    y2: float
    width_mm: float
    tool_id: int


@dataclass
class RuboutLayerPlan:
    """Planned copper rubout zone (in tool-center space) for a single tool."""

    tool_id: int
    effective_diameter_mm: float
    center_zone: BaseGeometry
    safe_centers: BaseGeometry
    is_finishing: bool
    estimated_area_mm2: float


@dataclass
class SidePlan:
    """Complete CAM execution plan for one side of the PCB."""

    side: SideName
    geometry: SideGeometry
    rubout_target: BaseGeometry
    finishing_tool_id: int
    rubout_plans: list[RuboutLayerPlan]
    hole_ops: list[PlannedHoleOp]
    slot_ops: list[PlannedSlotOp]
    alignment_pin_ops: list[AlignmentPin]
    perform_cutout: bool
    tool_sequence: list[int]
    unmillable_bridges: BaseGeometry
    warnings: list[CAMWarning] = field(default_factory=list)


def _check_isolation(
    outline: Polygon,
    copper: BaseGeometry,
    rubout_target: BaseGeometry,
    tool_diameter_mm: float,
    margin_mm: float,
) -> tuple[bool, int, BaseGeometry]:
    """Check whether a circular tool of tool_diameter_mm isolates all copper components."""
    copper_in_board = copper.intersection(outline)
    orig_polys = iter_polygons(copper_in_board)
    if len(orig_polys) <= 1:
        return True, 0, Polygon()

    test_r = (tool_diameter_mm + margin_mm) / 2.0
    safe_centers = rubout_target.buffer(-test_r, quad_segs=10)
    if safe_centers.is_empty:
        return False, len(orig_polys) - 1, rubout_target

    reachable = safe_centers.buffer(test_r, quad_segs=10)
    rem_polys = iter_polygons(outline.difference(reachable))
    orig_tree = STRtree(orig_polys)

    bridged_count = 0
    bridge_geoms: list[BaseGeometry] = []
    for rp in rem_polys:
        hits = sum(
            1
            for idx in orig_tree.query(rp, predicate="intersects")
            if rp.intersection(orig_polys[idx]).area > 1e-4
        )
        if hits >= 2:
            bridged_count += hits - 1
            bridge_only = rp.difference(copper_in_board)
            if not bridge_only.is_empty:
                bridge_geoms.append(bridge_only)

    return bridged_count == 0, bridged_count, (unary_union(bridge_geoms) if bridge_geoms else Polygon())


def _select_finishing_tool(
    side: SideGeometry,
    rubout_target: BaseGeometry,
    cfg: JobConfig,
) -> tuple[int, BaseGeometry, list[CAMWarning]]:
    """Select the widest tool that electrically isolates all copper features on this side."""
    if side.copper.is_empty:
        return TOOL_ENDMILL_1_16, Polygon(), []

    candidates = (
        [TOOL_VBIT_90]
        if cfg.vbit_preference == "90"
        else [TOOL_VBIT_60]
        if cfg.vbit_preference == "60"
        else [TOOL_ENDMILL_1_32, TOOL_VBIT_90, TOOL_VBIT_60]
    )

    chosen_tid = candidates[-1]
    chosen_bridges: BaseGeometry = Polygon()
    warnings: list[CAMWarning] = []

    for tid in candidates:
        tool = cfg.get_tool(tid)
        eff_dia = tool.effective_diameter(cfg.copper_cut_depth_mm)
        isolated, n_bridges, bridges = _check_isolation(
            side.outline, side.copper, rubout_target, eff_dia, cfg.isolation_margin_mm
        )
        chosen_tid, chosen_bridges = tid, (Polygon() if isolated else bridges)
        if isolated:
            break
        if tid == candidates[-1]:
            warnings.append(
                CAMWarning(
                    severity="error",
                    code="UNMILLABLE_CLEARANCE",
                    side=side.side,
                    message=(
                        f"{n_bridges} copper clearance gap(s) are narrower than "
                        f"{tool.name} effective width ({eff_dia:.3f} mm at "
                        f"{cfg.copper_cut_depth_mm:.2f} mm depth). "
                        f"Bridged regions are highlighted in magenta in {side.side}_preview.svg."
                    ),
                )
            )

    return chosen_tid, chosen_bridges, warnings


def _compute_rest_plans(
    rubout_target: BaseGeometry,
    tool_ids_desc: list[int],
    finishing_tool_id: int,
    cfg: JobConfig,
) -> list[RuboutLayerPlan]:
    """Compute non-overlapping rest-machining center zones from largest to smallest tool."""
    plans: list[RuboutLayerPlan] = []
    cleared_so_far: BaseGeometry = Polygon()

    for idx, tid in enumerate(tool_ids_desc):
        tool = cfg.get_tool(tid)
        eff_dia = tool.effective_diameter(cfg.copper_cut_depth_mm)
        r = eff_dia / 2.0
        safe_centers = rubout_target.buffer(-r, quad_segs=10)
        if safe_centers.is_empty:
            continue

        if idx == 0:
            center_zone = safe_centers
        else:
            uncut = rubout_target.difference(cleared_so_far)
            if uncut.is_empty and tid != finishing_tool_id:
                continue
            center_zone = safe_centers.intersection(uncut.buffer(r + cfg.rest_overlap_mm, quad_segs=8))

        if center_zone.is_empty and tid != finishing_tool_id:
            continue

        swept = center_zone.buffer(r, quad_segs=8) if not center_zone.is_empty else Polygon()
        cleared_so_far = swept if cleared_so_far.is_empty else cleared_so_far.union(swept)
        plans.append(
            RuboutLayerPlan(
                tool_id=tid,
                effective_diameter_mm=eff_dia,
                center_zone=center_zone,
                safe_centers=safe_centers,
                is_finishing=(tid == finishing_tool_id),
                estimated_area_mm2=swept.area if not swept.is_empty else 0.0,
            )
        )

    return plans


def _estimate_rubout_time_s(plans: list[RuboutLayerPlan], cfg: JobConfig) -> float:
    """Estimate total copper rubout cutting time in seconds for a rest-machining plan."""
    total_s = 0.0
    for rp in plans:
        tool = cfg.get_tool(rp.tool_id)
        stepover = tool.stepover_mm(cfg.copper_cut_depth_mm)
        perim = rp.center_zone.length if not rp.center_zone.is_empty else 0.0
        est_length_mm = (rp.estimated_area_mm2 / stepover) + 0.35 * perim
        n_z = max(1, math.ceil(cfg.copper_cut_depth_mm / tool.pass_depth_mm))
        total_s += (est_length_mm * n_z) / (tool.feed_mm_min / 60.0)
    return total_s


def _map_holes_and_slots(
    side: SideGeometry,
    has_122: bool,
    cfg: JobConfig,
) -> tuple[list[PlannedHoleOp], list[PlannedSlotOp], set[int], float, list[CAMWarning]]:
    """Map Excellon holes and slots to tools, returning ops, required tools, est time, and warnings."""
    hole_ops: list[PlannedHoleOp] = []
    slot_ops: list[PlannedSlotOp] = []
    used_tools: set[int] = set()
    warnings: list[CAMWarning] = []
    snap_warned: set[tuple[float, int]] = set()
    total_depth = cfg.board_thickness_mm + cfg.drill_overcut_mm
    est_time_s = 0.0

    t112 = cfg.get_tool(TOOL_ENDMILL_1_16)
    t122 = cfg.get_tool(TOOL_ENDMILL_1_32)

    def add_peck(h: DrillHole, drill: ToolDef) -> None:
        nonlocal est_time_s
        err = abs(drill.diameter_mm - h.diameter_mm)
        key = (round(h.diameter_mm, 3), drill.tool_id)
        if err > cfg.drill_snap_warn_mm and key not in snap_warned:
            snap_warned.add(key)
            warnings.append(
                CAMWarning(
                    severity="warning",
                    code="DRILL_SNAPPED",
                    side=side.side,
                    message=(
                        f"Hole diameter {h.diameter_mm:.2f} mm snapped to {drill.name} "
                        f"({drill.diameter_mm:.2f} mm, delta {err:+.2f} mm)."
                    ),
                )
            )
        hole_ops.append(PlannedHoleOp(h.x, h.y, h.diameter_mm, drill.diameter_mm, drill.tool_id, "peck_drill"))
        used_tools.add(drill.tool_id)
        est_time_s += (total_depth / (drill.plunge_mm_min / 60.0)) * 1.4 + 0.5

    def add_helical(h: DrillHole, endmill: ToolDef) -> None:
        nonlocal est_time_s
        hole_ops.append(PlannedHoleOp(h.x, h.y, h.diameter_mm, h.diameter_mm, endmill.tool_id, "helical_bore"))
        used_tools.add(endmill.tool_id)
        r_orbit = max(0.05, (h.diameter_mm - endmill.diameter_mm) / 2.0)
        revs = max(1, math.ceil(total_depth / endmill.pass_depth_mm)) + 1
        est_time_s += (2.0 * math.pi * r_orbit * revs) / (endmill.feed_mm_min / 60.0) + 1.0

    for s in side.slots:
        if s.width_mm >= t112.diameter_mm + 0.05:
            tool = t112
        else:
            tool = t122
            if s.width_mm < t122.diameter_mm - 0.02:
                warnings.append(
                    CAMWarning(
                        severity="warning",
                        code="SLOT_ENLARGED",
                        side=side.side,
                        message=(
                            f'Slot width {s.width_mm:.2f} mm is narrower than 1/32" endmill '
                            f"({t122.diameter_mm:.3f} mm); will cut at {t122.diameter_mm:.3f} mm."
                        ),
                    )
                )
        slot_ops.append(PlannedSlotOp(s.x1, s.y1, s.x2, s.y2, s.width_mm, tool.tool_id))
        used_tools.add(tool.tool_id)
        passes = max(1, math.ceil(total_depth / tool.pass_depth_mm))
        est_time_s += (math.hypot(s.x2 - s.x1, s.y2 - s.y1) * passes) / (tool.feed_mm_min / 60.0) + 2.0

    small_drills = [cfg.get_tool(TOOL_DRILL_0_4), cfg.get_tool(TOOL_DRILL_0_8)]
    mid_drills = [cfg.get_tool(TOOL_DRILL_1_0), cfg.get_tool(TOOL_DRILL_1_2)]
    mid_groups: dict[int, list[DrillHole]] = {TOOL_DRILL_1_0: [], TOOL_DRILL_1_2: []}

    for h in side.holes:
        if h.diameter_mm < 0.90:
            add_peck(h, min(small_drills, key=lambda d: abs(d.diameter_mm - h.diameter_mm)))
        elif h.diameter_mm >= 1.65:
            add_helical(h, t112)
        else:
            nearest = min(mid_drills, key=lambda d: abs(d.diameter_mm - h.diameter_mm))
            mid_groups[nearest.tool_id].append(h)

    for drill_tid, group in mid_groups.items():
        if not group:
            continue
        if has_122 and len(group) <= cfg.helical_hole_threshold:
            for h in group:
                add_helical(h, t122)
        else:
            drill_tool = cfg.get_tool(drill_tid)
            for h in group:
                add_peck(h, drill_tool)

    return hole_ops, slot_ops, used_tools, est_time_s, warnings


def _order_tool_sequence(used_tools: set[int]) -> list[int]:
    """Order unique tool IDs: V-bit -> 1/32" -> drills (asc) -> 1/16" (pins & cutout last)."""
    priority = (
        TOOL_VBIT_60,
        TOOL_VBIT_90,
        TOOL_ENDMILL_1_32,
        TOOL_DRILL_0_4,
        TOOL_DRILL_0_8,
        TOOL_DRILL_1_0,
        TOOL_DRILL_1_2,
        TOOL_ENDMILL_1_16,
    )
    ordered = [tid for tid in priority if tid in used_tools]
    ordered.extend(tid for tid in sorted(used_tools) if tid not in ordered)
    return ordered


def plan_side(side: SideGeometry, cfg: JobConfig) -> SidePlan:
    """Create the globally tool-change-optimized CAM plan for a single PCB side."""
    rubout_boundary = side.outline.buffer(cfg.rubout_edge_overcut_mm, quad_segs=10)
    rubout_target = rubout_boundary.difference(side.copper) if not side.copper.is_empty else rubout_boundary

    finishing_tid, bridges, base_warnings = _select_finishing_tool(side, rubout_target, cfg)

    t112 = cfg.get_tool(TOOL_ENDMILL_1_16)
    must_have_tools: set[int] = {finishing_tid}
    if side.perform_cutout or side.alignment_pins_to_mill or any(h.diameter_mm >= 1.65 for h in side.holes):
        must_have_tools.add(TOOL_ENDMILL_1_16)
    if any(s.width_mm >= t112.diameter_mm + 0.05 for s in side.slots):
        must_have_tools.add(TOOL_ENDMILL_1_16)
    if any(s.width_mm < t112.diameter_mm + 0.05 for s in side.slots):
        must_have_tools.add(TOOL_ENDMILL_1_32)

    fin_dia = cfg.get_tool(finishing_tid).effective_diameter(cfg.copper_cut_depth_mm)
    rougher_candidates = [
        tid
        for tid in (TOOL_ENDMILL_1_16, TOOL_ENDMILL_1_32)
        if tid != finishing_tid and cfg.get_tool(tid).diameter_mm > fin_dia + 0.05
    ]

    subsets: list[list[int]] = [[]]
    for cand in rougher_candidates:
        subsets.extend([s + [cand] for s in subsets])

    best_score = float("inf")
    best_result = None
    for subset in subsets:
        rubout_tids = sorted(
            set(subset) | {finishing_tid},
            key=lambda t: cfg.get_tool(t).effective_diameter(cfg.copper_cut_depth_mm),
            reverse=True,
        )
        rubout_plans = _compute_rest_plans(rubout_target, rubout_tids, finishing_tid, cfg)
        has_122 = (TOOL_ENDMILL_1_32 in subset) or (TOOL_ENDMILL_1_32 in must_have_tools)
        hole_ops, slot_ops, drill_tids, drill_time_s, drill_warnings = _map_holes_and_slots(side, has_122, cfg)

        all_tools = {rp.tool_id for rp in rubout_plans} | must_have_tools | drill_tids
        score = (
            _estimate_rubout_time_s(rubout_plans, cfg)
            + drill_time_s
            + max(0, len(all_tools) - 1) * cfg.tool_change_penalty_s
        )
        if score < best_score:
            best_score = score
            best_result = (rubout_plans, hole_ops, slot_ops, all_tools, drill_warnings)

    assert best_result is not None
    rubout_plans, hole_ops, slot_ops, all_tools, drill_warnings = best_result

    pin_warnings = [
        CAMWarning(
            severity="error",
            code="PIN_TOO_SMALL",
            side=side.side,
            message=(
                f'Alignment pin diameter ({pin.diameter_mm:.3f} mm) is smaller than '
                f'1/16" endmill ({t112.diameter_mm:.3f} mm).'
            ),
        )
        for pin in side.alignment_pins_to_mill
        if pin.diameter_mm < t112.diameter_mm - 0.01
    ]

    return SidePlan(
        side=side.side,
        geometry=side,
        rubout_target=rubout_target,
        finishing_tool_id=finishing_tid,
        rubout_plans=rubout_plans,
        hole_ops=hole_ops,
        slot_ops=slot_ops,
        alignment_pin_ops=list(side.alignment_pins_to_mill),
        perform_cutout=side.perform_cutout,
        tool_sequence=_order_tool_sequence(all_tools),
        unmillable_bridges=bridges,
        warnings=base_warnings + drill_warnings + pin_warnings,
    )
