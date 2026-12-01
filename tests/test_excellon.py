"""Tests for the Excellon drill file parser (PTH, NPTH, holes, and G85 slots)."""

from __future__ import annotations

from pathlib import Path

from kicad_to_carbide.excellon import parse_excellon_file, parse_excellon_files


def test_kicad_metric_pth_and_npth_with_slots(tmp_path: Path) -> None:
    pth = tmp_path / "board-PTH.drl"
    pth.write_text(
        """\
M48
; DRILL file {KiCad 8.0}
; FORMAT={-:-/ absolute / metric / decimal}
FMAT,2
METRIC
T1C0.400
T2C0.800
T3C1.000
%
G90
G05
T1
X10.000Y12.500
X15.000Y12.500
T2
X20.000Y8.000
T3
X5.000Y5.000G85X8.000Y5.000
T0
M30
""",
        encoding="utf-8",
    )

    npth = tmp_path / "board-NPTH.drl"
    npth.write_text(
        """\
M48
; NonPlated through holes
FMAT,2
METRIC
T1C3.200
%
G90
G05
T1
X3.5Y3.5
X36.5Y26.5
T0
M30
""",
        encoding="utf-8",
    )

    data = parse_excellon_files([pth, npth])
    assert len(data.holes) == 5
    assert len(data.slots) == 1

    plated_holes = [h for h in data.holes if h.plated]
    npth_holes = [h for h in data.holes if not h.plated]
    assert len(plated_holes) == 3
    assert len(npth_holes) == 2
    assert npth_holes[0].diameter_mm == 3.2

    slot = data.slots[0]
    assert (slot.x1, slot.y1, slot.x2, slot.y2) == (5.0, 5.0, 8.0, 5.0)
    assert slot.width_mm == 1.0


def test_inch_implied_decimal_excellon(tmp_path: Path) -> None:
    drl = tmp_path / "inch-PTH.drl"
    drl.write_text(
        """\
M48
INCH,TZ
T1C0.0315
%
T1
X010000Y020000
M30
""",
        encoding="utf-8",
    )
    data = parse_excellon_file(drl)
    assert len(data.holes) == 1
    h = data.holes[0]
    assert abs(h.x - 25.4) < 0.01
    assert abs(h.y - 50.8) < 0.01
    assert abs(h.diameter_mm - 0.8001) < 0.01
