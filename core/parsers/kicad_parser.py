"""KiCad (.kicad_sch) S-expression schematic parser with optional kicad-cli enrichment."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from core.models import ComponentCategory, ComponentRecord, ParsedSchematic, SchematicFormat
from core.parsers.common import (
    classify_component,
    extract_package_from_footprint,
    parse_capacitance_and_voltage,
    parse_rail_voltage,
    parse_si_number,
)
from core.tool_finder import ToolEntry


@dataclass(frozen=True)
class SExpSymbol:
    """Distinguishes an unquoted S-expression atom from a quoted string."""

    name: str


SExpNode = Union[SExpSymbol, str, List[Any]]


def parse_sexp(text: str) -> List[SExpNode]:
    """Parse KiCad S-expression text into nested Python lists."""
    tokens: List[SExpNode] = []
    stack: List[List[SExpNode]] = [tokens]
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "(":
            new_list: List[SExpNode] = []
            stack[-1].append(new_list)
            stack.append(new_list)
            i += 1
            continue
        if ch == ")":
            if len(stack) > 1:
                stack.pop()
            i += 1
            continue
        if ch == '"':
            i += 1
            buf: List[str] = []
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "n":
                        buf.append("\n")
                    elif nxt == "r":
                        buf.append("\r")
                    elif nxt == "t":
                        buf.append("\t")
                    else:
                        buf.append(nxt)
                    i += 2
                    continue
                if c == '"':
                    i += 1
                    break
                buf.append(c)
                i += 1
            stack[-1].append("".join(buf))
            continue

        # Unquoted atom
        start = i
        while i < n and not text[i].isspace() and text[i] not in ("(", ")"):
            i += 1
        stack[-1].append(SExpSymbol(text[start:i]))

    return tokens


def _head(node: Any) -> Optional[str]:
    if isinstance(node, list) and node and isinstance(node[0], SExpSymbol):
        return node[0].name
    return None


def _as_str(node: Any) -> str:
    if isinstance(node, SExpSymbol):
        return node.name
    if isinstance(node, str):
        return node
    return ""


def _find_child(node: List[Any], key: str) -> Optional[List[Any]]:
    for item in node[1:]:
        if _head(item) == key:
            return item
    return None


def _find_children(node: List[Any], key: str) -> List[List[Any]]:
    return [item for item in node[1:] if _head(item) == key]


def _extract_lib_pin_counts(root: List[Any]) -> Dict[str, int]:
    """Count electrical pins defined in (lib_symbols ...) keyed by lib_id."""
    pin_counts: Dict[str, int] = {}
    lib_syms = _find_child(root, "lib_symbols")
    if not lib_syms:
        return pin_counts

    def _count_pins(sym_node: List[Any]) -> int:
        count = 0
        for child in sym_node[1:]:
            h = _head(child)
            if h == "pin":
                count += 1
            elif h == "symbol":
                count += _count_pins(child)
        return count

    for sym in _find_children(lib_syms, "symbol"):
        if len(sym) >= 2:
            lib_id = _as_str(sym[1])
            pin_counts[lib_id] = _count_pins(sym)
    return pin_counts


def _extract_instance_reference(sym_node: List[Any]) -> Optional[str]:
    """Extract per-instance Reference from KiCad 7/8/9 (instances ...) block."""
    instances = _find_child(sym_node, "instances")
    if not instances:
        return None
    for proj in _find_children(instances, "project"):
        for path_node in _find_children(proj, "path"):
            ref_node = _find_child(path_node, "reference")
            if ref_node and len(ref_node) >= 2:
                val = _as_str(ref_node[1]).strip()
                if val:
                    return val
    return None


def _bool_flag(sym_node: List[Any], key: str, default: bool) -> bool:
    child = _find_child(sym_node, key)
    if not child or len(child) < 2:
        return default
    val = _as_str(child[1]).strip().lower()
    if val in {"yes", "true", "1"}:
        return True
    if val in {"no", "false", "0"}:
        return False
    return default


def _parse_float_prop(props: Dict[str, str], keys: Tuple[str, ...], unit_hint: str = "") -> Optional[float]:
    lower_map = {k.lower(): v for k, v in props.items()}
    for key in keys:
        if key.lower() in lower_map:
            parsed = parse_si_number(lower_map[key.lower()], unit_hint=unit_hint)
            if parsed is not None:
                return parsed
    return None


def _run_kicad_cli_netlist(
    schematic_path: Path, kicad_cli: ToolEntry
) -> Tuple[List[str], str, Optional[str]]:
    """Optionally invoke kicad-cli sch export netlist into a temp file."""
    if not kicad_cli.is_available():
        return [], "", None
    try:
        with tempfile.TemporaryDirectory(prefix="kicad_audit_") as tmp_dir:
            out_net = Path(tmp_dir) / "exported.net"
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
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0 or not out_net.is_file():
                note = (proc.stderr or proc.stdout or "").strip()
                return [], "", f"kicad-cli netlist export skipped: {note[:160]}" if note else None

            raw_net_text = out_net.read_text(encoding="utf-8", errors="replace")
            net_tree = parse_sexp(raw_net_text)
            nets: List[str] = []
            for top in net_tree:
                if _head(top) == "export":
                    nets_node = _find_child(top, "nets")
                    if nets_node:
                        for net in _find_children(nets_node, "net"):
                            name_node = _find_child(net, "name")
                            if name_node and len(name_node) >= 2:
                                name = _as_str(name_node[1]).strip()
                                if name and name not in nets:
                                    nets.append(name)
            return nets, raw_net_text, None
    except (OSError, subprocess.SubprocessError) as exc:
        return [], "", f"kicad-cli invocation failed ({exc}); using built-in S-expression parser."


def parse_kicad_schematic(
    path: Path,
    kicad_cli: Optional[ToolEntry] = None,
    use_external_kicad_cli: bool = True,
) -> ParsedSchematic:
    """Parse a KiCad .kicad_sch file (and any hierarchical sub-sheets)."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"KiCad schematic not found: {resolved}")

    result = ParsedSchematic(
        source_path=resolved,
        schematic_format=SchematicFormat.KICAD,
    )
    visited_files: Set[Path] = set()
    seen_nets: Set[str] = set()
    power_rails: Dict[str, float] = {}
    sheet_counter = 0
    entry_root: Optional[List[Any]] = None

    def _parse_sheet(sheet_file: Path, sheet_hierarchy: str) -> None:
        nonlocal sheet_counter, entry_root
        canon = sheet_file.resolve()
        if canon in visited_files or not canon.is_file():
            return
        visited_files.add(canon)
        sheet_counter += 1

        text = canon.read_text(encoding="utf-8", errors="replace")
        nodes = parse_sexp(text)
        root: Optional[List[Any]] = None
        for n in nodes:
            if _head(n) == "kicad_sch":
                root = n
                break
        if root is None:
            raise ValueError(f"Invalid KiCad schematic (missing kicad_sch root): {canon}")

        if sheet_counter == 1:
            entry_root = root
            tb = _find_child(root, "title_block")
            if tb:
                t_node = _find_child(tb, "title")
                r_node = _find_child(tb, "rev")
                if t_node and len(t_node) >= 2:
                    result.title = _as_str(t_node[1]).strip()
                if r_node and len(r_node) >= 2:
                    result.revision = _as_str(r_node[1]).strip()

        lib_pins = _extract_lib_pin_counts(root)

        # Extract schematic text annotations (e.g., "Output: 5V 1A")
        for txt_node in _find_children(root, "text"):
            if len(txt_node) >= 2:
                txt_val = _as_str(txt_node[1]).strip()
                if txt_val:
                    result.schematic_texts.append(txt_val)

        # Extract net labels and power rails
        for label_key in ("label", "global_label", "hierarchical_label"):
            for lbl in _find_children(root, label_key):
                if len(lbl) >= 2:
                    net_name = _as_str(lbl[1]).strip()
                    if net_name:
                        seen_nets.add(net_name)
                        rail_v = parse_rail_voltage(net_name)
                        if rail_v is not None:
                            power_rails[net_name] = rail_v

        # Extract placed symbols
        for sym in _find_children(root, "symbol"):
            lib_node = _find_child(sym, "lib_id")
            lib_id = _as_str(lib_node[1]).strip() if (lib_node and len(lib_node) >= 2) else ""
            at_node = _find_child(sym, "at")
            sch_x: Optional[float] = None
            sch_y: Optional[float] = None
            sch_rot = 0.0
            if at_node and len(at_node) >= 3:
                try:
                    sch_x = float(_as_str(at_node[1]))
                    sch_y = float(_as_str(at_node[2]))
                    if len(at_node) >= 4:
                        sch_rot = float(_as_str(at_node[3]))
                except ValueError:
                    pass

            props: Dict[str, str] = {}
            for prop in _find_children(sym, "property"):
                if len(prop) >= 3:
                    p_name = _as_str(prop[1]).strip()
                    p_val = _as_str(prop[2]).strip()
                    props[p_name] = p_val

            ref = _extract_instance_reference(sym) or props.get("Reference", "").strip()
            value = props.get("Value", "").strip()
            footprint = props.get("Footprint", "").strip()
            description = props.get("Description", "") or props.get("ki_description", "")

            if not ref:
                continue

            is_virtual = (
                ref.startswith("#PWR")
                or ref.startswith("#FLG")
                or lib_id.lower().startswith("power:")
            )
            if is_virtual and value:
                seen_nets.add(value)
                rail_v = parse_rail_voltage(value)
                if rail_v is not None:
                    power_rails[value] = rail_v

            dnp = _bool_flag(sym, "dnp", False) or (
                props.get("DNP", "").strip().lower() in {"1", "yes", "true", "dnp"}
            )
            in_bom = _bool_flag(sym, "in_bom", True)
            on_board = _bool_flag(sym, "on_board", True)

            category = classify_component(ref, lib_id, value, description)
            raw_pkg = props.get("Package", "").strip()
            package = extract_package_from_footprint(raw_pkg or footprint, lib_id)
            mpn = (
                props.get("MPN", "")
                or props.get("Manufacturer_Part_Number", "")
                or props.get("PartNumber", "")
            ).strip()

            rated_power = _parse_float_prop(
                props, ("RatedPower", "Pmax", "PowerRating", "Wattage"), unit_hint="W"
            )
            est_power = _parse_float_prop(
                props, ("Power", "P_diss", "Pdiss", "PowerDissipation"), unit_hint="W"
            )
            rth_ja = _parse_float_prop(props, ("Rth_JA", "RthJA", "ThetaJA"))
            max_temp = _parse_float_prop(props, ("Tmax", "Tj_max", "MaxTemp"))
            op_volt = _parse_float_prop(props, ("Voltage", "Vop", "Vin"), unit_hint="V")
            volt_rating = _parse_float_prop(props, ("Vmax", "VoltageRating"), unit_hint="V")
            op_curr = _parse_float_prop(props, ("Current", "Iop", "Imax"), unit_hint="A")

            power_source = "explicit" if est_power is not None else "heuristic"
            if is_virtual or dnp or not in_bom:
                power_source = "none"

            result.components.append(
                ComponentRecord(
                    reference=ref,
                    value=value,
                    category=category,
                    footprint=footprint,
                    package=package,
                    symbol_name=lib_id,
                    description=description,
                    sheet_path=sheet_hierarchy,
                    dnp=dnp,
                    in_bom=in_bom,
                    on_board=on_board,
                    rated_power_w=rated_power,
                    estimated_power_w=est_power,
                    power_source=power_source,
                    voltage_rating_v=volt_rating,
                    operating_voltage_v=op_volt,
                    operating_current_a=op_curr,
                    rth_ja_c_per_w=rth_ja,
                    max_temp_c=max_temp,
                    mpn=mpn,
                    pins_count=lib_pins.get(lib_id, 0),
                    is_virtual=is_virtual,
                    properties=props,
                    sch_x=sch_x,
                    sch_y=sch_y,
                    sch_rotation_deg=sch_rot,
                )
            )

        # Follow hierarchical subsheets
        for sheet_node in _find_children(root, "sheet"):
            sheet_file_val = ""
            sheet_name_val = ""
            for prop in _find_children(sheet_node, "property"):
                if len(prop) >= 3:
                    k = _as_str(prop[1]).strip().lower()
                    v = _as_str(prop[2]).strip()
                    if k in {"sheetfile", "sheet file"}:
                        sheet_file_val = v
                    elif k in {"sheetname", "sheet name"}:
                        sheet_name_val = v
            if sheet_file_val:
                sub_path = (canon.parent / sheet_file_val).resolve()
                if sub_path.is_file():
                    sub_hier = f"{sheet_hierarchy.rstrip('/')}/{sheet_name_val or sub_path.stem}"
                    _parse_sheet(sub_path, sub_hier)
                else:
                    result.parser_notes.append(
                        f"Referenced hierarchical sheet not found: {sheet_file_val}"
                    )

    _parse_sheet(resolved, "/")

    for comp in result.components:
        if comp.category == ComponentCategory.CAPACITOR:
            cap_uf, cap_vr = parse_capacitance_and_voltage(
                comp.value,
                comp.properties,
                result.schematic_texts,
                comp.footprint,
                comp.package,
            )
            comp.capacitance_uf = cap_uf
            if comp.voltage_rating_v is None:
                comp.voltage_rating_v = cap_vr

    # Optional enrichment via kicad-cli
    cli_raw_netlist = ""
    log_lines = [
        f"[kicad_parser] Loaded schematic: {resolved}",
        f"[kicad_parser] Parsed {sheet_counter} sheet(s), {len(result.components)} symbol instance(s).",
    ]
    if use_external_kicad_cli and kicad_cli and kicad_cli.is_available():
        cli_nets, cli_raw_netlist, note = _run_kicad_cli_netlist(resolved, kicad_cli)
        if cli_nets:
            seen_nets.update(cli_nets)
            for net_name in cli_nets:
                rail_v = parse_rail_voltage(net_name)
                if rail_v is not None and net_name not in power_rails:
                    power_rails[net_name] = rail_v
            result.used_external_tool = True
            result.external_tool_name = kicad_cli.path
            log_lines.append(f"[kicad-cli] Exported netlist via {kicad_cli.path} ({len(cli_nets)} nets).")
        if note:
            result.parser_notes.append(note)
            log_lines.append(f"[kicad-cli] {note}")
    else:
        log_lines.append("[kicad-cli] Binary not configured; used built-in S-expression parser.")

    if not result.title:
        result.title = resolved.stem

    result.sheet_count = sheet_counter
    result.nets = sorted(seen_nets)
    result.power_rails = power_rails

    if cli_raw_netlist:
        result.netlist_text = cli_raw_netlist
    else:
        net_lines = [
            f"* KiCad Schematic Netlist & Component Extract: {result.title}",
            f"* Source: {resolved.name}",
            f"* Power Rails: {', '.join(f'{k}={v:g}V' for k, v in sorted(power_rails.items())) or 'None detected'}",
            f"* Nets ({len(result.nets)}): {', '.join(result.nets) or 'None'}",
            "",
        ]
        for comp in result.components:
            if comp.is_virtual:
                continue
            dnp_tag = " [DNP]" if comp.dnp else ""
            net_lines.append(
                f"{comp.reference:<8} {comp.value:<16} {comp.footprint or '<unassigned>'}{dnp_tag}"
            )
        result.netlist_text = "\n".join(net_lines)

    if entry_root is not None:
        from core.schematic_geometry import attach_voltages_to_geometry, extract_kicad_schematic_geometry

        result.schematic_geometry = extract_kicad_schematic_geometry(entry_root, result.components)
        attach_voltages_to_geometry(result)

    log_lines.append(
        f"[kicad_parser] Detected power rails: {', '.join(power_rails.keys()) or 'none (using 5V/3.3V fallback)'}"
    )
    result.execution_log = "\n".join(log_lines)
    return result
