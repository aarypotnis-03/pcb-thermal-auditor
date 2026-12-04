"""Domain models for schematic parsing, thermal analysis, and fabrication checks.

All classes in this module are pure data structures decoupled from both the CLI
and any future GUI or web frontend.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional


class SchematicFormat(str, Enum):
    """Supported input schematic / PCB / netlist file formats."""

    KICAD = "kicad_sch"
    LTSPICE = "ltspice_asc"
    KICAD_PCB = "kicad_pcb"
    SPICE_NETLIST = "spice_cir"


class Severity(str, Enum):
    """Status severity for thermal and fabrication checks."""

    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    INFO = "INFO"


class FabReadiness(str, Enum):
    """Overall fabrication feasibility verdict."""

    READY = "READY"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    BLOCKED = "BLOCKED"


class ComponentCategory(str, Enum):
    """Normalized electrical component categories."""

    RESISTOR = "Resistor"
    CAPACITOR = "Capacitor"
    INDUCTOR = "Inductor"
    DIODE = "Diode"
    TRANSISTOR = "Transistor"
    IC_REGULATOR = "Voltage Regulator / PMIC"
    IC = "Integrated Circuit"
    CONNECTOR = "Connector"
    SWITCH_RELAY = "Switch / Relay"
    CRYSTAL = "Crystal / Oscillator"
    FUSE_PROTECTION = "Fuse / Protection"
    POWER_SOURCE = "Power Source / Rail"
    OTHER = "Other"


@dataclass
class ComponentRecord:
    """Normalized schematic component extracted from KiCad or LTspice."""

    reference: str
    value: str
    category: ComponentCategory = ComponentCategory.OTHER
    footprint: str = ""
    package: str = ""
    symbol_name: str = ""
    description: str = ""
    sheet_path: str = "/"
    dnp: bool = False
    in_bom: bool = True
    on_board: bool = True
    # Optional electrical/thermal parameters parsed from schematic attributes/directives
    rated_power_w: Optional[float] = None
    estimated_power_w: Optional[float] = None
    power_source: str = "heuristic"  # explicit | ltspice_sim | heuristic | none
    capacitance_uf: Optional[float] = None
    voltage_rating_v: Optional[float] = None
    operating_voltage_v: Optional[float] = None
    operating_current_a: Optional[float] = None
    rth_ja_c_per_w: Optional[float] = None
    max_temp_c: Optional[float] = None
    mpn: str = ""
    pins_count: int = 0
    is_virtual: bool = False  # Power flags, simulation sources, ground symbols
    properties: Dict[str, str] = field(default_factory=dict)
    # Optional real PCB layout metadata (from paired or standalone .kicad_pcb)
    pcb_x_mm: Optional[float] = None
    pcb_y_mm: Optional[float] = None
    pcb_rotation_deg: float = 0.0
    pcb_layer: str = "F.Cu"
    pcb_width_mm: Optional[float] = None
    pcb_height_mm: Optional[float] = None
    copper_pour_area_mm2: float = 0.0
    # Optional schematic coordinates (from .kicad_sch or .asc)
    sch_x: Optional[float] = None
    sch_y: Optional[float] = None
    sch_rotation_deg: float = 0.0


@dataclass
class ParsedSchematic:
    """Result returned by any schematic parser."""

    source_path: Path
    schematic_format: SchematicFormat
    title: str = ""
    revision: str = ""
    sheet_count: int = 1
    components: List[ComponentRecord] = field(default_factory=list)
    nets: List[str] = field(default_factory=list)
    power_rails: Dict[str, float] = field(default_factory=dict)
    spice_directives: List[str] = field(default_factory=list)
    parser_notes: List[str] = field(default_factory=list)
    used_external_tool: bool = False
    external_tool_name: Optional[str] = None
    sim_operating_point: Dict[str, Dict[str, float]] = field(default_factory=dict)
    netlist_text: str = ""
    execution_log: str = ""
    pcb_board_outline: Optional[Dict[str, Any]] = None
    local_model_files: List[Path] = field(default_factory=list)
    paired_pcb_path: Optional[Path] = None
    schematic_texts: List[str] = field(default_factory=list)
    schematic_geometry: Optional[Dict[str, Any]] = None
    pcb_geometry: Optional[Dict[str, Any]] = None


@dataclass
class AuditSettings:
    """Configurable engineering assumptions for thermal and fab analysis."""

    ambient_temp_c: float = 25.0
    copper_oz: float = 1.0
    board_layers: int = 2
    airflow_lfm: float = 0.0  # 0 = natural convection
    fab_profile: str = "standard"  # standard | advanced | prototype
    max_board_temp_c: float = 85.0
    optimum_derating_ratio: float = 0.60
    derating_warn_ratio: float = 0.60
    derating_fail_ratio: float = 0.95
    run_simulation: bool = False
    use_external_kicad_cli: bool = True


@dataclass
class ThermalResult:
    """Computed thermal evaluation for a single BOM component."""

    reference: str
    value: str
    category: str
    package: str
    power_w: float
    power_source: str
    rated_power_w: float
    power_utilization_pct: float
    rth_ja_c_per_w: float
    delta_t_c: float
    estimated_temp_c: float
    max_allowed_temp_c: float
    thermal_margin_c: float
    status: Severity
    recommendation: str = ""
    optimum_limit_w: float = 0.0
    ambient_temp_c: float = 25.0
    power_display: str = "0.00 µW"
    capacitance_uf: Optional[float] = None
    capacitance_display: Optional[str] = None
    voltage_rating_v: Optional[float] = None
    applied_voltage_v: Optional[float] = None
    voltage_utilization_pct: Optional[float] = None


@dataclass
class FabCheck:
    """Single fabrication/DFM/DFA feasibility check finding."""

    check_id: str
    category: str
    scope: str  # Board-level or component reference(s)
    title: str
    status: Severity
    detail: str
    recommendation: str
    impact_points: int = 0


@dataclass
class BomLine:
    """Consolidated Bill of Materials row."""

    item_no: int
    references: List[str]
    quantity: int
    value: str
    footprint: str
    package: str
    category: str
    mpn: str
    dnp: bool
    mount_type: str  # SMD | THT | Mechanical | Unassigned
    unit_power_w: float
    total_power_w: float
    notes: str = ""


@dataclass
class ThermalSummary:
    """Aggregated thermal metrics for the full schematic."""

    total_components: int
    active_bom_components: int
    total_dissipated_power_w: float
    max_estimated_temp_c: float
    max_temp_component: str
    pass_count: int
    warn_count: int
    fail_count: int
    recommended_copper_oz: float
    cooling_recommendation: str


@dataclass
class FabSummary:
    """Aggregated fabrication feasibility metrics."""

    readiness: FabReadiness
    feasibility_score: int
    smd_count: int
    tht_count: int
    unassigned_footprint_count: int
    missing_value_count: int
    fine_pitch_or_micro_count: int
    thermal_pad_count: int
    estimated_min_layers: int
    recommended_copper_oz: float
    checks: List[FabCheck] = field(default_factory=list)


@dataclass
class AuditReport:
    """Complete output object consumed by Excel reporter, CLI, or future UI."""

    schematic: ParsedSchematic
    settings: AuditSettings
    tool_config: Dict[str, Any]
    thermal_results: List[ThermalResult]
    thermal_summary: ThermalSummary
    fab_summary: FabSummary
    bom_lines: List[BomLine]
    generated_at: str

    def to_dict(self, output_xlsx: Optional[Path] = None) -> Dict[str, Any]:
        """Serialize the audit report into a pure JSON-serializable dictionary."""
        ts = self.thermal_summary
        fs = self.fab_summary
        return {
            "schema_version": 1,
            "generated_at": self.generated_at,
            "input_path": str(self.schematic.source_path),
            "output_xlsx": str(output_xlsx) if output_xlsx is not None else None,
            "feasibility_verdict": fs.readiness.value,
            "feasibility_score": fs.feasibility_score,
            "schematic": {
                "title": self.schematic.title,
                "revision": self.schematic.revision,
                "format": self.schematic.schematic_format.value,
                "sheet_count": self.schematic.sheet_count,
                "nets": list(self.schematic.nets),
                "power_rails": dict(self.schematic.power_rails),
                "spice_directives": list(self.schematic.spice_directives),
                "parser_notes": list(self.schematic.parser_notes),
                "used_external_tool": self.schematic.used_external_tool,
                "external_tool_name": self.schematic.external_tool_name,
            },
            "settings": asdict(self.settings),
            "summary": {
                "total_components": ts.total_components,
                "active_bom_components": ts.active_bom_components,
                "total_dissipated_power_w": ts.total_dissipated_power_w,
                "max_estimated_temp_c": ts.max_estimated_temp_c,
                "max_temp_component": ts.max_temp_component,
                "pass_count": ts.pass_count,
                "warn_count": ts.warn_count,
                "fail_count": ts.fail_count,
                "recommended_copper_oz": fs.recommended_copper_oz,
                "estimated_min_layers": fs.estimated_min_layers,
                "cooling_recommendation": ts.cooling_recommendation,
                "smd_count": fs.smd_count,
                "tht_count": fs.tht_count,
                "unassigned_footprint_count": fs.unassigned_footprint_count,
                "missing_value_count": fs.missing_value_count,
                "fine_pitch_or_micro_count": fs.fine_pitch_or_micro_count,
                "thermal_pad_count": fs.thermal_pad_count,
            },
            "thermal_table": [
                {
                    "reference": row.reference,
                    "value": row.value,
                    "category": row.category,
                    "package": row.package,
                    "power_source": row.power_source,
                    "power_w": row.power_w,
                    "power_display": row.power_display,
                    "optimum_limit_w": row.optimum_limit_w,
                    "rated_power_w": row.rated_power_w,
                    "capacitance_uf": row.capacitance_uf,
                    "capacitance_display": row.capacitance_display,
                    "voltage_rating_v": row.voltage_rating_v,
                    "applied_voltage_v": row.applied_voltage_v,
                    "voltage_utilization_pct": row.voltage_utilization_pct,
                    "power_utilization_pct": row.power_utilization_pct,
                    "rth_ja_c_per_w": row.rth_ja_c_per_w,
                    "ambient_temp_c": row.ambient_temp_c,
                    "delta_t_c": row.delta_t_c,
                    "estimated_temp_c": row.estimated_temp_c,
                    "max_allowed_temp_c": row.max_allowed_temp_c,
                    "thermal_margin_c": row.thermal_margin_c,
                    "status": row.status.value,
                    "recommendation": row.recommendation,
                }
                for row in self.thermal_results
            ],
            "fab_checks": [
                {
                    "check_id": chk.check_id,
                    "category": chk.category,
                    "scope": chk.scope,
                    "title": chk.title,
                    "status": chk.status.value,
                    "detail": chk.detail,
                    "recommendation": chk.recommendation,
                    "impact_points": chk.impact_points,
                }
                for chk in fs.checks
            ],
            "bom": [asdict(line) for line in self.bom_lines],
            "tools": self.tool_config.get("tools", {}),
            "logs": {
                "netlist": self.schematic.netlist_text,
                "execution_log": self.schematic.execution_log,
            },
            "pcb_layout": (
                {
                    "board_outline": dict(self.schematic.pcb_board_outline or {}),
                    "paired_pcb": self.schematic.paired_pcb_path.name if self.schematic.paired_pcb_path else None,
                    "components": [
                        {
                            "reference": c.reference,
                            "value": c.value,
                            "package": c.package,
                            "x_mm": c.pcb_x_mm,
                            "y_mm": c.pcb_y_mm,
                            "rotation_deg": c.pcb_rotation_deg,
                            "layer": c.pcb_layer,
                            "width_mm": c.pcb_width_mm,
                            "height_mm": c.pcb_height_mm,
                            "copper_pour_area_mm2": round(c.copper_pour_area_mm2, 2),
                        }
                        for c in self.schematic.components
                        if not c.is_virtual and not c.dnp and c.in_bom and c.pcb_x_mm is not None and c.pcb_y_mm is not None
                    ],
                }
                if self.schematic.pcb_board_outline is not None
                or any(c.pcb_x_mm is not None for c in self.schematic.components)
                else None
            ),
            "schematic_layout": [
                {
                    "reference": c.reference,
                    "value": c.value,
                    "package": c.package,
                    "x": c.sch_x,
                    "y": c.sch_y,
                    "rotation_deg": c.sch_rotation_deg,
                }
                for c in self.schematic.components
                if not c.is_virtual and not c.dnp and c.in_bom and c.sch_x is not None and c.sch_y is not None
            ],
            "schematic_geometry": self.schematic.schematic_geometry,
            "pcb_geometry": self.schematic.pcb_geometry,
        }
