"""Thin CLI wrapper for PCB Thermal & Fabrication Feasibility Auditor.

All parsing, tool discovery, thermal modeling, fabrication checks, and Excel
reporting live under ``core/`` so a GUI or web backend can reuse them directly.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

from core.models import AuditSettings
from core.pipeline import analyze_schematic, default_output_path
from core.project_loader import load_project_from_path
from core.tool_finder import ToolFinder

try:
    from rich.console import Console
    from rich.table import Table
    _HAS_RICH = True
except ImportError:  # pragma: no cover
    _HAS_RICH = False


def _add_tool_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to config.json (defaults to config.json in tool directory).",
    )
    parser.add_argument(
        "--kicad-cli",
        dest="kicad_cli",
        default=None,
        help="Optional override path to kicad-cli executable.",
    )
    parser.add_argument(
        "--ltspice",
        dest="ltspice",
        default=None,
        help="Optional override path to LTspice executable (LTspice.exe / XVIIx64.exe / ltspice).",
    )
    parser.add_argument(
        "--save-overrides",
        action="store_true",
        help="Persist --kicad-cli / --ltspice overrides into config.json.",
    )
    parser.add_argument(
        "--rediscover",
        action="store_true",
        help="Ignore cached paths in config.json and re-scan PATH and OS directories.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pcb-thermal-auditor",
        description="Convert KiCad (.kicad_sch) or LTspice (.asc) schematics into thermal & fabrication Excel reports.",
    )
    sub = parser.add_subparsers(dest="command")

    # Subcommand: analyze
    p_analyze = sub.add_parser(
        "analyze",
        help="Analyze a schematic, PCB layout, SPICE netlist, or .zip archive and generate an Excel (.xlsx) report.",
    )
    p_analyze.add_argument(
        "schematic",
        nargs="?",
        type=Path,
        default=None,
        help="Path to .kicad_sch, .kicad_pcb, .asc, .cir, or .zip archive anywhere on the filesystem.",
    )
    p_analyze.add_argument(
        "-i",
        "--input",
        dest="input_schematic",
        type=Path,
        default=None,
        help="Path to .kicad_sch, .kicad_pcb, .asc, .cir, or .zip archive (alternative to positional argument).",
    )
    p_analyze.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output .xlsx file path (defaults alongside the input schematic).",
    )
    p_analyze.add_argument(
        "--ambient",
        type=float,
        default=25.0,
        help="Ambient temperature in C (default: 25.0).",
    )
    p_analyze.add_argument(
        "--copper-oz",
        type=float,
        default=1.0,
        help="PCB outer-layer copper weight in oz (default: 1.0).",
    )
    p_analyze.add_argument(
        "--layers",
        type=int,
        default=2,
        help="Target PCB layer count (default: 2).",
    )
    p_analyze.add_argument(
        "--airflow",
        type=float,
        default=0.0,
        help="Forced airflow in LFM; 0 = natural convection (default: 0).",
    )
    p_analyze.add_argument(
        "--fab-profile",
        choices=("standard", "advanced", "prototype"),
        default="standard",
        help="PCB fabrication capability tier (default: standard).",
    )
    p_analyze.add_argument(
        "--simulate",
        action="store_true",
        help="Run LTspice batch simulation (-b) when LTspice is available.",
    )
    p_analyze.add_argument(
        "--no-kicad-cli",
        action="store_true",
        help="Skip external kicad-cli netlist enrichment and use built-in parser only.",
    )
    p_analyze.add_argument(
        "--json-summary",
        action="store_true",
        help="Print a JSON summary to stdout instead of formatted tables.",
    )
    _add_tool_flags(p_analyze)

    # Subcommand: discover
    p_discover = sub.add_parser(
        "discover",
        help="Auto-discover KiCad CLI and LTspice installations and update config.json.",
    )
    p_discover.add_argument(
        "--json",
        action="store_true",
        help="Output discovered config.json payload as JSON.",
    )
    _add_tool_flags(p_discover)

    return parser


def _print_report_summary(result: Dict[str, Any]) -> None:
    summary = result["summary"]
    sch = result["schematic"]
    if _HAS_RICH:
        console = Console()
        table = Table(title="PCB Thermal & Fabrication Audit Summary")
        table.add_column("Metric", style="bold cyan")
        table.add_column("Value", style="white")
        table.add_row("Schematic", str(result["input_path"]))
        table.add_row("Format", str(sch["format"]))
        table.add_row("Active BOM Parts", str(summary["active_bom_components"]))
        table.add_row("Total Dissipated Power", f"{summary['total_dissipated_power_w']:.3f} W")
        table.add_row(
            "Peak Estimated Temp",
            f"{summary['max_estimated_temp_c']:.1f} C ({summary['max_temp_component']})",
        )
        table.add_row(
            "Thermal Status (P/W/F)",
            f"{summary['pass_count']} / {summary['warn_count']} / {summary['fail_count']}",
        )
        table.add_row(
            "Fabrication Verdict",
            f"{result['feasibility_verdict']} (Score: {result['feasibility_score']}/100)",
        )
        table.add_row(
            "Recommended Copper / Layers",
            f"{summary['recommended_copper_oz']:.1f} oz / {summary['estimated_min_layers']} layers",
        )
        table.add_row("Excel Report", str(result["output_xlsx"]))
        console.print(table)
    else:
        print(f"Schematic: {result['input_path']}")
        print(f"Format: {sch['format']}")
        print(f"Active BOM Parts: {summary['active_bom_components']}")
        print(f"Total Dissipated Power: {summary['total_dissipated_power_w']:.3f} W")
        print(
            f"Peak Estimated Temp: {summary['max_estimated_temp_c']:.1f} C ({summary['max_temp_component']})"
        )
        print(
            f"Thermal Status (P/W/F): {summary['pass_count']} / {summary['warn_count']} / {summary['fail_count']}"
        )
        print(
            f"Fabrication Verdict: {result['feasibility_verdict']} (Score: {result['feasibility_score']}/100)"
        )
        print(f"Excel Report: {result['output_xlsx']}")


def main(argv: Optional[List[str]] = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)

    # Allow shorthand: `python cli.py path/to/file.kicad_sch` or `python cli.py --input ...` -> `analyze ...`
    if raw_args and raw_args[0] not in {"analyze", "discover", "-h", "--help"}:
        if not raw_args[0].startswith("-") or any(
            a in {"-i", "--input"} or a.startswith("--input=") for a in raw_args
        ):
            raw_args = ["analyze", *raw_args]

    parser = build_parser()
    args = parser.parse_args(raw_args)

    if not args.command:
        parser.print_help()
        return 1

    try:
        if args.command == "discover":
            finder = ToolFinder(config_path=args.config)
            res = finder.resolve(
                kicad_override=args.kicad_cli,
                ltspice_override=args.ltspice,
                force_rediscover=args.rediscover,
                persist_overrides=args.save_overrides,
                save_config=True,
            )
            if args.json:
                print(json.dumps(res.to_config_dict(), indent=2))
            else:
                print(f"Config saved to: {res.config_path}")
                print(f"  kicad-cli : {res.kicad_cli.path or 'Not found'} ({res.kicad_cli.source})")
                print(f"  ltspice   : {res.ltspice.path or 'Not found'} ({res.ltspice.source})")
            return 0

        if args.command == "analyze":
            schematic_path = args.input_schematic or args.schematic
            if not schematic_path:
                parser.error("A schematic, PCB, or archive path is required (positional or --input).")
            resolved_input = Path(schematic_path).expanduser().resolve()
            loaded_proj = load_project_from_path(resolved_input)
            target_out = args.output or default_output_path(resolved_input)
            settings = AuditSettings(
                ambient_temp_c=args.ambient,
                copper_oz=args.copper_oz,
                board_layers=args.layers,
                airflow_lfm=args.airflow,
                fab_profile=args.fab_profile,
                run_simulation=args.simulate,
                use_external_kicad_cli=not args.no_kicad_cli,
            )
            result = analyze_schematic(
                input_path=loaded_proj.entry_path,
                ambient_temp=args.ambient,
                output_xlsx=target_out,
                settings=settings,
                config_path=args.config,
                kicad_override=args.kicad_cli,
                ltspice_override=args.ltspice,
                force_rediscover=args.rediscover,
                persist_overrides=args.save_overrides,
            )
            if args.json_summary:
                print(json.dumps(result, indent=2))
            else:
                _print_report_summary(result)
            return 0

    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
