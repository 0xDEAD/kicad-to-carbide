"""Pure-Python Excellon drill file parser for KiCad PTH and NPTH .drl files."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class DrillHole:
    """A circular drilled hole in mm."""

    x: float
    y: float
    diameter_mm: float
    plated: bool = True


@dataclass(frozen=True)
class DrillSlot:
    """A routed linear slot (G85) in mm."""

    x1: float
    y1: float
    x2: float
    y2: float
    width_mm: float
    plated: bool = True


@dataclass
class DrillData:
    """Parsed holes and slots from one or more Excellon files."""

    holes: list[DrillHole] = field(default_factory=list)
    slots: list[DrillSlot] = field(default_factory=list)

    def extend(self, other: DrillData) -> None:
        self.holes.extend(other.holes)
        self.slots.extend(other.slots)


_TOOL_DEF_RE = re.compile(r"^T0*(\d+)(?:[FS][0-9.]+)*C([0-9.]+)")
_TOOL_SEL_RE = re.compile(r"^T0*(\d+)$")
_SLOT_G85_RE = re.compile(
    r"^X([+-]?[0-9.]+)Y([+-]?[0-9.]+)G85X([+-]?[0-9.]+)Y([+-]?[0-9.]+)"
)
_XY_RE = re.compile(r"(?:X([+-]?[0-9.]+))?(?:Y([+-]?[0-9.]+))?")


def parse_fixed_coord(
    raw: str,
    int_digits: int,
    dec_digits: int,
    pad_right: bool,
    unit_scale: float,
) -> float:
    """Parse an explicit-decimal or fixed-point coordinate string into mm."""
    if "." in raw:
        return float(raw) * unit_scale
    sign = -1.0 if raw.startswith("-") else 1.0
    digits = raw.lstrip("+-")
    total = int_digits + dec_digits
    digits = digits.ljust(total, "0") if pad_right else digits.rjust(total, "0")
    return sign * (int(digits) / (10.0**dec_digits)) * unit_scale


def parse_excellon_file(path: Path) -> DrillData:
    """Parse a single KiCad Excellon .drl file into mm DrillHoles and DrillSlots."""
    text = path.read_text(encoding="utf-8", errors="replace")
    name_upper = path.name.upper()
    plated = "NPTH" not in name_upper

    unit_scale = 1.0  # default mm
    zero_mode = "TZ"  # KiCad default: METRIC,TZ (trailing zeros retained -> pad left)
    int_digits = 3
    dec_digits = 3
    has_explicit_fmt = False

    tool_diameters: dict[int, float] = {}
    current_tool: int | None = None
    in_header = False
    cur_x = 0.0
    cur_y = 0.0

    data = DrillData()

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # Header comments may specify format or plating
        if line.startswith(";"):
            upper = line.upper()
            if "NONPLATED" in upper or "NPTH" in upper:
                plated = False
            elif "PLATED" in upper and "NON" not in upper:
                plated = True
            fmt_m = re.search(r"FILE_FORMAT\s*=\s*(\d+):(\d+)", upper)
            if fmt_m:
                int_digits, dec_digits = int(fmt_m.group(1)), int(fmt_m.group(2))
                has_explicit_fmt = True
            continue

        upper = line.upper()

        if upper == "M48":
            in_header = True
            continue
        if upper in ("%", "M95"):
            in_header = False
            continue
        if upper == "M30":
            break

        # Units and zero suppression
        if upper.startswith(("METRIC", "INCH")):
            is_metric = upper.startswith("METRIC")
            unit_scale = 1.0 if is_metric else 25.4
            if "LZ" in upper:
                zero_mode = "LZ"
            elif "TZ" in upper:
                zero_mode = "TZ"
            dot_m = re.search(r"(0+)\.(0+)", upper)
            if dot_m:
                int_digits, dec_digits = len(dot_m.group(1)), len(dot_m.group(2))
                has_explicit_fmt = True
            elif not has_explicit_fmt:
                int_digits, dec_digits = (3, 3) if is_metric else (2, 4)
            continue

        if upper == "M71":
            unit_scale = 1.0
            continue
        if upper == "M72":
            unit_scale = 25.4
            continue
        if upper.startswith("FMAT") or upper in ("G90", "G05", "ICI,OFF"):
            continue

        # Tool definition (header or inline): T1C0.800
        m_def = _TOOL_DEF_RE.match(upper)
        if m_def:
            tnum = int(m_def.group(1))
            dia = float(m_def.group(2)) * unit_scale
            tool_diameters[tnum] = dia
            continue

        if in_header:
            continue

        # Tool selection: T1, T01, T0 (deselect)
        m_sel = _TOOL_SEL_RE.match(upper)
        if m_sel:
            tnum = int(m_sel.group(1))
            current_tool = None if tnum == 0 else tnum
            continue

        # Routed slot: X..Y..G85X..Y..
        m_slot = _SLOT_G85_RE.match(upper)
        if m_slot and current_tool is not None and current_tool in tool_diameters:
            pad_right = zero_mode == "LZ"
            x1 = parse_fixed_coord(m_slot.group(1), int_digits, dec_digits, pad_right, unit_scale)
            y1 = parse_fixed_coord(m_slot.group(2), int_digits, dec_digits, pad_right, unit_scale)
            x2 = parse_fixed_coord(m_slot.group(3), int_digits, dec_digits, pad_right, unit_scale)
            y2 = parse_fixed_coord(m_slot.group(4), int_digits, dec_digits, pad_right, unit_scale)
            cur_x, cur_y = x2, y2
            data.slots.append(
                DrillSlot(x1=x1, y1=y1, x2=x2, y2=y2, width_mm=tool_diameters[current_tool], plated=plated)
            )
            continue

        # Standard drill hit: X..Y.. (either or both coordinates)
        if ("X" in upper or "Y" in upper) and current_tool is not None and current_tool in tool_diameters:
            m_xy = _XY_RE.match(upper)
            if m_xy and (m_xy.group(1) is not None or m_xy.group(2) is not None):
                pad_right = zero_mode == "LZ"
                if m_xy.group(1) is not None:
                    cur_x = parse_fixed_coord(m_xy.group(1), int_digits, dec_digits, pad_right, unit_scale)
                if m_xy.group(2) is not None:
                    cur_y = parse_fixed_coord(m_xy.group(2), int_digits, dec_digits, pad_right, unit_scale)
                data.holes.append(
                    DrillHole(x=cur_x, y=cur_y, diameter_mm=tool_diameters[current_tool], plated=plated)
                )

    return data


def parse_excellon_files(paths: list[Path]) -> DrillData:
    """Parse and merge multiple Excellon drill files."""
    combined = DrillData()
    for p in paths:
        combined.extend(parse_excellon_file(p))
    return combined
