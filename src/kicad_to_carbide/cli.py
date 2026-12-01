"""Command-line interface for kicad-to-carbide."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from kicad_to_carbide import __version__
from kicad_to_carbide.config import (
    JobConfig,
    dump_config_toml,
    load_config_from_toml,
    validate_config,
)
from kicad_to_carbide.excellon import DrillData, parse_excellon_files
from kicad_to_carbide.gcode import GeneratedGCodeFile, generate_gcode_files, write_gcode_files
from kicad_to_carbide.geometry import prepare_board_job
from kicad_to_carbide.gerber import parse_copper_gerber, parse_edge_cuts_gerber
from kicad_to_carbide.planner import plan_side
from kicad_to_carbide.preview import write_preview_and_report
from kicad_to_carbide.toolpaths import SideToolpaths, generate_side_toolpaths


def _fmt_duration(seconds: float) -> str:
    s = int(round(seconds))
    mins, rem = divmod(s, 60)
    if mins >= 60:
        hrs, mins = divmod(mins, 60)
        return f"{hrs}h {mins:02d}m {rem:02d}s"
    return f"{mins}m {rem:02d}s"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="kicad-to-carbide",
        description=(
            "Convert exported KiCad Gerber + Excellon drill files directly into "
            "Carbide Motion GRBL 1.1 G-code for Carbide 3D Nomad CNC machines."
        ),
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    # Explicit Gerber / Excellon inputs
    inp = p.add_argument_group("input files (explicit paths)")
    inp.add_argument("--front", type=Path, help="Front copper Gerber file (F_Cu)")
    inp.add_argument("--back", type=Path, help="Back copper Gerber file (B_Cu)")
    inp.add_argument("--edge", type=Path, help="Board outline Gerber file (Edge_Cuts)")
    inp.add_argument(
        "--drill",
        type=Path,
        action="append",
        default=[],
        help="Excellon drill file (.drl); may be passed multiple times (e.g., PTH and NPTH)",
    )

    # Output
    out = p.add_argument_group("output")
    out.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("carbide_out"),
        help="Output directory for .nc G-code, SVG previews, and report.json (default: ./carbide_out)",
    )
    out.add_argument(
        "--split-by-tool",
        action="store_true",
        default=None,
        help="Emit separate .nc files per tool load instead of one combined multi-tool file per side",
    )

    # Material & board parameters
    mat = p.add_argument_group("material & board")
    mat.add_argument(
        "--material",
        choices=("fr1", "fr4"),
        default=None,
        help="Built-in Nomad speeds/feeds preset (default: fr1)",
    )
    mat.add_argument(
        "--thickness",
        type=float,
        default=None,
        help="PCB thickness in mm (default: 1.6)",
    )
    mat.add_argument(
        "--copper-depth",
        type=float,
        default=None,
        help="Copper rubout cut depth in mm (default: 0.10)",
    )
    mat.add_argument(
        "--origin",
        choices=("bottom-left", "center"),
        default=None,
        help="Work X/Y=0 origin relative to Edge.Cuts (default: bottom-left)",
    )

    # Tool selection & optimization
    tools = p.add_argument_group("tooling & optimization")
    tools.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional TOML config file overriding tool library and job settings",
    )
    tools.add_argument(
        "--dump-config",
        action="store_true",
        help="Print default TOML configuration for the chosen --material preset and exit",
    )
    tools.add_argument(
        "--vbit",
        choices=("auto", "60", "90"),
        default=None,
        help="Finishing V-bit selection: auto (widest that isolates), 60, or 90 (default: auto)",
    )
    tools.add_argument(
        "--tool-change-penalty",
        type=float,
        default=None,
        help="Tool-change time penalty in seconds used by the optimizer (default: 90)",
    )
    tools.add_argument(
        "--helical-threshold",
        type=int,
        default=None,
        help="Max mid-size holes (0.90-1.65mm) to helical-bore with #122 before loading a drill bit (default: 12)",
    )

    # 2-sided alignment
    align = p.add_argument_group("2-sided alignment")
    align.add_argument(
        "--alignment",
        choices=("pins", "none"),
        default=None,
        help="2-sided alignment mode: symmetric auto-placed pins or none (default: pins)",
    )
    align.add_argument(
        "--flip-axis",
        choices=("x", "y"),
        default=None,
        help="Flip axis for bottom side mirroring: x (left-to-right) or y (top-to-bottom) (default: x)",
    )
    align.add_argument(
        "--flip-axis-pos",
        type=float,
        default=None,
        help="Explicit flip axis coordinate in mm (defaults to board center)",
    )
    align.add_argument(
        "--pin-diameter",
        type=float,
        default=None,
        help='Alignment dowel pin diameter in mm (default: 3.175 = 1/8")',
    )
    align.add_argument(
        "--pin-margin",
        type=float,
        default=None,
        help="Margin outside board outline for alignment pin centers in mm (default: 5.0)",
    )

    # Holding tabs
    tabs = p.add_argument_group("Edge.Cuts holding tabs (default: tabless for tape hold-down)")
    tabs.add_argument(
        "--tabs",
        action="store_true",
        default=None,
        help="Enable holding tabs along Edge.Cuts perimeter",
    )
    tabs.add_argument(
        "--tab-count",
        type=int,
        default=None,
        help="Number of holding tabs when --tabs is enabled (default: 4)",
    )
    tabs.add_argument(
        "--tab-width",
        type=float,
        default=None,
        help="Width of each holding tab in mm (default: 3.0)",
    )
    tabs.add_argument(
        "--tab-height",
        type=float,
        default=None,
        help="Remaining material height of each holding tab in mm (default: 0.6)",
    )

    # Verification
    p.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 2 if any error-severity CAM warning (e.g., UNMILLABLE_CLEARANCE) occurs",
    )

    return p


def _apply_cli_overrides(cfg: JobConfig, args: argparse.Namespace) -> JobConfig:
    if args.thickness is not None:
        cfg.board_thickness_mm = args.thickness
    if args.copper_depth is not None:
        cfg.copper_cut_depth_mm = args.copper_depth
    if args.origin is not None:
        cfg.origin = args.origin
    if args.vbit is not None:
        cfg.vbit_preference = args.vbit
    if args.tool_change_penalty is not None:
        cfg.tool_change_penalty_s = args.tool_change_penalty
    if args.helical_threshold is not None:
        cfg.helical_hole_threshold = args.helical_threshold
    if args.split_by_tool is not None:
        cfg.split_by_tool = args.split_by_tool

    if args.alignment is not None:
        cfg.alignment.mode = args.alignment
    if args.flip_axis is not None:
        cfg.alignment.flip_axis = args.flip_axis
    if args.flip_axis_pos is not None:
        cfg.alignment.flip_axis_pos_mm = args.flip_axis_pos
    if args.pin_diameter is not None:
        cfg.alignment.pin_diameter_mm = args.pin_diameter
    if args.pin_margin is not None:
        cfg.alignment.pin_margin_mm = args.pin_margin

    if args.tabs is not None:
        cfg.tabs.enabled = args.tabs
    if args.tab_count is not None:
        cfg.tabs.count = args.tab_count
    if args.tab_width is not None:
        cfg.tabs.width_mm = args.tab_width
    if args.tab_height is not None:
        cfg.tabs.height_mm = args.tab_height

    return cfg


def _print_console_summary(report: dict, output_dir: Path) -> None:
    bw = report["board_size_mm"]["width"]
    bh = report["board_size_mm"]["height"]
    sw = report["min_stock_size_mm"]["width"]
    sh = report["min_stock_size_mm"]["height"]
    sided = "2-sided" if report["is_two_sided"] else "1-sided"

    print(f"kicad-to-carbide — {sided} PCB ({report['material'].upper()} {report['board_thickness_mm']:.2f} mm)")
    print(f"  Board size : {bw:.2f} x {bh:.2f} mm")
    print(f"  Min stock  : {sw:.1f} x {sh:.1f} mm")
    print(f"  Origin     : X/Y=0 at {report['origin']} of Edge.Cuts | Z=0 at top of copper")
    print(f"  Output dir : {output_dir.resolve()}")
    print()

    for side in report["sides"]:
        files_str = ", ".join(side["gcode_files"])
        tools_str = " -> ".join(f"T{tid}" for tid in side["tool_sequence"])
        print(
            f"  [{side['side'].upper()}] {files_str}  "
            f"({len(side['tool_sequence'])} tools, {side['tool_changes']} changes, "
            f"est. {_fmt_duration(side['estimated_time_s'])})"
        )
        print(f"        Tool order : {tools_str}")
        print(f"        Preview    : {side['preview_svg']}")
        if side["alignment_pins_milled"]:
            pins_fmt = ", ".join(f"({p['x']:.2f}, {p['y']:.2f})" for p in side["alignment_pins_milled"])
            print(f"        Align pins : {pins_fmt}")
        if side["holding_tabs"]:
            print(f"        Cutout tabs: {len(side['holding_tabs'])} tab(s)")
        if side["hole_mapping"]:
            print("        Holes      :")
            for hm in side["hole_mapping"]:
                print(
                    f"          - {hm['count']:>3d}x Ø{hm['nominal_diameter_mm']:.2f}mm -> "
                    f"T{hm['tool_id']} ({hm['method']})"
                )

    print()
    print(
        f"  Total: {report['total_tool_changes']} tool change(s) | "
        f"Est. time: {_fmt_duration(report['estimated_total_time_s'])} | "
        f"Report: report.json"
    )

    if report["warnings"]:
        print()
        print("  CAM Diagnostics:")
        for w in report["warnings"]:
            print(f"    [{w['severity'].upper():7s}] ({w['side']}/{w['code']}) {w['message']}")


def run_job(args: argparse.Namespace) -> int:
    # Load configuration
    try:
        if args.config is not None:
            if not args.config.exists():
                print(f"Error: config file not found: {args.config}", file=sys.stderr)
                return 1
            cfg = load_config_from_toml(args.config, material_override=args.material)
        else:
            cfg = JobConfig(material=args.material or "fr1")

        cfg = _apply_cli_overrides(cfg, args)
        validate_config(cfg)
    except ValueError as exc:
        print(f"Error: invalid configuration: {exc}", file=sys.stderr)
        return 1

    if args.dump_config:
        print(dump_config_toml(cfg), end="")
        return 0

    # Validate explicit inputs
    if args.edge is None:
        print("Error: --edge <Edge_Cuts.gbr> is required.", file=sys.stderr)
        return 1
    if args.front is None and args.back is None:
        print("Error: at least one of --front or --back must be provided.", file=sys.stderr)
        return 1

    for flag, path in (("--edge", args.edge), ("--front", args.front), ("--back", args.back)):
        if path is not None and not path.exists():
            print(f"Error: {flag} file not found: {path}", file=sys.stderr)
            return 1
    for dp in args.drill:
        if not dp.exists():
            print(f"Error: --drill file not found: {dp}", file=sys.stderr)
            return 1

    # Parse inputs & normalize board geometry
    try:
        edge_cuts = parse_edge_cuts_gerber(args.edge)
        front_copper = parse_copper_gerber(args.front) if args.front is not None else None
        back_copper = parse_copper_gerber(args.back) if args.back is not None else None
        drills = parse_excellon_files(args.drill) if args.drill else DrillData()
        board = prepare_board_job(edge_cuts, front_copper, back_copper, drills, cfg)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    # Plan, generate toolpaths, and postprocess G-code
    side_toolpaths: list[SideToolpaths] = []
    gcode_by_side: dict[str, list[GeneratedGCodeFile]] = {}
    all_gcode_files: list[GeneratedGCodeFile] = []

    for side_geom in board.sides:
        plan = plan_side(side_geom, cfg)
        stp = generate_side_toolpaths(plan, cfg)
        side_toolpaths.append(stp)
        gfiles = generate_gcode_files(stp, board, cfg)
        gcode_by_side[side_geom.side] = gfiles
        all_gcode_files.extend(gfiles)

    # Write G-code, SVG previews, and report.json
    write_gcode_files(all_gcode_files, args.output)
    _, _, report = write_preview_and_report(board, side_toolpaths, gcode_by_side, cfg, args.output)

    _print_console_summary(report, args.output)

    if args.strict and any(w["severity"] == "error" for w in report["warnings"]):
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return run_job(args)


if __name__ == "__main__":
    raise SystemExit(main())
