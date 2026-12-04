"""Unified schematic parser dispatcher for KiCad (.kicad_sch) and LTspice (.asc)."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from core.models import AuditSettings, ParsedSchematic, SchematicFormat
from core.parsers.kicad_parser import parse_kicad_schematic
from core.parsers.kicad_pcb_parser import parse_kicad_pcb
from core.parsers.ltspice_parser import parse_ltspice_schematic
from core.parsers.spice_parser import parse_spice_netlist
from core.tool_finder import ToolDiscoveryResult


def detect_schematic_format(path: Path) -> SchematicFormat:
    """Identify schematic / layout / netlist format from file extension."""
    suffix = path.suffix.lower()
    if suffix == ".kicad_sch":
        return SchematicFormat.KICAD
    if suffix == ".kicad_pcb":
        return SchematicFormat.KICAD_PCB
    if suffix == ".asc":
        return SchematicFormat.LTSPICE
    if suffix in {".cir", ".net", ".sp"}:
        return SchematicFormat.SPICE_NETLIST
    raise ValueError(
        f"Unsupported input format '{path.suffix}'. Expected .kicad_sch, .kicad_pcb, .asc, .cir, .net, or .sp."
    )


def parse_schematic(
    schematic_path: Path,
    tools: Optional[ToolDiscoveryResult] = None,
    settings: Optional[AuditSettings] = None,
) -> ParsedSchematic:
    """Parse any KiCad schematic/PCB, LTspice .asc, or SPICE netlist anywhere on disk."""
    resolved = Path(schematic_path).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Schematic file does not exist: {resolved}")

    fmt = detect_schematic_format(resolved)
    cfg = settings or AuditSettings()

    if fmt == SchematicFormat.KICAD:
        return parse_kicad_schematic(
            resolved,
            kicad_cli=tools.kicad_cli if tools else None,
            use_external_kicad_cli=cfg.use_external_kicad_cli,
        )
    if fmt == SchematicFormat.KICAD_PCB:
        return parse_kicad_pcb(resolved)
    if fmt == SchematicFormat.SPICE_NETLIST:
        return parse_spice_netlist(resolved)

    return parse_ltspice_schematic(
        resolved,
        ltspice=tools.ltspice if tools else None,
        run_simulation=cfg.run_simulation,
    )
