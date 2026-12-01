# `kicad-to-carbide` — Design Specification

## 1. Overview & Goals

`kicad-to-carbide` is a self-contained Python CAM postprocessor that converts exported KiCad Gerber and Excellon drill files directly into **Carbide Motion–compatible GRBL 1.1 G-code** for **Carbide 3D Nomad** (Nomad 3 / 883 Pro) CNC machines equipped with a BitSetter and software-controlled spindle.

It eliminates the manual SVG import and toolpath assignment workflow in Carbide Create by automating:

- **Full copper rubout** using a fixed, predefined tool library with multi-tool rest machining.
- **Minimal tool-change optimization** across copper clearing, through-hole drilling, helical boring, alignment pins, and perimeter cutout.
- **1-sided and 2-sided PCB workflows** with symmetric alignment pins or custom flip-axis mirroring.
- **Pre-cut verification** via per-side SVG toolpath previews (highlighting unmillable clearances) and a machine-readable JSON job report.

> **Roadmap Note:** This initial implementation focuses on manual CLI usage and verification. The CLI contract (explicit inputs, deterministic outputs, structured JSON report, exit codes) is designed from day one so an agentic `SKILL.md` wrapper can be added cleanly in a follow-up phase.

---

## 2. Target Machine & G-code Dialect

- **Machine:** Carbide 3D Nomad (Nomad 3 / 883 Pro) with BitSetter and software-controlled spindle (`M03 S<rpm>`).
- **Units:** Metric (`G21`), absolute positioning (`G90`), XY plane (`G17`), work coordinate system `G54`.
- **Z-Zero Convention:** `Z = 0.0` is the **top surface of the copper blank**. Negative Z cuts into the board (e.g., `Z = -0.10 mm` for copper rubout; `Z = -(thickness + overcut)` for drills and cutout).
- **X/Y Origin Convention:** `X = 0, Y = 0` at the **bottom-left corner of `Edge.Cuts`** by default (configurable via `--origin center`).
- **GRBL 1.1 / Carbide Motion Compatibility:**
  - Tool changes use Carbide Motion's `M6 T<num>` flow with `M05`, `(TOOL/...)` metadata comments, `M6 T<num>`, `M03 S<rpm>`, and a spindle spin-up dwell (`G04 P2.0`).
  - No GRBL-unsupported canned cycles (`G81`/`G83`) or cutter compensation (`G41`/`G42`). All peck drilling is expanded to explicit `G00`/`G01` moves.
  - Helical boring uses GRBL-supported `G02`/`G03` `I`/`J` helical arcs with a flat bottom cleanup pass.
- **Output File Organization:**
  - Default: One combined multi-tool `.nc` file per board side (`top.nc`, and `bottom.nc` for 2-sided boards; or `bottom.nc` for a 1-sided bottom-only board).
  - Optional `--split-by-tool`: Emits separate `.nc` files per tool load (e.g., `top_01_T302_vbit_60.nc`, `top_02_T122_endmill_1_32.nc`).

---

## 3. Input Contract

The CLI accepts **exported Gerber (RS-274X) and Excellon drill files** via explicit flags (no directory auto-guessing):

| Flag | Required | Description |
| --- | --- | --- |
| `--front <path>` | One of `--front`/`--back` | Front copper Gerber (`F_Cu`) |
| `--back <path>` | One of `--front`/`--back` | Back copper Gerber (`B_Cu`) |
| `--edge <path>` | Yes | Board outline / cutouts Gerber (`Edge_Cuts`) |
| `--drill <path>` | No (repeatable) | Excellon drill file(s) (e.g., PTH and NPTH `.drl`) |
| `-o, --output <dir>` | No (default `./carbide_out`) | Output directory for `.nc`, `.svg`, and `report.json` |

### 1-Sided vs. 2-Sided Determination

- `--front` only → **1-sided top** (`top.nc`, unmirrored).
- `--back` only → **1-sided bottom** (`bottom.nc`, mirrored in X so bottom copper faces upward on the mill).
- `--front` and `--back` → **2-sided** (`top.nc` for Side 1, `bottom.nc` for Side 2 mirrored across the flip axis).

---

## 4. Fixed Tool Library & Material Presets

Built-in presets for **FR1 1.6 mm** (default) and **FR4 1.6 mm** (`--material fr4`), overridable via a TOML configuration file (`--config`) and CLI flags. Users can export defaults with `--dump-config`.

| Tool ID | Name | Kind | Geometry | Typical Role |
| --- | --- | --- | --- | --- |
| `#112` | 1/16" Flat Endmill | `endmill` | Ø 1.5875 mm | Bulk copper rubout, large holes (≥ 1.65 mm), wide slots, alignment pins, `Edge.Cuts` cutout |
| `#122` | 1/32" Flat Endmill | `endmill` | Ø 0.7938 mm | Mid-scale copper rubout, mid-size helical holes (0.90–1.65 mm), narrow slots, coarse finishing |
| `#301` | 90° V-Bit | `vbit` | 90°, tip flat 0.10 mm | Copper isolation/rubout when clearance allows ($w \approx 0.30$ mm at 0.10 mm depth) |
| `#302` | 60° V-Bit | `vbit` | 60°, tip flat 0.10 mm | Fine-pitch copper isolation/rubout ($w \approx 0.215$ mm at 0.10 mm depth) |
| `#404` | 0.4 mm PCB Drill | `drill` | Ø 0.40 mm | Small vias / fine component leads |
| `#408` | 0.8 mm PCB Drill | `drill` | Ø 0.80 mm | Standard THT leads & larger vias |
| `#410` | 1.0 mm PCB Drill | `drill` | Ø 1.00 mm | Larger THT pins (loaded when count exceeds helical threshold) |
| `#412` | 1.2 mm PCB Drill | `drill` | Ø 1.20 mm | Header / connector pins (loaded when count exceeds helical threshold) |

### V-Bit Effective Width

For a V-bit with tip flat $w_0$ and included angle $\theta$ cutting at depth $d$:

$$w_{\text{eff}}(d) = w_0 + 2 d \tan\left(\frac{\theta}{2}\right)$$

---

## 5. CAM Strategy & Tool-Change Optimization

### 5.1 Full Copper Rubout & Finishing Tool Selection

The rubout target for a side is:

$$R_{\text{target}} = \text{buffer}(\text{BoardOutline}, \text{edge\_overcut}) \setminus \text{Copper}$$

For any candidate tool with effective diameter $D$ (radius $r = D/2$), the exact area reachable without gouging copper is the morphological opening:

$$\text{Reachable}(D) = \text{buffer}(\text{buffer}(R_{\text{target}}, -r), +r)$$

1. **Electrical isolation test:** We evaluate remaining copper $C_{\text{rem}} = \text{BoardOutline} \setminus \text{Reachable}(D)$ against the distinct connected components of $\text{Copper}$. If two separate copper polygons merge into one connected component in $C_{\text{rem}}$, the tool cannot isolate that gap.
2. **Finishing tool selection (`--vbit auto`):** Evaluate candidates from widest to narrowest: `#122` → `#301` (90° V) → `#302` (60° V). Pick the **largest single tool** that isolates all copper features cleanly. Both V-bits are **never** used on the same side.
3. **Unmillable clearance detection:** If even `#302` (60° V) leaves two copper polygons bridged, the exact bridge geometry is computed, reported as a high-severity CAM warning in `report.json`, and highlighted in bright magenta on the SVG preview.

### 5.2 Rest-Machining Optimizer

Once the finishing tool $T_{\text{fin}}$ is selected, larger roughing candidates (subsets of `{#122, #112}` strictly larger than $T_{\text{fin}}$) are evaluated by total effective time:

$$T_{\text{total}}(S) = \sum_{t \in S \cup \{T_{\text{fin}}\}} T_{\text{cut}}(t) + N_{\text{added}}(S) \cdot P_{\text{change}}$$

where:
- $N_{\text{added}}(S)$ counts **only** roughing tools not already required on this side by drilling, alignment pins, or board cutout (so `#112` on the cutout side has zero marginal tool-change cost!).
- $P_{\text{change}}$ is the configurable tool-change penalty (default `90 s`).
- Rest regions are computed strictly inside `rubout_target.buffer(-r)` with a small overlap margin between tools, plus a clean final perimeter trace contour pass by $T_{\text{fin}}$.

### 5.3 Drill & Hole Mapping

Through-holes are machined on **Side 1** (or the sole side for 1-sided boards):

| Hole Diameter $d$ | Mapping Rule |
| --- | --- |
| $d < 0.90\text{ mm}$ | Snap to closest of `#404` (0.4 mm) or `#408` (0.8 mm). Emit a warning if snap error $> 0.15\text{ mm}$. |
| $0.90\text{ mm} \le d < 1.65\text{ mm}$ | Prefer helical boring with `#122` (1/32") when `#122` is already loaded on this side and the hole count for that size is $\le$ threshold (default `12`); otherwise snap to `#410` (1.0 mm) or `#412` (1.2 mm). |
| $d \ge 1.65\text{ mm}$ | Helical bore with `#112` (1/16"). |
| Routed slots (`G85`) | Mill with `#112` if width $\ge 1.65\text{ mm}$, else `#122` if width $\ge 0.80\text{ mm}$ (with warning if narrower). |

### 5.4 Per-Side Tool Sequencing

Every tool is loaded **at most once per side**, ordered to keep the copper flat for fine engraving and the board rigidly held until the final pass:

1. **Finishing V-bit (`#302` or `#301`)** — fine copper rubout & trace isolation contours.
2. **`#122` (1/32" endmill)** — mid-scale copper rubout → mid-size helical holes & narrow slots.
3. **PCB Drill Bits (`#404`, `#408`, `#410`, `#412`)** — peck-drilled through-holes (ascending diameter).
4. **`#112` (1/16" endmill)** — bulk copper rubout → large helical holes & wide slots → alignment pin holes (Side 1 of 2-sided) → `Edge.Cuts` interior cutouts & final perimeter cutout (last side only).

---

## 6. Two-Sided PCB Workflow & Alignment

### Mode 1: Symmetric Auto-Placed Alignment Pins (Default, `--alignment pins`)

- Two pin holes (default Ø `3.175 mm` = 1/8" dowel, configurable) are placed outside the board outline, symmetric across the X flip axis $x_{\text{flip}} = \frac{x_{\min} + x_{\max}}{2}$:
  - Pin 1: $(x_{\min} - m,\; y_{\min} + 0.35 H)$
  - Pin 2: $(x_{\max} + m,\; y_{\min} + 0.35 H)$
- Placing both pins at $0.35 H$ (asymmetric in Y) ensures the flipped board seats cleanly left-to-right while making an accidental 180° in-plane rotation visually obvious against the stock edge.
- **Side 1 (`top.nc`):** Mills front copper, drills all through-holes, and helical-bores the two alignment pin holes with `#112` through the PCB and `4.0 mm` into the spoilboard.
- **Flip:** Remove tape/board, insert two dowel pins into the spoilboard holes, flip the PCB **left-to-right** onto the pins, tape down, and remove pins (if protruding above copper). **X/Y zero does not change**; re-zero Z on the new top copper surface.
- **Side 2 (`bottom.nc`):** Coordinates are mirrored via $x' = 2 x_{\text{flip}} - x$. Mills back copper and finishes with `Edge.Cuts` cutout.

### Mode 2: No-Pin / Custom Flip Axis (`--alignment none`)

- No alignment holes are generated.
- Side 2 mirrors across `--flip-axis x` (default, at board center or `--flip-axis-pos <mm>`) or `--flip-axis y` (for top-to-bottom flips against a custom jig or vise stop).

---

## 7. Board Cutout & Holding Tabs

- **Default (Tabless):** Designed for double-sided tape hold-down. Cuts `Edge.Cuts` interior cutouts first, then the exterior perimeter offset outward by $r_{\#112}$, stepping down by `pass_depth_mm` to `-(thickness + cutout_overcut)` (default overcut `0.15 mm`).
- **Optional Holding Tabs (`--tabs`):** Automatically places `--tab-count` (default `4`) tabs along the longest straight perimeter segments (avoiding corners). On depth passes below `-(thickness - tab_height)`, Z lifts over each tab span (`tab_width + D_tool`).

---

## 8. Verification & Preview Outputs

Every invocation writes to `<output_dir>`:

- `top.nc` and/or `bottom.nc` (or split per-tool `.nc` files with `--split-by-tool`).
- `top_preview.svg` and/or `bottom_preview.svg`: Scaled vector preview showing board outline, copper polygons, color-coded toolpaths per tool, drill holes, alignment pins, holding tabs, and bright magenta highlights for any unmillable clearance bridges.
- `report.json`: Structured summary containing board dimensions, minimum stock size (including alignment pins), per-side tool sequence, tool-change count, estimated cutting/rapid/tool-change durations, hole-to-tool mapping table, and structured warnings/errors.
- Concise console summary printed to stdout.

---

## 9. Software Architecture

```text
src/kicad_to_carbide/
├── __init__.py
├── config.py      # Tool definitions, FR1/FR4 presets, TOML loading & dumping
├── gerber.py      # Pure-Python RS-274X parser (apertures, macros, regions, arcs, LPC/LPD)
├── excellon.py    # Pure-Python Excellon drill/slot parser (PTH & NPTH)
├── geometry.py    # Board model, origin normalization, mirroring, alignment pins
├── planner.py     # Clearance analysis, finishing tool selector, rest-machining & drill optimizer
├── toolpaths.py   # Offset pocketing, TSP ordering, helical boring, peck drilling, tabs
├── gcode.py       # Carbide Motion GRBL 1.1 G-code postprocessor (combined & split)
├── preview.py     # SVG visual preview & JSON job report generator
└── cli.py         # Explicit-flag CLI entry point
```
