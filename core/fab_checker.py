"""Fabrication, DFM/DFA feasibility checker, and BOM consolidation engine."""

from __future__ import annotations

from collections import defaultdict
from typing import Dict, List, Optional, Tuple

from core.models import (
    AuditSettings,
    BomLine,
    ComponentCategory,
    ComponentRecord,
    FabCheck,
    FabReadiness,
    FabSummary,
    ParsedSchematic,
    SchematicFormat,
    Severity,
    ThermalResult,
    ThermalSummary,
)


_THT_KEYWORDS = ("THT", "DIP", "TO-220", "TO-92", "TO-247", "AXIAL", "RADIAL", "PINHEADER")
_FINE_PITCH_KEYWORDS = ("0201", "BGA", "WLCSP", "QFN", "DFN", "TQFP", "LQFP", "MSOP", "TSSOP")
_THERMAL_PAD_KEYWORDS = ("QFN", "DFN", "TO-252", "DPAK", "TO-263", "D2PAK", "SOT-223", "EP", "POWERPAD")
_PLACEHOLDER_VALUES = {"", "?", "TBD", "VALUE", "R", "C", "L", "D", "Q", "U"}


def infer_mount_type(footprint: str, package: str) -> str:
    """Classify mounting technology as SMD, THT, or Unassigned."""
    blob = f"{footprint} {package}".upper()
    if not blob.strip():
        return "Unassigned"
    if any(k in blob for k in _THT_KEYWORDS):
        return "THT"
    return "SMD"


def build_bom_lines(
    schematic: ParsedSchematic, thermal_results: List[ThermalResult]
) -> List[BomLine]:
    """Group physical components into a consolidated BOM."""
    thermal_by_ref: Dict[str, ThermalResult] = {r.reference: r for r in thermal_results}
    grouped: Dict[Tuple[str, str, str, str, bool], List[ComponentRecord]] = defaultdict(list)

    for comp in schematic.components:
        if comp.is_virtual or not comp.in_bom:
            continue
        key = (
            comp.value or "<EMPTY>",
            comp.footprint or "",
            comp.package or "",
            comp.mpn or "",
            comp.dnp,
        )
        grouped[key].append(comp)

    lines: List[BomLine] = []
    sorted_groups = sorted(grouped.items(), key=lambda kv: kv[1][0].reference)
    for idx, ((val, fp, pkg, mpn, dnp), members) in enumerate(sorted_groups, start=1):
        refs = sorted(m.reference for m in members)
        mount = infer_mount_type(fp, pkg)
        powers = [
            thermal_by_ref[m.reference].power_w
            for m in members
            if m.reference in thermal_by_ref
        ]
        unit_p = round(max(powers), 6) if powers else 0.0
        total_p = round(sum(powers), 6) if powers else 0.0
        note_parts: List[str] = []
        if not fp:
            note_parts.append("Missing footprint")
        if val.upper() in _PLACEHOLDER_VALUES:
            note_parts.append("Verify value")
        if dnp:
            note_parts.append("Do Not Populate")
        lines.append(
            BomLine(
                item_no=idx,
                references=refs,
                quantity=len(members),
                value=val,
                footprint=fp,
                package=pkg or "Unassigned",
                category=members[0].category.value,
                mpn=mpn,
                dnp=dnp,
                mount_type=mount,
                unit_power_w=unit_p,
                total_power_w=total_p,
                notes="; ".join(note_parts) if note_parts else "OK",
            )
        )
    return lines


def check_fabrication_feasibility(
    schematic: ParsedSchematic,
    thermal_summary: ThermalSummary,
    settings: Optional[AuditSettings] = None,
) -> FabSummary:
    """Evaluate schematic components for PCB fabrication & assembly feasibility."""
    cfg = settings or AuditSettings()
    checks: List[FabCheck] = []

    physical = [c for c in schematic.components if not c.is_virtual and c.in_bom and not c.dnp]
    smd_count = 0
    tht_count = 0
    missing_fp_refs: List[str] = []
    missing_val_refs: List[str] = []
    fine_pitch_refs: List[str] = []
    thermal_pad_refs: List[str] = []
    micro_0201_refs: List[str] = []

    for comp in physical:
        mount = infer_mount_type(comp.footprint, comp.package)
        if mount == "SMD":
            smd_count += 1
        elif mount == "THT":
            tht_count += 1

        if not comp.footprint.strip():
            missing_fp_refs.append(comp.reference)

        if comp.value.strip().upper() in _PLACEHOLDER_VALUES:
            missing_val_refs.append(comp.reference)

        blob = f"{comp.footprint} {comp.package}".upper()
        if "0201" in blob:
            micro_0201_refs.append(comp.reference)
        if any(k in blob for k in _FINE_PITCH_KEYWORDS):
            fine_pitch_refs.append(comp.reference)
        if any(k in blob for k in _THERMAL_PAD_KEYWORDS):
            thermal_pad_refs.append(comp.reference)

    # Check 1: Empty schematic
    if not physical:
        checks.append(
            FabCheck(
                check_id="FAB-001",
                category="BOM Completeness",
                scope="Board",
                title="No physical BOM components detected",
                status=Severity.FAIL,
                detail="Schematic contains zero active physical components.",
                recommendation="Verify schematic file contains placed components.",
                impact_points=50,
            )
        )

    # Check 2: Footprint assignment
    is_ltspice = schematic.schematic_format == SchematicFormat.LTSPICE
    if missing_fp_refs:
        if is_ltspice:
            checks.append(
                FabCheck(
                    check_id="FAB-002",
                    category="PCB Footprint Mapping",
                    scope=", ".join(missing_fp_refs[:8]) + ("..." if len(missing_fp_refs) > 8 else ""),
                    title="LTspice components lack PCB footprints",
                    status=Severity.WARN,
                    detail=(
                        f"{len(missing_fp_refs)}/{len(physical)} component(s) do not specify a PCB "
                        "footprint (expected for simulation-only .asc files)."
                    ),
                    recommendation=(
                        "Assign IPC-7351 footprints (or import netlist into KiCad) prior to PCB Gerber generation."
                    ),
                    impact_points=15,
                )
            )
        else:
            status = Severity.FAIL if len(missing_fp_refs) == len(physical) else Severity.WARN
            checks.append(
                FabCheck(
                    check_id="FAB-002",
                    category="PCB Footprint Mapping",
                    scope=", ".join(missing_fp_refs[:8]) + ("..." if len(missing_fp_refs) > 8 else ""),
                    title="Components missing Footprint property",
                    status=status,
                    detail=f"{len(missing_fp_refs)} component(s) have no Footprint assigned.",
                    recommendation="Assign valid KiCad footprints before running PCB layout / Gerber export.",
                    impact_points=25 if status == Severity.FAIL else 12,
                )
            )
    else:
        checks.append(
            FabCheck(
                check_id="FAB-002",
                category="PCB Footprint Mapping",
                scope="Board",
                title="All physical components have footprints assigned",
                status=Severity.PASS,
                detail="100% footprint coverage across active BOM.",
                recommendation="No action required.",
                impact_points=0,
            )
        )

    # Check 3: Component Values
    if missing_val_refs:
        checks.append(
            FabCheck(
                check_id="FAB-003",
                category="BOM Completeness",
                scope=", ".join(missing_val_refs[:8]),
                title="Unassigned or placeholder component values",
                status=Severity.WARN,
                detail=f"{len(missing_val_refs)} component(s) have empty or placeholder Value fields.",
                recommendation="Populate exact part values and MPNs for PCBA sourcing.",
                impact_points=10,
            )
        )
    else:
        checks.append(
            FabCheck(
                check_id="FAB-003",
                category="BOM Completeness",
                scope="Board",
                title="All components have explicit electrical values",
                status=Severity.PASS,
                detail="No placeholder or blank values detected.",
                recommendation="No action required.",
                impact_points=0,
            )
        )

    # Check 4: Micro-passives / fine pitch DFM
    if micro_0201_refs and cfg.fab_profile == "standard":
        checks.append(
            FabCheck(
                check_id="FAB-004",
                category="Assembly Capability (DFA)",
                scope=", ".join(micro_0201_refs[:8]),
                title="0201 passives on standard fab profile",
                status=Severity.WARN,
                detail=f"{len(micro_0201_refs)} 0201 component(s) require high-precision pick-and-place and 4 mil stencil.",
                recommendation="Use advanced assembly tier or upsize non-critical 0201 passives to 0402/0603.",
                impact_points=10,
            )
        )
    elif fine_pitch_refs:
        checks.append(
            FabCheck(
                check_id="FAB-004",
                category="Assembly Capability (DFA)",
                scope=", ".join(fine_pitch_refs[:8]),
                title="Fine-pitch IC / QFN / BGA packages present",
                status=Severity.INFO,
                detail=f"{len(fine_pitch_refs)} fine-pitch component(s) detected; verify >=3.5-4 mil trace/space & X-ray inspection if BGA.",
                recommendation="Confirm fab house solder mask bridge clearance (>= 0.1 mm) for fine-pitch pads.",
                impact_points=4,
            )
        )

    # Check 5: Mixed SMD + THT assembly
    if smd_count > 0 and tht_count > 0:
        checks.append(
            FabCheck(
                check_id="FAB-005",
                category="Assembly Process",
                scope="Board",
                title="Mixed SMD and Through-Hole (THT) assembly",
                status=Severity.INFO,
                detail=f"Board mixes {smd_count} SMD and {tht_count} THT parts (requires reflow + selective/hand solder).",
                recommendation="Keep THT parts on top side only to minimize PCBA assembly fixture cost.",
                impact_points=3,
            )
        )

    # Check 6: Thermal pad & via stitching
    if thermal_pad_refs:
        checks.append(
            FabCheck(
                check_id="FAB-006",
                category="Thermal DFM",
                scope=", ".join(thermal_pad_refs[:8]),
                title="Exposed thermal pad packages detected",
                status=Severity.INFO,
                detail=f"{len(thermal_pad_refs)} power/exposed-pad package(s) require thermal via arrays to inner/bottom copper.",
                recommendation="Place 0.3 mm tented/plugged thermal vias in 1.0 mm grid under exposed pads.",
                impact_points=0,
            )
        )

    # Check 7: Thermal compliance impact on Fab
    if thermal_summary.fail_count > 0:
        checks.append(
            FabCheck(
                check_id="FAB-007",
                category="Thermal Feasibility",
                scope="Board",
                title="Thermal limits exceeded on current PCB assumptions",
                status=Severity.FAIL,
                detail=(
                    f"{thermal_summary.fail_count} component(s) exceed thermal or power derating limits "
                    f"(Peak: {thermal_summary.max_estimated_temp_c:.1f} C on {thermal_summary.max_temp_component})."
                ),
                recommendation=(
                    f"Upgrade copper weight to {thermal_summary.recommended_copper_oz:.0f} oz, add heatsinking/vias, "
                    "or redesign high-dissipation stages."
                ),
                impact_points=25,
            )
        )
    elif thermal_summary.warn_count > 0:
        checks.append(
            FabCheck(
                check_id="FAB-007",
                category="Thermal Feasibility",
                scope="Board",
                title="Thermal margin warnings detected",
                status=Severity.WARN,
                detail=f"{thermal_summary.warn_count} component(s) operate within 15 C of thermal limit or >70% rated power.",
                recommendation="Provide generous copper pours around warm components.",
                impact_points=8,
            )
        )
    else:
        checks.append(
            FabCheck(
                check_id="FAB-007",
                category="Thermal Feasibility",
                scope="Board",
                title="Thermal margin acceptable for fabrication",
                status=Severity.PASS,
                detail=f"Peak estimated temp {thermal_summary.max_estimated_temp_c:.1f} C is within safe limits.",
                recommendation="No special thermal stackup required.",
                impact_points=0,
            )
        )

    # Check 8: High-voltage clearance advisory (IPC-2221)
    max_rail = max(schematic.power_rails.values(), default=0.0)
    if max_rail >= 48.0:
        checks.append(
            FabCheck(
                check_id="FAB-008",
                category="IPC-2221 Clearance",
                scope=f"Max Rail {max_rail:.1f} V",
                title="High-voltage net detected (>= 48 V)",
                status=Severity.WARN,
                detail=f"Detected rail up to {max_rail:.1f} V; standard 6 mil clearance may violate IPC-2221 creepage/clearance.",
                recommendation="Enforce >= 0.4 mm (or mains-rated) clearance rules and milled isolation slots where applicable.",
                impact_points=8,
            )
        )

    # Layer count estimation
    high_pin_ics = sum(1 for c in physical if c.pins_count >= 32 or "BGA" in c.package.upper())
    est_layers = max(cfg.board_layers, 4 if (high_pin_ics > 0 or len(physical) >= 40) else 2)
    if est_layers > cfg.board_layers:
        checks.append(
            FabCheck(
                check_id="FAB-009",
                category="Stackup Planning",
                scope="Board",
                title=f"4-layer stackup recommended over {cfg.board_layers}-layer baseline",
                status=Severity.INFO,
                detail="Component density or pin count benefits from dedicated GND/PWR inner planes for SI & thermal spreading.",
                recommendation="Consider 4-layer FR4 stackup (Signal / GND / PWR / Signal).",
                impact_points=0,
            )
        )

    penalty = sum(c.impact_points for c in checks)
    score = max(0, min(100, 100 - penalty))

    has_fail = any(c.status == Severity.FAIL for c in checks)
    has_warn = any(c.status == Severity.WARN for c in checks)
    if has_fail or score < 60:
        readiness = FabReadiness.BLOCKED
    elif has_warn or score < 85:
        readiness = FabReadiness.REVIEW_REQUIRED
    else:
        readiness = FabReadiness.READY

    return FabSummary(
        readiness=readiness,
        feasibility_score=score,
        smd_count=smd_count,
        tht_count=tht_count,
        unassigned_footprint_count=len(missing_fp_refs),
        missing_value_count=len(missing_val_refs),
        fine_pitch_or_micro_count=len(fine_pitch_refs),
        thermal_pad_count=len(thermal_pad_refs),
        estimated_min_layers=est_layers,
        recommended_copper_oz=thermal_summary.recommended_copper_oz,
        checks=checks,
    )
