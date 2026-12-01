"""Tool library, material presets, validation, and TOML configuration management."""

from __future__ import annotations

import json
import math
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Literal

ToolKind = Literal["endmill", "vbit", "drill"]
MaterialPreset = Literal["fr1", "fr4"]
OriginMode = Literal["bottom-left", "center"]
AlignmentMode = Literal["pins", "none"]
FlipAxis = Literal["x", "y"]
VBitPreference = Literal["auto", "60", "90"]

# Standard Carbide 3D / Nomad PCB tool IDs
TOOL_ENDMILL_1_16 = 112
TOOL_ENDMILL_1_32 = 122
TOOL_VBIT_90 = 301
TOOL_VBIT_60 = 302
TOOL_DRILL_0_4 = 404
TOOL_DRILL_0_8 = 408
TOOL_DRILL_1_0 = 410
TOOL_DRILL_1_2 = 412


@dataclass(frozen=True)
class ToolDef:
    """Definition of a CNC cutting tool with Nomad feeds and speeds."""

    tool_id: int
    slug: str
    name: str
    kind: ToolKind
    diameter_mm: float
    rpm: int
    feed_mm_min: float
    plunge_mm_min: float
    pass_depth_mm: float
    overlap_ratio: float = 0.55
    angle_deg: float = 0.0
    tip_width_mm: float = 0.0
    peck_depth_mm: float = 0.0
    flute_length_mm: float = 6.35
    shank_diameter_mm: float = 3.175

    def effective_diameter(self, cut_depth_mm: float) -> float:
        """Return the cutting width in mm at the given Z depth."""
        if self.kind == "vbit":
            return self.tip_width_mm + 2.0 * abs(cut_depth_mm) * math.tan(math.radians(self.angle_deg / 2.0))
        return self.diameter_mm

    @property
    def stepover_ratio(self) -> float:
        """Fractional stepover (1 - overlap), clamped to (0.05, 0.95]."""
        return max(0.05, min(0.95, 1.0 - self.overlap_ratio))

    def stepover_mm(self, cut_depth_mm: float) -> float:
        """Lateral stepover distance in mm."""
        return self.effective_diameter(cut_depth_mm) * self.stepover_ratio

    def carbide_tool_comment(self) -> str:
        """Carbide Motion / MeshCAM style tool metadata comment."""
        if self.kind == "vbit":
            return f"(TOOL/CHAMFER,{self.shank_diameter_mm:.4f},{self.angle_deg:.1f},{self.flute_length_mm:.4f})"
        return f"(TOOL/MILL,{self.diameter_mm:.4f},0.0000,{self.flute_length_mm:.4f},0.0000)"


@dataclass
class AlignmentConfig:
    """Configuration for 2-sided PCB flipping and alignment pins."""

    mode: AlignmentMode = "pins"
    flip_axis: FlipAxis = "x"
    flip_axis_pos_mm: float | None = None
    pin_diameter_mm: float = 3.175  # 1/8" dowel pin
    pin_margin_mm: float = 5.0
    pin_spoilboard_depth_mm: float = 4.0
    pin_y_fraction: float = 0.35  # Asymmetric in Y to prevent 180-deg flip error


@dataclass
class TabConfig:
    """Holding tab configuration for Edge.Cuts perimeter cutout."""

    enabled: bool = False
    count: int = 4
    width_mm: float = 3.0
    height_mm: float = 0.6


@dataclass
class JobConfig:
    """Full CAM job configuration."""

    material: MaterialPreset = "fr1"
    board_thickness_mm: float = 1.6
    copper_cut_depth_mm: float = 0.10
    drill_overcut_mm: float = 0.30
    cutout_overcut_mm: float = 0.15
    rubout_edge_overcut_mm: float = 0.25

    z_safe_mm: float = 5.0
    z_plunge_start_mm: float = 0.5
    z_retract_mm: float = 2.0
    spindle_dwell_s: float = 2.0
    rapid_rate_mm_min: float = 1800.0

    origin: OriginMode = "bottom-left"
    alignment: AlignmentConfig = field(default_factory=AlignmentConfig)
    tabs: TabConfig = field(default_factory=TabConfig)

    vbit_preference: VBitPreference = "auto"
    tool_change_penalty_s: float = 90.0
    helical_hole_threshold: int = 12
    drill_snap_warn_mm: float = 0.15
    rest_overlap_mm: float = 0.12
    isolation_margin_mm: float = 0.02
    split_by_tool: bool = False

    tools: dict[int, ToolDef] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.tools:
            self.tools = default_tools(self.material)

    def get_tool(self, tool_id: int) -> ToolDef:
        if tool_id not in self.tools:
            raise KeyError(f"Tool #{tool_id} is not defined in tool library")
        return self.tools[tool_id]


_FR1_TOOLS: tuple[ToolDef, ...] = (
    ToolDef(TOOL_ENDMILL_1_16, "endmill_1_16", '1/16" Flat Endmill (#112)', "endmill", 1.5875, 18000, 450.0, 120.0, 0.55),
    ToolDef(TOOL_ENDMILL_1_32, "endmill_1_32", '1/32" Flat Endmill (#122)', "endmill", 0.79375, 20000, 300.0, 80.0, 0.30, flute_length_mm=3.175),
    ToolDef(TOOL_VBIT_90, "vbit_90", "90 deg V-Bit (#301)", "vbit", 3.175, 20000, 250.0, 60.0, 0.12, angle_deg=90.0, tip_width_mm=0.10),
    ToolDef(TOOL_VBIT_60, "vbit_60", "60 deg V-Bit (#302)", "vbit", 3.175, 20000, 220.0, 50.0, 0.12, angle_deg=60.0, tip_width_mm=0.10),
    ToolDef(TOOL_DRILL_0_4, "drill_0_4mm", "0.4mm PCB Drill (#404)", "drill", 0.40, 20000, 45.0, 45.0, 0.40, peck_depth_mm=0.40, flute_length_mm=5.5),
    ToolDef(TOOL_DRILL_0_8, "drill_0_8mm", "0.8mm PCB Drill (#408)", "drill", 0.80, 18000, 75.0, 75.0, 0.60, peck_depth_mm=0.60, flute_length_mm=8.0),
    ToolDef(TOOL_DRILL_1_0, "drill_1_0mm", "1.0mm PCB Drill (#410)", "drill", 1.00, 16000, 85.0, 85.0, 0.75, peck_depth_mm=0.75, flute_length_mm=9.0),
    ToolDef(TOOL_DRILL_1_2, "drill_1_2mm", "1.2mm PCB Drill (#412)", "drill", 1.20, 15000, 95.0, 95.0, 0.85, peck_depth_mm=0.85, flute_length_mm=9.5),
)

_FR4_OVERRIDES: dict[int, dict[str, Any]] = {
    TOOL_ENDMILL_1_16: {"rpm": 16000, "feed_mm_min": 280.0, "plunge_mm_min": 80.0, "pass_depth_mm": 0.35},
    TOOL_ENDMILL_1_32: {"rpm": 18000, "feed_mm_min": 180.0, "plunge_mm_min": 55.0, "pass_depth_mm": 0.20},
    TOOL_VBIT_90: {"rpm": 18000, "feed_mm_min": 160.0, "plunge_mm_min": 45.0},
    TOOL_VBIT_60: {"rpm": 18000, "feed_mm_min": 140.0, "plunge_mm_min": 35.0},
    TOOL_DRILL_0_4: {"rpm": 18000, "feed_mm_min": 30.0, "plunge_mm_min": 30.0, "peck_depth_mm": 0.30},
    TOOL_DRILL_0_8: {"rpm": 16000, "feed_mm_min": 50.0, "plunge_mm_min": 50.0, "peck_depth_mm": 0.45},
    TOOL_DRILL_1_0: {"rpm": 15000, "feed_mm_min": 60.0, "plunge_mm_min": 60.0, "peck_depth_mm": 0.55},
    TOOL_DRILL_1_2: {"rpm": 14000, "feed_mm_min": 65.0, "plunge_mm_min": 65.0, "peck_depth_mm": 0.65},
}


def default_tools(material: MaterialPreset = "fr1") -> dict[int, ToolDef]:
    """Return conservative Nomad 3 / 883 Pro tool definitions for FR1 or FR4."""
    if material == "fr1":
        return {t.tool_id: t for t in _FR1_TOOLS}
    if material == "fr4":
        return {t.tool_id: replace(t, **_FR4_OVERRIDES.get(t.tool_id, {})) for t in _FR1_TOOLS}
    raise ValueError(f"Unknown material preset: {material!r}")


def validate_config(cfg: JobConfig) -> None:
    """Validate trust-boundary config values to prevent unsafe G-code or divide-by-zero."""
    if cfg.material not in ("fr1", "fr4"):
        raise ValueError(f"Invalid material {cfg.material!r}; expected 'fr1' or 'fr4'.")
    if cfg.origin not in ("bottom-left", "center"):
        raise ValueError(f"Invalid origin {cfg.origin!r}; expected 'bottom-left' or 'center'.")
    if cfg.vbit_preference not in ("auto", "60", "90"):
        raise ValueError(f"Invalid vbit_preference {cfg.vbit_preference!r}.")
    if cfg.alignment.mode not in ("pins", "none"):
        raise ValueError(f"Invalid alignment.mode {cfg.alignment.mode!r}.")
    if cfg.alignment.flip_axis not in ("x", "y"):
        raise ValueError(f"Invalid alignment.flip_axis {cfg.alignment.flip_axis!r}.")

    for name in ("board_thickness_mm", "copper_cut_depth_mm", "z_safe_mm", "z_retract_mm", "rapid_rate_mm_min"):
        if getattr(cfg, name) <= 0:
            raise ValueError(f"job.{name} must be > 0 (got {getattr(cfg, name)}).")

    for name in (
        "drill_overcut_mm",
        "cutout_overcut_mm",
        "rubout_edge_overcut_mm",
        "z_plunge_start_mm",
        "spindle_dwell_s",
        "tool_change_penalty_s",
        "rest_overlap_mm",
        "isolation_margin_mm",
    ):
        if getattr(cfg, name) < 0:
            raise ValueError(f"job.{name} must be >= 0 (got {getattr(cfg, name)}).")

    if cfg.helical_hole_threshold < 0:
        raise ValueError(f"job.helical_hole_threshold must be >= 0 (got {cfg.helical_hole_threshold}).")

    if cfg.alignment.mode == "pins":
        if cfg.alignment.pin_diameter_mm <= 0:
            raise ValueError(f"alignment.pin_diameter_mm must be > 0 (got {cfg.alignment.pin_diameter_mm}).")
        if cfg.alignment.pin_margin_mm < 0 or cfg.alignment.pin_spoilboard_depth_mm < 0:
            raise ValueError("alignment.pin_margin_mm and alignment.pin_spoilboard_depth_mm must be >= 0.")
        if not (0.0 < cfg.alignment.pin_y_fraction < 1.0):
            raise ValueError(f"alignment.pin_y_fraction must be in (0, 1) (got {cfg.alignment.pin_y_fraction}).")

    if cfg.tabs.enabled:
        if cfg.tabs.count <= 0 or cfg.tabs.width_mm <= 0 or cfg.tabs.height_mm <= 0:
            raise ValueError("tabs.count, tabs.width_mm, and tabs.height_mm must be > 0 when tabs are enabled.")
        if cfg.tabs.height_mm >= cfg.board_thickness_mm:
            raise ValueError("tabs.height_mm must be less than board_thickness_mm.")

    for tid, t in cfg.tools.items():
        for name in ("diameter_mm", "rpm", "feed_mm_min", "plunge_mm_min", "pass_depth_mm"):
            if getattr(t, name) <= 0:
                raise ValueError(f"tools.{tid}.{name} must be > 0 (got {getattr(t, name)}).")
        if not (0.0 <= t.overlap_ratio < 1.0):
            raise ValueError(f"tools.{tid}.overlap_ratio must be in [0, 1) (got {t.overlap_ratio}).")
        if t.kind == "vbit" and (not (0.0 < t.angle_deg < 180.0) or t.tip_width_mm < 0):
            raise ValueError(f"tools.{tid} has invalid V-bit angle ({t.angle_deg}) or tip_width ({t.tip_width_mm}).")
        if t.kind == "drill" and t.peck_depth_mm < 0:
            raise ValueError(f"tools.{tid}.peck_depth_mm must be >= 0.")


def _apply_section(obj: Any, section: dict[str, Any], skip: frozenset[str] = frozenset()) -> None:
    valid = {f.name for f in fields(obj)} - skip
    for key, val in section.items():
        if key in valid:
            setattr(obj, key, val)


def _toml_val(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, str):
        return json.dumps(val)
    return str(val)


def _dump_section(header: str, obj: Any, skip: frozenset[str] = frozenset()) -> list[str]:
    out = ["", f"[{header}]"]
    for f in fields(obj):
        if f.name in skip:
            continue
        val = getattr(obj, f.name)
        if val is not None:
            out.append(f"{f.name} = {_toml_val(val)}")
    return out


def load_config_from_toml(path: Path, material_override: MaterialPreset | None = None) -> JobConfig:
    """Load a JobConfig from a TOML file, merging onto built-in material defaults."""
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    job_sec = raw.get("job", {})
    material: MaterialPreset = material_override or job_sec.get("material", "fr1")
    cfg = JobConfig(material=material)

    _apply_section(cfg, job_sec, skip=frozenset({"material", "alignment", "tabs", "tools"}))
    _apply_section(cfg.alignment, raw.get("alignment", {}))
    _apply_section(cfg.tabs, raw.get("tabs", {}))

    tool_fields = {f.name for f in fields(ToolDef)} - {"tool_id"}
    for tid_str, tdata in raw.get("tools", {}).items():
        tid = int(tid_str)
        updates = {k: v for k, v in tdata.items() if k in tool_fields}
        base = cfg.tools.get(tid)
        if base is None:
            updates.setdefault("slug", f"tool_{tid}")
            updates.setdefault("name", f"Tool #{tid}")
            try:
                cfg.tools[tid] = ToolDef(tool_id=tid, **updates)
            except TypeError as exc:
                raise ValueError(f"tools.{tid} is missing required fields: {exc}") from exc
        else:
            cfg.tools[tid] = replace(base, **updates)

    validate_config(cfg)
    return cfg


def dump_config_toml(cfg: JobConfig) -> str:
    """Serialize a JobConfig to a clean, commented TOML string."""
    lines = ["# kicad-to-carbide configuration (Carbide 3D Nomad)"]
    lines.extend(_dump_section("job", cfg, skip=frozenset({"alignment", "tabs", "tools"})))
    lines.extend(_dump_section("alignment", cfg.alignment))
    lines.extend(_dump_section("tabs", cfg.tabs))

    for tid in sorted(cfg.tools):
        t = cfg.tools[tid]
        skip = {"tool_id"}
        if t.kind != "vbit":
            skip |= {"angle_deg", "tip_width_mm"}
        if t.kind != "drill":
            skip.add("peck_depth_mm")
        lines.extend(_dump_section(f"tools.{tid}", t, skip=frozenset(skip)))

    lines.append("")
    return "\n".join(lines)
