"""SPICE netlist parser for .cir, .net, and .sp files."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Dict, List, Set

from core.models import ComponentCategory, ComponentRecord, ParsedSchematic, SchematicFormat
from core.parsers.common import classify_component, extract_package_from_footprint, parse_rail_voltage, parse_si_number


def parse_spice_netlist(path: Path) -> ParsedSchematic:
    """Parse a standard SPICE netlist (.cir, .net, .sp) into a ParsedSchematic."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"SPICE netlist not found: {resolved}")

    text = resolved.read_text(encoding="utf-8", errors="replace")
    raw_lines = text.splitlines()
    title = resolved.stem
    if raw_lines and raw_lines[0].strip().startswith("*"):
        t = raw_lines[0].strip().lstrip("*").strip()
        if t:
            title = t

    components: List[ComponentRecord] = []
    nets: Set[str] = set()
    power_rails: Dict[str, float] = {}
    directives: List[str] = []

    in_subckt = False
    for raw_line in raw_lines[1:] if len(raw_lines) > 1 else raw_lines:
        line = raw_line.strip()
        if not line or line.startswith("*") or line.startswith(";"):
            continue
        upper = line.upper()
        if upper.startswith(".SUBCKT"):
            in_subckt = True
            directives.append(line)
            continue
        if upper.startswith(".ENDS"):
            in_subckt = False
            directives.append(line)
            continue
        if line.startswith("."):
            directives.append(line)
            continue
        if in_subckt:
            continue

        tokens = line.split()
        if len(tokens) < 3:
            continue
        ref = tokens[0].strip()
        prefix = ref[0].upper()

        if prefix in {"V", "I"}:
            n1, n2 = tokens[1], tokens[2]
            nets.update([n1, n2])
            val_str = " ".join(tokens[3:])
            if prefix == "V":
                v_num = parse_si_number(val_str.replace("DC", "").strip(), unit_hint="V")
                if v_num is not None:
                    rail_name = n1 if n1 != "0" else n2
                    if rail_name != "0":
                        power_rails[rail_name] = abs(v_num)
            components.append(
                ComponentRecord(
                    reference=ref,
                    value=val_str or "DC",
                    category=ComponentCategory.POWER_SOURCE,
                    is_virtual=True,
                    in_bom=False,
                    on_board=False,
                    power_source="none",
                    properties={"spice_nodes": f"{n1} {n2}"},
                )
            )
            continue

        if prefix in {"R", "C", "L"} and len(tokens) >= 4:
            n1, n2, val_tok = tokens[1], tokens[2], tokens[3]
            nets.update([n1, n2])
            cat = classify_component(ref, "", val_tok)
            pkg = extract_package_from_footprint(" ".join(tokens[4:]))
            components.append(
                ComponentRecord(
                    reference=ref,
                    value=val_tok,
                    category=cat,
                    package=pkg,
                    power_source="heuristic",
                    properties={"spice_nodes": f"{n1} {n2}"},
                )
            )
        elif prefix == "D" and len(tokens) >= 4:
            n1, n2, model_tok = tokens[1], tokens[2], tokens[3]
            nets.update([n1, n2])
            components.append(
                ComponentRecord(
                    reference=ref,
                    value=model_tok,
                    category=ComponentCategory.DIODE,
                    power_source="heuristic",
                    properties={"spice_nodes": f"{n1} {n2}"},
                )
            )
        elif prefix in {"Q", "M"} and len(tokens) >= 5:
            node_slice = tokens[1:4]
            nets.update(node_slice)
            model_tok = tokens[4] if len(tokens) == 5 else tokens[5] if len(tokens) > 5 else tokens[4]
            components.append(
                ComponentRecord(
                    reference=ref,
                    value=model_tok,
                    category=ComponentCategory.TRANSISTOR,
                    power_source="heuristic",
                    properties={"spice_nodes": " ".join(node_slice)},
                )
            )
        elif prefix in {"X", "U"} and len(tokens) >= 4:
            model_tok = tokens[-1]
            node_slice = tokens[1:-1]
            nets.update(node_slice)
            cat = classify_component(ref, model_tok, model_tok)
            components.append(
                ComponentRecord(
                    reference=ref,
                    value=model_tok,
                    category=cat,
                    power_source="heuristic",
                    properties={"spice_nodes": " ".join(node_slice)},
                )
            )

        for n in nets:
            rv = parse_rail_voltage(n)
            if rv is not None and n not in power_rails and n != "0":
                power_rails[n] = rv

    notes = [f"Parsed SPICE netlist '{resolved.name}': {len(components)} elements, {len(nets)} nets."]
    return ParsedSchematic(
        source_path=resolved,
        schematic_format=SchematicFormat.SPICE_NETLIST,
        title=title,
        components=components,
        nets=sorted(n for n in nets if n != "0"),
        power_rails=power_rails,
        spice_directives=directives,
        parser_notes=notes,
        netlist_text=text,
        execution_log="\n".join(["[spice_parser] " + n for n in notes]),
    )
