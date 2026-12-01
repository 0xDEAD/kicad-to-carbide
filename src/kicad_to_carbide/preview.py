"""SVG toolpath preview and structured JSON job report generator."""

from __future__ import annotations

import json
import math
from dataclasses import asdict
from html import escape
from pathlib import Path

from shapely.geometry import Polygon
from shapely.geometry.base import BaseGeometry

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
)
from kicad_to_carbide.gcode import GeneratedGCodeFile
from kicad_to_carbide.geometry import BoardJob, iter_polygons
from kicad_to_carbide.toolpaths import SideToolpaths

TOOL_COLORS: dict[int, str] = {
    TOOL_VBIT_60: "#38bdf8",
    TOOL_VBIT_90: "#2dd4bf",
    TOOL_ENDMILL_1_32: "#a78bfa",
    TOOL_ENDMILL_1_16: "#4ade80",
    TOOL_DRILL_0_4: "#fb7185",
    TOOL_DRILL_0_8: "#fbbf24",
    TOOL_DRILL_1_0: "#f97316",
    TOOL_DRILL_1_2: "#e879f9",
}


def _tool_color(tool_id: int) -> str:
    return TOOL_COLORS.get(tool_id, "#94a3b8")


def _poly_to_svg_path(poly: Polygon, y_flip_fn) -> str:
    """Convert a Shapely Polygon (with holes) into an SVG path 'd' attribute."""
    def ring_d(coords) -> str:
        pts = list(coords)
        if not pts:
            return ""
        return " ".join(
            [f"M {pts[0][0]:.3f} {y_flip_fn(pts[0][1]):.3f}"]
            + [f"L {x:.3f} {y_flip_fn(y):.3f}" for x, y in pts[1:]]
            + ["Z"]
        )

    return " ".join(ring_d(r.coords) for r in (poly.exterior, *poly.interiors))


def _geom_to_svg_paths(geom: BaseGeometry, y_flip_fn) -> list[str]:
    return [_poly_to_svg_path(p, y_flip_fn) for p in iter_polygons(geom)]


def render_side_svg(
    side_tp: SideToolpaths,
    board: BoardJob,
    cfg: JobConfig,
) -> str:
    """Render a standalone SVG toolpath preview for one PCB side."""
    plan = side_tp.plan
    side_geom = plan.geometry

    # Determine viewport bounds including alignment pins and padding
    minx, miny, maxx, maxy = side_geom.outline.bounds
    for pin in side_geom.alignment_pins_reference:
        r = pin.diameter_mm / 2.0 + 2.0
        minx = min(minx, pin.x - r)
        miny = min(miny, pin.y - r)
        maxx = max(maxx, pin.x + r)
        maxy = max(maxy, pin.y + r)

    pad = max(4.0, 0.08 * max(maxx - minx, maxy - miny))
    vx0, vy0 = minx - pad, miny - pad
    vx1, vy1 = maxx + pad, maxy + pad
    vw = vx1 - vx0
    vh = vy1 - vy0

    # Reserve bottom strip for legend (in mm-equivalent viewBox units)
    legend_h = max(8.0, vh * 0.16)
    total_h = vh + legend_h

    def fy(y: float) -> float:
        return (vy0 + vy1) - y  # Flip Y so +Y is up

    # Scale SVG pixel size nicely (max ~1100px wide)
    px_per_mm = min(14.0, max(4.0, 960.0 / max(vw, 1.0)))
    svg_w = int(round(vw * px_per_mm))
    svg_h = int(round(total_h * px_per_mm))
    stroke_thin = max(0.08, vw * 0.0022)
    font_size = max(1.6, min(3.4, legend_h * 0.22))

    elems: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{svg_w}" height="{svg_h}" '
        f'viewBox="{vx0:.3f} {vy0:.3f} {vw:.3f} {total_h:.3f}">',
        f'<rect x="{vx0:.3f}" y="{vy0:.3f}" width="{vw:.3f}" height="{total_h:.3f}" fill="#0f172a"/>',
    ]

    # 1. Subtle 5mm grid
    grid_step = 5.0 if max(vw, vh) <= 120.0 else 10.0
    gx = math.floor(vx0 / grid_step) * grid_step
    grid_lines: list[str] = []
    while gx <= vx1:
        grid_lines.append(f'<line x1="{gx:.2f}" y1="{vy0:.2f}" x2="{gx:.2f}" y2="{vy1:.2f}"/>')
        gx += grid_step
    gy = math.floor(vy0 / grid_step) * grid_step
    while gy <= vy1:
        grid_lines.append(f'<line x1="{vx0:.2f}" y1="{fy(gy):.2f}" x2="{vx1:.2f}" y2="{fy(gy):.2f}"/>')
        gy += grid_step
    elems.append(
        f'<g stroke="#1e293b" stroke-width="{stroke_thin * 0.6:.3f}">' + "".join(grid_lines) + "</g>"
    )

    # 2. Board substrate & interior cutouts
    outline_d = _poly_to_svg_path(side_geom.outline, fy)
    elems.append(
        f'<path d="{outline_d}" fill="#1e293b" stroke="#cbd5e1" '
        f'stroke-width="{stroke_thin * 1.4:.3f}" fill-rule="evenodd"/>'
    )
    for cutout in side_geom.cutouts:
        cd = _poly_to_svg_path(cutout, fy)
        elems.append(
            f'<path d="{cd}" fill="#0f172a" stroke="#94a3b8" stroke-width="{stroke_thin:.3f}"/>'
        )

    # 3. Copper traces & pads (warm metallic copper)
    copper_paths = _geom_to_svg_paths(side_geom.copper, fy)
    if copper_paths:
        elems.append('<g fill="#d97706" fill-opacity="0.88" fill-rule="evenodd">')
        for d in copper_paths:
            elems.append(f'<path d="{d}"/>')
        elems.append("</g>")

    # 4. Toolpaths per stage (color-coded by tool)
    for stage in side_tp.stages:
        color = _tool_color(stage.tool.tool_id)
        tool_w = (
            stage.tool.effective_diameter(cfg.copper_cut_depth_mm)
            if stage.tool.kind in ("vbit", "endmill")
            else stage.tool.diameter_mm
        )
        line_w = max(stroke_thin * 0.85, min(tool_w * 0.35, 0.35))

        elems.append(
            f'<g id="tool-{stage.tool.tool_id}" stroke="{color}" fill="none" '
            f'stroke-linecap="round" stroke-linejoin="round">'
        )
        for op in stage.polylines:
            if len(op.points) < 2:
                continue
            pts_str = " ".join(f"{x:.3f},{fy(y):.3f}" for x, y in op.points)
            sw = stroke_thin * 1.6 if op.category == "cutout" else line_w
            opacity = "0.95" if op.category in ("contour", "cutout", "slot") else "0.55"
            dash = ' stroke-dasharray="1.0,0.6"' if op.category == "cutout" else ""
            elems.append(
                f'<polyline points="{pts_str}" stroke-width="{sw:.3f}" '
                f'stroke-opacity="{opacity}"{dash}/>'
            )

        for d_op in stage.peck_drills:
            r = max(0.20, stage.tool.diameter_mm / 2.0)
            elems.append(
                f'<circle cx="{d_op.x:.3f}" cy="{fy(d_op.y):.3f}" r="{r:.3f}" '
                f'fill="{color}" fill-opacity="0.35" stroke="{color}" stroke-width="{stroke_thin:.3f}"/>'
            )

        for h_op in stage.helical_bores:
            r_target = h_op.target_diameter_mm / 2.0
            elems.append(
                f'<circle cx="{h_op.x:.3f}" cy="{fy(h_op.y):.3f}" r="{r_target:.3f}" '
                f'fill="{color}" fill-opacity="0.22" stroke="{color}" stroke-width="{stroke_thin * 1.2:.3f}"/>'
            )
        elems.append("</g>")

    # 5. Alignment pin reference crosshairs
    for pin in side_geom.alignment_pins_reference:
        r = pin.diameter_mm / 2.0
        cy = fy(pin.y)
        elems.append(
            f'<g stroke="#facc15" fill="none" stroke-width="{stroke_thin * 1.2:.3f}">'
            f'<circle cx="{pin.x:.3f}" cy="{cy:.3f}" r="{r:.3f}" stroke-dasharray="0.8,0.5"/>'
            f'<line x1="{pin.x - r - 1.0:.3f}" y1="{cy:.3f}" x2="{pin.x + r + 1.0:.3f}" y2="{cy:.3f}"/>'
            f'<line x1="{pin.x:.3f}" y1="{cy - r - 1.0:.3f}" x2="{pin.x:.3f}" y2="{cy + r + 1.0:.3f}"/>'
            f"</g>"
        )

    # 6. Holding tab markers
    for tab in side_tp.tab_markers:
        cy = fy(tab.y)
        r = max(0.8, tab.width_mm * 0.35)
        elems.append(
            f'<circle cx="{tab.x:.3f}" cy="{cy:.3f}" r="{r:.3f}" '
            f'fill="#22c55e" fill-opacity="0.6" stroke="#dcfce7" stroke-width="{stroke_thin:.3f}"/>'
        )

    # 7. Flip axis indicator (for 2-sided)
    if board.is_two_sided and side_geom.flip_axis and side_geom.flip_axis_pos_mm is not None:
        if side_geom.flip_axis == "x":
            fx = side_geom.flip_axis_pos_mm
            elems.append(
                f'<line x1="{fx:.3f}" y1="{vy0:.3f}" x2="{fx:.3f}" y2="{vy1:.3f}" '
                f'stroke="#64748b" stroke-width="{stroke_thin:.3f}" stroke-dasharray="1.5,1.0"/>'
            )
        else:
            fpos = fy(side_geom.flip_axis_pos_mm)
            elems.append(
                f'<line x1="{vx0:.3f}" y1="{fpos:.3f}" x2="{vx1:.3f}" y2="{fpos:.3f}" '
                f'stroke="#64748b" stroke-width="{stroke_thin:.3f}" stroke-dasharray="1.5,1.0"/>'
            )

    # 8. Unmillable clearance bridges (bright magenta warning highlight!)
    bridge_paths = _geom_to_svg_paths(plan.unmillable_bridges, fy)
    if bridge_paths:
        elems.append(
            f'<g fill="#ff006e" fill-opacity="0.85" stroke="#ffffff" stroke-width="{stroke_thin * 1.1:.3f}">'
        )
        for d in bridge_paths:
            elems.append(f'<path d="{d}"/>')
        elems.append("</g>")

    # 9. Work origin crosshair (0, 0)
    o_size = max(1.5, vw * 0.025)
    oy = fy(0.0)
    elems.append(
        f'<g stroke="#ef4444" stroke-width="{stroke_thin * 1.4:.3f}">'
        f'<line x1="{-o_size:.3f}" y1="{oy:.3f}" x2="{o_size:.3f}" y2="{oy:.3f}"/>'
        f'<line x1="0.000" y1="{oy - o_size:.3f}" x2="0.000" y2="{oy + o_size:.3f}"/>'
        f"</g>"
    )

    # 10. Legend strip at bottom
    ly = vy1
    elems.append(
        f'<rect x="{vx0:.3f}" y="{ly:.3f}" width="{vw:.3f}" height="{legend_h:.3f}" fill="#020617"/>'
    )
    title = (
        f"{side_geom.side.upper()} SIDE | {board.width_mm:.1f} x {board.height_mm:.1f} mm | "
        f"{cfg.material.upper()} | {len(side_tp.stages)} tool(s), "
        f"{max(0, len(side_tp.stages) - 1)} tool change(s)"
    )
    elems.append(
        f'<text x="{vx0 + pad * 0.4:.3f}" y="{ly + font_size * 1.35:.3f}" '
        f'fill="#f8fafc" font-family="monospace" font-size="{font_size:.2f}">{escape(title)}</text>'
    )

    # Legend swatches
    swatch_y = ly + font_size * 2.55
    cursor_x = vx0 + pad * 0.4
    items: list[tuple[str, str]] = [("#d97706", "Copper")]
    for stage in side_tp.stages:
        items.append((_tool_color(stage.tool.tool_id), f"T{stage.tool.tool_id} {stage.tool.slug}"))
    if bridge_paths:
        items.append(("#ff006e", "UNMILLABLE BRIDGE"))
    if side_geom.alignment_pins_reference:
        items.append(("#facc15", "Align Pins"))

    swatch_sz = font_size * 0.85
    for col, label in items:
        elems.append(
            f'<rect x="{cursor_x:.3f}" y="{swatch_y - swatch_sz * 0.85:.3f}" '
            f'width="{swatch_sz:.3f}" height="{swatch_sz:.3f}" fill="{col}"/>'
        )
        text_x = cursor_x + swatch_sz * 1.35
        elems.append(
            f'<text x="{text_x:.3f}" y="{swatch_y:.3f}" fill="#cbd5e1" '
            f'font-family="monospace" font-size="{font_size * 0.85:.2f}">{escape(label)}</text>'
        )
        cursor_x = text_x + len(label) * font_size * 0.54 + font_size * 1.0

    elems.append("</svg>\n")
    return "\n".join(elems)


def build_job_report(
    board: BoardJob,
    side_toolpaths: list[SideToolpaths],
    gcode_by_side: dict[str, list[GeneratedGCodeFile]],
    svg_by_side: dict[str, str],
    cfg: JobConfig,
) -> dict:
    """Build a structured JSON-serializable CAM job report."""
    sw = board.stock_bounds[2] - board.stock_bounds[0]
    sh = board.stock_bounds[3] - board.stock_bounds[1]

    all_warnings: list[dict] = []
    sides_report: list[dict] = []
    total_time_s = 0.0
    total_tool_changes = 0

    for stp in side_toolpaths:
        plan = stp.plan
        gfiles = gcode_by_side.get(plan.side, [])
        side_time_s = sum(gf.estimated_total_time_s for gf in gfiles)
        tool_changes = max(0, len(stp.stages) - 1)
        total_time_s += side_time_s
        total_tool_changes += tool_changes

        # Aggregate hole mapping summary
        hole_summary: dict[tuple[float, int, str], int] = {}
        for h in plan.hole_ops:
            key = (round(h.nominal_diameter_mm, 3), h.tool_id, h.method)
            hole_summary[key] = hole_summary.get(key, 0) + 1

        hole_mapping = [
            {
                "nominal_diameter_mm": nom,
                "tool_id": tid,
                "tool_name": cfg.get_tool(tid).name,
                "method": method,
                "count": cnt,
            }
            for (nom, tid, method), cnt in sorted(hole_summary.items())
        ]

        stages_report = []
        for gf in gfiles:
            for st in gf.stage_stats:
                stages_report.append(
                    {
                        "tool_id": st.tool_id,
                        "tool_name": st.tool_name,
                        "cut_distance_mm": round(st.cut_distance_mm, 2),
                        "rapid_distance_mm": round(st.rapid_distance_mm, 2),
                        "cut_time_s": round(st.cut_time_s, 1),
                        "rapid_time_s": round(st.rapid_time_s, 1),
                        "operations": st.operation_counts,
                    }
                )

        side_warnings = [asdict(w) for w in plan.warnings]
        all_warnings.extend(side_warnings)

        sides_report.append(
            {
                "side": plan.side,
                "mirrored": plan.geometry.mirrored,
                "gcode_files": [gf.filename for gf in gfiles],
                "preview_svg": svg_by_side.get(plan.side),
                "finishing_tool_id": plan.finishing_tool_id,
                "tool_sequence": [s.tool.tool_id for s in stp.stages],
                "tool_changes": tool_changes,
                "estimated_time_s": round(side_time_s, 1),
                "has_unmillable_bridges": not plan.unmillable_bridges.is_empty,
                "alignment_pins_milled": [asdict(p) for p in plan.alignment_pin_ops],
                "holding_tabs": [asdict(t) for t in stp.tab_markers],
                "hole_mapping": hole_mapping,
                "stages": stages_report,
                "warnings": side_warnings,
            }
        )

    return {
        "schema_version": "1.0",
        "material": cfg.material,
        "board_thickness_mm": cfg.board_thickness_mm,
        "copper_cut_depth_mm": cfg.copper_cut_depth_mm,
        "is_two_sided": board.is_two_sided,
        "origin": cfg.origin,
        "board_size_mm": {
            "width": round(board.width_mm, 3),
            "height": round(board.height_mm, 3),
        },
        "min_stock_size_mm": {
            "width": round(sw, 2),
            "height": round(sh, 2),
            "bounds": [round(v, 3) for v in board.stock_bounds],
        },
        "total_tool_changes": total_tool_changes,
        "estimated_total_time_s": round(total_time_s, 1),
        "sides": sides_report,
        "warnings": all_warnings,
    }


def write_preview_and_report(
    board: BoardJob,
    side_toolpaths: list[SideToolpaths],
    gcode_by_side: dict[str, list[GeneratedGCodeFile]],
    cfg: JobConfig,
    output_dir: Path,
) -> tuple[list[Path], Path, dict]:
    """Write per-side SVG previews and report.json to output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    svg_paths: list[Path] = []
    svg_by_side: dict[str, str] = {}

    for stp in side_toolpaths:
        svg_name = f"{stp.plan.side}_preview.svg"
        svg_path = output_dir / svg_name
        svg_path.write_text(render_side_svg(stp, board, cfg), encoding="utf-8")
        svg_paths.append(svg_path)
        svg_by_side[stp.plan.side] = svg_name

    report = build_job_report(board, side_toolpaths, gcode_by_side, svg_by_side, cfg)
    report_path = output_dir / "report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return svg_paths, report_path, report
