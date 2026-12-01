"""End-to-end tests for Carbide Motion G-code output, zero-gouge verification, previews, and CLI."""

from __future__ import annotations

import json
import re
from pathlib import Path

from shapely.geometry import LineString

from kicad_to_carbide.cli import main
from kicad_to_carbide.config import JobConfig
from kicad_to_carbide.gerber import parse_copper_gerber, parse_edge_cuts_gerber


def _write_sample_kicad_board(
    base_dir: Path,
    *,
    two_sided: bool = True,
    tight_gap_mm: float = 0.45,
) -> dict[str, Path]:
    """Write realistic KiCad RS-274X Gerbers + Excellon drill files to base_dir."""
    # Edge.Cuts: 45 x 30 mm board placed at KiCad coordinates (100..145, 50..80)
    edge = base_dir / "demo-Edge_Cuts.gbr"
    edge.write_text(
        """\
%FSLAX46Y46*%
%MOMM*%
%ADD10C,0.050000*%
%LPD*%
D10*
G01*
X100000000Y50000000D02*
X145000000Y50000000D01*
X145000000Y80000000D01*
X100000000Y80000000D01*
X100000000Y50000000D01*
M02*
""",
        encoding="utf-8",
    )

    # Front copper: two parallel pads separated by tight_gap_mm + trace + THT pads
    # Pad A center x=112 (width 2mm -> [111..113]); Pad B left edge = 113 + tight_gap_mm
    pad_b_cx = int(round((113.0 + tight_gap_mm + 1.0) * 1_000_000))
    front = base_dir / "demo-F_Cu.gbr"
    front.write_text(
        f"""\
%FSLAX46Y46*%
%MOMM*%
%ADD10R,2.000000X3.000000*%
%ADD11C,1.800000*%
%ADD12C,0.500000*%
%LPD*%
D10*
X112000000Y65000000D03*
X{pad_b_cx}Y65000000D03*
D11*
X130000000Y65000000D03*
X135000000Y65000000D03*
D12*
G01*
X{pad_b_cx}Y65000000D02*
X130000000Y65000000D01*
M02*
""",
        encoding="utf-8",
    )

    paths: dict[str, Path] = {"edge": edge, "front": front}

    if two_sided:
        back = base_dir / "demo-B_Cu.gbr"
        back.write_text(
            """\
%FSLAX46Y46*%
%MOMM*%
%ADD10C,2.000000*%
%ADD11C,0.600000*%
%LPD*%
D10*
X130000000Y65000000D03*
X135000000Y65000000D03*
D11*
G01*
X130000000Y65000000D02*
X135000000Y65000000D01*
M02*
""",
            encoding="utf-8",
        )
        paths["back"] = back

    pth = base_dir / "demo-PTH.drl"
    pth.write_text(
        """\
M48
FMAT,2
METRIC
T1C0.400
T2C0.800
T3C1.000
%
G90
G05
T1
X112.000Y65.000
T2
X130.000Y65.000
T3
X135.000Y65.000
T0
M30
""",
        encoding="utf-8",
    )

    npth = base_dir / "demo-NPTH.drl"
    npth.write_text(
        """\
M48
FMAT,2
METRIC
T1C3.200
%
G90
G05
T1
X104.000Y54.000
X141.000Y76.000
T0
M30
""",
        encoding="utf-8",
    )
    paths["pth"] = pth
    paths["npth"] = npth
    return paths


def _assert_grbl_carbide_valid(gcode: str) -> None:
    """Verify Carbide Motion / GRBL 1.1 compliance."""
    assert "G90" in gcode
    assert "G21" in gcode
    assert "G17" in gcode
    assert "G54" in gcode
    assert "M05" in gcode
    assert "M02" in gcode
    assert re.search(r"M6 T\d+", gcode)
    assert re.search(r"\(TOOL/(MILL|CHAMFER),", gcode)
    assert re.search(r"M03 S\d+", gcode)
    assert re.search(r"G04 P\d+\.\d+", gcode)

    # Disallow GRBL-unsupported canned cycles and cutter comp
    for forbidden in ("G81", "G82", "G83", "G41", "G42", "G43"):
        assert not re.search(rf"\b{forbidden}\b", gcode), f"Forbidden G-code {forbidden} found"


def _verify_zero_copper_gouge(
    gcode: str,
    copper_geom,
    cfg: JobConfig,
    copper_z: float = -0.10,
) -> None:
    """Parse emitted G-code moves at copper_z and verify no cut gouges the copper geometry."""
    cur_tool: int | None = None
    x, y, z = 0.0, 0.0, 5.0
    checked_segments = 0

    for line in gcode.splitlines():
        line = line.strip()
        if not line or line.startswith("("):
            continue
        m_tool = re.match(r"M6 T(\d+)", line)
        if m_tool:
            cur_tool = int(m_tool.group(1))
            continue

        if line.startswith(("G0 ", "G1 ")):
            is_cut = line.startswith("G1 ")
            mx = re.search(r"X([+-]?[0-9.]+)", line)
            my = re.search(r"Y([+-]?[0-9.]+)", line)
            mz = re.search(r"Z([+-]?[0-9.]+)", line)
            nx = float(mx.group(1)) if mx else x
            ny = float(my.group(1)) if my else y
            nz = float(mz.group(1)) if mz else z

            if is_cut and cur_tool is not None and abs(z - copper_z) < 0.01 and abs(nz - copper_z) < 0.01:
                if (nx != x) or (ny != y):
                    tool = cfg.get_tool(cur_tool)
                    eff_r = tool.effective_diameter(cfg.copper_cut_depth_mm) / 2.0
                    seg = LineString([(x, y), (nx, ny)])
                    dist = seg.distance(copper_geom)
                    # Allow tiny polygon-simplification tolerance (0.015 mm)
                    assert dist >= eff_r - 0.015, (
                        f"Tool T{cur_tool} (R={eff_r:.3f}mm) gouged copper! "
                        f"Segment ({x:.3f},{y:.3f})->({nx:.3f},{ny:.3f}) distance={dist:.4f}mm"
                    )
                    checked_segments += 1

            x, y, z = nx, ny, nz

    assert checked_segments > 0, "Expected to verify at least one copper rubout segment"


def test_end_to_end_two_sided_cli_and_zero_gouge(tmp_path: Path) -> None:
    files = _write_sample_kicad_board(tmp_path, two_sided=True, tight_gap_mm=0.45)
    out_dir = tmp_path / "out"

    rc = main(
        [
            "--front",
            str(files["front"]),
            "--back",
            str(files["back"]),
            "--edge",
            str(files["edge"]),
            "--drill",
            str(files["pth"]),
            "--drill",
            str(files["npth"]),
            "-o",
            str(out_dir),
        ]
    )
    assert rc == 0

    top_nc = out_dir / "top.nc"
    bot_nc = out_dir / "bottom.nc"
    top_svg = out_dir / "top_preview.svg"
    bot_svg = out_dir / "bottom_preview.svg"
    report_json = out_dir / "report.json"

    for p in (top_nc, bot_nc, top_svg, bot_svg, report_json):
        assert p.exists(), f"Expected output file missing: {p}"

    top_gcode = top_nc.read_text(encoding="utf-8")
    bot_gcode = bot_nc.read_text(encoding="utf-8")
    _assert_grbl_carbide_valid(top_gcode)
    _assert_grbl_carbide_valid(bot_gcode)

    # Top side should have helical bores (G2) for alignment pins + 3.2mm mounting holes
    assert "G2 " in top_gcode
    assert "Alignment pin holes" in top_gcode
    assert "Edge.Cuts board cutout" not in top_gcode
    # Bottom side should perform the Edge.Cuts board cutout
    assert "Edge.Cuts board cutout" in bot_gcode

    # Verify zero copper gouge on top side against normalized copper geometry
    from shapely import affinity

    edge = parse_edge_cuts_gerber(files["edge"])
    front_raw = parse_copper_gerber(files["front"])
    minx, miny, _, _ = edge.exterior.bounds
    front_norm = affinity.translate(front_raw, xoff=-minx, yoff=-miny)
    _verify_zero_copper_gouge(top_gcode, front_norm, JobConfig(material="fr1"))

    # Verify SVG & report.json
    assert "<svg" in top_svg.read_text(encoding="utf-8")
    assert "<svg" in bot_svg.read_text(encoding="utf-8")

    report = json.loads(report_json.read_text(encoding="utf-8"))
    assert report["is_two_sided"] is True
    assert report["board_size_mm"] == {"width": 45.0, "height": 30.0}
    assert len(report["sides"]) == 2
    assert len(report["sides"][0]["alignment_pins_milled"]) == 2
    assert report["sides"][1]["alignment_pins_milled"] == []
    assert report["estimated_total_time_s"] > 0


def test_one_sided_with_tabs_and_split_by_tool(tmp_path: Path) -> None:
    files = _write_sample_kicad_board(tmp_path, two_sided=False, tight_gap_mm=0.45)
    out_dir = tmp_path / "out_split"

    rc = main(
        [
            "--front",
            str(files["front"]),
            "--edge",
            str(files["edge"]),
            "--drill",
            str(files["pth"]),
            "--material",
            "fr4",
            "--tabs",
            "--tab-count",
            "4",
            "--tab-width",
            "3.0",
            "--tab-height",
            "0.6",
            "--split-by-tool",
            "-o",
            str(out_dir),
        ]
    )
    assert rc == 0

    report = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert report["material"] == "fr4"
    assert report["is_two_sided"] is False
    side_rep = report["sides"][0]
    assert len(side_rep["holding_tabs"]) == 4

    # Each split file has exactly one M6 tool change
    nc_files = [out_dir / name for name in side_rep["gcode_files"]]
    assert len(nc_files) == len(side_rep["tool_sequence"])
    for nf in nc_files:
        text = nf.read_text(encoding="utf-8")
        _assert_grbl_carbide_valid(text)
        assert len(re.findall(r"M6 T\d+", text)) == 1

    # Cutout file (last split file, T112) must lift Z to tab_z = -(1.6 - 0.6) = -1.000 during final pass
    cutout_text = nc_files[-1].read_text(encoding="utf-8")
    assert "Z-1.000" in cutout_text
    assert "Z-1.750" in cutout_text


def test_dump_config_roundtrip_and_strict_unmillable_exit_code(tmp_path: Path, capsys) -> None:
    # 1. Dump default config to TOML and modify a value
    rc = main(["--dump-config", "--material", "fr1"])
    assert rc == 0
    toml_text = capsys.readouterr().out
    assert "[tools.302]" in toml_text
    assert "[tools.404]" in toml_text

    cfg_path = tmp_path / "custom.toml"
    cfg_path.write_text(toml_text.replace("copper_cut_depth_mm = 0.1", "copper_cut_depth_mm = 0.12"), encoding="utf-8")

    # 2. Create a board with an impossible 0.10mm gap and run with --strict + --config
    files = _write_sample_kicad_board(tmp_path, two_sided=False, tight_gap_mm=0.10)
    out_dir = tmp_path / "out_strict"
    rc_strict = main(
        [
            "--config",
            str(cfg_path),
            "--front",
            str(files["front"]),
            "--edge",
            str(files["edge"]),
            "--strict",
            "-o",
            str(out_dir),
        ]
    )
    assert rc_strict == 2

    report = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert report["copper_cut_depth_mm"] == 0.12
    assert report["sides"][0]["has_unmillable_bridges"] is True
    assert any(w["code"] == "UNMILLABLE_CLEARANCE" for w in report["warnings"])

    svg = (out_dir / "top_preview.svg").read_text(encoding="utf-8")
    assert "#ff006e" in svg
    assert "UNMILLABLE BRIDGE" in svg


def test_tool_change_always_emits_explicit_xy_after_m6() -> None:
    from kicad_to_carbide.gcode import _GCodeWriter
    from kicad_to_carbide.toolpaths import PeckDrillOp, PolylineOp

    cfg = JobConfig(material="fr1")
    w = _GCodeWriter(cfg)

    # Tool 1 starts right at (0.0, 0.0) and ends at (10.0, 5.0)
    w.tool_change(cfg.get_tool(302))
    w.emit_polyline(PolylineOp("rubout", [(0.0, 0.0), (10.0, 5.0)], [-0.10], 220.0, 50.0, False))

    # Tool 2 starts at the exact same (10.0, 5.0) where Tool 1 ended
    w.tool_change(cfg.get_tool(408))
    w.emit_peck_drill(PeckDrillOp("drill", 10.0, 5.0, -1.9, 0.6, 75.0))

    lines = w.lines
    m6_indices = [i for i, ln in enumerate(lines) if ln.startswith("M6 T")]
    assert len(m6_indices) == 2

    # First XY G0 after EACH M6 must explicitly contain BOTH X and Y
    for idx in m6_indices:
        first_xy = next(ln for ln in lines[idx + 1 :] if ln.startswith("G0 ") and ("X" in ln or "Y" in ln))
        assert "X" in first_xy and "Y" in first_xy, f"Missing axis after M6: {first_xy}"

    # Final peck must retract directly to z_retract without a redundant G0 Z0.500 right before G0 Z2.000
    joined = "\n".join(lines)
    assert "G0 Z0.500\nG0 Z2.000" not in joined


def test_config_validation_rejects_unsafe_values(tmp_path: Path, capsys) -> None:
    files = _write_sample_kicad_board(tmp_path, two_sided=False)
    out_dir = tmp_path / "out_bad"

    # Bad CLI numeric override
    rc = main(["--front", str(files["front"]), "--edge", str(files["edge"]), "--thickness", "0", "-o", str(out_dir)])
    assert rc == 1
    assert "invalid configuration" in capsys.readouterr().err

    # Bad TOML tool feed_mm_min = 0
    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text("[tools.112]\nfeed_mm_min = 0.0\n", encoding="utf-8")
    rc2 = main(["--config", str(bad_toml), "--front", str(files["front"]), "--edge", str(files["edge"]), "-o", str(out_dir)])
    assert rc2 == 1
    assert "invalid configuration" in capsys.readouterr().err


def test_slots_interior_cutout_and_center_origin_end_to_end(tmp_path: Path) -> None:
    # 40x30 board with an 8x6 interior cutout + narrow (0.8mm) and wide (2.4mm) G85 slots
    edge = tmp_path / "slot-Edge_Cuts.gbr"
    edge.write_text(
        """\
%FSLAX46Y46*%
%MOMM*%
%ADD10C,0.050000*%
%LPD*%
D10*
G01*
X0Y0D02*
X40000000Y0D01*
X40000000Y30000000D01*
X0Y30000000D01*
X0Y0D01*
X16000000Y12000000D02*
X24000000Y12000000D01*
X24000000Y18000000D01*
X16000000Y18000000D01*
X16000000Y12000000D01*
M02*
""",
        encoding="utf-8",
    )
    front = tmp_path / "slot-F_Cu.gbr"
    front.write_text(
        """\
%FSLAX46Y46*%
%MOMM*%
%ADD10C,2.000000*%
%LPD*%
D10*
X6000000Y6000000D03*
M02*
""",
        encoding="utf-8",
    )
    drl = tmp_path / "slot-PTH.drl"
    drl.write_text(
        """\
M48
METRIC
T1C0.800
T2C2.400
%
T1
X8.000Y24.000G85X12.000Y24.000
T2
X28.000Y24.000G85X33.000Y24.000
M30
""",
        encoding="utf-8",
    )

    out_dir = tmp_path / "out_slots"
    rc = main(
        [
            "--front",
            str(front),
            "--edge",
            str(edge),
            "--drill",
            str(drl),
            "--origin",
            "center",
            "-o",
            str(out_dir),
        ]
    )
    assert rc == 0

    gcode = (out_dir / "top.nc").read_text(encoding="utf-8")
    _assert_grbl_carbide_valid(gcode)
    assert "Routed slots" in gcode
    assert "Edge.Cuts board cutout [2 paths]" in gcode

    # With --origin center on 40x30 board: interior cutout is inside [-4..4, -3..3],
    # while exterior perimeter reaches X <= -20.7 and X >= +20.7. Verify interior runs BEFORE exterior!
    cut_sec = gcode.split("Edge.Cuts board cutout")[1]
    xs = [float(m) for m in re.findall(r"X([+-]?[0-9.]+)", cut_sec)]
    first_ext_idx = next(i for i, x in enumerate(xs) if abs(x) > 15.0)
    assert first_ext_idx > 4, "Interior cutout must be milled before exterior board perimeter"
    assert min(xs) < -20.0 and max(xs) > 20.0
