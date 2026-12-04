"""Autonomous Schematic-to-LTspice Synthesis Engine.

Takes any raw KiCad (.kicad_sch) or LTspice (.asc) schematic — even one without
SPICE directives, semiconductor models, or power sources — infers circuit
connectivity and power rails, attaches SPICE models/subcircuits and convergence
guards, and exports both a valid LTspice Version 4 (.asc) schematic and an
executable SPICE netlist.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from core.models import ComponentCategory, ComponentRecord, ParsedSchematic, SchematicFormat
from core.parsers import parse_schematic
from core.parsers.common import parse_rail_voltage, parse_si_number
from core.parsers.kicad_parser import _as_str, _find_child, _find_children, _head, parse_sexp
from core.tool_finder import ToolEntry, ToolFinder


# =============================================================================
# Built-in SPICE Model & Subcircuit Library
# =============================================================================

_DIODE_MODELS: Dict[str, Tuple[str, str, float]] = {
    # keyword -> (model_name, .model line, nominal Vf)
    "1N4148": (
        "D1N4148",
        ".model D1N4148 D(Is=2.52n Rs=.568 N=1.752 Cjo=4p M=.4 tt=20n BV=100 Iave=200m mfg=OnSemi)",
        0.72,
    ),
    "1N4007": (
        "D1N4007",
        ".model D1N4007 D(Is=7.02n Rs=0.034 N=1.80 Cjo=10p BV=1000 Iave=1 mfg=Vishay)",
        0.78,
    ),
    "1N5819": (
        "D1N5819",
        ".model D1N5819 D(Is=31.7u Rs=0.05 N=1.35 Cjo=110p BV=40 Iave=1 type=Schottky mfg=Vishay)",
        0.42,
    ),
    "SS34": (
        "DSS34",
        ".model DSS34 D(Is=45u Rs=0.025 N=1.28 Cjo=180p BV=40 Iave=3 type=Schottky mfg=Vishay)",
        0.40,
    ),
    "MBRS340": (
        "DMBRS340",
        ".model DMBRS340 D(Is=40u Rs=0.022 N=1.25 Cjo=200p BV=40 Iave=3 type=Schottky mfg=OnSemi)",
        0.38,
    ),
    "BAT54": (
        "DBAT54",
        ".model DBAT54 D(Is=9.8u Rs=0.45 N=1.18 Cjo=10p BV=30 Iave=200m type=Schottky)",
        0.35,
    ),
}

_BJT_MODELS: Dict[str, Tuple[str, str, str]] = {
    # keyword -> (model_name, symbol_name, .model line)
    "2N2222": (
        "Q2N2222",
        "npn",
        ".model Q2N2222 NPN(IS=14.34f XTI=3 EG=1.11 VAF=74.03 BF=255.9 NE=1.307 ISE=14.34f IKF=.2847 BR=6.092 RC=1 CJC=7.306p CJE=22.01p RB=10)",
    ),
    "2N3904": (
        "Q2N3904",
        "npn",
        ".model Q2N3904 NPN(IS=1e-14 BF=300 VAF=100 IKF=0.2 RC=0.5 CJC=4p CJE=8p)",
    ),
    "BC547": (
        "QBC547",
        "npn",
        ".model QBC547 NPN(IS=1.8E-14 BF=400 NF=1.0 VAF=80 IKF=0.14 ISE=5.0E-14 NE=1.46 BR=35.5 RC=0.6 CJC=4.8E-12 CJE=11E-12)",
    ),
    "BC557": (
        "QBC557",
        "pnp",
        ".model QBC557 PNP(IS=1.8E-14 BF=350 NF=1.0 VAF=60 IKF=0.12 RC=0.8 CJC=5.0E-12 CJE=12E-12)",
    ),
}

_MOSFET_MODELS: Dict[str, Tuple[str, str, str, float]] = {
    # keyword -> (model_name, symbol_name, .model line, nominal Rds_on)
    "IRF540": (
        "MIRF540N",
        "nmos",
        ".model MIRF540N VDMOS(Rg=3 Rd=18m Rs=12m Vto=3.5 Kp=35 Cgdmax=1.5n Cgdmin=.1n Cgs=1.8n Cjo=1n Is=5p Rb=10m)",
        0.044,
    ),
    "AO3400": (
        "MAO3400",
        "nmos",
        ".model MAO3400 VDMOS(Rg=2 Rd=14m Rs=10m Vto=1.1 Kp=22 Cgdmax=400p Cgdmin=40p Cgs=550p Is=1p)",
        0.026,
    ),
    "2N7002": (
        "M2N7002",
        "nmos",
        ".model M2N7002 VDMOS(Rg=5 Rd=0.8 Rs=0.4 Vto=2.0 Kp=0.4 Cgdmax=25p Cgdmin=5p Cgs=50p)",
        1.8,
    ),
    "SI2301": (
        "MSI2301",
        "pmos",
        ".model MSI2301 VDMOS(pchan Rg=3 Rd=45m Rs=30m Vto=-1.0 Kp=12 Cgdmax=350p Cgdmin=40p Cgs=500p)",
        0.09,
    ),
}

_SWITCHING_NET_KEYWORDS = (
    "SW",
    "PH",
    "BOOT",
    "BST",
    "CLK",
    "OSC",
    "PWM",
    "GATE",
    "XTAL",
    "BUCK",
    "BOOST",
)

_RAIL_FALLBACK_VOLTAGES: Dict[str, float] = {
    "VCC": 5.0,
    "VDD": 3.3,
    "VIN": 12.0,
    "VBAT": 3.7,
    "VBUS": 5.0,
    "AVCC": 5.0,
    "AVDD": 3.3,
    "DVDD": 3.3,
    "VSYS": 5.0,
    "VPP": 12.0,
}


@dataclass
class SynthesizedRail:
    """Power rail inferred from schematic net labels or user overrides."""

    name: str
    voltage: float
    source_kind: str  # injected_dc_source | regulated_rail | existing_source | user_override
    source_ref: Optional[str] = None


@dataclass
class SynthesizedComponent:
    """SPICE-mapped and grid-placed component ready for .asc and netlist emission."""

    reference: str
    value: str
    category: ComponentCategory
    package: str
    footprint: str
    ltspice_symbol: str
    pins: Dict[str, str]  # ordered pin -> net
    spice_model_name: str
    spice_card: str
    x: int = 0
    y: int = 0
    rotation: str = "R0"
    estimated_iq_a: float = 0.0
    nominal_vout: Optional[float] = None
    nominal_vf: Optional[float] = None
    nominal_rds_on: Optional[float] = None
    explicit_power_w: Optional[float] = None
    explicit_current_a: Optional[float] = None
    is_regulator_switching: bool = False


@dataclass
class SynthesizedCircuit:
    """Complete synthesized LTspice circuit ready for headless simulation and .asc export."""

    source_path: Path
    title: str
    parsed_schematic: ParsedSchematic
    rails: Dict[str, SynthesizedRail]
    components: List[SynthesizedComponent]
    models_and_subckts: List[str] = field(default_factory=list)
    convergence_resistors: List[Tuple[str, str, str]] = field(default_factory=list)
    directives: List[str] = field(default_factory=list)
    asc_text: str = ""
    netlist_text: str = ""
    has_switching_nodes: bool = False
    synthesis_notes: List[str] = field(default_factory=list)
    rail_voltages: Dict[str, float] = field(default_factory=dict)
    unrecognized_ics: List[Dict[str, Any]] = field(default_factory=list)


def _load_user_spice_models(model_files: Sequence[Path]) -> Tuple[Dict[str, Tuple[str, str, str]], List[str]]:
    """Parse .model and .subckt blocks from uploaded .lib/.mod/.sub/.cir/.txt files.

    Returns ({UPPER_NAME: (exact_name, kind ['model'|'subckt'], block_text)}, notes).
    """
    catalog: Dict[str, Tuple[str, str, str]] = {}
    notes: List[str] = []
    for path in model_files:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        lines = text.splitlines()
        i = 0
        found_in_file = 0
        while i < len(lines):
            stripped = lines[i].strip()
            m_mod = re.match(r"^\.model\s+(\S+)\s+(.+)$", stripped, re.IGNORECASE)
            if m_mod:
                m_name = m_mod.group(1).strip()
                block_lines = [stripped]
                while i + 1 < len(lines) and lines[i + 1].lstrip().startswith("+"):
                    i += 1
                    block_lines.append(lines[i].strip())
                catalog[m_name.upper()] = (m_name, "model", "\n".join(block_lines))
                found_in_file += 1
                i += 1
                continue

            m_sub = re.match(r"^\.subckt\s+(\S+)\b", stripped, re.IGNORECASE)
            if m_sub:
                s_name = m_sub.group(1).strip()
                sub_lines = [stripped]
                while i + 1 < len(lines):
                    i += 1
                    sub_lines.append(lines[i].strip())
                    if lines[i].strip().upper().startswith(".ENDS"):
                        break
                catalog[s_name.upper()] = (s_name, "subckt", "\n".join(sub_lines))
                found_in_file += 1
                i += 1
                continue

            i += 1

        if found_in_file:
            notes.append(f"Loaded {found_in_file} SPICE model/subcircuit definition(s) from '{path.name}'.")
    return catalog, notes


# =============================================================================
# Net & Rail Normalization Helpers
# =============================================================================

def _sanitize_spice_net(net_name: str) -> str:
    """Normalize any schematic net name into a valid SPICE node identifier."""
    clean = (net_name or "").strip()
    if not clean or clean.upper() in {"0", "GND", "AGND", "DGND", "PGND", "VSS", "COM"}:
        return "0"
    if clean.upper() == "PWR_FLAG":
        return ""
    clean = clean.lstrip("/")
    clean = re.sub(r"[^A-Za-z0-9_+\-]", "_", clean)
    if not clean:
        return "N_MISC"
    return clean


def _infer_rail_voltage_extended(net_name: str) -> Optional[float]:
    """Infer DC rail voltage from standard rail names (+3V3, 5V, VCC, VDD, VIN, VBAT)."""
    if not net_name or net_name.strip().upper() in {"PWR_FLAG", "VCC"}:
        return None
    direct = parse_rail_voltage(net_name)
    if direct is not None:
        return direct
    upper = net_name.strip().lstrip("/").upper()
    for token, volt in _RAIL_FALLBACK_VOLTAGES.items():
        if upper == token or upper.startswith(f"{token}_") or upper.endswith(f"_{token}"):
            return volt
    return None


def _is_power_rail_name(net_name: str) -> bool:
    return _infer_rail_voltage_extended(net_name) is not None and _sanitize_spice_net(net_name) != "0"


def _infer_ic_vout(value: str, symbol_name: str, fallback: float = 5.0) -> float:
    blob = f"{value} {symbol_name}"
    m = re.search(r"[-_](\d+(?:\.\d+)?)\s*V?\b", blob, re.IGNORECASE)
    if m:
        try:
            v = float(m.group(1))
            if 0.8 <= v <= 24.0:
                return v
        except ValueError:
            pass
    upper = blob.upper()
    if "7805" in upper or "AMS1117-5" in upper or "LM1117-5" in upper:
        return 5.0
    if "7812" in upper:
        return 12.0
    if "3V3" in upper or "3.3" in upper:
        return 3.3
    if "1V8" in upper or "1.8" in upper:
        return 1.8
    return fallback


def _is_switching_regulator(value: str, symbol_name: str, description: str = "") -> bool:
    blob = f"{value} {symbol_name} {description}".upper()
    return any(
        k in blob
        for k in (
            "TPS5",
            "LM2596",
            "LM5",
            "XL4",
            "SY8",
            "MP158",
            "LT8",
            "LTC3",
            "MAX17",
            "BUCK",
            "BOOST",
            "DC-DC",
            "STEP-DOWN",
            "SYNCHRONOUS",
            "REGULATOR_SWITCHING",
        )
    )


def _infer_inductor_rser(comp: ComponentRecord) -> float:
    """Infer realistic DC resistance (50 mOhm - 150 mOhm) for inductors/chokes."""
    explicit = parse_si_number(comp.properties.get("spice_rser", ""), unit_hint="ohm")
    if explicit is not None and explicit > 0:
        return explicit
    blob = f"{comp.footprint} {comp.package} {comp.value}".upper()
    if comp.reference.upper().startswith("FB") or "0402" in blob or "0603" in blob:
        return 0.15
    if any(k in blob for k in ("6060", "SMC", "10X10", "1210", "2520", "POWER")):
        return 0.05
    if any(k in blob for k in ("4040", "1206", "0805", "SMB")):
        return 0.085
    return 0.06


def _infer_output_load_ohms(
    parsed: ParsedSchematic,
    rail_name: str,
    rail_v: float,
    regulators: Sequence[ComponentRecord],
) -> Tuple[float, float, str]:
    """Infer (load_ohms, load_current_a, reason) from schematic notes, attributes, or 50 Ohm default."""
    v_target = max(0.5, float(rail_v))
    # 1. Check schematic text annotations like "Output: 5V 1A" or "3.3V 500mA"
    for txt in parsed.schematic_texts:
        m = re.search(
            r"(?:output[:\s]*)?(\d+(?:\.\d+)?)\s*V\s*[,/]?\s*(\d+(?:\.\d+)?)\s*(m?A)\b",
            txt,
            re.IGNORECASE,
        )
        if m:
            v_note = float(m.group(1))
            i_num = float(m.group(2))
            if m.group(3).lower() == "ma":
                i_num *= 1e-3
            if abs(v_note - v_target) <= 1.0 and i_num > 0:
                r_ohms = round(v_target / i_num, 3)
                return r_ohms, i_num, f"schematic text note ({v_note:g}V {i_num:g}A)"

    # 2. Check regulator Current attribute (e.g. Current="0.25A")
    for reg in regulators:
        if reg.operating_current_a and reg.operating_current_a > 0:
            r_ohms = round(v_target / reg.operating_current_a, 3)
            return r_ohms, reg.operating_current_a, f"{reg.reference} Current={reg.operating_current_a:g}A"

    # 3. Safe 50 Ohm default resistive load
    r_default = 50.0
    return r_default, round(v_target / r_default, 4), "default 50 Ohm output load"


# =============================================================================
# KiCad Connectivity Extraction (kicad-cli netlist + S-expr wire tracing)
# =============================================================================

def _extract_kicad_cli_pin_map(
    schematic_path: Path, kicad_cli: Optional[ToolEntry]
) -> Tuple[Dict[str, Dict[str, str]], Set[str]]:
    """Use kicad-cli netlist export when available to get exact ref -> {pin: net}."""
    if not kicad_cli or not kicad_cli.is_available():
        return {}, set()
    try:
        with tempfile.TemporaryDirectory(prefix="kicad_syn_") as tmp_dir:
            out_net = Path(tmp_dir) / "syn.net"
            cmd = kicad_cli.build_command(
                [
                    "sch",
                    "export",
                    "netlist",
                    "--format",
                    "kicadsexpr",
                    "-o",
                    str(out_net),
                    str(schematic_path),
                ]
            )
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
            if proc.returncode != 0 or not out_net.is_file():
                return {}, set()
            tree = parse_sexp(out_net.read_text(encoding="utf-8", errors="replace"))
            ref_pins: Dict[str, Dict[str, str]] = {}
            all_nets: Set[str] = set()
            for top in tree:
                if _head(top) != "export":
                    continue
                nets_node = _find_child(top, "nets")
                if not nets_node:
                    continue
                for net in _find_children(nets_node, "net"):
                    name_node = _find_child(net, "name")
                    net_name = _as_str(name_node[1]).strip() if (name_node and len(name_node) >= 2) else ""
                    if not net_name:
                        continue
                    spice_net = _sanitize_spice_net(net_name)
                    all_nets.add(spice_net)
                    for node in _find_children(net, "node"):
                        ref_node = _find_child(node, "ref")
                        pin_node = _find_child(node, "pin")
                        if ref_node and pin_node and len(ref_node) >= 2 and len(pin_node) >= 2:
                            ref = _as_str(ref_node[1]).strip()
                            pin = _as_str(pin_node[1]).strip()
                            ref_pins.setdefault(ref, {})[pin] = spice_net
            return ref_pins, all_nets
    except (OSError, subprocess.SubprocessError):
        return {}, set()


def _extract_kicad_sexpr_wires(schematic_path: Path) -> Tuple[Dict[str, Dict[str, str]], Dict[str, List[str]]]:
    """Trace explicit KiCad S-expression wires/labels and extract lib_symbol pin names."""
    try:
        text = schematic_path.read_text(encoding="utf-8", errors="replace")
        nodes = parse_sexp(text)
    except OSError:
        return {}, {}

    root = next((n for n in nodes if _head(n) == "kicad_sch"), None)
    if root is None:
        return {}, {}

    # 1. Extract pin definitions per lib_id: lib_id -> [(pin_num, pin_name, rel_x, rel_y)]
    lib_pins: Dict[str, List[Tuple[str, str, float, float]]] = {}
    lib_syms = _find_child(root, "lib_symbols")
    if lib_syms:
        for sym in _find_children(lib_syms, "symbol"):
            if len(sym) < 2:
                continue
            lib_id = _as_str(sym[1])
            pins: List[Tuple[str, str, float, float]] = []

            def _walk_pins(node: List[Any]) -> None:
                for ch in node[1:]:
                    h = _head(ch)
                    if h == "pin":
                        at_node = _find_child(ch, "at")
                        px = float(_as_str(at_node[1])) if (at_node and len(at_node) >= 3) else 0.0
                        py = float(_as_str(at_node[2])) if (at_node and len(at_node) >= 3) else 0.0
                        name_n = _find_child(ch, "name")
                        num_n = _find_child(ch, "number")
                        pname = _as_str(name_n[1]) if (name_n and len(name_n) >= 2) else "~"
                        pnum = _as_str(num_n[1]) if (num_n and len(num_n) >= 2) else str(len(pins) + 1)
                        pins.append((pnum, pname, px, py))
                    elif h == "symbol":
                        _walk_pins(ch)

            _walk_pins(sym)
            lib_pins[lib_id] = pins

    # 2. Check if explicit wires exist; if so, union-find wire endpoints + labels + pin coords
    wires = _find_children(root, "wire")
    lib_pin_names = {
        lib_id: [f"{pnum}:{pname}" for pnum, pname, _, _ in pdata]
        for lib_id, pdata in lib_pins.items()
    }
    if not wires:
        return {}, lib_pin_names

    parent: Dict[Tuple[int, int], Tuple[int, int]] = {}

    def _pt(x: float, y: float) -> Tuple[int, int]:
        return (round(x * 100), round(y * 100))

    def _find(p: Tuple[int, int]) -> Tuple[int, int]:
        parent.setdefault(p, p)
        while parent[p] != p:
            parent[p] = parent[parent[p]]
            p = parent[p]
        return p

    def _union(a: Tuple[int, int], b: Tuple[int, int]) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    segments: List[Tuple[Tuple[int, int], Tuple[int, int]]] = []
    for w in wires:
        pts_node = _find_child(w, "pts")
        if not pts_node:
            continue
        xys = _find_children(pts_node, "xy")
        if len(xys) >= 2:
            coords = [_pt(float(_as_str(xy[1])), float(_as_str(xy[2]))) for xy in xys if len(xy) >= 3]
            for a, b in zip(coords, coords[1:]):
                _union(a, b)
                segments.append((a, b))

    def _attach_to_segments(pt: Tuple[int, int]) -> None:
        px, py = pt
        tol = 5  # 0.05 mm tolerance
        for a, b in segments:
            ax, ay = a
            bx, by = b
            if (min(ax, bx) - tol <= px <= max(ax, bx) + tol) and (min(ay, by) - tol <= py <= max(ay, by) + tol):
                # Distance from pt to segment ab
                dx, dy = bx - ax, by - ay
                if dx == 0 and dy == 0:
                    if abs(px - ax) <= tol and abs(py - ay) <= tol:
                        _union(pt, a)
                else:
                    cross = abs((px - ax) * dy - (py - ay) * dx)
                    seg_len = math.hypot(dx, dy)
                    if cross / seg_len <= tol:
                        _union(pt, a)

    for junc in _find_children(root, "junction"):
        at_n = _find_child(junc, "at")
        if at_n and len(at_n) >= 3:
            _attach_to_segments(_pt(float(_as_str(at_n[1])), float(_as_str(at_n[2]))))

    coord_labels: Dict[Tuple[int, int], str] = {}
    for lk in ("label", "global_label", "hierarchical_label"):
        for lbl in _find_children(root, lk):
            at_n = _find_child(lbl, "at")
            if len(lbl) >= 2 and at_n and len(at_n) >= 3:
                pt = _pt(float(_as_str(at_n[1])), float(_as_str(at_n[2])))
                _attach_to_segments(pt)
                sname = _sanitize_spice_net(_as_str(lbl[1]))
                if sname:
                    coord_labels[_find(pt)] = sname

    ref_pins: Dict[str, Dict[str, str]] = {}
    net_counter = 1
    root_to_net: Dict[Tuple[int, int], str] = dict(coord_labels)

    for sym in _find_children(root, "symbol"):
        lib_n = _find_child(sym, "lib_id")
        at_n = _find_child(sym, "at")
        if not lib_n or not at_n or len(at_n) < 3:
            continue
        lib_id = _as_str(lib_n[1])
        sx, sy = float(_as_str(at_n[1])), float(_as_str(at_n[2]))
        rot_deg = float(_as_str(at_n[3])) if len(at_n) >= 4 else 0.0
        rad = math.radians(rot_deg)
        mirror_n = _find_child(sym, "mirror")
        mirror_axis = _as_str(mirror_n[1]).lower() if (mirror_n and len(mirror_n) >= 2) else ""

        props = {
            _as_str(p[1]): _as_str(p[2])
            for p in _find_children(sym, "property")
            if len(p) >= 3
        }
        # Prefer KiCad 7/8/9 instance reference
        ref = props.get("Reference", "").strip()
        inst_n = _find_child(sym, "instances")
        if inst_n:
            for proj in _find_children(inst_n, "project"):
                for pnode in _find_children(proj, "path"):
                    rn = _find_child(pnode, "reference")
                    if rn and len(rn) >= 2 and _as_str(rn[1]).strip():
                        ref = _as_str(rn[1]).strip()
                        break
        if not ref:
            continue

        if ref.startswith("#PWR") or ref.startswith("#FLG") or lib_id.lower().startswith("power:"):
            val = props.get("Value", "")
            if val and val.upper() != "PWR_FLAG":
                pt = _pt(sx, sy)
                _attach_to_segments(pt)
                sname = _sanitize_spice_net(val)
                if sname:
                    root_to_net[_find(pt)] = sname
            continue

        for pnum, pname, px_raw, py_raw in lib_pins.get(lib_id, []):
            px, py = px_raw, py_raw
            if mirror_axis == "x":
                py = -py
            elif mirror_axis == "y":
                px = -px
            rx = px * math.cos(rad) - py * math.sin(rad)
            ry = px * math.sin(rad) + py * math.cos(rad)
            wx = sx + rx
            wy = sy - ry
            pt = _pt(wx, wy)
            _attach_to_segments(pt)
            root_pt = _find(pt)
            if root_pt not in root_to_net:
                root_to_net[root_pt] = f"N_{net_counter:03d}"
                net_counter += 1
            key = f"{pnum}:{pname}" if (pname and pname != "~") else pnum
            ref_pins.setdefault(ref, {})[key] = root_to_net[root_pt]

    return ref_pins, lib_pin_names


# =============================================================================
# SPICE Model Mapping
# =============================================================================

def _attach_spice_model(
    comp: ComponentRecord,
    model_defs: Dict[str, str],
    inferred_vout: float,
    user_catalog: Optional[Dict[str, Tuple[str, str, str]]] = None,
) -> Tuple[str, str, Optional[float], Optional[float], Optional[float], bool]:
    """Return (ltspice_symbol, model_name, nom_vf, nom_rds, nom_vout, is_unrecognized_ic)."""
    blob = f"{comp.value} {comp.symbol_name} {comp.mpn}".upper()

    # Check user-uploaded .lib/.mod/.sub SPICE definitions first
    if user_catalog:
        candidates = [
            re.sub(r"[^A-Za-z0-9_]", "_", (comp.value or "").strip()).upper(),
            (comp.value or "").strip().upper(),
            (comp.mpn or "").strip().upper(),
            (comp.symbol_name.split(":")[-1] if ":" in comp.symbol_name else comp.symbol_name).strip().upper(),
        ]
        for cand in candidates:
            if not cand:
                continue
            hit = user_catalog.get(cand)
            if not hit:
                # Partial match if user model name is contained in component value/MPN
                for key, entry in user_catalog.items():
                    if len(key) >= 4 and (key in cand or cand in key):
                        hit = entry
                        break
            if hit:
                exact_name, kind, block_text = hit
                model_defs[exact_name] = block_text
                if comp.category == ComponentCategory.DIODE:
                    sym = "schottky" if "SCHOTTKY" in block_text.upper() else "diode"
                    return sym, exact_name, 0.45 if sym == "schottky" else 0.72, None, None, False
                if comp.category == ComponentCategory.TRANSISTOR:
                    sym = "nmos" if "MOS" in block_text.upper() else "npn"
                    return sym, exact_name, None, 0.05, None, False
                if comp.category == ComponentCategory.IC_REGULATOR:
                    vout = _infer_ic_vout(comp.value, comp.symbol_name, fallback=inferred_vout)
                    return "U_REG", exact_name, None, None, vout, False
                return "U_IC", exact_name, None, None, None, False

    if comp.category == ComponentCategory.RESISTOR:
        return "res", "", None, None, None, False
    if comp.category == ComponentCategory.CAPACITOR:
        return "cap", "", None, None, None, False
    if comp.category == ComponentCategory.INDUCTOR:
        return "ind", "", None, None, None, False

    if comp.category == ComponentCategory.DIODE:
        if "LED" in f"{comp.reference.upper()} {blob}":
            model_defs["DLED"] = ".model DLED D(Is=1e-18 Rs=2.5 N=2.2 BV=5)"
            return "LED", "DLED", 2.0, None, None, False
        for kw, (mname, mline, vf) in _DIODE_MODELS.items():
            if kw in blob:
                model_defs[mname] = mline
                sym = "schottky" if "SCHOTTKY" in mline.upper() else "diode"
                return sym, mname, vf, None, None, False
        if "SCHOTTKY" in blob or "MBR" in blob or "SS" in blob:
            mname, mline, vf = _DIODE_MODELS["1N5819"]
            model_defs[mname] = mline
            return "schottky", mname, vf, None, None, False
        model_defs["D_DEFAULT"] = ".model D_DEFAULT D(Is=1e-12 Rs=0.1 N=1.5 BV=100)"
        return "diode", "D_DEFAULT", 0.72, None, None, False

    if comp.category == ComponentCategory.TRANSISTOR:
        for kw, (mname, sym, mline) in _BJT_MODELS.items():
            if kw in blob:
                model_defs[mname] = mline
                return sym, mname, None, None, None, False
        for kw, (mname, sym, mline, rds) in _MOSFET_MODELS.items():
            if kw in blob:
                model_defs[mname] = mline
                return sym, mname, None, rds, None, False
        if comp.reference.upper().startswith("M") or any(k in blob for k in ("MOS", "FET", "IRF", "AO", "SI23")):
            if "P" in blob and ("PMOS" in blob or "P-CH" in blob):
                model_defs["PMOS_DEFAULT"] = ".model PMOS_DEFAULT VDMOS(pchan Rg=3 Rd=60m Rs=30m Vto=-1.8 Kp=8)"
                return "pmos", "PMOS_DEFAULT", None, 0.09, None, False
            model_defs["NMOS_DEFAULT"] = ".model NMOS_DEFAULT VDMOS(Rg=3 Rd=40m Rs=20m Vto=1.8 Kp=10)"
            return "nmos", "NMOS_DEFAULT", None, 0.06, None, False
        model_defs["NPN_DEFAULT"] = ".model NPN_DEFAULT NPN(BF=200 IS=1e-14 VAF=80 RC=0.5)"
        return "npn", "NPN_DEFAULT", None, None, None, False

    if comp.category == ComponentCategory.IC_REGULATOR:
        safe_id = re.sub(r"[^A-Za-z0-9_]", "_", comp.value or comp.reference).upper()
        is_sw = _is_switching_regulator(comp.value, comp.symbol_name, comp.description)
        vout = _infer_ic_vout(comp.value, comp.symbol_name, fallback=inferred_vout)
        if is_sw:
            sub_name = f"BUCK_{safe_id}"
            eff = 0.90
            model_defs[sub_name] = (
                f".subckt {sub_name} IN GND OUT\n"
                f"* Efficiency-Based Steady-State Switching Buck Model (eff={eff:.2f}, Vout={vout:g}V)\n"
                f"I_q IN GND 2m\n"
                f"G_out GND OUT VALUE={{ limit(( {vout:g} - V(OUT) ) * 200, 0, 10) }}\n"
                f"G_in IN GND VALUE={{ max(0, V(OUT) * I(G_out) / ({eff:.2f} * max(V(IN), 1))) }}\n"
                f".ends {sub_name}"
            )
            return "U_REG", sub_name, None, None, vout, False
        sub_name = f"LDO_{safe_id}"
        iq_ma = 5.0
        vdrop = 1.1
        model_defs[sub_name] = (
            f".subckt {sub_name} IN GND OUT\n"
            f"* Behavioral Linear Regulator (Vout={vout:g}V, Vdrop={vdrop}V, Iq={iq_ma}mA)\n"
            f"I_q IN GND {iq_ma:g}m\n"
            f"G_pass IN OUT VALUE={{ max(0, (min(V(IN)-{vdrop}, {vout:g}) - V(OUT)) * 200) }}\n"
            f"R_out_bleed OUT GND 10k\n"
            f".ends {sub_name}"
        )
        return "U_REG", sub_name, None, None, vout, False

    # Unrecognized IC / Crystal / Switch / Protection / Connector -> Behavioral quiescent load model
    safe_id = re.sub(r"[^A-Za-z0-9_]", "_", comp.reference).upper()
    sub_name = f"IC_LOAD_{safe_id}"
    iq_a = comp.operating_current_a or (0.025 if comp.category == ComponentCategory.IC else 0.005)
    r_eq = max(10.0, round(inferred_vout / max(iq_a, 1e-4), 2))
    model_defs[sub_name] = (
        f".subckt {sub_name} VCC GND\n"
        f"* Behavioral Quiescent Load Model (Iq~{iq_a*1e3:.1f}mA @ {inferred_vout:g}V)\n"
        f"R_quiescent VCC GND {r_eq:g}\n"
        f".ends {sub_name}"
    )
    is_unrecognized_ic = (
        comp.category == ComponentCategory.IC
        and comp.estimated_power_w is None
        and comp.operating_current_a is None
    )
    return "U_IC", sub_name, None, None, None, is_unrecognized_ic


# =============================================================================
# Autonomous Synthesis Pipeline
# =============================================================================

def _collect_rails(
    parsed: ParsedSchematic,
    rail_overrides: Optional[Mapping[str, float]] = None,
) -> Dict[str, float]:
    """Collect power rail voltages from parsed rails, nets, and user overrides (excluding PWR_FLAG)."""
    rails: Dict[str, float] = {}
    for name, volt in parsed.power_rails.items():
        s_name = _sanitize_spice_net(name)
        if not s_name or s_name == "0" or name.endswith("_SRC") or s_name.upper() == "PWR_FLAG":
            continue
        rails[s_name] = float(volt)

    for net in parsed.nets:
        s_name = _sanitize_spice_net(net)
        if s_name and s_name != "0" and s_name not in rails and s_name.upper() != "PWR_FLAG":
            v = _infer_rail_voltage_extended(net)
            if v is not None:
                rails[s_name] = float(v)

    if not rails:
        rails["VIN"] = 12.0

    if rail_overrides:
        for k, v in rail_overrides.items():
            s_key = _sanitize_spice_net(k)
            if s_key and s_key != "0":
                try:
                    rails[s_key] = abs(float(v))
                except (TypeError, ValueError):
                    continue
    return rails


def _parse_component_si_value(val: str, unit_hint: str = "") -> Optional[float]:
    """Parse engineering values even with descriptive suffixes like '220R_BLEED' or '1R0_SENSE'."""
    if not val:
        return None
    direct = parse_si_number(val, unit_hint=unit_hint)
    if direct is not None:
        return direct
    lead_token = re.split(r"[_\s/]+", val.strip())[0]
    if lead_token:
        parsed_lead = parse_si_number(lead_token, unit_hint=unit_hint)
        if parsed_lead is not None:
            return parsed_lead
    return None


def _format_spice_value(comp: ComponentRecord) -> str:
    """Extract clean numeric/SI value suitable for LTspice netlist."""
    val = (comp.value or "").strip()
    if comp.category == ComponentCategory.RESISTOR:
        num = _parse_component_si_value(val, unit_hint="ohm")
        if num is not None and num > 0:
            if num >= 1e6:
                return f"{num / 1e6:g}Meg"
            if num >= 1e3:
                return f"{num / 1e3:g}k"
            return f"{num:g}"
        return "1k"
    if comp.category == ComponentCategory.CAPACITOR:
        num = _parse_component_si_value(val, unit_hint="F")
        if num is not None and num > 0:
            if num >= 1e-3:
                return f"{num * 1e3:g}m"
            if num >= 1e-6:
                return f"{num * 1e6:g}u"
            if num >= 1e-9:
                return f"{num * 1e9:g}n"
            return f"{num * 1e12:g}p"
        return "10u"
    if comp.category == ComponentCategory.INDUCTOR:
        num = parse_si_number(val, unit_hint="H")
        if num is not None and num > 0:
            if num >= 1e-3:
                return f"{num * 1e3:g}m"
            if num >= 1e-6:
                return f"{num * 1e6:g}u"
            return f"{num * 1e9:g}n"
        return "10u"
    return val or "1k"


def _build_valid_asc(
    title: str,
    rails: Dict[str, SynthesizedRail],
    components: List[SynthesizedComponent],
    models_and_subckts: List[str],
    convergence_resistors: List[Tuple[str, str, str]],
    directives: List[str],
) -> str:
    """Emit a clean, valid LTspice Version 4 .asc schematic arranged on a 16px grid."""
    lines: List[str] = ["VERSION 4"]

    # Grid layout parameters (all multiples of 16)
    col_pitch = 192
    row_pitch = 144
    start_x = 128
    bus_y = 96
    gnd_y = 512

    # Position voltage sources on the left, components in 4-row grid columns
    injected_sources = [r for r in rails.values() if r.source_kind in {"injected_dc_source", "existing_source", "user_override"}]
    n_cols = len(injected_sources) + max(1, math.ceil(len(components) / 3))
    sheet_w = max(960, start_x + n_cols * col_pitch + 160)
    sheet_h = max(680, gnd_y + 220 + (len(models_and_subckts) + len(directives)) * 24)
    lines.append(f"SHEET 1 {sheet_w} {sheet_h}")

    # Emit top power rail wires and flags
    x_cursor = start_x
    for rail in injected_sources:
        vx = x_cursor
        vy = 144
        # Voltage source terminals in R0: top=(vx, vy+16), bot=(vx, vy+96)
        lines.append(f"WIRE {vx} {vy + 16} {vx} {bus_y}")
        lines.append(f"FLAG {vx} {vy + 96} 0")
        lines.append(f"FLAG {vx} {bus_y} {rail.name}")
        lines.append(f"SYMBOL voltage {vx} {vy} R0")
        lines.append(f"SYMATTR InstName {rail.source_ref or 'V1'}")
        lines.append(f"SYMATTR Value {rail.voltage:g}")
        x_cursor += col_pitch

    # Place components in non-overlapping columns (up to 3 rows per column)
    for idx, comp in enumerate(components):
        col = idx // 3
        row = idx % 3
        cx = x_cursor + col * col_pitch
        cy = 144 + row * row_pitch
        comp.x = cx
        comp.y = cy
        comp.rotation = "R0"

        sym = comp.ltspice_symbol
        pin_vals = list(comp.pins.values())
        net_a = pin_vals[0] if len(pin_vals) >= 1 else "0"
        net_b = pin_vals[1] if len(pin_vals) >= 2 else "0"

        if sym in {"res", "cap", "ind", "diode", "schottky", "LED"}:
            # 2-pin vertical LTspice symbol: pin1 at (cx+16, cy+16), pin2 at (cx+16, cy+96)
            px = cx + 16
            lines.append(f"WIRE {px} {cy + 16} {px} {cy}")
            lines.append(f"FLAG {px} {cy} {net_a}")
            lines.append(f"WIRE {px} {cy + 96} {px} {cy + 112}")
            lines.append(f"FLAG {px} {cy + 112} {net_b}")
            lines.append(f"SYMBOL {sym} {cx} {cy} R0")
            lines.append(f"SYMATTR InstName {comp.reference}")
            spice_disp = comp.spice_model_name or _format_spice_value(comp_stub := ComponentRecord(
                reference=comp.reference, value=comp.value, category=comp.category
            ))
            lines.append(f"SYMATTR Value {spice_disp}")
            if comp.package:
                lines.append(f"SYMATTR SpiceLine Package={comp.package}")
        elif sym in {"npn", "pnp", "nmos", "pmos"}:
            lines.append(f"FLAG {cx + 64} {cy} {net_a}")
            lines.append(f"FLAG {cx} {cy + 48} {net_b}")
            net_c = pin_vals[2] if len(pin_vals) >= 3 else "0"
            lines.append(f"FLAG {cx + 64} {cy + 96} {net_c}")
            lines.append(f"SYMBOL {sym} {cx} {cy} R0")
            lines.append(f"SYMATTR InstName {comp.reference}")
            lines.append(f"SYMATTR Value {comp.spice_model_name}")
        else:
            # IC / Regulator / Behavioral block represented cleanly as LTspice res/load or U block
            px = cx + 16
            lines.append(f"FLAG {px} {cy} {net_a}")
            lines.append(f"FLAG {px} {cy + 112} {net_b}")
            if len(pin_vals) >= 3:
                lines.append(f"FLAG {cx + 64} {cy + 56} {pin_vals[2]}")
            lines.append(f"SYMBOL res {cx} {cy} R0")
            lines.append(f"SYMATTR InstName {comp.reference}")
            lines.append(f"SYMATTR Value {comp.spice_model_name or comp.value}")
            lines.append(f"SYMATTR SpiceLine ; {comp.value} ({comp.package or 'IC'})")

    # Convergence guard 1G bleed resistors placed in a neat footer row
    if convergence_resistors:
        cg_y = gnd_y + 32
        for cg_idx, (cg_ref, cg_node, cg_val) in enumerate(convergence_resistors):
            gx = start_x + (cg_idx % 6) * 144
            lines.append(f"FLAG {gx + 16} {cg_y} {cg_node}")
            lines.append(f"FLAG {gx + 16} {cg_y + 96} 0")
            lines.append(f"SYMBOL res {gx} {cg_y} R0")
            lines.append(f"SYMATTR InstName {cg_ref}")
            lines.append(f"SYMATTR Value {cg_val}")

    # Directives & SPICE Models as LTspice TEXT blocks
    text_y = gnd_y + 160
    for d in directives:
        lines.append(f"TEXT {start_x} {text_y} Left 2 !{d}")
        text_y += 28

    for mblock in models_and_subckts:
        for mline in mblock.splitlines():
            lines.append(f"TEXT {start_x} {text_y} Left 2 !{mline}")
            text_y += 24

    lines.append(f"TEXT {start_x} {text_y} Left 2 ; Synthesized by pcb-thermal-auditor ({title})")
    return "\n".join(lines) + "\n"


def synthesize_ltspice_circuit(
    schematic_or_path: Path | str | ParsedSchematic,
    *,
    rail_overrides: Optional[Mapping[str, float]] = None,
    ambient_temp_c: float = 25.0,
    output_asc_path: Optional[Path] = None,
    kicad_cli: Optional[ToolEntry] = None,
    local_model_files: Optional[Sequence[Path]] = None,
) -> SynthesizedCircuit:
    """Synthesize a complete LTspice circuit (.asc + SPICE netlist) from any .kicad_sch, .asc, or SPICE file."""
    if isinstance(schematic_or_path, ParsedSchematic):
        parsed = schematic_or_path
    else:
        src_path = Path(schematic_or_path).expanduser().resolve()
        if kicad_cli is None:
            kicad_cli = ToolFinder().resolve(save_config=False).kicad_cli
        parsed = parse_schematic(src_path, tools=ToolFinder().resolve(save_config=False))

    notes: List[str] = []
    lib_files = list(local_model_files or []) + [
        p for p in (parsed.local_model_files or []) if p not in (local_model_files or [])
    ]
    user_catalog, lib_notes = _load_user_spice_models(lib_files)
    notes.extend(lib_notes)
    # 1. Extract explicit connectivity from KiCad when possible
    kicad_pin_map: Dict[str, Dict[str, str]] = {}
    if parsed.schematic_format == SchematicFormat.KICAD and parsed.source_path.is_file():
        cli_map, cli_nets = _extract_kicad_cli_pin_map(parsed.source_path, kicad_cli)
        if cli_map:
            kicad_pin_map = cli_map
            notes.append(f"Extracted exact KiCad netlist connectivity via kicad-cli ({len(cli_nets)} nets).")
        else:
            wire_map, _ = _extract_kicad_sexpr_wires(parsed.source_path)
            if wire_map:
                kicad_pin_map = wire_map
                notes.append("Extracted pin connectivity from KiCad S-expression wires & labels.")
            else:
                notes.append("No explicit wires in .kicad_sch; applied topological rail & stage inference.")

    # 2. Collect power rails & classify primary input supply vs regulated/downstream output rails
    raw_rails = _collect_rails(parsed, rail_overrides=rail_overrides)
    sorted_rail_items = sorted(raw_rails.items(), key=lambda kv: (-kv[1], kv[0]))
    highest_rail_v = sorted_rail_items[0][1]
    lowest_rail_name, lowest_rail_v = sorted_rail_items[-1]

    # Pick the true upstream primary input supply rail (VIN, VBAT, *FUSED*, J1 net, or highest voltage)
    top_voltage_rails = [name for name, v in sorted_rail_items if abs(v - highest_rail_v) < 0.25]
    def _input_rail_priority(rname: str) -> Tuple[int, str]:
        u = rname.upper()
        if any(k in u for k in ("FUSED", "VIN", "VBAT", "VBUS", "RAW")):
            return (0, u)
        if "FILTER" in u:
            return (2, u)
        return (1, u)
    top_voltage_rails.sort(key=_input_rail_priority)
    highest_rail_name = top_voltage_rails[0]

    # Identify regulators & inductor-fed buck stages; output/downstream rails NEVER get stiff V sources
    regulators = [
        c for c in parsed.components
        if not c.is_virtual and not c.dnp and c.category == ComponentCategory.IC_REGULATOR
    ]
    inductors = [
        c for c in parsed.components
        if not c.is_virtual and not c.dnp and c.category == ComponentCategory.INDUCTOR
    ]
    is_implicit_buck = (not regulators) and bool(inductors) and len(sorted_rail_items) > 1 and highest_rail_v > lowest_rail_v

    regulated_rail_names: Set[str] = set()
    downstream_supply_names: Set[str] = set(top_voltage_rails[1:])  # e.g. 12V_filtered downstream of F1/L1
    for reg in regulators:
        reg_vout = _infer_ic_vout(reg.value, reg.symbol_name, fallback=lowest_rail_v)
        for rname, rv in raw_rails.items():
            if abs(rv - reg_vout) < 0.35 and rname != highest_rail_name:
                regulated_rail_names.add(rname)
    # Any standard output rail name (+5V, +3V3, VCC, VDD) when a higher input rail exists is regulated/output
    for rname, rv in sorted_rail_items:
        if rname != highest_rail_name and (
            rv < highest_rail_v - 0.5
            or rname.upper() in {"+5V", "5V", "+3V3", "3V3", "VCC", "VDD", "+1V8", "1V8"}
        ):
            regulated_rail_names.add(rname)
    if is_implicit_buck:
        regulated_rail_names.add(lowest_rail_name)

    synthesized_rails: Dict[str, SynthesizedRail] = {}
    v_idx = 1
    for rname, rv in sorted_rail_items:
        is_user_override = bool(rail_overrides and any(_sanitize_spice_net(k) == rname for k in rail_overrides))
        if rname in regulated_rail_names or rname in downstream_supply_names:
            synthesized_rails[rname] = SynthesizedRail(
                name=rname,
                voltage=rv,
                source_kind="user_override" if is_user_override else "regulated_rail",
                source_ref=None,
            )
            if rname in downstream_supply_names:
                notes.append(f"Preserved downstream filtered rail '{rname}' without injecting conflicting DC source.")
        else:
            src_ref = f"V{v_idx}"
            v_idx += 1
            kind = "user_override" if is_user_override else "injected_dc_source"
            synthesized_rails[rname] = SynthesizedRail(
                name=rname,
                voltage=rv,
                source_kind=kind,
                source_ref=src_ref,
            )
            notes.append(f"Auto-injected primary DC supply {src_ref}: {rname} = {rv:g} V -> GND (0).")

    # 3. Map every physical component to SPICE models & pin connectivity
    model_defs: Dict[str, str] = {}
    syn_components: List[SynthesizedComponent] = []
    node_degree: Dict[str, int] = {}

    def _touch_node(n: str) -> None:
        if n != "0":
            node_degree[n] = node_degree.get(n, 0) + 1

    # Check if an input diode exists (e.g., D1 before U1)
    input_bus_node = highest_rail_name
    diodes = [c for c in parsed.components if not c.is_virtual and not c.dnp and c.category == ComponentCategory.DIODE]
    has_input_schottky = any(
        d.reference.upper().startswith("D") and "LED" not in d.value.upper()
        for d in diodes
    ) and bool(regulators)

    unrecognized_ics: List[Dict[str, Any]] = []
    for comp in parsed.components:
        if comp.is_virtual or comp.dnp or not comp.in_bom:
            continue

        # Target rail for output/passives
        target_rail = lowest_rail_name if len(sorted_rail_items) > 1 else highest_rail_name
        inferred_v = target_rail and raw_rails.get(target_rail, 5.0) or 5.0
        lt_sym, model_name, nom_vf, nom_rds, nom_vout, is_unrec_ic = _attach_spice_model(
            comp, model_defs, inferred_vout=inferred_v, user_catalog=user_catalog
        )
        if is_unrec_ic:
            est_w = round(inferred_v * 0.025, 4)
            unrecognized_ics.append(
                {
                    "reference": comp.reference,
                    "value": comp.value,
                    "package": comp.package or "Unassigned",
                    "estimated_power_w": est_w,
                    "rail": target_rail,
                }
            )

        # If user overrode a regulated rail voltage, adjust regulator nominal target too
        if comp.category == ComponentCategory.IC_REGULATOR and rail_overrides:
            for rk, rv in rail_overrides.items():
                if _sanitize_spice_net(rk) in regulated_rail_names:
                    nom_vout = abs(float(rv))
                    safe_id = re.sub(r"[^A-Za-z0-9_]", "_", comp.value or comp.reference).upper()
                    for prefix_tag in ("LDO", "BUCK"):
                        sub_key = f"{prefix_tag}_{safe_id}"
                        if sub_key in model_defs:
                            if prefix_tag == "BUCK":
                                model_defs[sub_key] = (
                                    f".subckt {sub_key} IN GND OUT\n"
                                    f"* Efficiency-Based Steady-State Switching Buck Model (eff=0.90, Vout={nom_vout:g}V)\n"
                                    f"I_q IN GND 2m\n"
                                    f"G_out GND OUT VALUE={{ limit(( {nom_vout:g} - V(OUT) ) * 200, 0, 10) }}\n"
                                    f"G_in IN GND VALUE={{ max(0, V(OUT) * I(G_out) / (0.90 * max(V(IN), 1))) }}\n"
                                    f".ends {sub_key}"
                                )
                            else:
                                model_defs[sub_key] = (
                                    f".subckt {sub_key} IN GND OUT\n"
                                    f"* Behavioral Linear Regulator (Vout={nom_vout:g}V, Vdrop=1.1V, Iq=5mA)\n"
                                    f"I_q IN GND 5m\n"
                                    f"G_pass IN OUT VALUE={{ max(0, (min(V(IN)-1.1, {nom_vout:g}) - V(OUT)) * 200) }}\n"
                                    f"R_out_bleed OUT GND 10k\n"
                                    f".ends {sub_key}"
                                )

        explicit_pins = kicad_pin_map.get(comp.reference, {})
        pins: Dict[str, str] = {}
        is_sw_reg = _is_switching_regulator(comp.value, comp.symbol_name, comp.description)

        if explicit_pins and len(explicit_pins) >= 2:
            if comp.category == ComponentCategory.IC_REGULATOR:
                # Pick exact IN, GND, OUT/LX pins from multi-pin regulator symbols (e.g. 24-pin MAX17574)
                in_net = next(
                    (v for k, v in explicit_pins.items() if re.search(r"\b(IN|VI|VIN|PVIN)\b", k, re.I)),
                    None,
                )
                gnd_net = next(
                    (v for k, v in explicit_pins.items() if v == "0" or re.search(r"\b(GND|PGND|AGND|VSS|EP)\b", k, re.I)),
                    "0",
                )
                out_net = next(
                    (v for k, v in explicit_pins.items() if re.search(r"\b(LX|SW|PH|OUT|VO|VOUT)\b", k, re.I)),
                    None,
                )
                in_fallback = next((r for r in downstream_supply_names if "FILTER" in r.upper()), highest_rail_name)
                pins = {
                    "IN": in_net if (in_net and in_net != "0") else in_fallback,
                    "GND": "0" if gnd_net in {"0", "GND"} else gnd_net,
                    "OUT": out_net if (out_net and out_net != "0") else target_rail,
                }
            else:
                pins = dict(explicit_pins)
        else:
            # Topological inference based on component role
            if comp.category == ComponentCategory.IC_REGULATOR:
                in_fallback = next((r for r in downstream_supply_names if "FILTER" in r.upper()), highest_rail_name)
                in_node = "N_VIN_PROT" if has_input_schottky else in_fallback
                out_node = lowest_rail_name if lowest_rail_name != highest_rail_name else "N_VOUT"
                pins = {"IN": in_node, "GND": "0", "OUT": out_node}
            elif comp.category == ComponentCategory.DIODE:
                if "LED" in f"{comp.reference.upper()} {comp.value.upper()}":
                    pins = {"A": f"N_{comp.reference}_A", "K": "0"}
                elif has_input_schottky and not is_sw_reg:
                    pins = {"A": highest_rail_name, "K": "N_VIN_PROT"}
                elif is_implicit_buck:
                    pins = {"A": "0", "K": "N_SW"}
                else:
                    pins = {"A": target_rail, "K": "0"}
            elif comp.category == ComponentCategory.RESISTOR:
                r_ohms = _parse_component_si_value(comp.value, unit_hint="ohm") or 1000.0
                if r_ohms <= 5.0 and (regulators or len(sorted_rail_items) > 1):
                    pins = {"1": target_rail, "2": f"N_{comp.reference}_LOAD"}
                else:
                    pins = {"1": target_rail, "2": "0"}
            elif comp.category == ComponentCategory.CAPACITOR:
                pins = {"1": target_rail, "2": "0"}
            elif comp.category == ComponentCategory.INDUCTOR:
                if is_implicit_buck:
                    pins = {"1": "N_SW", "2": target_rail}
                else:
                    pins = {"1": highest_rail_name, "2": target_rail}
            elif comp.category == ComponentCategory.TRANSISTOR:
                pins = {"D_C": target_rail, "G_B": f"N_{comp.reference}_CTRL", "S_E": "0"}
            else:
                pins = {"VCC": target_rail, "GND": "0"}

        for n in pins.values():
            _touch_node(n)

        pin_list = list(pins.values())
        if comp.category == ComponentCategory.RESISTOR:
            spice_card = f"{comp.reference} {pin_list[0]} {pin_list[1]} {_format_spice_value(comp)}"
        elif comp.category == ComponentCategory.CAPACITOR:
            spice_card = f"{comp.reference} {pin_list[0]} {pin_list[1]} {_format_spice_value(comp)}"
        elif comp.category == ComponentCategory.INDUCTOR:
            rser = _infer_inductor_rser(comp)
            spice_card = f"{comp.reference} {pin_list[0]} {pin_list[1]} {_format_spice_value(comp)} Rser={rser:g}"
        elif comp.category == ComponentCategory.FUSE_PROTECTION:
            spice_card = f"R_{comp.reference} {pin_list[0]} {pin_list[1]} 0.02"
        elif comp.category == ComponentCategory.SWITCH_RELAY:
            is_open = "OPEN" in f"{comp.value} {comp.symbol_name} {comp.footprint}".upper()
            spice_card = f"R_{comp.reference} {pin_list[0]} {pin_list[1]} {'100Meg' if is_open else '0.02'}"
        elif comp.category == ComponentCategory.CONNECTOR:
            spice_card = f"R_{comp.reference} {pin_list[0]} {pin_list[1]} 100Meg"
        elif comp.category == ComponentCategory.DIODE:
            spice_card = f"{comp.reference} {pin_list[0]} {pin_list[1]} {model_name}"
        elif comp.category == ComponentCategory.TRANSISTOR:
            p3 = pin_list[2] if len(pin_list) >= 3 else "0"
            spice_card = f"{comp.reference} {pin_list[0]} {pin_list[1]} {p3} {model_name}"
        elif comp.category == ComponentCategory.IC_REGULATOR:
            p3 = pin_list[2] if len(pin_list) >= 3 else target_rail
            spice_card = f"X{comp.reference} {pin_list[0]} {pin_list[1]} {p3} {model_name}"
        else:
            spice_card = f"X{comp.reference} {pin_list[0]} {pin_list[1]} {model_name}"

        syn_components.append(
            SynthesizedComponent(
                reference=comp.reference,
                value=comp.value,
                category=comp.category,
                package=comp.package,
                footprint=comp.footprint,
                ltspice_symbol=lt_sym,
                pins=pins,
                spice_model_name=model_name,
                spice_card=spice_card,
                estimated_iq_a=0.002 if is_sw_reg else (0.005 if comp.category == ComponentCategory.IC_REGULATOR else 0.02),
                nominal_vout=nom_vout,
                nominal_vf=nom_vf,
                nominal_rds_on=nom_rds,
                explicit_power_w=comp.estimated_power_w,
                explicit_current_a=comp.operating_current_a,
                is_regulator_switching=is_sw_reg,
            )
        )

    # 4. Terminate regulated output rails with realistic resistive load to GND (parsed or 50 Ohm default)
    extra_load_cards: List[str] = []
    if is_implicit_buck:
        duty = max(0.05, min(0.95, lowest_rail_v / max(highest_rail_v, 0.5)))
        i_buck_load = max((c.explicit_current_a or 0.0) for c in syn_components) or 0.8
        l_rser = min((_infer_inductor_rser(ind) for ind in inductors), default=0.06)
        v_sw_avg = lowest_rail_v + i_buck_load * l_rser
        extra_load_cards.append(f"V_SW_AVG N_SW 0 DC {v_sw_avg:g}")
        extra_load_cards.append(f"I_LOAD_BUCK {lowest_rail_name} 0 {i_buck_load:g}")
        _touch_node("N_SW")
        _touch_node(lowest_rail_name)
        notes.append(
            f"Synthesized averaged buck stage (D={duty:.2f}, V_SW_AVG={v_sw_avg:g}V, I_load={i_buck_load:g}A) driving {lowest_rail_name}."
        )
    elif regulators:
        # Terminate primary regulated output rail with realistic resistive load to GND
        out_rname = lowest_rail_name if lowest_rail_name != highest_rail_name else "N_VOUT"
        out_rv = raw_rails.get(out_rname, 5.0)
        r_load_ohms, i_load_a, load_reason = _infer_output_load_ohms(parsed, out_rname, out_rv, regulators)
        # If there is a sense resistor in series to a load node, place load there, else directly on out_rname
        sense_nodes = [
            c.pins.get("2")
            for c in syn_components
            if c.category == ComponentCategory.RESISTOR
            and c.pins.get("1") == out_rname
            and c.pins.get("2") not in {"0", out_rname}
            and (_parse_component_si_value(c.value, unit_hint="ohm") or 1000.0) <= 5.0
        ]
        load_node = sense_nodes[0] if sense_nodes else out_rname
        extra_load_cards.append(f"R_LOAD_{out_rname} {load_node} 0 {r_load_ohms:g}")
        _touch_node(load_node)
        notes.append(
            f"Terminated output rail '{load_node}' with resistive load R_LOAD={r_load_ohms:g} Ohm (~{i_load_a:g}A from {load_reason})."
        )

    for sc in syn_components:
        if sc.ltspice_symbol == "LED":
            a_net = sc.pins.get("A", "")
            if a_net.startswith("N_"):
                extra_load_cards.append(f"R_LED_{sc.reference} {lowest_rail_name} {a_net} 330")
                _touch_node(a_net)

    # 5. Auto-Convergence Guard: 1G bleed resistors on any node with degree <= 1 + SPICE options
    convergence_resistors: List[Tuple[str, str, str]] = []
    cg_idx = 1
    for node_name, deg in sorted(node_degree.items()):
        if node_name not in synthesized_rails and deg <= 1:
            cg_ref = f"R_CG_{cg_idx}"
            cg_idx += 1
            convergence_resistors.append((cg_ref, node_name, "1G"))
            notes.append(f"Convergence Guard: added {cg_ref}=1G from floating node '{node_name}' to GND (0).")

    # Detect switching/oscillator nets to decide whether to append .tran alongside .op
    all_net_upper = " ".join([*parsed.nets, *node_degree.keys()]).upper()
    has_switching = (
        any(k in all_net_upper for k in _SWITCHING_NET_KEYWORDS)
        or any(sc.is_regulator_switching for sc in syn_components)
        or any(sc.category == ComponentCategory.INDUCTOR for sc in syn_components)
    )

    directives = [
        f".temp {ambient_temp_c:g}",
        ".options gmin=1e-10 reltol=0.005",
        ".op",
    ]
    if has_switching:
        directives.append(".tran 5m")
        notes.append("Switching/inductive topology detected: added .tran 5m alongside .op.")

    models_list = [model_defs[k] for k in sorted(model_defs.keys())]

    # 6. Build full executable SPICE netlist
    net_lines: List[str] = [
        f"* Autonomous Synthesized LTspice Netlist: {parsed.title or parsed.source_path.stem}",
        f"* Source Schematic: {parsed.source_path.name}",
        f"* Ambient Temperature: {ambient_temp_c:g} C",
        "",
        "* --- Power Rail DC Sources ---",
    ]
    for rail in synthesized_rails.values():
        if rail.source_ref:
            net_lines.append(f"{rail.source_ref} {rail.name} 0 DC {rail.voltage:g}")

    net_lines.extend(["", "* --- Synthesized Components ---"])
    for sc in syn_components:
        net_lines.append(sc.spice_card)

    if extra_load_cards:
        net_lines.extend(["", "* --- Inferred Load & Bias Elements ---"])
        net_lines.extend(extra_load_cards)

    if convergence_resistors:
        net_lines.extend(["", "* --- Auto-Convergence Guard (1G Floating Node Bleeds) ---"])
        for cg_ref, cg_node, cg_val in convergence_resistors:
            net_lines.append(f"{cg_ref} {cg_node} 0 {cg_val}")

    if models_list:
        net_lines.extend(["", "* --- Auto-Mapped SPICE Models & Behavioral Subcircuits ---"])
        net_lines.extend(models_list)

    net_lines.extend(["", "* --- Simulation Directives & Convergence Options ---"])
    net_lines.extend(directives)
    net_lines.append(".end")
    netlist_text = "\n".join(net_lines) + "\n"

    # 7. Build valid LTspice Version 4 .asc schematic
    asc_text = _build_valid_asc(
        title=parsed.title or parsed.source_path.stem,
        rails=synthesized_rails,
        components=syn_components,
        models_and_subckts=models_list,
        convergence_resistors=convergence_resistors,
        directives=directives,
    )

    if output_asc_path is not None:
        out_p = Path(output_asc_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(asc_text, encoding="utf-8")

    return SynthesizedCircuit(
        source_path=parsed.source_path,
        title=parsed.title or parsed.source_path.stem,
        parsed_schematic=parsed,
        rails=synthesized_rails,
        components=syn_components,
        models_and_subckts=models_list,
        convergence_resistors=convergence_resistors,
        directives=directives,
        asc_text=asc_text,
        netlist_text=netlist_text,
        has_switching_nodes=has_switching,
        synthesis_notes=notes,
        rail_voltages={k: v.voltage for k, v in synthesized_rails.items()},
        unrecognized_ics=unrecognized_ics,
    )
