"""Circuit & Thermal Evaluator bridging LTspice simulation outputs into AuditReport."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from typing import Mapping, Optional

from core.fab_checker import build_bom_lines, check_fabrication_feasibility
from core.ltspice_runner import LtspiceSimulationResult
from core.ltspice_synthesizer import SynthesizedCircuit
from core.models import AuditReport, AuditSettings, FabCheck, FabReadiness, ParsedSchematic, Severity
from core.schematic_geometry import attach_voltages_to_geometry
from core.thermal_analyzer import analyze_thermal
from core.tool_finder import ToolDiscoveryResult, ToolFinder


def _apply_solver_plausibility_guard(
    parsed: ParsedSchematic,
    thermal_results: list,
    settings: AuditSettings,
) -> Optional[FabCheck]:
    """Catch non-physical solver spikes (>50W or >500C) on <=60V boards and clamp safely."""
    max_rail_v = max((abs(float(v)) for v in parsed.power_rails.values()), default=0.0)
    if max_rail_v > 60.0:
        return None

    anomalies = [
        tr
        for tr in thermal_results
        if (tr.power_w > 50.0 or tr.estimated_temp_c > 500.0)
        and tr.power_source != "user_override"
    ]
    if not anomalies:
        return None

    details = [f"{tr.reference}: {tr.power_w:.2f}W / {tr.estimated_temp_c:.1f}C" for tr in anomalies]
    flagged_refs = [tr.reference for tr in anomalies]
    comp_by_ref = {c.reference: c for c in parsed.components}
    for ref in flagged_refs:
        parsed.sim_operating_point.pop(ref, None)
        comp = comp_by_ref.get(ref)
        if comp is not None and comp.power_source != "user_override":
            if comp.estimated_power_w is not None and comp.estimated_power_w > 50.0:
                comp.estimated_power_w = None
            comp.power_source = "solver_clamped"

    parsed.parser_notes.append(
        f"SOLVER_CHECK plausibility guard clamped non-physical spike(s) on <=60V board: {', '.join(details)}"
    )
    return FabCheck(
        check_id="SOLVER_CHECK",
        category="Simulation Integrity",
        scope=", ".join(flagged_refs[:6]) + ("..." if len(flagged_refs) > 6 else ""),
        title="Solver Physical Plausibility Guard Triggered",
        status=Severity.WARN,
        detail=(
            f"Clamped non-physical solver operating-point artifact(s) on <=60V board ({', '.join(details)}) "
            "and reverted affected component(s) to safe thermal bounds."
        ),
        recommendation="Verify SPICE pin mapping, inductor DCR, or series impedance in the schematic.",
        impact_points=5,
    )


def evaluate_synthesized_simulation(
    circuit: SynthesizedCircuit,
    sim_result: LtspiceSimulationResult,
    *,
    settings: Optional[AuditSettings] = None,
    tools: Optional[ToolDiscoveryResult] = None,
    package_overrides: Optional[Mapping[str, str]] = None,
    component_overrides: Optional[Mapping[str, float]] = None,
) -> AuditReport:
    """Combine synthesized LTspice operating-point results with thermal & DFM checks."""
    cfg = settings or AuditSettings()
    resolved_tools = tools or ToolFinder().resolve(save_config=False)

    parsed = deepcopy(circuit.parsed_schematic)
    parsed.sim_operating_point = dict(sim_result.operating_point)
    parsed.power_rails = dict(circuit.rail_voltages)
    pin_voltages = {}
    for sc in circuit.components:
        for pkey, pnet in sc.pins.items():
            pnum = pkey.split(":", 1)[0]
            if pnet in sim_result.node_voltages:
                pin_voltages[(sc.reference, pnum)] = (pnet, float(sim_result.node_voltages[pnet]))
    attach_voltages_to_geometry(
        parsed,
        node_voltages=sim_result.node_voltages,
        pin_voltages=pin_voltages,
    )
    parsed.spice_directives = list(circuit.directives)
    parsed.netlist_text = circuit.netlist_text
    parsed.used_external_tool = sim_result.used_external_ltspice
    if sim_result.used_external_ltspice and resolved_tools.ltspice.path:
        parsed.external_tool_name = resolved_tools.ltspice.path
    else:
        parsed.external_tool_name = sim_result.solver_mode

    for note in sim_result.notes:
        if note not in parsed.parser_notes:
            parsed.parser_notes.append(note)

    log_sections = []
    if parsed.execution_log:
        log_sections.append(parsed.execution_log.strip())
    log_sections.append("=== AUTONOMOUS LTSPICE SYNTHESIS & SOLVER ===")
    log_sections.append(f"Solver Mode: {sim_result.solver_mode}")
    log_sections.append(
        "Rails: " + ", ".join(f"{k}={v:g}V" for k, v in sorted(circuit.rail_voltages.items()))
    )
    if sim_result.log_text:
        log_sections.append(sim_result.log_text.strip())
    parsed.execution_log = "\n\n".join(log_sections)

    if component_overrides:
        for comp in parsed.components:
            if comp.reference in component_overrides:
                try:
                    p_override = abs(float(component_overrides[comp.reference]))
                except (TypeError, ValueError):
                    continue
                comp.estimated_power_w = p_override
                comp.power_source = "user_override"
                parsed.parser_notes.append(
                    f"Component Power Override: {comp.reference} = {p_override:.4f} W"
                )

    if package_overrides:
        baseline_results, _ = analyze_thermal(parsed, settings=cfg)
        baseline_by_ref = {r.reference: r for r in baseline_results}
        for comp in parsed.components:
            new_pkg = package_overrides.get(comp.reference)
            if not new_pkg or not str(new_pkg).strip():
                continue
            clean_pkg = str(new_pkg).strip()
            if comp.reference in baseline_by_ref and comp.estimated_power_w is None:
                comp.estimated_power_w = baseline_by_ref[comp.reference].power_w
                comp.power_source = baseline_by_ref[comp.reference].power_source
            old_pkg = comp.package or comp.footprint or "Unassigned"
            comp.package = clean_pkg
            comp.footprint = clean_pkg
            comp.rated_power_w = None
            comp.rth_ja_c_per_w = None
            comp.max_temp_c = None
            parsed.parser_notes.append(f"What-If Override: {comp.reference} ({old_pkg} -> {clean_pkg})")

    thermal_results, thermal_summary = analyze_thermal(parsed, settings=cfg)
    solver_guard_check = _apply_solver_plausibility_guard(parsed, thermal_results, cfg)
    if solver_guard_check is not None:
        thermal_results, thermal_summary = analyze_thermal(parsed, settings=cfg)
        # Secondary safety clamp if heuristic/metadata power still exceeds 50W on <=60V board
        comp_by_ref = {c.reference: c for c in parsed.components}
        reclamp_needed = False
        for tr in thermal_results:
            if (tr.power_w > 50.0 or tr.estimated_temp_c > 500.0) and tr.power_source != "user_override":
                comp = comp_by_ref.get(tr.reference)
                if comp is not None:
                    comp.estimated_power_w = 0.25
                    comp.power_source = "solver_clamped"
                    reclamp_needed = True
        if reclamp_needed:
            thermal_results, thermal_summary = analyze_thermal(parsed, settings=cfg)

    fab_summary = check_fabrication_feasibility(parsed, thermal_summary, settings=cfg)
    if solver_guard_check is not None:
        fab_summary.checks.insert(0, solver_guard_check)
        fab_summary.feasibility_score = max(0, fab_summary.feasibility_score - solver_guard_check.impact_points)
        if fab_summary.readiness == FabReadiness.READY:
            fab_summary.readiness = FabReadiness.REVIEW_REQUIRED

    bom_lines = build_bom_lines(parsed, thermal_results)

    return AuditReport(
        schematic=parsed,
        settings=cfg,
        tool_config=resolved_tools.to_config_dict(),
        thermal_results=thermal_results,
        thermal_summary=thermal_summary,
        fab_summary=fab_summary,
        bom_lines=bom_lines,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
    )
