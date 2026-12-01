"""Pure-Python RS-274X Gerber parser tailored for KiCad copper and Edge.Cuts layers."""

from __future__ import annotations

import ast
import math
import operator
import re
from dataclasses import dataclass
from pathlib import Path

from shapely import affinity
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box
from shapely.geometry.base import BaseGeometry
from shapely.ops import linemerge, polygonize, unary_union
from shapely.validation import make_valid

from kicad_to_carbide.excellon import parse_fixed_coord

ARC_CHORD_MM = 0.05
ARC_MIN_SEGMENTS = 8
CIRCLE_QUAD_SEGS = 12


@dataclass
class Aperture:
    """Compiled aperture shape centered at (0, 0) in mm."""

    kind: str  # "C", "R", "O", "P", "MACRO"
    geometry: BaseGeometry
    diameter_mm: float = 0.0


@dataclass
class EdgeCutsResult:
    """Parsed Edge.Cuts geometry: outer board boundary and any interior cutouts."""

    exterior: Polygon
    cutouts: list[Polygon]


# ---------------------------------------------------------------------------
# Aperture Macro Expression Evaluator (stdlib AST, numeric arithmetic only)
# ---------------------------------------------------------------------------

_MACRO_VAR_RE = re.compile(r"\$(\d+)")
_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: lambda a, b: a / b if b != 0 else 0.0,
}


def _eval_ast(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval_ast(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        val = _eval_ast(node.operand)
        return val if isinstance(node.op, ast.UAdd) else -val
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        return _BIN_OPS[type(node.op)](_eval_ast(node.left), _eval_ast(node.right))
    raise ValueError(f"Unsupported macro expression node: {type(node).__name__}")


def _eval_macro_expr(expr: str, params: dict[int, float]) -> float:
    """Safely evaluate a Gerber aperture macro arithmetic expression using stdlib ast."""
    subst = _MACRO_VAR_RE.sub(lambda m: f"({params.get(int(m.group(1)), 0.0)!r})", expr.strip())
    subst = subst.replace("x", "*").replace("X", "*")
    if not subst:
        return 0.0
    return _eval_ast(ast.parse(subst, mode="eval"))


def _regular_polygon(cx: float, cy: float, radius: float, n_verts: int) -> Polygon:
    pts = [
        (cx + radius * math.cos(2.0 * math.pi * i / n_verts), cy + radius * math.sin(2.0 * math.pi * i / n_verts))
        for i in range(max(3, n_verts))
    ]
    return Polygon(pts)


def _instantiate_macro(
    macro_blocks: list[str], param_values: list[float], unit_scale: float
) -> BaseGeometry:
    """Instantiate a Gerber aperture macro into a Shapely geometry in mm."""
    params: dict[int, float] = {i + 1: v for i, v in enumerate(param_values)}
    geom: BaseGeometry = Polygon()

    for raw in macro_blocks:
        block = raw.strip()
        if not block or block.startswith("0"):
            continue
        if block.startswith("$") and "=" in block:
            lhs, rhs = block.split("=", 1)
            params[int(lhs.strip()[1:])] = _eval_macro_expr(rhs, params)
            continue

        parts = [p.strip() for p in block.split(",")]
        try:
            prim = int(float(_eval_macro_expr(parts[0], params)))
        except ValueError:
            continue
        vals = [_eval_macro_expr(p, params) for p in parts[1:]]

        shape: BaseGeometry | None = None
        exposure = 1
        rot = 0.0
        s = unit_scale

        if prim == 1 and len(vals) >= 4:
            exposure, dia, cx, cy = int(round(vals[0])), vals[1] * s, vals[2] * s, vals[3] * s
            rot = vals[4] if len(vals) >= 5 else 0.0
            if dia > 0:
                shape = Point(cx, cy).buffer(dia / 2.0, quad_segs=CIRCLE_QUAD_SEGS)

        elif prim == 4 and len(vals) >= 8:
            exposure, n_verts = int(round(vals[0])), int(round(vals[1]))
            coord_count = (n_verts + 1) * 2
            if len(vals) >= 2 + coord_count:
                pts = [(vals[2 + 2 * i] * s, vals[3 + 2 * i] * s) for i in range(n_verts + 1)]
                rot = vals[2 + coord_count] if len(vals) > 2 + coord_count else 0.0
                if len(pts) >= 3:
                    poly = Polygon(pts)
                    shape = poly if poly.is_valid else make_valid(poly)

        elif prim == 5 and len(vals) >= 6:
            exposure, n_verts, cx, cy, r, rot = (
                int(round(vals[0])),
                int(round(vals[1])),
                vals[2] * s,
                vals[3] * s,
                vals[4] * s / 2.0,
                vals[5],
            )
            if r > 0:
                shape = _regular_polygon(cx, cy, r, n_verts)

        elif prim == 20 and len(vals) >= 7:
            exposure, w = int(round(vals[0])), vals[1] * s
            x1, y1, x2, y2, rot = vals[2] * s, vals[3] * s, vals[4] * s, vals[5] * s, vals[6]
            if w > 0:
                shape = LineString([(x1, y1), (x2, y2)]).buffer(w / 2.0, cap_style="flat")

        elif prim == 21 and len(vals) >= 6:
            exposure, w, h, cx, cy, rot = (
                int(round(vals[0])),
                vals[1] * s,
                vals[2] * s,
                vals[3] * s,
                vals[4] * s,
                vals[5],
            )
            if w > 0 and h > 0:
                shape = box(cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)

        elif prim == 22 and len(vals) >= 6:
            exposure, w, h, xll, yll, rot = (
                int(round(vals[0])),
                vals[1] * s,
                vals[2] * s,
                vals[3] * s,
                vals[4] * s,
                vals[5],
            )
            if w > 0 and h > 0:
                shape = box(xll, yll, xll + w, yll + h)

        if shape is not None and not shape.is_empty:
            if rot != 0.0:
                shape = affinity.rotate(shape, rot, origin=(0.0, 0.0))
            if exposure == 1:
                geom = shape if geom.is_empty else geom.union(shape)
            else:
                geom = geom.difference(shape)

    return geom


# ---------------------------------------------------------------------------
# Standard Aperture Builders & Arc Discretization
# ---------------------------------------------------------------------------


def _build_standard_aperture(ap_type: str, params: list[float], unit_scale: float) -> Aperture:
    """Build a standard Gerber aperture (C, R, O, P)."""
    p = [v * unit_scale for v in params]
    hole_dia = 0.0
    geom: BaseGeometry = Polygon()
    dia = 0.0

    if ap_type == "C":
        dia = p[0] if p else 0.0
        hole_dia = p[1] if len(p) >= 2 else 0.0
        geom = Point(0.0, 0.0).buffer(dia / 2.0, quad_segs=CIRCLE_QUAD_SEGS) if dia > 0 else Point(0, 0)

    elif ap_type == "R":
        w, h = p[0], (p[1] if len(p) >= 2 else p[0])
        hole_dia = p[2] if len(p) >= 3 else 0.0
        geom = box(-w / 2.0, -h / 2.0, w / 2.0, h / 2.0)
        dia = max(w, h)

    elif ap_type == "O":
        w, h = p[0], (p[1] if len(p) >= 2 else p[0])
        hole_dia = p[2] if len(p) >= 3 else 0.0
        if w >= h:
            span = (w - h) / 2.0
            geom = LineString([(-span, 0.0), (span, 0.0)]).buffer(h / 2.0, quad_segs=CIRCLE_QUAD_SEGS)
        else:
            span = (h - w) / 2.0
            geom = LineString([(0.0, -span), (0.0, span)]).buffer(w / 2.0, quad_segs=CIRCLE_QUAD_SEGS)
        dia = max(w, h)

    elif ap_type == "P":
        dia = p[0]
        n_verts = int(round(params[1])) if len(params) >= 2 else 4
        rot_deg = params[2] if len(params) >= 3 else 0.0
        hole_dia = p[3] if len(p) >= 4 else 0.0
        geom = _regular_polygon(0.0, 0.0, dia / 2.0, n_verts)
        if rot_deg != 0.0:
            geom = affinity.rotate(geom, rot_deg, origin=(0.0, 0.0))

    if hole_dia > 0 and not geom.is_empty:
        geom = geom.difference(Point(0.0, 0.0).buffer(hole_dia / 2.0, quad_segs=CIRCLE_QUAD_SEGS))

    return Aperture(kind=ap_type, geometry=geom, diameter_mm=dia)


def _discretize_arc(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    i_off: float,
    j_off: float,
    clockwise: bool,
    multi_quadrant: bool,
) -> list[tuple[float, float]]:
    """Discretize a Gerber G02/G03 circular arc into XY polyline points."""
    if multi_quadrant:
        cx, cy = x0 + i_off, y0 + j_off
        r0 = math.hypot(x0 - cx, y0 - cy)
        if r0 < 1e-9:
            return [(x0, y0), (x1, y1)]
        a0, a1 = math.atan2(y0 - cy, x0 - cx), math.atan2(y1 - cy, x1 - cx)
        if math.hypot(x1 - x0, y1 - y0) < 1e-6:
            sweep = -2.0 * math.pi if clockwise else 2.0 * math.pi
        else:
            sweep = a1 - a0
            if clockwise:
                while sweep >= 0:
                    sweep -= 2.0 * math.pi
            else:
                while sweep <= 0:
                    sweep += 2.0 * math.pi
    else:
        best = None
        for sx in (1.0, -1.0):
            for sy in (1.0, -1.0):
                tcx, tcy = x0 + sx * abs(i_off), y0 + sy * abs(j_off)
                r0, r1 = math.hypot(x0 - tcx, y0 - tcy), math.hypot(x1 - tcx, y1 - tcy)
                if r0 < 1e-9:
                    continue
                a0, a1 = math.atan2(y0 - tcy, x0 - tcx), math.atan2(y1 - tcy, x1 - tcx)
                sw = a1 - a0
                if clockwise:
                    while sw > 1e-9:
                        sw -= 2.0 * math.pi
                    if sw < -(math.pi / 2.0 + 1e-3):
                        continue
                else:
                    while sw < -1e-9:
                        sw += 2.0 * math.pi
                    if sw > (math.pi / 2.0 + 1e-3):
                        continue
                err = abs(r0 - r1)
                if best is None or err < best[0]:
                    best = (err, tcx, tcy, r0, a0, sw)
        if best is None:
            return [(x0, y0), (x1, y1)]
        _, cx, cy, r0, a0, sweep = best

    n_segs = max(ARC_MIN_SEGMENTS, int(math.ceil(abs(sweep) * r0 / ARC_CHORD_MM)))
    pts = [(x0, y0)]
    for k in range(1, n_segs):
        ang = a0 + sweep * (k / n_segs)
        pts.append((cx + r0 * math.cos(ang), cy + r0 * math.sin(ang)))
    pts.append((x1, y1))
    return pts


def _stroke_aperture(aperture: Aperture, pts: list[tuple[float, float]]) -> BaseGeometry:
    """Sweep an aperture along a polyline."""
    if len(pts) < 2:
        return affinity.translate(aperture.geometry, xoff=pts[0][0], yoff=pts[0][1])
    if aperture.kind == "C":
        if aperture.diameter_mm <= 0:
            return Polygon()
        return LineString(pts).buffer(
            aperture.diameter_mm / 2.0, cap_style="round", join_style="round", quad_segs=CIRCLE_QUAD_SEGS
        )
    pieces = [
        affinity.translate(aperture.geometry, xoff=p0[0], yoff=p0[1])
        .union(affinity.translate(aperture.geometry, xoff=p1[0], yoff=p1[1]))
        .convex_hull
        for p0, p1 in zip(pts[:-1], pts[1:])
    ]
    return unary_union(pieces) if pieces else Polygon()


# ---------------------------------------------------------------------------
# Gerber Stream Parser
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"%([^%]*)%|([^*%]+)\*")
_FS_RE = re.compile(r"FS([LT])([AI])X(\d)(\d)Y(\d)(\d)")
_ADD_RE = re.compile(r"ADD(\d+)([A-Za-z_.$][A-Za-z0-9_.$]*)(?:,(.*))?")
_COORD_RE = re.compile(r"([XYIJGD])([+-]?\d+(?:\.\d+)?)")


def _parse_gerber_core(
    text: str,
    collect_centerlines: bool = False,
) -> tuple[BaseGeometry, list[LineString]]:
    """Parse a Gerber file into copper geometry and/or stroke centerlines."""
    zero_mode = "L"
    incremental = False
    x_int, x_dec, y_int, y_dec = 4, 6, 4, 6
    unit_scale = 1.0

    macros: dict[str, list[str]] = {}
    apertures: dict[int, Aperture] = {}
    current_ap: Aperture | None = None

    interp_mode = 1  # 1=linear, 2=CW, 3=CCW
    multi_quadrant = True
    in_region = False
    polarity_dark = True
    last_d_op = 1

    cur_x = cur_y = 0.0
    region_contours: list[list[tuple[float, float]]] = []
    current_contour: list[tuple[float, float]] = []
    batches: list[tuple[bool, list[BaseGeometry]]] = []
    centerlines: list[LineString] = []

    def add_geom(g: BaseGeometry) -> None:
        if g.is_empty:
            return
        if not batches or batches[-1][0] != polarity_dark:
            batches.append((polarity_dark, [g]))
        else:
            batches[-1][1].append(g)

    def flush_region() -> None:
        nonlocal region_contours, current_contour
        if len(current_contour) >= 3:
            region_contours.append(current_contour)
        current_contour = []
        for pts in region_contours:
            if len(pts) < 3:
                continue
            ring = pts if pts[0] == pts[-1] else pts + [pts[0]]
            poly = Polygon(ring)
            if not poly.is_valid:
                poly = make_valid(poly)
            if not poly.is_empty:
                add_geom(poly)
        region_contours = []

    for m in _TOKEN_RE.finditer(text):
        ext_raw, cmd_raw = m.group(1), m.group(2)

        if ext_raw is not None:
            ext_blocks = [b.strip() for b in ext_raw.replace("\r", "").replace("\n", "").split("*") if b.strip()]
            if not ext_blocks:
                continue
            head = ext_blocks[0]

            if head.startswith("FS"):
                fm = _FS_RE.match(head)
                if fm:
                    zero_mode = fm.group(1)
                    incremental = fm.group(2) == "I"
                    x_int, x_dec = int(fm.group(3)), int(fm.group(4))
                    y_int, y_dec = int(fm.group(5)), int(fm.group(6))
            elif head.startswith("MO"):
                unit_scale = 25.4 if "IN" in head else 1.0
            elif head.startswith("LP"):
                polarity_dark = head[2:3] != "C"
            elif head.startswith("AM"):
                macros[head[2:].strip()] = ext_blocks[1:]
            elif head.startswith("ADD"):
                am = _ADD_RE.match(head)
                if am:
                    code, ap_type, pstr = int(am.group(1)), am.group(2), am.group(3) or ""
                    pvals = [float(v) for v in pstr.split("X") if v.strip()] if pstr.strip() else []
                    if ap_type in ("C", "R", "O", "P") and ap_type not in macros:
                        apertures[code] = _build_standard_aperture(ap_type, pvals, unit_scale)
                    elif ap_type in macros:
                        geom = _instantiate_macro(macros[ap_type], pvals, unit_scale)
                        b = geom.bounds if not geom.is_empty else (0.0, 0.0, 0.0, 0.0)
                        apertures[code] = Aperture("MACRO", geom, max(b[2] - b[0], b[3] - b[1]))
            continue

        cmd = cmd_raw.replace("\r", "").replace("\n", "").strip()
        if not cmd or cmd.startswith("G04"):
            continue
        if cmd in ("M02", "M00"):
            break

        pairs = _COORD_RE.findall(cmd)
        if not pairs:
            continue

        pad_right = zero_mode == "T"
        x_val: float | None = None
        y_val: float | None = None
        i_val = j_val = 0.0
        d_op: int | None = None

        for letter, num_str in pairs:
            if letter == "G":
                g = int(num_str)
                if g in (1, 2, 3):
                    interp_mode = g
                elif g == 36:
                    in_region, region_contours, current_contour = True, [], []
                elif g == 37:
                    if in_region:
                        flush_region()
                    in_region = False
                elif g in (70, 71):
                    unit_scale = 25.4 if g == 70 else 1.0
                elif g in (74, 75):
                    multi_quadrant = g == 75
            elif letter == "D":
                d = int(num_str)
                if d in (1, 2, 3):
                    d_op = d
                    last_d_op = d
                elif d >= 10:
                    current_ap = apertures.get(d)
            elif letter == "X":
                val = parse_fixed_coord(num_str, x_int, x_dec, pad_right, unit_scale)
                x_val = (cur_x + val) if incremental else val
            elif letter == "Y":
                val = parse_fixed_coord(num_str, y_int, y_dec, pad_right, unit_scale)
                y_val = (cur_y + val) if incremental else val
            elif letter == "I":
                i_val = parse_fixed_coord(num_str, x_int, x_dec, pad_right, unit_scale)
            elif letter == "J":
                j_val = parse_fixed_coord(num_str, y_int, y_dec, pad_right, unit_scale)

        if d_op is None and (x_val is not None or y_val is not None):
            d_op = last_d_op

        nx = cur_x if x_val is None else x_val
        ny = cur_y if y_val is None else y_val

        if d_op == 2:
            if in_region:
                if len(current_contour) >= 3:
                    region_contours.append(current_contour)
                current_contour = [(nx, ny)]
            cur_x, cur_y = nx, ny
        elif d_op == 3:
            cur_x, cur_y = nx, ny
            if not in_region and current_ap is not None and not current_ap.geometry.is_empty:
                add_geom(affinity.translate(current_ap.geometry, xoff=cur_x, yoff=cur_y))
        elif d_op == 1:
            pts = (
                [(cur_x, cur_y), (nx, ny)]
                if interp_mode == 1
                else _discretize_arc(cur_x, cur_y, nx, ny, i_val, j_val, interp_mode == 2, multi_quadrant)
            )
            if in_region:
                if not current_contour:
                    current_contour.append(pts[0])
                current_contour.extend(pts[1:])
            else:
                if collect_centerlines and (
                    len(pts) > 2 or math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) > 1e-7
                ):
                    centerlines.append(LineString(pts))
                if not collect_centerlines and current_ap is not None:
                    add_geom(_stroke_aperture(current_ap, pts))
            cur_x, cur_y = nx, ny

    result: BaseGeometry = Polygon()
    for is_dark, geoms in batches:
        merged = unary_union(geoms)
        if not merged.is_valid:
            merged = make_valid(merged)
        if is_dark:
            result = merged if result.is_empty else result.union(merged)
        elif not result.is_empty:
            result = result.difference(merged)

    if not result.is_empty and not result.is_valid:
        result = make_valid(result)
    return result, centerlines


def _extract_polygonal(geom: BaseGeometry) -> BaseGeometry:
    """Filter a Shapely geometry down to only Polygon/MultiPolygon components."""
    if geom.is_empty or isinstance(geom, (Polygon, MultiPolygon)):
        return geom
    polys = [g for g in getattr(geom, "geoms", []) if isinstance(g, (Polygon, MultiPolygon)) and not g.is_empty]
    return unary_union(polys) if polys else Polygon()


def parse_copper_gerber(path: Path) -> BaseGeometry:
    """Parse a KiCad copper Gerber file (F_Cu or B_Cu) into a Shapely Polygon/MultiPolygon in mm."""
    geom, _ = _parse_gerber_core(path.read_text(encoding="utf-8", errors="replace"), collect_centerlines=False)
    return _extract_polygonal(geom)


def _snap_lines(lines: list[LineString], tol: float = 0.02) -> list[LineString]:
    """O(N) grid-based snapping of nearly-coincident Edge.Cuts endpoints so loops close cleanly."""
    grid: dict[tuple[int, int], list[tuple[float, float]]] = {}

    def snap_pt(pt: tuple[float, float]) -> tuple[float, float]:
        gx, gy = round(pt[0] / tol), round(pt[1] / tol)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for ax, ay in grid.get((gx + dx, gy + dy), ()):
                    if abs(pt[0] - ax) <= tol and abs(pt[1] - ay) <= tol:
                        return (ax, ay)
        grid.setdefault((gx, gy), []).append(pt)
        return pt

    snapped: list[LineString] = []
    for line in lines:
        coords = list(line.coords)
        if len(coords) < 2:
            continue
        coords[0] = snap_pt((coords[0][0], coords[0][1]))
        coords[-1] = snap_pt((coords[-1][0], coords[-1][1]))
        if len(coords) == 2 and coords[0] == coords[1]:
            continue
        snapped.append(LineString(coords))
    return snapped


def parse_edge_cuts_gerber(path: Path) -> EdgeCutsResult:
    """Parse a KiCad Edge.Cuts Gerber into exterior board polygon and interior cutouts."""
    region_geom, centerlines = _parse_gerber_core(
        path.read_text(encoding="utf-8", errors="replace"), collect_centerlines=True
    )

    polys: list[Polygon] = []
    if centerlines:
        snapped = _snap_lines(centerlines, tol=0.02)
        polys.extend(p for p in polygonize(unary_union(snapped)) if p.area > 1e-3)
        if not polys:
            merged = linemerge(snapped)
            cands = [merged] if isinstance(merged, LineString) else list(getattr(merged, "geoms", []))
            for ls in cands:
                coords = list(ls.coords)
                if len(coords) >= 3:
                    p = Polygon(coords)
                    if not p.is_valid:
                        p = make_valid(p)
                    if isinstance(p, Polygon) and p.area > 1e-3:
                        polys.append(p)

    if not polys and not region_geom.is_empty:
        pg = _extract_polygonal(region_geom)
        if isinstance(pg, Polygon):
            polys.append(pg)
        elif isinstance(pg, MultiPolygon):
            polys.extend(pg.geoms)

    if not polys:
        raise ValueError(f"Could not extract a closed board outline from Edge.Cuts file: {path}")

    polys.sort(key=lambda p: p.area, reverse=True)
    exterior = Polygon(polys[0].exterior)
    cutouts = [p for r in polys[0].interiors if (p := Polygon(r)).area > 1e-3]

    for p in polys[1:]:
        p_outer = Polygon(p.exterior)
        if exterior.contains(p_outer.representative_point()):
            if not any(existing.symmetric_difference(p_outer).area < 1e-3 for existing in cutouts):
                cutouts.append(p_outer)

    return EdgeCutsResult(exterior=exterior, cutouts=cutouts)
