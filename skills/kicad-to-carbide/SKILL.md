---
name: kicad-to-carbide
description: >
  Design CNC-machinable KiCad PCBs for Carbide 3D Nomad mills, export Gerber and
  Excellon files with kicad-cli, and generate Carbide Motion GRBL 1.1 G-code with
  kicad-to-carbide. Use when designing, laying out, reviewing, or postprocessing a
  KiCad PCB intended for Carbide CNC prototyping.
---

# KiCad to Carbide CNC Prototyping

Use this skill whenever designing a KiCad PCB for milling on a Carbide 3D Nomad (BitSetter + software spindle) or converting KiCad exports to Carbide Motion G-code with `kicad-to-carbide`.

## 1. KiCad Design Rules for Carbide CNC Machinability

`kicad-to-carbide` always performs **full copper rubout** using a fixed tool library (`#112` 1/16", `#122` 1/32", `#301` 90° V, `#302` 60° V, and `#404`/`#408`/`#410`/`#412` drills) and optimizes for the fewest tool changes. Set KiCad Board Setup → Design Rules to match these constraints before routing.

### Clearances & Trace Widths

| Rule | Absolute Min | Recommended | Why |
| --- | --- | --- | --- |
| Copper-to-copper clearance | `0.25 mm` | `0.35 mm` (or `0.85 mm`) | `#302` 60° V-bit cuts `0.215 mm` wide at `0.10 mm` depth (+`0.02 mm` margin); `>= 0.35 mm` allows the sturdier `#301` 90° V-bit (`0.30 mm`); `>= 0.85 mm` lets `#122` (1/32") finish with no V-bit tool change. |
| Track width | `0.40 mm` | `0.50–0.80 mm` | Thin tracks (`< 0.35 mm`) lift or break if board warpage deepens the V-bit cut slightly. |
| Copper-to-edge clearance | `0.50 mm` | `0.80 mm` | Keeps traces clear of `Edge.Cuts` milling and rubout edge overcut (`0.25 mm`). |
| THT pad annular ring | `0.40 mm` | `0.50–0.65 mm` | Milled boards have **no plated barrels** to anchor pads; use generous pads (`>= 1.8 mm` OD for `0.8 mm` holes, `>= 2.2 mm` OD for `1.0 mm` holes) or ovals. |

### Avoid Vias (Critical for Prototyping Speed)

Milled PCBs have **no plated through-holes**. Every via requires manually threading, cutting, and soldering a wire jumper on both sides, which is slow, fragile, and impossible to solder underneath flush components.

- **Prefer 1-sided routing** whenever possible:
  - SMD-heavy boards: route everything on `F.Cu` (`--front` only).
  - THT-heavy boards: route everything on `B.Cu` (`--back` only; `kicad-to-carbide` mirrors it automatically for face-up milling).
- **Use 0 Ω resistors (1206 / `3216Metric` or larger) or wire-bridge jumpers** on the top side instead of going 2-sided just to cross 1–3 signals.
- **On 2-sided boards, bridge layers through THT component leads** (resistors, diodes, open pin headers) rather than dedicated vias—never rely on soldering a top-side pad underneath a flush plastic IC socket or shrouded header.
- **If a via is unavoidable:** place it in open space (never under a footprint), use `0.8 mm` drill (`#408`, fits 24–26 AWG solid wire or rivets) with `>= 1.8 mm` pad OD (or `0.4 mm` `#404` with `>= 1.2 mm` pad OD for fine wire).

### Holes, Slots & Cutouts (Minimize Tool Changes)

- **Standard drill sizes:** use `0.4 mm` (`#404`), `0.8 mm` (`#408`), `1.0 mm` (`#410`), `1.2 mm` (`#412`), or `>= 1.7 mm` (helical-bored with `#112` 1/16", e.g., `3.2 mm` M3 mounting holes).
- **Consolidate hole diameters:** unifying THT leads to `0.8 mm` (and keeping `1.0`/`1.2 mm` holes to `<= 12` so `#122` helical-bores them) eliminates extra drill-bit tool changes.
- **Avoid off-grid drill sizes:** holes `< 0.90 mm` snap to `0.4` or `0.8 mm` and emit `DRILL_SNAPPED` warnings if off by `> 0.15 mm`.
- **Routed slots (`G85`):** make slot width `>= 0.85 mm` (`#122`) or `>= 1.65 mm` (`#112`).
- **Board outline (`Edge.Cuts`):** must form a closed loop. Interior cutouts must be wider than `1.7 mm` with inner corner radii `>= 0.85 mm` (cut with `#112` 1/16").
- **2-sided stock margin:** default symmetric alignment pins sit `5.0 mm` outside `Edge.Cuts` (Ø `3.175 mm`); leave at least `~20 mm` extra stock width beyond the board outline.

### Footprints & Copper Pours

- **Prefer hand-solderable footprints:** milled boards have no soldermask, so pick KiCad `*_HandSolder` footprint variants when available and leaded packages (`DIP`, `SOIC`, `SOT-23`, `SOT-223`, `TO-252`, `2.54 mm` headers) over leadless `QFN`/`DFN`/`BGA` or `<= 0.50 mm`-pitch ICs (pad gaps `<= 0.22 mm` fail `#302` isolation).
- **Minimum SMD passive size (`>= 32xx` metric):** default to **at least `32xx` metric** (`3216Metric` / `1206` imperial, `3225Metric` / `1210`, or larger—e.g., `R_1206_3216Metric_Pad1.30x1.75mm_HandSolder`) unless overridden by a project's specific requirements. Larger `32xx`+ passives are much easier to hand-solder, tolerate wider pads, and allow routing a trace cleanly underneath between the pads.
- **Copper zones/pours:** on a 1-sided board, avoid unnecessary ground pours that create tight gaps and thin slivers; on a 2-sided board, a large continuous `B.Cu` ground plane reduces bottom rubout time if clearance to isolated pads is `>= 0.40 mm`.

### Enforce Rules in KiCad Up Front (Fewer Verification Loops)

Always configure these limits **in KiCad before routing** so KiCad's router and DRC catch clearance, track, annular-ring, hole, and via violations immediately—rather than discovering them after exporting Gerbers and running `kicad-to-carbide`:

1. **Set hard minimums in `<project>.kicad_pro`** (`Board Setup → Design Rules → Constraints`):
   - `min_clearance`: `0.35 mm` (recommended for `#301` 90° V-bit; absolute floor `0.25 mm` for `#302` 60° V-bit)
   - `min_track_width`: `0.40 mm` (set Default netclass track width to `0.60 mm`)
   - `min_copper_edge_clearance`: `0.50 mm`
   - `min_through_hole_diameter`: `0.40 mm`
   - `min_via_annular_width`: `0.40 mm`, `min_via_diameter`: `1.80 mm`
2. **Add `<project>.kicad_dru` custom rules** to enforce CNC limits and flag vias automatically:

```lisp
(version 1)

(rule "carbide_clearance"
  (constraint clearance (min 0.35mm))
  (severity error))

(rule "carbide_track_width"
  (constraint track_width (min 0.4mm))
  (severity error))

(rule "carbide_edge_clearance"
  (constraint edge_clearance (min 0.5mm))
  (severity error))

(rule "carbide_annular_width"
  (constraint annular_width (min 0.4mm))
  (severity error))

(rule "carbide_hole_size"
  (constraint hole_size (min 0.4mm))
  (severity error))

# Use (severity error) on 1-sided boards; (severity warning) on 2-sided boards
(rule "carbide_avoid_vias"
  (constraint disallow via)
  (severity warning))
```

> **Note:** Lower `carbide_clearance` to `0.25mm` only when a required footprint cannot satisfy `0.35mm`. Keep the base minimums in `.kicad_pro` Constraints as well, because a syntax error in `.kicad_dru` causes `kicad-cli pcb drc` to silently skip the custom rules file.

---

## 2. Run KiCad DRC & Export (`kicad-cli`)

Gate on KiCad DRC **before** exporting Gerbers so layout violations are fixed in one pass:

```bash
mkdir -p build/gerbers

# 1. Run KiCad DRC first (exit code 5 means violations exist; fix before exporting)
kicad-cli pcb drc \
  --severity-all \
  --exit-code-violations \
  --format json \
  --output build/drc.json \
  board.kicad_pcb

# 2. Export copper + Edge.Cuts Gerbers (adjust --layers to F.Cu,Edge.Cuts or B.Cu,Edge.Cuts for 1-sided)
kicad-cli pcb export gerbers \
  --output build/gerbers/ \
  --layers F.Cu,B.Cu,Edge.Cuts \
  --subtract-soldermask \
  board.kicad_pcb

# 3. Export Excellon drill files in mm (creates *-PTH.drl and *-NPTH.drl when present)
kicad-cli pcb export drill \
  --output build/gerbers/ \
  --format excellon \
  --excellon-units mm \
  --excellon-zeros-format decimal \
  board.kicad_pcb
```

Verify exported filenames (`ls build/gerbers/`) before calling `kicad-to-carbide` because the CLI requires explicit file flags.

---

## 3. Generate Carbide Motion G-code

### 1-Sided PCB (Front or Back)

```bash
# Front-only (SMD)
uv run kicad-to-carbide \
  --front build/gerbers/board-F_Cu.gbr \
  --edge build/gerbers/board-Edge_Cuts.gbr \
  --drill build/gerbers/board-PTH.drl \
  --strict \
  -o build/carbide/

# Back-only (THT; automatically mirrored for face-up milling)
uv run kicad-to-carbide \
  --back build/gerbers/board-B_Cu.gbr \
  --edge build/gerbers/board-Edge_Cuts.gbr \
  --drill build/gerbers/board-PTH.drl \
  --strict \
  -o build/carbide/
```

### 2-Sided PCB (Symmetric Alignment Pins)

```bash
uv run kicad-to-carbide \
  --front build/gerbers/board-F_Cu.gbr \
  --back build/gerbers/board-B_Cu.gbr \
  --edge build/gerbers/board-Edge_Cuts.gbr \
  --drill build/gerbers/board-PTH.drl \
  --drill build/gerbers/board-NPTH.drl \
  --strict \
  -o build/carbide/
```

### Useful Options

| Flag | Purpose |
| --- | --- |
| `--material fr1\|fr4` | Preset speeds/feeds (`fr1` default; use `fr4` for fiberglass). |
| `--thickness <mm>` | Board thickness (default `1.6`). |
| `--copper-depth <mm>` | Copper rubout depth (default `0.10`; shallower narrows V-bit cut width). |
| `--vbit auto\|60\|90` | Override automatic finishing V-bit choice. |
| `--tabs --tab-count 4 --tab-width 3.0 --tab-height 0.6` | Add holding tabs when not using double-sided tape. |
| `--alignment none --flip-axis x\|y [--flip-axis-pos <mm>]` | Mirror bottom side without drilling alignment pins (custom jig/vise). |
| `--origin bottom-left\|center` | Work `X/Y=0` origin (`Z=0` is always top of copper). |
| `--split-by-tool` | Write separate `.nc` files per tool load instead of combined multi-tool `M6` files. |
| `--dump-config` / `--config <toml>` | Export and override tool library / job settings. |
| `--strict` | Exit with code `2` on error-severity CAM warnings (always pass in agent loops). |

---

## 4. Agent Verification & Iteration Loop

After every run, inspect `build/carbide/report.json` and the generated `*_preview.svg`:

1. **Check exit code and `warnings` in `report.json`:**
   - `UNMILLABLE_CLEARANCE` (error, exit code `2` with `--strict`): two distinct copper nets are closer than the `#302` 60° V-bit cut width. Open `<side>_preview.svg` and locate the bright magenta (`#ff006e`) bridge polygons, then widen clearances or swap footprints in KiCad and re-run.
   - `PIN_TOO_SMALL` (error): alignment pin diameter is smaller than `#112` (`1.588 mm`).
   - `DRILL_SNAPPED` / `SLOT_ENLARGED` (warning): adjust drill/slot sizes in KiCad if annular rings would become too thin.
2. **Check manufacturability metrics in `report.json`:**
   - `total_tool_changes` and each side's `tool_sequence`: if extra drill bits (`T410`, `T412`) or `T302` were pulled in by just one or two features, consider widening that clearance or unifying the drill size.
   - `min_stock_size_mm`: report the minimum required copper blank dimensions to the user.
3. **Summarize for the user:** report the output `.nc` files, tool sequence, tool-change count, estimated runtime, minimum stock size, and (for 2-sided boards) the flip axis and alignment pin coordinates from `report.json`.
