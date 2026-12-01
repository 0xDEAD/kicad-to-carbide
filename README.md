# kicad-to-carbide

Direct KiCad Gerber + Excellon drill to **Carbide Motion–compatible GRBL 1.1 G-code** CAM postprocessor for Carbide 3D Nomad CNC machines (BitSetter + software-controlled spindle).

- **Full copper rubout** with automatic multi-tool rest machining (`#302` 60° V-bit, `#301` 90° V-bit, `#122` 1/32" endmill, `#112` 1/16" endmill)
- **Tool-change optimization** across copper clearing, drilling (`#404`, `#408`, `#410`, `#412` drills + helical boring with `#122`/`#112`), alignment pins, and perimeter cutout
- **1-sided and 2-sided PCB support** with symmetric auto-placed alignment pins or custom flip-axis mode
- **Pre-cut verification** via per-side SVG toolpath previews (with unmillable clearance highlights) and a structured `report.json`

See [docs/DESIGN.md](docs/DESIGN.md) for the full architecture and specification.

## Installation

```bash
uv sync --extra dev
```

Or with `pip`:

```bash
pip install -e ".[dev]"
```

## Usage

### 1-Sided PCB (Front Copper Only)

```bash
uv run kicad-to-carbide \
  --front gerbers/board-F_Cu.gbr \
  --edge gerbers/board-Edge_Cuts.gbr \
  --drill gerbers/board-PTH.drl \
  --drill gerbers/board-NPTH.drl \
  -o out/
```

### 2-Sided PCB (with Symmetric Alignment Pins)

```bash
uv run kicad-to-carbide \
  --front gerbers/board-F_Cu.gbr \
  --back gerbers/board-B_Cu.gbr \
  --edge gerbers/board-Edge_Cuts.gbr \
  --drill gerbers/board-PTH.drl \
  -o out/
```

### Common Options

```bash
# Use FR4 speeds/feeds preset and add 4 holding tabs
uv run kicad-to-carbide \
  --front board-F_Cu.gbr --edge board-Edge_Cuts.gbr \
  --material fr4 --tabs --tab-count 4 --tab-width 3.0 --tab-height 0.6 \
  -o out/

# Emit separate G-code files per tool
uv run kicad-to-carbide \
  --front board-F_Cu.gbr --edge board-Edge_Cuts.gbr \
  --split-by-tool -o out/

# Export the built-in TOML tool & job configuration for customization
uv run kicad-to-carbide --dump-config > my-nomad.toml
uv run kicad-to-carbide --config my-nomad.toml \
  --front board-F_Cu.gbr --edge board-Edge_Cuts.gbr -o out/
```

## Agent Skill

An Agent Skills–compatible skill for AI coding/EDA agents designing KiCad boards for Carbide CNC milling is included at [skills/kicad-to-carbide/SKILL.md](skills/kicad-to-carbide/SKILL.md). It covers CNC-machinable KiCad design rules (clearances, trace widths, pad sizes, avoiding vias, hole consolidation), `kicad-cli` export commands, `kicad-to-carbide` CLI usage, and the `report.json` / SVG verification loop.

## Development & Tests

```bash
uv run pytest
```
