"""High-level decoupled audit pipeline for CLI and future UI frontends."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union

from core.evaluator import evaluate_synthesized_simulation
from core.excel_exporter import export_audit_to_excel
from core.excel_reporter import write_excel_report
from core.fab_checker import build_bom_lines, check_fabrication_feasibility
from core.ltspice_runner import LtspiceSimulationResult, run_ltspice_simulation
from core.ltspice_synthesizer import SynthesizedCircuit, synthesize_ltspice_circuit
from core.models import AuditReport, AuditSettings, SchematicFormat
from core.parsers import parse_schematic
from core.parsers.kicad_pcb_parser import enrich_schematic_with_pcb
from core.project_loader import load_project_from_path
from core.thermal_analyzer import analyze_thermal
from core.tool_finder import ToolFinder


def default_output_path(schematic_path: Union[str, Path]) -> Path:
    """Derive a default .xlsx report path next to the input schematic."""
    resolved = Path(schematic_path).expanduser().resolve()
    return resolved.with_name(f"{resolved.stem}_thermal_fab_report.xlsx")


def run_audit(
    schematic_path: Union[str, Path],
    settings: Optional[AuditSettings] = None,
    config_path: Optional[Union[str, Path]] = None,
    kicad_override: Optional[str] = None,
    ltspice_override: Optional[str] = None,
    force_rediscover: bool = False,
    persist_overrides: bool = False,
    package_overrides: Optional[Mapping[str, str]] = None,
) -> AuditReport:
    """Parse any KiCad/LTspice schematic and compute structured AuditReport data."""
    cfg = settings or AuditSettings()
    cfg_path = Path(config_path) if config_path is not None else None
    finder = ToolFinder(config_path=cfg_path)
    tools = finder.resolve(
        kicad_override=kicad_override,
        ltspice_override=ltspice_override,
        force_rediscover=force_rediscover,
        persist_overrides=persist_overrides,
        save_config=True,
    )

    loaded = load_project_from_path(Path(schematic_path))
    parsed = parse_schematic(loaded.entry_path, tools=tools, settings=cfg)
    if loaded.local_model_files:
        parsed.local_model_files = list(loaded.local_model_files)
    if loaded.paired_pcb_path and parsed.schematic_format != SchematicFormat.KICAD_PCB:
        enrich_schematic_with_pcb(parsed, loaded.paired_pcb_path)
    for note in loaded.notes:
        if note not in parsed.parser_notes:
            parsed.parser_notes.append(note)

    if package_overrides:
        baseline_results, _ = analyze_thermal(parsed, settings=cfg)
        baseline_by_ref = {r.reference: r for r in baseline_results}
        applied_notes: list[str] = []
        for comp in parsed.components:
            new_pkg = package_overrides.get(comp.reference)
            if not new_pkg:
                continue
            clean_pkg = str(new_pkg).strip()
            if not clean_pkg:
                continue
            # Preserve baseline dissipated power so package swap only changes thermal capability
            if comp.reference in baseline_by_ref and comp.estimated_power_w is None:
                comp.estimated_power_w = baseline_by_ref[comp.reference].power_w
                comp.power_source = baseline_by_ref[comp.reference].power_source
            old_pkg = comp.package or comp.footprint or "Unassigned"
            comp.package = clean_pkg
            comp.footprint = clean_pkg
            comp.rated_power_w = None
            comp.rth_ja_c_per_w = None
            comp.max_temp_c = None
            applied_notes.append(f"What-If Override: {comp.reference} ({old_pkg} -> {clean_pkg})")
        if applied_notes:
            parsed.parser_notes.extend(applied_notes)

    thermal_results, thermal_summary = analyze_thermal(parsed, settings=cfg)
    fab_summary = check_fabrication_feasibility(parsed, thermal_summary, settings=cfg)
    bom_lines = build_bom_lines(parsed, thermal_results)

    return AuditReport(
        schematic=parsed,
        settings=cfg,
        tool_config=tools.to_config_dict(),
        thermal_results=thermal_results,
        thermal_summary=thermal_summary,
        fab_summary=fab_summary,
        bom_lines=bom_lines,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
    )


def run_audit_and_export(
    schematic_path: Union[str, Path],
    output_path: Optional[Union[str, Path]] = None,
    settings: Optional[AuditSettings] = None,
    config_path: Optional[Union[str, Path]] = None,
    kicad_override: Optional[str] = None,
    ltspice_override: Optional[str] = None,
    force_rediscover: bool = False,
    persist_overrides: bool = False,
    package_overrides: Optional[Mapping[str, str]] = None,
) -> Tuple[AuditReport, Path]:
    """Run the full audit pipeline and write the formatted Excel report."""
    report = run_audit(
        schematic_path=schematic_path,
        settings=settings,
        config_path=config_path,
        kicad_override=kicad_override,
        ltspice_override=ltspice_override,
        force_rediscover=force_rediscover,
        persist_overrides=persist_overrides,
        package_overrides=package_overrides,
    )
    target_xlsx = Path(output_path) if output_path else default_output_path(schematic_path)
    written = write_excel_report(report, target_xlsx)
    return report, written


def analyze_schematic(
    input_path: Union[str, Path],
    ambient_temp: float = 25.0,
    output_xlsx: Optional[Union[str, Path]] = None,
    *,
    settings: Optional[AuditSettings] = None,
    config_path: Optional[Union[str, Path]] = None,
    kicad_override: Optional[str] = None,
    ltspice_override: Optional[str] = None,
    force_rediscover: bool = False,
    persist_overrides: bool = False,
    package_overrides: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Single decoupled entry point for CLI and UI frontends.

    Parses any KiCad (.kicad_sch) or LTspice (.asc) schematic, runs thermal and
    fabrication feasibility checks, writes the formatted .xlsx report, and
    returns a JSON-serializable dictionary containing the feasibility verdict,
    summary metrics, per-component thermal table, fabrication checks, and BOM.
    """
    cfg = settings if settings is not None else AuditSettings(ambient_temp_c=float(ambient_temp))
    report, written = run_audit_and_export(
        schematic_path=input_path,
        output_path=output_xlsx,
        settings=cfg,
        config_path=config_path,
        kicad_override=kicad_override,
        ltspice_override=ltspice_override,
        force_rediscover=force_rediscover,
        persist_overrides=persist_overrides,
        package_overrides=package_overrides,
    )
    return report.to_dict(output_xlsx=written)


def run_autonomous_ltspice_audit(
    input_path: Union[str, Path],
    *,
    ambient_temp: float = 25.0,
    output_xlsx: Optional[Union[str, Path]] = None,
    output_asc: Optional[Union[str, Path]] = None,
    settings: Optional[AuditSettings] = None,
    rail_overrides: Optional[Mapping[str, float]] = None,
    package_overrides: Optional[Mapping[str, str]] = None,
    component_overrides: Optional[Mapping[str, float]] = None,
    paired_pcb_path: Optional[Union[str, Path]] = None,
    local_model_files: Optional[Sequence[Union[str, Path]]] = None,
    work_dir: Optional[Union[str, Path]] = None,
) -> Tuple[Dict[str, Any], Optional[SynthesizedCircuit], Optional[LtspiceSimulationResult], Path]:
    """Synthesize an LTspice .asc circuit, simulate headlessly, evaluate, and export .xlsx."""
    cfg = settings if settings is not None else AuditSettings(ambient_temp_c=float(ambient_temp))
    tools = ToolFinder().resolve(save_config=True)

    loaded = load_project_from_path(Path(input_path))
    parsed = parse_schematic(loaded.entry_path, tools=tools, settings=cfg)

    resolved_pcb = Path(paired_pcb_path) if paired_pcb_path else loaded.paired_pcb_path
    resolved_models = [Path(p) for p in local_model_files] if local_model_files is not None else list(loaded.local_model_files)
    if resolved_models:
        parsed.local_model_files = resolved_models
    for note in loaded.notes:
        if note not in parsed.parser_notes:
            parsed.parser_notes.append(note)

    if resolved_pcb and parsed.schematic_format != SchematicFormat.KICAD_PCB:
        enrich_schematic_with_pcb(parsed, resolved_pcb)

    # Standalone .kicad_pcb has no schematic netlist -> static thermal & copper-pour audit
    if parsed.schematic_format == SchematicFormat.KICAD_PCB:
        if component_overrides:
            for comp in parsed.components:
                if comp.reference in component_overrides:
                    try:
                        comp.estimated_power_w = abs(float(component_overrides[comp.reference]))
                        comp.power_source = "user_override"
                    except (TypeError, ValueError):
                        pass
        if package_overrides:
            for comp in parsed.components:
                new_pkg = package_overrides.get(comp.reference)
                if new_pkg and str(new_pkg).strip():
                    comp.package = str(new_pkg).strip()
                    comp.footprint = str(new_pkg).strip()
                    comp.rated_power_w = None
                    comp.rth_ja_c_per_w = None
                    comp.max_temp_c = None

        thermal_results, thermal_summary = analyze_thermal(parsed, settings=cfg)
        fab_summary = check_fabrication_feasibility(parsed, thermal_summary, settings=cfg)
        bom_lines = build_bom_lines(parsed, thermal_results)
        report = AuditReport(
            schematic=parsed,
            settings=cfg,
            tool_config=tools.to_config_dict(),
            thermal_results=thermal_results,
            thermal_summary=thermal_summary,
            fab_summary=fab_summary,
            bom_lines=bom_lines,
            generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        )
        target_xlsx = Path(output_xlsx) if output_xlsx else default_output_path(input_path)
        written_xlsx = export_audit_to_excel(report, target_xlsx)
        payload = report.to_dict(output_xlsx=written_xlsx)
        payload["unrecognized_ics"] = []
        payload["synthesis"] = {
            "solver_mode": "standalone_pcb_static_check",
            "used_external_ltspice": False,
            "converged": False,
            "rails": [{"name": k, "voltage": v, "source_kind": "inferred", "source_ref": None} for k, v in sorted(parsed.power_rails.items())],
            "node_voltages": {},
            "branch_currents": {},
            "component_powers": {r.reference: r.power_w for r in thermal_results},
            "models_count": 0,
            "convergence_guards": [],
            "has_switching_nodes": False,
            "notes": list(parsed.parser_notes),
        }
        return payload, None, None, written_xlsx

    circuit = synthesize_ltspice_circuit(
        parsed,
        rail_overrides=rail_overrides,
        ambient_temp_c=cfg.ambient_temp_c,
        output_asc_path=Path(output_asc) if output_asc is not None else None,
        kicad_cli=tools.kicad_cli,
        local_model_files=resolved_models,
    )
    sim_result = run_ltspice_simulation(
        circuit,
        work_dir=Path(work_dir) if work_dir is not None else None,
        ltspice=tools.ltspice,
    )
    if output_asc is not None:
        Path(output_asc).write_text(circuit.asc_text, encoding="utf-8")

    report = evaluate_synthesized_simulation(
        circuit,
        sim_result,
        settings=cfg,
        tools=tools,
        package_overrides=package_overrides,
        component_overrides=component_overrides,
    )
    target_xlsx = Path(output_xlsx) if output_xlsx else default_output_path(input_path)
    written_xlsx = export_audit_to_excel(report, target_xlsx)
    payload = report.to_dict(output_xlsx=written_xlsx)
    payload["unrecognized_ics"] = list(circuit.unrecognized_ics)
    payload["synthesis"] = {
        "solver_mode": sim_result.solver_mode,
        "used_external_ltspice": sim_result.used_external_ltspice,
        "converged": sim_result.converged,
        "rails": [
            {
                "name": r.name,
                "voltage": r.voltage,
                "source_kind": r.source_kind,
                "source_ref": r.source_ref,
            }
            for r in circuit.rails.values()
        ],
        "node_voltages": sim_result.node_voltages,
        "branch_currents": sim_result.branch_currents,
        "component_powers": sim_result.component_powers,
        "models_count": len(circuit.models_and_subckts),
        "convergence_guards": [
            {"ref": ref, "node": node, "value": val}
            for ref, node, val in circuit.convergence_resistors
        ],
        "has_switching_nodes": circuit.has_switching_nodes,
        "notes": circuit.synthesis_notes,
    }
    return payload, circuit, sim_result, written_xlsx
