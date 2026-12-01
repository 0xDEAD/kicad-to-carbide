"""Toolpath generation: offset pocketing, TSP ordering, helical boring, peck drilling, and tabs."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

import shapely
from shapely.geometry import LineString, Polygon
from shapely.geometry.base import BaseGeometry

from kicad_to_carbide.config import TOOL_ENDMILL_1_16, JobConfig, ToolDef
from kicad_to_carbide.geometry import iter_polygons
from kicad_to_carbide.planner import PlannedSlotOp, SidePlan

OpCategory = Literal["rubout", "contour", "drill", "helical", "slot", "alignment_pin", "cutout"]


@dataclass
class PolylineOp:
    """A 2D or 3D milling polyline executed at one or more Z depths."""

    category: OpCategory
    points: list[tuple[float, float]]
    z_depths: list[float]
    feed_mm_min: float
    plunge_mm_min: float
    closed: bool = False
    tab_spans: list[tuple[float, float]] = field(default_factory=list)
    tab_z_mm: float | None = None


@dataclass
class PeckDrillOp:
    """Manual GRBL-safe peck drilling operation at a single XY point."""

    category: OpCategory
    x: float
    y: float
    z_bottom: float
    peck_depth_mm: float
    plunge_mm_min: float


@dataclass
class HelicalBoreOp:
    """Helical circular bore using GRBL G02/G03 arcs down to z_bottom."""

    category: OpCategory
    x: float
    y: float
    target_diameter_mm: float
    orbit_radius_mm: float
    z_bottom: float
    stepdown_mm: float
    feed_mm_min: float
    plunge_mm_min: float


@dataclass
class TabMarker:
    """Holding tab center position for preview visualization and reporting."""

    x: float
    y: float
    width_mm: float
    height_mm: float


@dataclass
class ToolStage:
    """All machining operations performed under a single tool load."""

    tool: ToolDef
    polylines: list[PolylineOp] = field(default_factory=list)
    peck_drills: list[PeckDrillOp] = field(default_factory=list)
    helical_bores: list[HelicalBoreOp] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not (self.polylines or self.peck_drills or self.helical_bores)


@dataclass
class SideToolpaths:
    """Generated toolpaths for one side of a PCB, grouped by tool load."""

    plan: SidePlan
    stages: list[ToolStage]
    tab_markers: list[TabMarker] = field(default_factory=list)


def _z_step_list(z_bottom: float, pass_depth: float) -> list[float]:
    depth = abs(z_bottom)
    if depth <= 1e-6:
        return []
    n = max(1, int(math.ceil(depth / max(0.01, abs(pass_depth)) - 1e-6)))
    return [-depth * (i / n) for i in range(1, n + 1)]


def _extract_rings(geom: BaseGeometry, simplify_tol: float = 0.005) -> list[list[tuple[float, float]]]:
    """Extract closed polygon rings (exteriors + interiors) from any Shapely geometry."""
    rings: list[list[tuple[float, float]]] = []
    for p in iter_polygons(geom):
        sp = p.simplify(simplify_tol, preserve_topology=True)
        poly = sp if isinstance(sp, Polygon) and not sp.is_empty else p
        for ring in (poly.exterior, *poly.interiors):
            pts = [(float(x), float(y)) for x, y in ring.coords]
            if len(pts) >= 4:
                rings.append(pts)
    return rings


def _extract_lines(geom: BaseGeometry, simplify_tol: float = 0.005) -> list[list[tuple[float, float]]]:
    """Extract polyline coordinate lists from LineString / MultiLineString / GeometryCollection."""
    if geom.is_empty:
        return []
    out: list[list[tuple[float, float]]] = []
    stack = [geom]
    while stack:
        cur = stack.pop()
        if cur.is_empty:
            continue
        if isinstance(cur, LineString):
            pts = [(float(x), float(y)) for x, y in cur.simplify(simplify_tol, preserve_topology=False).coords]
            if len(pts) >= 2:
                out.append(pts)
        else:
            parts = shapely.get_parts(cur)
            if len(parts) > 1 or (len(parts) == 1 and parts[0] is not cur):
                stack.extend(reversed(parts))
    return out


def _rotate_closed_ring(
    ring: list[tuple[float, float]], target_xy: tuple[float, float]
) -> list[tuple[float, float]]:
    if len(ring) < 4:
        return ring
    open_pts = ring[:-1]
    tx, ty = target_xy
    best_i = min(range(len(open_pts)), key=lambda i: (open_pts[i][0] - tx) ** 2 + (open_pts[i][1] - ty) ** 2)
    rotated = open_pts[best_i:] + open_pts[:best_i]
    rotated.append(rotated[0])
    return rotated


def _order_polylines_tsp(
    paths: list[tuple[list[tuple[float, float]], bool]],
    start_xy: tuple[float, float] = (0.0, 0.0),
) -> list[tuple[list[tuple[float, float]], bool]]:
    """Greedy nearest-neighbor ordering of polylines (reversing open paths or rotating closed loops)."""
    remaining = list(paths)
    ordered: list[tuple[list[tuple[float, float]], bool]] = []
    cur_x, cur_y = start_xy

    while remaining:
        best_i, best_d2, best_rev = 0, float("inf"), False
        for i, (pts, closed) in enumerate(remaining):
            if closed:
                stride = max(1, len(pts) // 24)
                d2 = min((pts[k][0] - cur_x) ** 2 + (pts[k][1] - cur_y) ** 2 for k in range(0, len(pts), stride))
                if d2 < best_d2:
                    best_i, best_d2, best_rev = i, d2, False
            else:
                d2_start = (pts[0][0] - cur_x) ** 2 + (pts[0][1] - cur_y) ** 2
                d2_end = (pts[-1][0] - cur_x) ** 2 + (pts[-1][1] - cur_y) ** 2
                if d2_start < best_d2:
                    best_i, best_d2, best_rev = i, d2_start, False
                if d2_end < best_d2:
                    best_i, best_d2, best_rev = i, d2_end, True

        pts, closed = remaining.pop(best_i)
        if closed:
            pts = _rotate_closed_ring(pts, (cur_x, cur_y))
        elif best_rev:
            pts = list(reversed(pts))
        ordered.append((pts, closed))
        cur_x, cur_y = pts[-1]

    return ordered


def _order_points_tsp(items: list, xy_fn, start_xy: tuple[float, float] = (0.0, 0.0)) -> list:
    remaining = list(items)
    ordered = []
    cur_x, cur_y = start_xy
    while remaining:
        best_i = min(
            range(len(remaining)),
            key=lambda i: (xy_fn(remaining[i])[0] - cur_x) ** 2 + (xy_fn(remaining[i])[1] - cur_y) ** 2,
        )
        item = remaining.pop(best_i)
        ordered.append(item)
        cur_x, cur_y = xy_fn(item)
    return ordered


def _generate_rubout_polylines(
    center_zone: BaseGeometry,
    safe_centers: BaseGeometry,
    copper: BaseGeometry,
    tool: ToolDef,
    is_finishing: bool,
    cfg: JobConfig,
) -> list[PolylineOp]:
    """Generate concentric inward-offset pocket polylines plus finishing trace contour pass."""
    z_depths = _z_step_list(-cfg.copper_cut_depth_mm, tool.pass_depth_mm)
    stepover = tool.stepover_mm(cfg.copper_cut_depth_mm)
    r = tool.effective_diameter(cfg.copper_cut_depth_mm) / 2.0

    raw_paths: list[tuple[list[tuple[float, float]], bool]] = []
    cur = center_zone
    for _ in range(500):
        rings = _extract_rings(cur)
        if not rings:
            break
        raw_paths.extend((ring, True) for ring in rings)
        cur = cur.buffer(-stepover, quad_segs=8)
        if cur.is_empty:
            break

    ops = [
        PolylineOp("rubout", pts, z_depths, tool.feed_mm_min, tool.plunge_mm_min, closed)
        for pts, closed in _order_polylines_tsp(raw_paths)
    ]

    if is_finishing and not copper.is_empty and not safe_centers.is_empty:
        contour_geom = safe_centers.boundary.intersection(copper.buffer(r + 0.04, quad_segs=12))
        c_raw = [
            (pts, math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-4)
            for pts in _extract_lines(contour_geom, simplify_tol=0.004)
            if LineString(pts).length > 0.05
        ]
        start_xy = ops[-1].points[-1] if ops else (0.0, 0.0)
        ops.extend(
            PolylineOp("contour", pts, z_depths, tool.feed_mm_min, tool.plunge_mm_min, closed)
            for pts, closed in _order_polylines_tsp(c_raw, start_xy=start_xy)
        )

    return ops


def _generate_slot_polylines(slots: list[PlannedSlotOp], tool: ToolDef, cfg: JobConfig) -> list[PolylineOp]:
    """Generate milling polylines for routed slots."""
    z_depths = _z_step_list(-(cfg.board_thickness_mm + cfg.drill_overcut_mm), tool.pass_depth_mm)
    ops: list[PolylineOp] = []
    for s in _order_points_tsp(slots, lambda s: ((s.x1 + s.x2) / 2.0, (s.y1 + s.y2) / 2.0)):
        if s.width_mm <= tool.diameter_mm + 0.04:
            ops.append(PolylineOp("slot", [(s.x1, s.y1), (s.x2, s.y2)], z_depths, tool.feed_mm_min, tool.plunge_mm_min, False))
        else:
            stadium = LineString([(s.x1, s.y1), (s.x2, s.y2)]).buffer((s.width_mm - tool.diameter_mm) / 2.0, quad_segs=12)
            ops.extend(
                PolylineOp("slot", ring, z_depths, tool.feed_mm_min, tool.plunge_mm_min, True)
                for ring in _extract_rings(stadium)
            )
    return ops


def _compute_holding_tabs(
    ring: list[tuple[float, float]],
    tool_diameter_mm: float,
    cfg: JobConfig,
) -> tuple[list[tuple[float, float]], list[TabMarker]]:
    """Place holding tabs evenly along the exterior cutout perimeter."""
    if not cfg.tabs.enabled or cfg.tabs.count <= 0:
        return [], []

    ls = LineString(ring)
    total_len = ls.length
    half_span = (cfg.tabs.width_mm + tool_diameter_mm) / 2.0
    if total_len < 4.0 * cfg.tabs.width_mm or cfg.tabs.count * 2.0 * half_span >= total_len * 0.7:
        return [], []

    spans: list[tuple[float, float]] = []
    markers: list[TabMarker] = []
    step = total_len / cfg.tabs.count
    for k in range(cfg.tabs.count):
        center_s = (step / 2.0 + k * step) % total_len
        s0, s1 = center_s - half_span, center_s + half_span
        if s0 < 0.0:
            center_s += -s0 + 0.1
            s0, s1 = center_s - half_span, center_s + half_span
        elif s1 > total_len:
            center_s -= (s1 - total_len) + 0.1
            s0, s1 = center_s - half_span, center_s + half_span
        spans.append((s0, s1))
        pt = ls.interpolate(center_s)
        markers.append(TabMarker(float(pt.x), float(pt.y), cfg.tabs.width_mm, cfg.tabs.height_mm))

    spans.sort(key=lambda t: t[0])
    return spans, markers


def _generate_cutout_polylines(
    plan: SidePlan, tool: ToolDef, cfg: JobConfig
) -> tuple[list[PolylineOp], list[TabMarker]]:
    """Generate Edge.Cuts interior cutouts first, then exterior perimeter cutout (with optional tabs)."""
    r = tool.diameter_mm / 2.0
    z_depths = _z_step_list(-(cfg.board_thickness_mm + cfg.cutout_overcut_mm), tool.pass_depth_mm)
    ops: list[PolylineOp] = []
    tab_markers: list[TabMarker] = []

    for cutout in plan.geometry.cutouts:
        for ring in _extract_rings(cutout.buffer(-r, quad_segs=12), simplify_tol=0.004):
            ops.append(PolylineOp("cutout", ring, z_depths, tool.feed_mm_min, tool.plunge_mm_min, True))

    ext_rings = _extract_rings(plan.geometry.outline.buffer(r, join_style="round", quad_segs=12), simplify_tol=0.004)
    if ext_rings:
        ext_ring = max(ext_rings, key=lambda pts: LineString(pts).length)
        tab_spans, tab_markers = _compute_holding_tabs(ext_ring, tool.diameter_mm, cfg)
        tab_z = -(cfg.board_thickness_mm - cfg.tabs.height_mm) if tab_spans else None
        ops.append(
            PolylineOp("cutout", ext_ring, z_depths, tool.feed_mm_min, tool.plunge_mm_min, True, tab_spans, tab_z)
        )

    return ops, tab_markers


def _add_bore_or_peck(
    stage: ToolStage,
    category: OpCategory,
    x: float,
    y: float,
    target_diameter_mm: float,
    z_bottom: float,
    tool: ToolDef,
) -> None:
    """Append a helical bore (or peck plunge if hole matches tool diameter closely)."""
    orbit_r = max(0.0, (target_diameter_mm - tool.diameter_mm) / 2.0)
    if orbit_r <= 0.02:
        stage.peck_drills.append(PeckDrillOp(category, x, y, z_bottom, tool.pass_depth_mm, tool.plunge_mm_min))
    else:
        stage.helical_bores.append(
            HelicalBoreOp(
                category, x, y, target_diameter_mm, orbit_r, z_bottom, tool.pass_depth_mm, tool.feed_mm_min, tool.plunge_mm_min
            )
        )


def generate_side_toolpaths(plan: SidePlan, cfg: JobConfig) -> SideToolpaths:
    """Build ordered ToolStages for a single PCB side according to plan.tool_sequence."""
    rubout_by_tid = {rp.tool_id: rp for rp in plan.rubout_plans}
    stages: list[ToolStage] = []
    tab_markers: list[TabMarker] = []

    drill_z_bottom = -(cfg.board_thickness_mm + cfg.drill_overcut_mm)
    pin_z_bottom = -(cfg.board_thickness_mm + cfg.alignment.pin_spoilboard_depth_mm)

    for tid in plan.tool_sequence:
        tool = cfg.get_tool(tid)
        stage = ToolStage(tool=tool)

        if tid in rubout_by_tid:
            rp = rubout_by_tid[tid]
            stage.polylines.extend(
                _generate_rubout_polylines(
                    rp.center_zone, rp.safe_centers, plan.geometry.copper, tool, rp.is_finishing, cfg
                )
            )

        pecks = [h for h in plan.hole_ops if h.tool_id == tid and h.method == "peck_drill"]
        for h in _order_points_tsp(pecks, lambda p: (p.x, p.y)):
            stage.peck_drills.append(
                PeckDrillOp("drill", h.x, h.y, drill_z_bottom, tool.peck_depth_mm or tool.pass_depth_mm, tool.plunge_mm_min)
            )

        helicals = [h for h in plan.hole_ops if h.tool_id == tid and h.method == "helical_bore"]
        for h in _order_points_tsp(helicals, lambda p: (p.x, p.y)):
            _add_bore_or_peck(stage, "helical", h.x, h.y, h.actual_diameter_mm, drill_z_bottom, tool)

        slots = [s for s in plan.slot_ops if s.tool_id == tid]
        if slots:
            stage.polylines.extend(_generate_slot_polylines(slots, tool, cfg))

        if tid == TOOL_ENDMILL_1_16:
            for pin in plan.alignment_pin_ops:
                _add_bore_or_peck(stage, "alignment_pin", pin.x, pin.y, pin.diameter_mm, pin_z_bottom, tool)
            if plan.perform_cutout:
                cut_ops, markers = _generate_cutout_polylines(plan, tool, cfg)
                stage.polylines.extend(cut_ops)
                tab_markers.extend(markers)

        if not stage.is_empty:
            stages.append(stage)

    return SideToolpaths(plan=plan, stages=stages, tab_markers=tab_markers)
