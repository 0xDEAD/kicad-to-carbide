"""Carbide Motion / GRBL 1.1 G-code postprocessor (combined and split-by-tool)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

from kicad_to_carbide.config import JobConfig, ToolDef
from kicad_to_carbide.geometry import BoardJob
from kicad_to_carbide.toolpaths import HelicalBoreOp, PeckDrillOp, PolylineOp, SideToolpaths, ToolStage


@dataclass
class StageStats:
    """Measured machining statistics for one tool stage."""

    tool_id: int
    tool_name: str
    cut_distance_mm: float = 0.0
    rapid_distance_mm: float = 0.0
    cut_time_s: float = 0.0
    rapid_time_s: float = 0.0
    operation_counts: dict[str, int] = field(default_factory=dict)


@dataclass
class GeneratedGCodeFile:
    """A single generated .nc G-code file with its content and statistics."""

    filename: str
    side: str
    tool_ids: list[int]
    content: str
    stage_stats: list[StageStats]
    estimated_total_time_s: float


def _split_polyline_for_tabs(
    points: list[tuple[float, float]],
    z_cut: float,
    z_tab: float,
    tab_spans: list[tuple[float, float]],
) -> list[tuple[float, float, float]]:
    """Build 3D (x, y, z) waypoints along a closed polyline, lifting to z_tab across tab_spans."""
    def in_tab(s: float) -> bool:
        return any(s0 <= s <= s1 for s0, s1 in tab_spans)

    s_acc = 0.0
    cur_in = in_tab(0.0)
    cur_z = z_tab if cur_in else z_cut
    waypoints: list[tuple[float, float, float]] = [(points[0][0], points[0][1], cur_z)]

    for p0, p1 in zip(points[:-1], points[1:]):
        seg_len = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        if seg_len < 1e-7:
            continue
        s_start, s_end = s_acc, s_acc + seg_len

        events: list[tuple[float, bool]] = []
        for t0, t1 in tab_spans:
            if s_start < t0 < s_end:
                events.append((t0, True))
            if s_start < t1 < s_end:
                events.append((t1, False))
        events.sort(key=lambda e: e[0])

        for s_ev, entering in events:
            frac = (s_ev - s_start) / seg_len
            ex = p0[0] + frac * (p1[0] - p0[0])
            ey = p0[1] + frac * (p1[1] - p0[1])
            waypoints.append((ex, ey, cur_z))
            cur_in = entering
            cur_z = z_tab if cur_in else z_cut
            waypoints.append((ex, ey, cur_z))

        s_acc = s_end
        end_in = in_tab(s_end)
        waypoints.append((p1[0], p1[1], cur_z))
        if end_in != cur_in:
            cur_in = end_in
            cur_z = z_tab if cur_in else z_cut
            waypoints.append((p1[0], p1[1], cur_z))

    return waypoints


class _GCodeWriter:
    """Stateful GRBL 1.1 G-code builder tracking machine position and cycle time."""

    def __init__(self, cfg: JobConfig) -> None:
        self.cfg = cfg
        self.lines: list[str] = []
        # None until explicitly commanded so first move after start or M6 never omits X/Y/Z
        self.x: float | None = None
        self.y: float | None = None
        self.z: float | None = None
        self.last_feed: float | None = None
        self.cut_dist = 0.0
        self.rapid_dist = 0.0
        self.cut_time_s = 0.0
        self.rapid_time_s = 0.0

    def comment(self, text: str) -> None:
        clean = text.replace("(", "[").replace(")", "]")
        self.lines.append(f"({clean})")

    def raw(self, line: str) -> None:
        self.lines.append(line)

    def _move(
        self,
        cmd: str,
        feed: float | None,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
    ) -> None:
        parts = [cmd]
        if x is not None and (self.x is None or abs(x - self.x) >= 1e-5):
            parts.append(f"X{x:.3f}")
        if y is not None and (self.y is None or abs(y - self.y) >= 1e-5):
            parts.append(f"Y{y:.3f}")
        if z is not None and (self.z is None or abs(z - self.z) >= 1e-5):
            parts.append(f"Z{z:.3f}")
        if len(parts) == 1:
            return

        if feed is not None and (self.last_feed is None or abs(feed - self.last_feed) > 0.05):
            parts.append(f"F{feed:.1f}")
            self.last_feed = feed

        self.lines.append(" ".join(parts))

        nx = self.x if x is None else x
        ny = self.y if y is None else y
        nz = self.z if z is None else z
        dx = 0.0 if (self.x is None or nx is None) else (nx - self.x)
        dy = 0.0 if (self.y is None or ny is None) else (ny - self.y)
        dz = 0.0 if (self.z is None or nz is None) else (nz - self.z)
        dist = math.sqrt(dx * dx + dy * dy + dz * dz)

        if feed is None:
            self.rapid_dist += dist
            self.rapid_time_s += dist / (self.cfg.rapid_rate_mm_min / 60.0)
        else:
            self.cut_dist += dist
            self.cut_time_s += dist / (feed / 60.0)

        self.x, self.y, self.z = nx, ny, nz

    def rapid(self, x: float | None = None, y: float | None = None, z: float | None = None) -> None:
        self._move("G0", None, x, y, z)

    def linear(
        self, feed: float, x: float | None = None, y: float | None = None, z: float | None = None
    ) -> None:
        self._move("G1", feed, x, y, z)

    def helical_circle_cw(
        self,
        end_x: float,
        end_y: float,
        end_z: float,
        i_off: float,
        j_off: float,
        feed: float,
    ) -> None:
        """Emit a full 360-degree clockwise helical (or flat) G2 circle."""
        radius = math.hypot(i_off, j_off)
        dz = 0.0 if self.z is None else abs(end_z - self.z)
        arc_len = math.hypot(2.0 * math.pi * radius, dz)
        parts = [f"G2 X{end_x:.3f} Y{end_y:.3f}"]
        if self.z is None or abs(end_z - self.z) >= 1e-5:
            parts.append(f"Z{end_z:.3f}")
        parts.append(f"I{i_off:.3f} J{j_off:.3f}")
        if self.last_feed is None or abs(feed - self.last_feed) > 0.05:
            parts.append(f"F{feed:.1f}")
            self.last_feed = feed
        self.lines.append(" ".join(parts))
        self.cut_dist += arc_len
        self.cut_time_s += arc_len / (feed / 60.0)
        self.x, self.y, self.z = end_x, end_y, end_z

    def tool_change(self, tool: ToolDef) -> None:
        """Emit Carbide Motion BitSetter tool change sequence with Nomad spindle control."""
        self.raw(f"G0 Z{self.cfg.z_safe_mm:.3f}")
        self.raw("M05")
        self.comment(f"Tool: {tool.name}")
        self.raw(tool.carbide_tool_comment())
        self.raw(f"M6 T{tool.tool_id}")
        self.raw(f"M03 S{tool.rpm}")
        if self.cfg.spindle_dwell_s > 0:
            self.raw(f"G04 P{self.cfg.spindle_dwell_s:.1f}")
        # Carbide Motion moves to BitSetter on M6, so XY position is unknown until next G0
        self.x = None
        self.y = None
        self.z = self.cfg.z_safe_mm
        self.last_feed = None

    def emit_polyline(self, op: PolylineOp) -> None:
        if len(op.points) < 2 or not op.z_depths:
            return
        self.rapid(z=self.cfg.z_retract_mm)
        self.rapid(x=op.points[0][0], y=op.points[0][1])
        self.rapid(z=self.cfg.z_plunge_start_mm)

        for pass_idx, z_pass in enumerate(op.z_depths):
            use_tabs = bool(op.tab_spans) and op.tab_z_mm is not None and z_pass < op.tab_z_mm - 1e-4
            if use_tabs:
                assert op.tab_z_mm is not None
                pts3d = _split_polyline_for_tabs(op.points, z_pass, op.tab_z_mm, op.tab_spans)
                self.linear(op.plunge_mm_min, z=pts3d[0][2])
                for wx, wy, wz in pts3d[1:]:
                    is_z_only = (
                        self.z is not None
                        and abs(wz - self.z) >= 1e-4
                        and self.x is not None
                        and abs(wx - self.x) < 1e-4
                        and self.y is not None
                        and abs(wy - self.y) < 1e-4
                    )
                    if is_z_only:
                        self.linear(op.plunge_mm_min, z=wz)
                    else:
                        self.linear(op.feed_mm_min, x=wx, y=wy, z=wz)
            else:
                pts = op.points if (op.closed or pass_idx % 2 == 0) else list(reversed(op.points))
                self.linear(op.plunge_mm_min, z=z_pass)
                for px, py in pts[1:]:
                    self.linear(op.feed_mm_min, x=px, y=py)

        self.rapid(z=self.cfg.z_retract_mm)

    def emit_peck_drill(self, op: PeckDrillOp) -> None:
        self.rapid(z=self.cfg.z_retract_mm)
        self.rapid(x=op.x, y=op.y)
        self.rapid(z=self.cfg.z_plunge_start_mm)

        depth = abs(op.z_bottom)
        peck = max(0.05, abs(op.peck_depth_mm))
        n_pecks = max(1, int(math.ceil(depth / peck - 1e-6)))
        for k in range(1, n_pecks + 1):
            self.linear(op.plunge_mm_min, z=-depth * (k / n_pecks))
            if k < n_pecks:
                self.rapid(z=self.cfg.z_plunge_start_mm)

        self.rapid(z=self.cfg.z_retract_mm)

    def emit_helical_bore(self, op: HelicalBoreOp) -> None:
        r = op.orbit_radius_mm
        start_x, start_y = op.x + r, op.y

        self.rapid(z=self.cfg.z_retract_mm)
        self.rapid(x=start_x, y=start_y)
        self.rapid(z=self.cfg.z_plunge_start_mm)
        self.linear(op.plunge_mm_min, z=0.0)

        depth = abs(op.z_bottom)
        step = max(0.05, abs(op.stepdown_mm))
        n_revs = max(1, int(math.ceil(depth / step - 1e-6)))
        for k in range(1, n_revs + 1):
            self.helical_circle_cw(start_x, start_y, -depth * (k / n_revs), -r, 0.0, op.feed_mm_min)

        # Flat bottom cleanup revolution, then step to center before retracting
        self.helical_circle_cw(start_x, start_y, op.z_bottom, -r, 0.0, op.feed_mm_min)
        self.linear(op.feed_mm_min, x=op.x, y=op.y)
        self.rapid(z=self.cfg.z_retract_mm)


def _emit_header(
    writer: _GCodeWriter,
    side_tp: SideToolpaths,
    board: BoardJob,
    stages: list[ToolStage],
    cfg: JobConfig,
) -> None:
    side_geom = side_tp.plan.geometry
    sw = board.stock_bounds[2] - board.stock_bounds[0]
    sh = board.stock_bounds[3] - board.stock_bounds[1]
    writer.comment("Generated by kicad-to-carbide (Carbide Motion / GRBL 1.1)")
    writer.comment(f"Side: {side_geom.side.upper()} | Material: {cfg.material.upper()} {cfg.board_thickness_mm:.2f}mm")
    writer.comment(f"Board size: {board.width_mm:.2f} x {board.height_mm:.2f} mm | Min stock: {sw:.1f} x {sh:.1f} mm")
    writer.comment(f"Origin: X/Y=0 at {cfg.origin} of Edge.Cuts | Z=0 at TOP of copper")

    if board.is_two_sided and side_geom.side == "top":
        axis_lbl = cfg.alignment.flip_axis.upper()
        if side_geom.alignment_pins_to_mill:
            pins_str = ", ".join(f"({p.x:.2f}, {p.y:.2f})" for p in side_geom.alignment_pins_to_mill)
            writer.comment(f"2-SIDED STEP 1: Alignment pins milled at {pins_str} (dia {cfg.alignment.pin_diameter_mm:.3f}mm)")
            writer.comment(
                f"AFTER TOP: Insert pins, flip board around {axis_lbl}-axis "
                f"at {side_geom.flip_axis_pos_mm:.2f}mm, keep X/Y zero, re-zero Z on copper"
            )
        else:
            writer.comment(
                f"2-SIDED STEP 1 (no pins): Flip around {axis_lbl}="
                f"{side_geom.flip_axis_pos_mm:.2f}mm before running bottom.nc"
            )
    elif board.is_two_sided and side_geom.side == "bottom":
        writer.comment(
            f"2-SIDED STEP 2: Mirrored around {cfg.alignment.flip_axis.upper()}="
            f"{side_geom.flip_axis_pos_mm:.2f}mm; keep X/Y zero from top, re-zero Z on copper"
        )

    writer.comment("Tools in file: " + ", ".join(f"T{s.tool.tool_id} ({s.tool.slug})" for s in stages))
    for code in ("G90", "G21", "G17", "G54"):
        writer.raw(code)


def _emit_stage(writer: _GCodeWriter, stage: ToolStage) -> StageStats:
    """Emit all operations for a single ToolStage in safe machining order."""
    d_cut0, d_rap0 = writer.cut_dist, writer.rapid_dist
    t_cut0, t_rap0 = writer.cut_time_s, writer.rapid_time_s
    counts: dict[str, int] = {}

    writer.tool_change(stage.tool)

    # Order within one tool load: rubout/contour -> drills -> helicals -> slots -> align pins -> cutout
    sections = [
        (
            "Copper rubout & isolation",
            "paths",
            [p for p in stage.polylines if p.category in ("rubout", "contour")],
            writer.emit_polyline,
            lambda p: p.category,
        ),
        (
            "Peck drilling",
            "holes",
            [d for d in stage.peck_drills if d.category != "alignment_pin"],
            writer.emit_peck_drill,
            lambda _: "drill",
        ),
        (
            "Helical hole boring",
            "holes",
            [h for h in stage.helical_bores if h.category != "alignment_pin"],
            writer.emit_helical_bore,
            lambda _: "helical",
        ),
        (
            "Routed slots",
            "paths",
            [p for p in stage.polylines if p.category == "slot"],
            writer.emit_polyline,
            lambda _: "slot",
        ),
        (
            "Alignment pin holes",
            "pins",
            [d for d in stage.peck_drills if d.category == "alignment_pin"],
            writer.emit_peck_drill,
            lambda _: "alignment_pin",
        ),
        (
            "Alignment pin holes",
            "pins",
            [h for h in stage.helical_bores if h.category == "alignment_pin"],
            writer.emit_helical_bore,
            lambda _: "alignment_pin",
        ),
        (
            "Edge.Cuts board cutout",
            "paths",
            [p for p in stage.polylines if p.category == "cutout"],
            writer.emit_polyline,
            lambda _: "cutout",
        ),
    ]

    for label, unit, ops, emit_fn, cat_fn in sections:
        if not ops:
            continue
        writer.comment(f"{label} ({len(ops)} {unit})")
        for op in ops:
            emit_fn(op)
            cat = cat_fn(op)
            counts[cat] = counts.get(cat, 0) + 1

    return StageStats(
        tool_id=stage.tool.tool_id,
        tool_name=stage.tool.name,
        cut_distance_mm=writer.cut_dist - d_cut0,
        rapid_distance_mm=writer.rapid_dist - d_rap0,
        cut_time_s=writer.cut_time_s - t_cut0,
        rapid_time_s=writer.rapid_time_s - t_rap0,
        operation_counts=counts,
    )


def generate_gcode_files(
    side_tp: SideToolpaths,
    board: BoardJob,
    cfg: JobConfig,
) -> list[GeneratedGCodeFile]:
    """Generate either one combined .nc file or per-tool .nc files for a board side."""
    side_name = side_tp.plan.side
    stage_groups = [[s] for s in side_tp.stages] if cfg.split_by_tool else [side_tp.stages]
    files: list[GeneratedGCodeFile] = []

    for idx, stages in enumerate(stage_groups, start=1):
        writer = _GCodeWriter(cfg)
        _emit_header(writer, side_tp, board, stages, cfg)
        stats = [_emit_stage(writer, s) for s in stages]
        writer.rapid(z=cfg.z_safe_mm)
        writer.raw("M05")
        writer.raw("M02")

        tool_changes = max(0, len(stages) - 1)
        est_total = (
            writer.cut_time_s
            + writer.rapid_time_s
            + len(stages) * cfg.spindle_dwell_s
            + tool_changes * cfg.tool_change_penalty_s
        )
        fname = (
            f"{side_name}_{idx:02d}_T{stages[0].tool.tool_id}_{stages[0].tool.slug}.nc"
            if cfg.split_by_tool
            else f"{side_name}.nc"
        )
        files.append(
            GeneratedGCodeFile(
                filename=fname,
                side=side_name,
                tool_ids=[s.tool.tool_id for s in stages],
                content="\n".join(writer.lines) + "\n",
                stage_stats=stats,
                estimated_total_time_s=est_total,
            )
        )

    return files


def write_gcode_files(files: list[GeneratedGCodeFile], output_dir: Path) -> list[Path]:
    """Write generated G-code files to disk."""
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for gf in files:
        out_path = output_dir / gf.filename
        out_path.write_text(gf.content, encoding="utf-8")
        written.append(out_path)
    return written
