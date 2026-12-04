"""LTspice (.asc) schematic parser with optional LTspice batch simulation."""

from __future__ import annotations

from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Dict, List, Optional, Set, Tuple

from core.models import ComponentCategory, ComponentRecord, ParsedSchematic, SchematicFormat
from core.parsers.common import (
    classify_component,
    extract_package_from_footprint,
    parse_capacitance_and_voltage,
    parse_rail_voltage,
    parse_si_number,
)
from core.tool_finder import ToolEntry


_KV_TOKEN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^\s]+)")


def _read_asc_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    # Heuristic check for BOM-less UTF-16LE (common in LTspice XVII with micro/ohm chars)
    if b"\x00" in raw[:200]:
        try:
            return raw.decode("utf-16-le", errors="replace")
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", errors="replace")


def _parse_spice_kv(line: str) -> Dict[str, str]:
    return {k.lower(): v for k, v in _KV_TOKEN_RE.findall(line)}


def _extract_dc_voltage(value_str: str) -> Optional[float]:
    if not value_str:
        return None
    s = value_str.strip()
    # Direct numeric e.g. "12", "5V", "3.3"
    direct = parse_si_number(s, unit_hint="V")
    if direct is not None:
        return abs(direct)
    # "DC 12" or "PULSE(0 12 0 1n 1n 5u 10u)" -> take high level or DC level
    dc_match = re.search(r"\bDC\s+([+-]?\d+(?:\.\d+)?[fpnuµμmkKMGT]?)", s, re.IGNORECASE)
    if dc_match:
        return abs(parse_si_number(dc_match.group(1), unit_hint="V") or 0.0)
    pulse_match = re.search(
        r"(?:PULSE|SINE|PWL)\s*\(\s*[+-]?\d+(?:\.\d+)?[a-zA-Z]*\s+([+-]?\d+(?:\.\d+)?[fpnuµμmkKMGT]?)",
        s,
        re.IGNORECASE,
    )
    if pulse_match:
        return abs(parse_si_number(pulse_match.group(1), unit_hint="V") or 0.0)
    return None


def _run_ltspice_batch_sim(
    asc_path: Path, ltspice: ToolEntry
) -> Tuple[Dict[str, Dict[str, float]], str, Optional[str]]:
    """Optionally run LTspice in batch mode (-b) on a temp copy to read .log/.op."""
    if not ltspice.is_available():
        return {}, "", None
    try:
        with tempfile.TemporaryDirectory(prefix="ltspice_audit_") as tmp_dir:
            tmp_asc = Path(tmp_dir) / asc_path.name
            shutil.copy2(asc_path, tmp_asc)
            # Copy local .lib / .sub / .asy sidecars if present
            for ext in ("*.lib", "*.sub", "*.mod", "*.asy", "*.txt"):
                for sidecar in asc_path.parent.glob(ext):
                    if sidecar.is_file():
                        shutil.copy2(sidecar, Path(tmp_dir) / sidecar.name)

            cmd = ltspice.build_command(["-b", "-Run", str(tmp_asc)])
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
            log_path = tmp_asc.with_suffix(".log")
            if not log_path.is_file():
                msg = (proc.stderr or proc.stdout or "").strip()
                return {}, "", f"LTspice batch run produced no .log file ({msg[:120]})"

            log_text = _read_asc_text(log_path)
            op_data: Dict[str, Dict[str, float]] = {}
            for line in log_text.splitlines():
                # Parse lines like "I(R1): 0.012" or "V(n001): 5.0" or "P(R1): 0.144"
                m = re.match(
                    r"^\s*([IVP])\(([^)]+)\)\s*[:=]\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)",
                    line,
                )
                if m:
                    metric, ref, val_str = m.groups()
                    op_data.setdefault(ref.strip(), {})[metric.upper()] = float(val_str)
            return op_data, log_text, None
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, "", f"LTspice batch execution skipped ({exc}); using analytical estimation."


def parse_ltspice_schematic(
    path: Path,
    ltspice: Optional[ToolEntry] = None,
    run_simulation: bool = False,
) -> ParsedSchematic:
    """Parse an LTspice .asc schematic file."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"LTspice schematic not found: {resolved}")

    text = _read_asc_text(resolved)
    lines = text.splitlines()

    result = ParsedSchematic(
        source_path=resolved,
        schematic_format=SchematicFormat.LTSPICE,
        title=resolved.stem,
    )

    seen_nets: Set[str] = set()
    power_rails: Dict[str, float] = {}
    directives: List[str] = []

    current_symbol: Optional[Dict[str, str]] = None
    raw_symbols: List[Dict[str, str]] = []

    def _flush_symbol() -> None:
        nonlocal current_symbol
        if current_symbol is not None:
            raw_symbols.append(current_symbol)
            current_symbol = None

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        upper_line = line.upper()

        if upper_line.startswith("SYMBOL "):
            _flush_symbol()
            parts = line.split()
            sym_type = parts[1] if len(parts) > 1 else ""
            current_symbol = {
                "_symbol": sym_type,
                "_x": parts[2] if len(parts) > 2 else "",
                "_y": parts[3] if len(parts) > 3 else "",
                "_rot": parts[4] if len(parts) > 4 else "R0",
            }
            continue

        if upper_line.startswith("SYMATTR ") and current_symbol is not None:
            # SYMATTR <Key> <Rest of line>
            parts = line.split(None, 2)
            if len(parts) >= 3:
                attr_key, attr_val = parts[1], parts[2].strip()
                current_symbol[attr_key] = attr_val
            elif len(parts) == 2:
                current_symbol[parts[1]] = ""
            continue

        if upper_line.startswith("FLAG "):
            _flush_symbol()
            parts = line.split(None, 3)
            if len(parts) >= 4:
                net_name = "GND" if parts[3].strip() == "0" else parts[3].strip()
                seen_nets.add(net_name)
                rv = parse_rail_voltage(net_name)
                if rv is not None:
                    power_rails[net_name] = rv
            continue

        if upper_line.startswith("TEXT "):
            _flush_symbol()
            # TEXT x y align size !<directive> or ;<comment>
            bang_idx = line.find("!")
            if bang_idx != -1:
                directive = line[bang_idx + 1 :].strip()
                if directive:
                    directives.append(directive)
            continue

        if upper_line.startswith(
            ("WIRE ", "WINDOW ", "SHEET ", "VERSION ", "LINE ", "RECTANGLE ", "CIRCLE ", "ARC ", "IOPIN ", "BUS ")
        ):
            if not upper_line.startswith("WINDOW "):
                _flush_symbol()
            continue

    _flush_symbol()

    for sym in raw_symbols:
        sym_type = sym.get("_symbol", "")
        ref = sym.get("InstName", "").strip()
        if not ref:
            continue

        val = sym.get("Value", "").strip()
        val2 = sym.get("Value2", "").strip()
        spice_line = sym.get("SpiceLine", "").strip()
        spice_line2 = sym.get("SpiceLine2", "").strip()
        combined_spice = f"{val2} {spice_line} {spice_line2}".strip()
        kv = _parse_spice_kv(combined_spice)

        # Combine display value cleanly
        display_val = val or val2 or sym_type
        category = classify_component(ref, sym_type, display_val)

        # Simulation voltage/current sources are virtual unless clearly marked as physical connectors/batteries
        sym_lower = sym_type.lower()
        is_sim_source = sym_lower in {"voltage", "current", "bv", "bi", "e", "g", "f", "h"}
        if is_sim_source and category == ComponentCategory.POWER_SOURCE:
            dc_v = _extract_dc_voltage(val)
            if dc_v is not None:
                power_rails[f"{ref}_SRC"] = dc_v

        footprint = kv.get("footprint", "") or sym.get("Footprint", "")
        raw_package = kv.get("package", "") or sym.get("Package", "")
        package = extract_package_from_footprint(raw_package or footprint, sym_type)
        mpn = kv.get("mfg", "") or sym.get("MPN", "")

        rated_power = None
        if "pwr" in kv:
            rated_power = parse_si_number(kv["pwr"], unit_hint="W")
        elif "pmax" in kv:
            rated_power = parse_si_number(kv["pmax"], unit_hint="W")

        est_power = None
        if "pdiss" in kv:
            est_power = parse_si_number(kv["pdiss"], unit_hint="W")
        elif "power" in kv:
            est_power = parse_si_number(kv["power"], unit_hint="W")

        volt_rating = parse_si_number(kv.get("vpk", "") or kv.get("vmax", ""), unit_hint="V")
        op_current = parse_si_number(kv.get("ipk", ""), unit_hint="A")
        rth_ja = parse_si_number(kv.get("rthja", "") or kv.get("rth_ja", ""))

        props: Dict[str, str] = {k: v for k, v in sym.items() if not k.startswith("_")}
        props["symbol_type"] = sym_type
        if kv:
            props.update({f"spice_{k}": v for k, v in kv.items()})

        cap_uf: Optional[float] = None
        if category == ComponentCategory.CAPACITOR:
            cap_uf, cap_vr = parse_capacitance_and_voltage(
                display_val, props, result.schematic_texts, footprint, package
            )
            if volt_rating is None:
                volt_rating = cap_vr

        power_source = "explicit" if est_power is not None else "heuristic"
        if is_sim_source:
            power_source = "none"

        sch_x: Optional[float] = None
        sch_y: Optional[float] = None
        sch_rot = 0.0
        try:
            if sym.get("_x") and sym.get("_y"):
                sch_x = float(sym["_x"])
                sch_y = float(sym["_y"])
                rot_tok = str(sym.get("_rot") or "R0").upper().lstrip("RM")
                if rot_tok.isdigit():
                    sch_rot = float(rot_tok)
        except ValueError:
            pass

        result.components.append(
            ComponentRecord(
                reference=ref,
                value=display_val,
                category=category,
                footprint=footprint,
                package=package,
                symbol_name=sym_type,
                description=f"LTspice {sym_type}",
                sheet_path="/",
                dnp=False,
                in_bom=not is_sim_source,
                on_board=not is_sim_source,
                rated_power_w=rated_power,
                estimated_power_w=est_power,
                power_source=power_source,
                capacitance_uf=cap_uf,
                voltage_rating_v=volt_rating,
                operating_current_a=op_current,
                rth_ja_c_per_w=rth_ja,
                mpn=mpn,
                is_virtual=is_sim_source,
                properties=props,
                sch_x=sch_x,
                sch_y=sch_y,
                sch_rotation_deg=sch_rot,
            )
        )

    # Optional LTspice batch simulation
    sim_log_text = ""
    log_lines = [
        f"[ltspice_parser] Loaded schematic: {resolved}",
        f"[ltspice_parser] Parsed {len(result.components)} symbol(s), {len(seen_nets)} net flag(s), {len(directives)} SPICE directive(s).",
    ]
    if run_simulation and ltspice and ltspice.is_available():
        op_data, sim_log_text, note = _run_ltspice_batch_sim(resolved, ltspice)
        if op_data:
            result.sim_operating_point = op_data
            result.used_external_tool = True
            result.external_tool_name = ltspice.path
            log_lines.append(f"[ltspice] Batch simulation completed via {ltspice.path}.")
        if note:
            result.parser_notes.append(note)
            log_lines.append(f"[ltspice] {note}")
    else:
        status_msg = "not configured" if not (ltspice and ltspice.is_available()) else "simulation flag disabled"
        log_lines.append(f"[ltspice] External binary {status_msg}; analytical thermal estimation active.")

    result.nets = sorted(seen_nets)
    result.power_rails = power_rails
    result.spice_directives = directives

    from core.schematic_geometry import extract_ltspice_schematic_geometry, attach_voltages_to_geometry

    result.schematic_geometry = extract_ltspice_schematic_geometry(text, result.components)
    attach_voltages_to_geometry(result, node_voltages=result.sim_operating_point and {})

    net_lines = [f"* LTspice Schematic SPICE Summary: {resolved.name}"]
    if power_rails:
        net_lines.append(
            f"* Detected Rails: {', '.join(f'{k}={v:g}V' for k, v in sorted(power_rails.items()))}"
        )
    for comp in result.components:
        spice_extra = comp.properties.get("SpiceLine", "")
        net_lines.append(
            f"{comp.reference:<8} [{comp.symbol_name}] {comp.value} {spice_extra}".strip()
        )
    for d in directives:
        net_lines.append(d)
    net_lines.append(".end")
    result.netlist_text = "\n".join(net_lines)

    if sim_log_text:
        log_lines.append("--- LTspice .log ---")
        log_lines.append(sim_log_text.strip())
    result.execution_log = "\n".join(log_lines)
    return result
