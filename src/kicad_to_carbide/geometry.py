"""Board geometry normalization, 2-sided mirroring, alignment pins, and shared Shapely helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import shapely
from shapely import affinity
from shapely.geometry import Polygon
from shapely.geometry.base import BaseGeometry

from kicad_to_carbide.config import TOOL_ENDMILL_1_16, AlignmentConfig, JobConfig
from kicad_to_carbide.excellon import DrillData, DrillHole, DrillSlot
from kicad_to_carbide.gerber import EdgeCutsResult

SideName = Literal["top", "bottom"]


def iter_polygons(geom: BaseGeometry, min_area: float = 1e-6) -> list[Polygon]:
    """Flatten any Shapely geometry into non-empty Polygon parts above min_area."""
    if geom.is_empty:
        return []
    out: list[Polygon] = []
    stack = [geom]
    while stack:
        cur = stack.pop()
        if cur.is_empty:
            continue
        if isinstance(cur, Polygon):
            if cur.area > min_area:
                out.append(cur)
        else:
            parts = shapely.get_parts(cur)
            if len(parts) > 1 or (len(parts) == 1 and parts[0] is not cur):
                stack.extend(reversed(parts))
    return out


@dataclass(frozen=True)
class AlignmentPin:
    """An alignment dowel pin hole location in machine work coordinates (mm)."""

    x: float
    y: float
    diameter_mm: float


@dataclass
class SideGeometry:
    """All geometry for milling a single side of a PCB, in machine work coordinates (mm)."""

    side: SideName
    mirrored: bool
    outline: Polygon
    cutouts: list[Polygon]
    copper: BaseGeometry
    holes: list[DrillHole] = field(default_factory=list)
    slots: list[DrillSlot] = field(default_factory=list)
    alignment_pins_to_mill: list[AlignmentPin] = field(default_factory=list)
    alignment_pins_reference: list[AlignmentPin] = field(default_factory=list)
    perform_cutout: bool = True
    flip_axis: Literal["x", "y"] | None = None
    flip_axis_pos_mm: float | None = None


@dataclass
class BoardJob:
    """Normalized board job consisting of 1 or 2 sides."""

    is_two_sided: bool
    width_mm: float
    height_mm: float
    board_bounds: tuple[float, float, float, float]  # (minx, miny, maxx, maxy)
    stock_bounds: tuple[float, float, float, float]  # includes alignment pins + margin
    sides: list[SideGeometry]


def _translate_geom(geom: BaseGeometry, dx: float, dy: float) -> BaseGeometry:
    return geom if geom.is_empty else affinity.translate(geom, xoff=dx, yoff=dy)


def _mirror_geom(geom: BaseGeometry, axis: Literal["x", "y"], axis_pos: float) -> BaseGeometry:
    if geom.is_empty:
        return geom
    if axis == "x":
        return affinity.scale(geom, xfact=-1.0, yfact=1.0, origin=(axis_pos, 0.0))
    return affinity.scale(geom, xfact=1.0, yfact=-1.0, origin=(0.0, axis_pos))


def _mirror_point(x: float, y: float, axis: Literal["x", "y"], axis_pos: float) -> tuple[float, float]:
    return (2.0 * axis_pos - x, y) if axis == "x" else (x, 2.0 * axis_pos - y)


def _compute_alignment_pins(
    bounds: tuple[float, float, float, float],
    align: AlignmentConfig,
) -> tuple[list[AlignmentPin], float]:
    """Compute symmetric alignment pins outside the board outline and the flip axis coordinate."""
    minx, miny, maxx, maxy = bounds
    is_x = align.flip_axis == "x"
    lo, hi = (minx, maxx) if is_x else (miny, maxy)
    other_lo, other_hi = (miny, maxy) if is_x else (minx, maxx)

    axis_pos = align.flip_axis_pos_mm if align.flip_axis_pos_mm is not None else (lo + hi) / 2.0
    if align.mode != "pins":
        return [], axis_pos

    cross_pos = other_lo + (other_hi - other_lo) * align.pin_y_fraction
    half_span = max(abs(axis_pos - lo), abs(hi - axis_pos)) + align.pin_margin_mm
    coords = (
        [(axis_pos - half_span, cross_pos), (axis_pos + half_span, cross_pos)]
        if is_x
        else [(cross_pos, axis_pos - half_span), (cross_pos, axis_pos + half_span)]
    )
    return [AlignmentPin(x=px, y=py, diameter_mm=align.pin_diameter_mm) for px, py in coords], axis_pos


def _build_mirrored_bottom_side(
    outline: Polygon,
    cutouts: list[Polygon],
    back_copper: BaseGeometry,
    holes: list[DrillHole],
    slots: list[DrillSlot],
    pins_ref: list[AlignmentPin],
    flip_axis: Literal["x", "y"],
    axis_pos: float,
) -> SideGeometry:
    """Mirror back-side outline, cutouts, copper, and optional holes/slots across flip_axis."""
    m_outline = _mirror_geom(outline, flip_axis, axis_pos)
    assert isinstance(m_outline, Polygon)
    m_cutouts = [c for c in (_mirror_geom(p, flip_axis, axis_pos) for p in cutouts) if isinstance(c, Polygon)]
    m_holes = [
        DrillHole(*_mirror_point(h.x, h.y, flip_axis, axis_pos), diameter_mm=h.diameter_mm, plated=h.plated)
        for h in holes
    ]
    m_slots = [
        DrillSlot(
            *_mirror_point(s.x1, s.y1, flip_axis, axis_pos),
            *_mirror_point(s.x2, s.y2, flip_axis, axis_pos),
            width_mm=s.width_mm,
            plated=s.plated,
        )
        for s in slots
    ]
    return SideGeometry(
        side="bottom",
        mirrored=True,
        outline=m_outline,
        cutouts=m_cutouts,
        copper=_mirror_geom(back_copper, flip_axis, axis_pos),
        holes=m_holes,
        slots=m_slots,
        alignment_pins_to_mill=[],
        alignment_pins_reference=pins_ref,
        perform_cutout=True,
        flip_axis=flip_axis,
        flip_axis_pos_mm=axis_pos,
    )


def prepare_board_job(
    edge_cuts: EdgeCutsResult,
    front_copper: BaseGeometry | None,
    back_copper: BaseGeometry | None,
    drills: DrillData,
    cfg: JobConfig,
) -> BoardJob:
    """Normalize coordinates, mirror back side, and attach alignment pins for 1- or 2-sided boards."""
    if front_copper is None and back_copper is None:
        raise ValueError("At least one copper layer (--front or --back) must be provided.")

    raw_minx, raw_miny, raw_maxx, raw_maxy = edge_cuts.exterior.bounds
    width, height = raw_maxx - raw_minx, raw_maxy - raw_miny
    dx = -(raw_minx + raw_maxx) / 2.0 if cfg.origin == "center" else -raw_minx
    dy = -(raw_miny + raw_maxy) / 2.0 if cfg.origin == "center" else -raw_miny

    outline = _translate_geom(edge_cuts.exterior, dx, dy)
    assert isinstance(outline, Polygon)
    cutouts = [c for c in (_translate_geom(p, dx, dy) for p in edge_cuts.cutouts) if isinstance(c, Polygon)]

    clip_region = outline.buffer(cfg.rubout_edge_overcut_mm + 1.0)
    norm_front = _translate_geom(front_copper, dx, dy).intersection(clip_region) if front_copper is not None else None
    norm_back = _translate_geom(back_copper, dx, dy).intersection(clip_region) if back_copper is not None else None

    norm_holes = [DrillHole(h.x + dx, h.y + dy, h.diameter_mm, h.plated) for h in drills.holes]
    norm_slots = [DrillSlot(s.x1 + dx, s.y1 + dy, s.x2 + dx, s.y2 + dy, s.width_mm, s.plated) for s in drills.slots]

    board_bounds = outline.bounds
    is_two_sided = norm_front is not None and norm_back is not None
    sides: list[SideGeometry] = []
    pins: list[AlignmentPin] = []

    if is_two_sided:
        assert norm_front is not None and norm_back is not None
        pins, axis_pos = _compute_alignment_pins(board_bounds, cfg.alignment)
        flip_axis = cfg.alignment.flip_axis
        sides.append(
            SideGeometry(
                side="top",
                mirrored=False,
                outline=outline,
                cutouts=cutouts,
                copper=norm_front,
                holes=norm_holes,
                slots=norm_slots,
                alignment_pins_to_mill=pins,
                alignment_pins_reference=pins,
                perform_cutout=False,
                flip_axis=flip_axis,
                flip_axis_pos_mm=axis_pos,
            )
        )
        sides.append(
            _build_mirrored_bottom_side(outline, cutouts, norm_back, [], [], pins, flip_axis, axis_pos)
        )
    elif norm_front is not None:
        sides.append(
            SideGeometry(
                side="top",
                mirrored=False,
                outline=outline,
                cutouts=cutouts,
                copper=norm_front,
                holes=norm_holes,
                slots=norm_slots,
                perform_cutout=True,
            )
        )
    else:
        assert norm_back is not None
        flip_axis = cfg.alignment.flip_axis
        _, axis_pos = _compute_alignment_pins(board_bounds, cfg.alignment)
        sides.append(
            _build_mirrored_bottom_side(
                outline, cutouts, norm_back, norm_holes, norm_slots, [], flip_axis, axis_pos
            )
        )

    s_minx, s_miny, s_maxx, s_maxy = board_bounds
    cutout_pad = cfg.get_tool(TOOL_ENDMILL_1_16).diameter_mm / 2.0 + 1.0
    s_minx -= cutout_pad
    s_miny -= cutout_pad
    s_maxx += cutout_pad
    s_maxy += cutout_pad
    for pin in pins:
        r = pin.diameter_mm / 2.0 + 3.0
        s_minx, s_miny = min(s_minx, pin.x - r), min(s_miny, pin.y - r)
        s_maxx, s_maxy = max(s_maxx, pin.x + r), max(s_maxy, pin.y + r)

    return BoardJob(
        is_two_sided=is_two_sided,
        width_mm=width,
        height_mm=height,
        board_bounds=board_bounds,
        stock_bounds=(s_minx, s_miny, s_maxx, s_maxy),
        sides=sides,
    )
