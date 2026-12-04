# PCB Thermal & Fabrication Feasibility Auditor

Modular Python engineering tool (CLI + FastAPI/Primer Web UI + UI-agnostic `core/` library) that converts **KiCad (`.kicad_sch`)** or **LTspice (`.asc`)** schematics into a multi-sheet **Thermal & Fabrication Feasibility Excel Report (`.xlsx`)** and structured JSON audit data.

## Architecture

- **`core/tool_finder.py`**: Cross-platform auto-discovery for `kicad-cli`, LTspice (`LTspice.exe`, `XVIIx64.exe`, Linux/Wine prefixes, macOS `/Applications`), and `ngspice`, persisting resolved paths into local `config.json`.
- **`core/parsers/`**: Built-in S-expression parser for `.kicad_sch` (including hierarchical sub-sheets and optional `kicad-cli` netlist enrichment) and ASCII/UTF-16 parser for `.asc` (including optional LTspice `-b` batch simulation).
- **`core/thermal_analyzer.py`**: Package-to-$R_{\theta JA}$ thermal model backed by `data/component_ratings.json`, power dissipation estimator, 60% optimum derating margins, and hotspot mitigation engine.
- **`core/fab_checker.py`**: DFM/DFA feasibility checks (footprint coverage, fine-pitch assembly, mixed SMD/THT, exposed thermal pads, copper weight/layers, IPC-2221 clearance) and BOM consolidation.
- **`core/excel_reporter.py`**: Multi-sheet `.xlsx` report generator (`Executive Summary` with hotspot bar chart, `Thermal Analysis` with live Excel formulas & 3-color scale conditional formatting, `Fabrication Feasibility`, `BOM & Component Map`, `Tooling & Assumptions`).
- **`core/pipeline.py`**: Single decoupled entry point `analyze_schematic(...)` supporting CLI, scripts, and web frontends.
- **`data/component_ratings.json`**: Shared package thermal resistance ($R_{\theta JA}$), rated power, and max temperature lookup table used by both the backend analyzer and the interactive What-If Package Override UI.
- **`cli.py`**: Command-line interface for discovery and headless `.xlsx` / JSON auditing.
- **`web/server.py` & `web/static/`**: FastAPI backend and GitHub Primer-styled web interface (`http://127.0.0.1:8000`) with dark/light theme toggle, sample loader, sortable thermal audit table, Component Inspector Drawer, Redesign Advisories, Simulator Logs, and live What-If Package Overrides.
- **`run_ui.py`**: One-command launcher that starts Uvicorn and opens the web UI in your browser.

## Setup

Create/activate the virtual environment and install dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Running the Web UI (`run_ui.py`)

Launch the local FastAPI + GitHub Primer web application on `http://127.0.0.1:8000` (automatically opens your default browser):

```powershell
python run_ui.py
```

Useful options:

```powershell
# Start on a custom port without opening a browser tab
python run_ui.py --port 8080 --no-browser

# Enable auto-reload during development
python run_ui.py --reload
```

### Web API Endpoints

- `GET /api/status` — Returns detected `kicad_cli`, `ltspice`, and `ngspice` paths/status from `config.json`.
- `GET /api/samples` — Lists schematic files in `samples/`.
- `GET /api/ratings` — Returns package ratings from `data/component_ratings.json`.
- `POST /api/analyze` — Multipart upload (`.kicad_sch` or `.asc` + `ambient_temp`), caches the `.xlsx` report under `report_id`, and returns full audit JSON.
- `POST /api/analyze-sample` — One-click analysis on any file in `samples/` (`{"sample_name": "test_kicad.kicad_sch", "ambient_temp": 25.0}`).
- `POST /api/export-modified` — Re-runs analysis with What-If `package_overrides` and streams an updated `.xlsx` workbook.
- `GET /api/download/{report_id}` — Streams the generated `.xlsx` report with the schematic's base filename.

## Running the CLI (`cli.py`)

```powershell
# Discover system KiCad / LTspice / ngspice paths and save config.json
python cli.py discover

# Analyze sample schematics
python cli.py analyze samples/test_ltspice.asc --ambient 25 -o test_ltspice_report.xlsx
python cli.py analyze samples/test_kicad.kicad_sch --ambient 30 --copper-oz 2 -o test_kicad_report.xlsx

# Shorthand invocation (positional or --input)
python cli.py --input "C:\path\to\board.kicad_sch" --ambient 25 --output report.xlsx

# Print full JSON audit payload to stdout
python cli.py analyze samples/test_kicad.kicad_sch --json-summary

# Optional binary overrides (persisted when --save-overrides is passed)
python cli.py discover --kicad-cli "C:\Program Files\KiCad\8.0\bin\kicad-cli.exe" --save-overrides
```

## Sample Schematics (`samples/`)

- `samples/test_ltspice.asc` — LTspice 12 V → 3.3 V buck test stage (`REVIEW_REQUIRED` due to simulation-only unassigned PCB footprints).
- `samples/test_kicad.kicad_sch` — KiCad 24 V → 5 V LDO + sense stage (`BLOCKED` with `FAIL`, `WARN`, and `PASS` parts for testing advisories and What-If package upgrades).
- `samples/buck_converter_3v3.asc`, `samples/ldo_24v_to_5v_stress.kicad_sch`, `samples/led_driver_mixed.kicad_sch` — Additional reference schematics.

## Running Automated Tests

```powershell
python -m unittest discover -s tests -v
```

## Library Integration: `analyze_schematic`

Import `analyze_schematic` directly from `core` (or `core.pipeline`) without invoking the CLI:

```python
from core import analyze_schematic

result = analyze_schematic(
    input_path="/path/to/schematic.kicad_sch",
    ambient_temp=25.0,
    output_xlsx=None,  # Optional; defaults to <stem>_thermal_fab_report.xlsx next to input_path
)
```

### Parameters

| Parameter | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `input_path` | `str \| Path` | *(required)* | Path to any `.kicad_sch` or `.asc` file anywhere on the filesystem. |
| `ambient_temp` | `float` | `25.0` | Ambient temperature in °C (used when `settings` is not supplied). |
| `output_xlsx` | `str \| Path \| None` | `None` | Destination `.xlsx` path; defaults next to `input_path`. |
| `settings` | `AuditSettings \| None` | `None` | Optional keyword-only full settings object (`copper_oz`, `board_layers`, `airflow_lfm`, `fab_profile`, `run_simulation`, etc.). |
| `config_path` | `str \| Path \| None` | `None` | Optional keyword-only path to `config.json`. |
| `kicad_override` | `str \| None` | `None` | Optional keyword-only path override for `kicad-cli`. |
| `ltspice_override` | `str \| None` | `None` | Optional keyword-only path override for LTspice. |
| `package_overrides` | `Mapping[str, str] \| None` | `None` | Optional keyword-only mapping of component reference → package name for What-If export. |

### Return Schema (JSON-Serializable `dict`)

`analyze_schematic` writes the `.xlsx` workbook and returns a pure Python dictionary ready for `json.dumps(...)` or direct UI binding:

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-04 12:00:00 UTC",
  "input_path": "C:\\path\\to\\schematic.kicad_sch",
  "output_xlsx": "C:\\path\\to\\schematic_thermal_fab_report.xlsx",
  "feasibility_verdict": "READY | REVIEW_REQUIRED | BLOCKED",
  "feasibility_score": 85,
  "schematic": {
    "title": "Board Title",
    "revision": "1.0",
    "format": "kicad_sch | ltspice_asc",
    "sheet_count": 1,
    "nets": ["+5V", "GND"],
    "power_rails": { "+5V": 5.0 },
    "spice_directives": [],
    "parser_notes": [],
    "used_external_tool": false,
    "external_tool_name": null
  },
  "settings": {
    "ambient_temp_c": 25.0,
    "copper_oz": 1.0,
    "board_layers": 2,
    "airflow_lfm": 0.0,
    "fab_profile": "standard",
    "max_board_temp_c": 85.0,
    "optimum_derating_ratio": 0.6,
    "derating_warn_ratio": 0.6,
    "derating_fail_ratio": 0.95,
    "run_simulation": false,
    "use_external_kicad_cli": true
  },
  "summary": {
    "total_components": 6,
    "active_bom_components": 4,
    "total_dissipated_power_w": 0.425,
    "max_estimated_temp_c": 64.2,
    "max_temp_component": "U1 (AMS1117-5.0)",
    "pass_count": 4,
    "warn_count": 0,
    "fail_count": 0,
    "recommended_copper_oz": 1.0,
    "estimated_min_layers": 2,
    "cooling_recommendation": "Natural convection on standard FR4 is sufficient for estimated dissipation.",
    "smd_count": 4,
    "tht_count": 0,
    "unassigned_footprint_count": 0,
    "missing_value_count": 0,
    "fine_pitch_or_micro_count": 0,
    "thermal_pad_count": 1
  },
  "thermal_table": [
    {
      "reference": "U1",
      "value": "AMS1117-5.0",
      "category": "Voltage Regulator / PMIC",
      "package": "SOT-223",
      "power_source": "heuristic",
      "power_w": 0.4,
      "optimum_limit_w": 0.9,
      "rated_power_w": 1.5,
      "power_utilization_pct": 26.7,
      "rth_ja_c_per_w": 68.0,
      "ambient_temp_c": 25.0,
      "delta_t_c": 27.2,
      "estimated_temp_c": 52.2,
      "max_allowed_temp_c": 150.0,
      "thermal_margin_c": 97.8,
      "status": "PASS | WARN | FAIL",
      "recommendation": "Within nominal thermal envelope."
    }
  ],
  "fab_checks": [
    {
      "check_id": "FAB-002",
      "category": "PCB Footprint Mapping",
      "scope": "Board",
      "title": "All physical components have footprints assigned",
      "status": "PASS | WARN | FAIL | INFO",
      "detail": "100% footprint coverage across active BOM.",
      "recommendation": "No action required.",
      "impact_points": 0
    }
  ],
  "bom": [
    {
      "item_no": 1,
      "references": ["R1", "R2"],
      "quantity": 2,
      "value": "10k",
      "footprint": "Resistor_SMD:R_0603_1608Metric",
      "package": "0603",
      "category": "Resistor",
      "mpn": "",
      "dnp": false,
      "mount_type": "SMD",
      "unit_power_w": 0.002,
      "total_power_w": 0.004,
      "notes": "OK"
    }
  ],
  "tools": {
    "kicad_cli": { "name": "kicad_cli", "path": null, "source": "not_found" },
    "ltspice": { "name": "ltspice", "path": null, "source": "not_found" },
    "ngspice": { "name": "ngspice", "path": null, "source": "not_found" }
  },
  "logs": {
    "netlist": "...",
    "execution_log": "..."
  }
}
```
