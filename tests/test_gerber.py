"""Tests for the RS-274X Gerber parser (copper layers and Edge.Cuts)."""

from __future__ import annotations

import math
from pathlib import Path

from kicad_to_carbide.gerber import parse_copper_gerber, parse_edge_cuts_gerber


def test_standard_apertures_and_polarity(tmp_path: Path) -> None:
    gbr = tmp_path / "copper.gbr"
    gbr.write_text(
        """\
G04 KiCad synthetic copper test*
%FSLAX46Y46*%
%MOMM*%
%LPD*%
%ADD10C,2.000000*%
%ADD11R,4.000000X2.000000*%
%ADD12O,4.000000X1.000000*%
%ADD13C,0.500000*%
%ADD14C,1.000000*%
D10*
X5000000Y5000000D03*
D11*
X15000000Y5000000D03*
D12*
X25000000Y5000000D03*
D13*
G01*
X5000000Y5000000D02*
X15000000Y5000000D01*
%LPC*%
D14*
X15000000Y5000000D03*
M02*
""",
        encoding="utf-8",
    )
    geom = parse_copper_gerber(gbr)
    assert not geom.is_empty
    # Clear polarity circle at (15, 5) should have punched a hole inside the 4x2 rect pad
    from shapely.geometry import Point

    assert not geom.contains(Point(15.0, 5.0))
    assert geom.contains(Point(16.5, 5.0))
    # Track connects (5,5) to (15,5)
    assert geom.contains(Point(10.0, 5.0))
    # Obround pad centered at (25, 5), 4mm wide
    assert geom.contains(Point(26.8, 5.0))


def test_aperture_macro_roundrect_and_region(tmp_path: Path) -> None:
    gbr = tmp_path / "macro_region.gbr"
    gbr.write_text(
        """\
%FSLAX46Y46*%
%MOMM*%
%AMRoundRect*
0 RoundRect macro*
1,1,$1,-$2,-$3*
1,1,$1,$2,-$3*
1,1,$1,$2,$3*
1,1,$1,-$2,$3*
21,1,$2x2+$1,$3x2,0,0,0*
21,1,$2x2,$3x2+$1,0,0,0*%
%ADD20RoundRect,0.500000X1.000000X0.500000*%
%LPD*%
D20*
X10000000Y10000000D03*
G36*
G01*
X20000000Y0D02*
X30000000Y0D01*
X30000000Y10000000D01*
X20000000Y10000000D01*
X20000000Y0D01*
G37*
M02*
""",
        encoding="utf-8",
    )
    geom = parse_copper_gerber(gbr)
    assert not geom.is_empty
    # Region is 10x10 = 100 mm^2; RoundRect is roughly 2.5 x 1.5 ≈ 3.7 mm^2
    assert 102.5 < geom.area < 104.5


def test_edge_cuts_with_arc_and_interior_cutout(tmp_path: Path) -> None:
    gbr = tmp_path / "edge.gbr"
    # 40x30mm board with a 5mm rounded corner at top-right and an 8x6mm interior slot cutout
    gbr.write_text(
        """\
%FSLAX46Y46*%
%MOMM*%
%ADD10C,0.050000*%
%LPD*%
D10*
G75*
G01*
X0Y0D02*
X40000000Y0D01*
X40000000Y25000000D01*
G03*
X35000000Y30000000I-5000000J0D01*
G01*
X0Y30000000D01*
X0Y0D01*
X10000000Y10000000D02*
X18000000Y10000000D01*
X18000000Y16000000D01*
X10000000Y16000000D01*
X10000000Y10000000D01*
M02*
""",
        encoding="utf-8",
    )
    edge = parse_edge_cuts_gerber(gbr)
    # Full 40x30 = 1200 minus corner (5*5 - pi*25/4 = 5.365) = 1194.635
    expected_area = 40.0 * 30.0 - (25.0 - math.pi * 25.0 / 4.0)
    assert abs(edge.exterior.area - expected_area) < 0.25
    assert len(edge.cutouts) == 1
    assert abs(edge.cutouts[0].area - 48.0) < 0.05


def test_inch_units_gerber(tmp_path: Path) -> None:
    gbr = tmp_path / "inch.gbr"
    gbr.write_text(
        """\
%FSLAX24Y24*%
%MOIN*%
%ADD10C,0.1000*%
%LPD*%
D10*
X10000Y10000D03*
M02*
""",
        encoding="utf-8",
    )
    geom = parse_copper_gerber(gbr)
    # 0.1 inch dia = 2.54 mm -> area = pi * 1.27^2 ≈ 5.067 mm^2
    assert abs(geom.area - math.pi * (1.27**2)) < 0.15
    cx, cy = geom.centroid.x, geom.centroid.y
    assert abs(cx - 25.4) < 0.05
    assert abs(cy - 25.4) < 0.05


def test_modal_flash_and_g02_g74_arcs(tmp_path: Path) -> None:
    from shapely.geometry import Point

    # Modal D03: second coordinate line omits D03 and must flash, NOT draw a trace
    gbr = tmp_path / "modal.gbr"
    gbr.write_text(
        """\
%FSLAX46Y46*%
%MOMM*%
%ADD10C,2.000000*%
%LPD*%
D10*
X5000000Y5000000D03*
X15000000Y5000000*
M02*
""",
        encoding="utf-8",
    )
    copper = parse_copper_gerber(gbr)
    assert copper.contains(Point(5.0, 5.0))
    assert copper.contains(Point(15.0, 5.0))
    assert not copper.contains(Point(10.0, 5.0))

    # G74 single-quadrant G02 CW quarter-circle corner on a 20x20 board (r=5mm at top-left)
    edge_gbr = tmp_path / "g74_edge.gbr"
    edge_gbr.write_text(
        """\
%FSLAX46Y46*%
%MOMM*%
%ADD10C,0.050000*%
%LPD*%
D10*
G74*
G01*
X0Y0D02*
X0Y15000000D01*
G02*
X5000000Y20000000I5000000J0D01*
G01*
X20000000Y20000000D01*
X20000000Y0D01*
X0Y0D01*
M02*
""",
        encoding="utf-8",
    )
    edge = parse_edge_cuts_gerber(edge_gbr)
    expected_area = 20.0 * 20.0 - (25.0 - math.pi * 25.0 / 4.0)
    assert abs(edge.exterior.area - expected_area) < 0.25
