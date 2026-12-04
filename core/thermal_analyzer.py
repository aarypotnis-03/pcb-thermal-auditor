"""Thermal & power dissipation analysis engine (UI/CLI agnostic)."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple

from core.models import (
    AuditSettings,
    ComponentCategory,
    ComponentRecord,
    ParsedSchematic,
    Severity,
    ThermalResult,
    ThermalSummary,
)
from core.parsers.common import (
    estimate_capacitor_esr_ohm,
    format_capacitance_uf,
    format_power_display,
    parse_capacitance_and_voltage,
    parse_si_number,
)


# Package -> (Rth_JA [C/W] on 1oz FR4 natural convection, rated_power [W], max_temp [C])
PACKAGE_THERMAL_DB: Dict[str, Tuple[float, float, float]] = {
    "0201": (450.0, 0.05, 125.0),
    "0402": (350.0, 0.0625, 125.0),
    "0603": (250.0, 0.10, 150.0),
    "0805": (180.0, 0.125, 150.0),
    "1206": (130.0, 0.25, 150.0),
    "1210": (100.0, 0.50, 150.0),
    "1812": (85.0, 0.75, 150.0),
    "2010": (75.0, 0.75, 150.0),
    "2512": (55.0, 1.00, 150.0),
    "SOT-23": (220.0, 0.30, 150.0),
    "SOT-23-5": (210.0, 0.35, 150.0),
    "SOT-23-6": (200.0, 0.40, 150.0),
    "SOT-89": (110.0, 1.00, 150.0),
    "SOT-223": (68.0, 1.50, 150.0),
    "TO-92": (180.0, 0.625, 150.0),
    "TO-220": (50.0, 2.50, 150.0),  # Without external heatsink
    "TO-252 (DPAK)": (45.0, 2.20, 150.0),
    "TO-263 (D2PAK)": (35.0, 3.00, 150.0),
    "TO-247": (35.0, 3.50, 150.0),
    "SOIC-8": (125.0, 0.80, 150.0),
    "SOIC-14": (105.0, 1.00, 150.0),
    "SOIC-16": (95.0, 1.10, 150.0),
    "TSSOP-8": (145.0, 0.60, 150.0),
    "TSSOP-14": (115.0, 0.75, 150.0),
    "TSSOP-16": (110.0, 0.80, 150.0),
    "MSOP-8": (150.0, 0.60, 150.0),
    "SMA (DO-214AC)": (95.0, 1.00, 150.0),
    "SMB (DO-214AA)": (75.0, 1.50, 150.0),
    "SMC (DO-214AB)": (55.0, 2.50, 150.0),
    "SOD-123": (210.0, 0.40, 150.0),
    "SOD-323": (280.0, 0.25, 150.0),
    "AXIAL THT": (120.0, 0.25, 150.0),
    "RADIAL THT": (95.0, 0.50, 105.0),
}

_RATINGS_JSON_PATH = Path(__file__).resolve().parent.parent / "data" / "component_ratings.json"


def load_component_ratings(ratings_path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Load package ratings from data/component_ratings.json with built-in fallback."""
    target = ratings_path or _RATINGS_JSON_PATH
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            pkgs = raw.get("packages")
            if isinstance(pkgs, dict) and pkgs:
                return pkgs
        except (OSError, json.JSONDecodeError):
            pass
    return {
        pkg: {
            "rth_ja_c_per_w": specs[0],
            "rated_power_w": specs[1],
            "max_temp_c": specs[2],
            "family": "Standard",
        }
        for pkg, specs in PACKAGE_THERMAL_DB.items()
    }


def _sync_package_db() -> None:
    """Populate PACKAGE_THERMAL_DB from data/component_ratings.json when present."""
    pkgs = load_component_ratings()
    for pkg, spec in pkgs.items():
        if not isinstance(spec, dict):
            continue
        try:
            rth = float(spec["rth_ja_c_per_w"])
            pwr = float(spec["rated_power_w"])
            tmax = float(spec["max_temp_c"])
            PACKAGE_THERMAL_DB[pkg] = (rth, pwr, tmax)
        except (KeyError, TypeError, ValueError):
            continue


_sync_package_db()


def _lookup_package_thermal(
    package: str, category: ComponentCategory
) -> Tuple[float, float, float, str]:
    """Return (rth_ja, rated_power_w, max_temp_c, normalized_pkg_label)."""
    pkg_upper = (package or "").strip().upper()

    for key, specs in PACKAGE_THERMAL_DB.items():
        if key.upper() == pkg_upper:
            return specs[0], specs[1], specs[2], key

    # Partial family matches (QFN-24, LQFP-48, DIP-8, etc.)
    if "QFN" in pkg_upper or "DFN" in pkg_upper:
        return 42.0, 1.80, 125.0, pkg_upper
    if "LQFP" in pkg_upper or "TQFP" in pkg_upper or "QFP" in pkg_upper:
        return 62.0, 1.20, 125.0, pkg_upper
    if "BGA" in pkg_upper:
        return 38.0, 2.00, 125.0, pkg_upper
    if "DIP" in pkg_upper:
        return 95.0, 0.80, 125.0, pkg_upper
    if "SOIC" in pkg_upper or "SO-" in pkg_upper:
        return 115.0, 0.90, 150.0, pkg_upper
    if "TSSOP" in pkg_upper or "MSOP" in pkg_upper:
        return 125.0, 0.70, 150.0, pkg_upper
    if "SOT-23" in pkg_upper:
        return 210.0, 0.35, 150.0, pkg_upper

    # Category defaults when footprint/package is not yet assigned (e.g., LTspice .asc)
    category_defaults: Dict[ComponentCategory, Tuple[float, float, float, str]] = {
        ComponentCategory.RESISTOR: (180.0, 0.125, 150.0, "Assumed 0805"),
        ComponentCategory.CAPACITOR: (150.0, 0.25, 105.0, "Assumed 0805/Radial"),
        ComponentCategory.INDUCTOR: (75.0, 1.20, 125.0, "Assumed SMD Power"),
        ComponentCategory.DIODE: (95.0, 1.00, 150.0, "Assumed SMA/SOD"),
        ComponentCategory.TRANSISTOR: (200.0, 0.35, 150.0, "Assumed SOT-23/TO-92"),
        ComponentCategory.IC_REGULATOR: (68.0, 1.50, 125.0, "Assumed SOT-223/Power"),
        ComponentCategory.IC: (90.0, 1.00, 125.0, "Assumed SOIC/QFN"),
        ComponentCategory.CONNECTOR: (45.0, 2.00, 105.0, "Header/Connector"),
        ComponentCategory.CRYSTAL: (160.0, 0.10, 85.0, "SMD Crystal"),
        ComponentCategory.FUSE_PROTECTION: (85.0, 1.00, 125.0, "Protection"),
        ComponentCategory.SWITCH_RELAY: (80.0, 1.00, 105.0, "Switch/Relay"),
    }
    if category in category_defaults:
        rth, p_rat, t_max, label = category_defaults[category]
        return rth, p_rat, t_max, (package or label)

    return 120.0, 0.50, 125.0, (package or "Generic")


def _effective_rth_ja(base_rth: float, settings: AuditSettings) -> float:
    """Adjust base JEDEC Rth_JA for PCB copper weight, layer count, and airflow."""
    copper_factor = 1.0
    if settings.copper_oz >= 2.0:
        copper_factor = 0.85
    elif settings.copper_oz <= 0.5:
        copper_factor = 1.12

    layer_factor = 0.90 if settings.board_layers >= 4 else 1.0
    airflow_factor = 1.0 / (1.0 + 0.0012 * max(0.0, min(settings.airflow_lfm, 400.0)))
    return round(base_rth * copper_factor * layer_factor * airflow_factor, 2)


def _infer_rail_bounds(schematic: ParsedSchematic) -> Tuple[float, float]:
    """Return (max_rail_v, min_nonzero_rail_v) from detected schematic power rails."""
    nonzero = sorted(v for v in schematic.power_rails.values() if v > 0.1)
    if not nonzero:
        return 5.0, 3.3
    if len(nonzero) == 1:
        return nonzero[0], min(3.3, nonzero[0] * 0.6)
    return nonzero[-1], nonzero[0]


def _infer_ldo_vout(value: str, fallback_vout: float) -> float:
    m = re.search(r"[-_](\d+(?:\.\d+)?)\s*V?\b", value, re.IGNORECASE)
    if m:
        try:
            v = float(m.group(1))
            if 0.8 <= v <= 24.0:
                return v
        except ValueError:
            pass
    if "3V3" in value.upper() or "3.3" in value:
        return 3.3
    if "5V" in value.upper() or "7805" in value:
        return 5.0
    if "12" in value and "7812" in value:
        return 12.0
    return fallback_vout


def _estimate_component_power(
    comp: ComponentRecord,
    schematic: ParsedSchematic,
    rated_power_w: float,
    pkg_label: str,
) -> Tuple[float, str]:
    """Estimate power dissipation (W) and return (power_w, power_source)."""
    if comp.estimated_power_w is not None:
        src = comp.power_source if comp.power_source == "user_override" else "explicit"
        return max(0.0, comp.estimated_power_w), src

    # Check LTspice operating point data if simulation ran
    op = schematic.sim_operating_point.get(comp.reference)
    if op:
        if "P" in op:
            return abs(op["P"]), "ltspice_sim"
        if "I" in op and "V" in op:
            return abs(op["I"] * op["V"]), "ltspice_sim"
        if "I" in op and comp.category == ComponentCategory.RESISTOR:
            r_val = parse_si_number(comp.value, unit_hint="ohm")
            if r_val and r_val > 0:
                return (op["I"] ** 2) * r_val, "ltspice_sim"

    if comp.operating_voltage_v is not None and comp.operating_current_a is not None:
        return abs(comp.operating_voltage_v * comp.operating_current_a), "explicit_vi"

    max_rail_v, min_rail_v = _infer_rail_bounds(schematic)
    val_upper = comp.value.upper()

    if comp.category == ComponentCategory.RESISTOR:
        r_ohms = parse_si_number(comp.value, unit_hint="ohm")
        if r_ohms is None or r_ohms <= 0:
            return 0.02, "heuristic"
        if r_ohms <= 2.0:
            # Current-sense / shunt resistor heuristic (assume 1.0 A typical load)
            i_sense = comp.operating_current_a or 1.0
            return min((i_sense ** 2) * r_ohms, rated_power_w * 2.5), "heuristic"
        if r_ohms < 100.0:
            # Power/snubber/gate resistor: assume 15% duty or voltage drop fraction
            v_eff = min(max_rail_v, 5.0) * 0.25
            return min((v_eff ** 2) / r_ohms, rated_power_w * 1.8), "heuristic"
        # Signal / bias / divider resistor
        v_app = comp.operating_voltage_v or max_rail_v
        return min((v_app ** 2) / r_ohms * 0.35, rated_power_w * 1.2), "heuristic"

    if comp.category == ComponentCategory.IC_REGULATOR:
        switching_hints = ("BUCK", "BOOST", "LM2596", "TPS5", "MP158", "LT8", "LTC3", "DC-DC")
        is_switcher = any(h in f"{val_upper} {comp.symbol_name.upper()}" for h in switching_hints)
        i_load = comp.operating_current_a or 0.35
        if is_switcher:
            v_out = _infer_ldo_vout(comp.value, min_rail_v)
            p_out = v_out * max(i_load, 0.8)
            eff = 0.88
            return p_out * (1.0 - eff) / eff, "heuristic"
        # Linear regulator (LDO)
        v_in = comp.operating_voltage_v or max_rail_v
        v_out = _infer_ldo_vout(comp.value, min_rail_v)
        v_drop = max(0.5, v_in - v_out) if v_in > v_out else 1.5
        return v_drop * i_load, "heuristic"

    if comp.category == ComponentCategory.TRANSISTOR:
        rds = parse_si_number(comp.properties.get("spice_rds_on", ""), unit_hint="ohm")
        is_power_pkg = any(
            k in pkg_label.upper() for k in ("TO-220", "DPAK", "D2PAK", "TO-247", "QFN", "SOT-223")
        )
        i_typ = comp.operating_current_a or (2.0 if is_power_pkg else 0.25)
        if rds is not None and rds > 0:
            return (i_typ ** 2) * rds, "heuristic"
        return (0.45 if is_power_pkg else 0.08), "heuristic"

    if comp.category == ComponentCategory.DIODE:
        if "LED" in f"{comp.reference.upper()} {val_upper} {comp.symbol_name.upper()}":
            return 0.025, "heuristic"
        i_typ = comp.operating_current_a or 0.5
        vf = 0.45 if any(k in val_upper for k in ("SCHOTTKY", "1N58", "SS", "MBR", "BAT")) else 0.72
        return vf * i_typ, "heuristic"

    if comp.category == ComponentCategory.INDUCTOR:
        rser = parse_si_number(comp.properties.get("spice_rser", ""), unit_hint="ohm")
        i_typ = comp.operating_current_a or 1.0
        if rser is not None and rser > 0:
            return (i_typ ** 2) * rser, "heuristic"
        if comp.reference.upper().startswith("FB"):
            return 0.015, "heuristic"
        return 0.14, "heuristic"

    if comp.category == ComponentCategory.IC:
        pin_scale = max(1.0, comp.pins_count / 16.0)
        return min(0.65, 0.08 * pin_scale), "heuristic"

    if comp.category == ComponentCategory.CAPACITOR:
        cap_uf = comp.capacitance_uf
        if cap_uf is None:
            cap_uf, _ = parse_capacitance_and_voltage(
                comp.value, comp.properties, schematic.schematic_texts, comp.footprint, comp.package
            )
        esr = estimate_capacitor_esr_ohm(cap_uf, comp.footprint or pkg_label, comp.value, comp.symbol_name)
        c_val = cap_uf or 1.0
        i_rms = 0.25 if c_val >= 20.0 else (0.12 if c_val >= 5.0 else (0.04 if c_val >= 1.0 else 0.018))
        return round((i_rms ** 2) * esr, 6), "heuristic"

    if comp.category == ComponentCategory.CONNECTOR:
        return 0.02, "heuristic"

    if comp.category == ComponentCategory.CRYSTAL:
        return 0.002, "heuristic"

    return 0.01, "heuristic"


def analyze_thermal(
    schematic: ParsedSchematic, settings: Optional[AuditSettings] = None
) -> Tuple[List[ThermalResult], ThermalSummary]:
    """Run per-component and board-level thermal analysis on a ParsedSchematic."""
    cfg = settings or AuditSettings()
    results: List[ThermalResult] = []

    bom_components = [
        c for c in schematic.components if not c.is_virtual and not c.dnp and c.in_bom
    ]

    for comp in bom_components:
        base_rth, pkg_rated_p, pkg_max_t, pkg_label = _lookup_package_thermal(
            comp.package, comp.category
        )
        rth_ja = comp.rth_ja_c_per_w if comp.rth_ja_c_per_w is not None else _effective_rth_ja(base_rth, cfg)
        if comp.rth_ja_c_per_w is None and comp.copper_pour_area_mm2 >= 50.0:
            # Connected PCB copper pour lowers effective Rth_JA up to 25% for >= 300 mm2
            pour_ratio = min(1.0, (comp.copper_pour_area_mm2 - 50.0) / 250.0)
            pour_factor = 1.0 - 0.25 * pour_ratio
            rth_ja = round(rth_ja * pour_factor, 2)
        rated_p = comp.rated_power_w if comp.rated_power_w is not None else pkg_rated_p
        max_temp = comp.max_temp_c if comp.max_temp_c is not None else pkg_max_t

        power_w, p_src = _estimate_component_power(comp, schematic, rated_p, pkg_label)
        power_w = round(power_w, 6)
        delta_t = round(power_w * rth_ja, 2)
        est_temp = round(cfg.ambient_temp_c + delta_t, 2)
        margin = round(max_temp - est_temp, 2)
        util_pct = round((power_w / rated_p) * 100.0, 2) if rated_p > 0 else 0.0

        recommendation = "Within nominal thermal envelope."
        if est_temp > max_temp or util_pct >= cfg.derating_fail_ratio * 100.0:
            status = Severity.FAIL
            if comp.category == ComponentCategory.IC_REGULATOR:
                recommendation = (
                    "CRITICAL: Switch linear regulator to buck converter, add heatsink, "
                    "or expand copper pour + thermal vias."
                )
            elif comp.category == ComponentCategory.RESISTOR:
                recommendation = (
                    "CRITICAL: Upgrade resistor package (e.g., 0805 -> 1206/2512) or split power "
                    "across parallel resistors."
                )
            else:
                recommendation = (
                    "CRITICAL: Add thermal relief vias, increase copper to 2 oz, or select a "
                    "lower-Rth_JA package."
                )
        elif (
            margin < 15.0
            or util_pct >= cfg.derating_warn_ratio * 100.0
            or est_temp > cfg.max_board_temp_c
        ):
            status = Severity.WARN
            recommendation = (
                "Elevated thermal stress: verify actual load current, add ground-plane thermal "
                "stitching, or derate package."
            )
        else:
            status = Severity.PASS

        optimum_limit_w = round(rated_p * cfg.optimum_derating_ratio, 6)

        cap_uf: Optional[float] = None
        cap_disp: Optional[str] = None
        cap_v_rat: Optional[float] = comp.voltage_rating_v
        v_app: Optional[float] = None
        v_util_pct: Optional[float] = None
        if comp.category == ComponentCategory.CAPACITOR:
            cap_uf = comp.capacitance_uf
            if cap_uf is None or cap_v_rat is None:
                p_uf, p_vr = parse_capacitance_and_voltage(
                    comp.value, comp.properties, schematic.schematic_texts, comp.footprint, pkg_label
                )
                if cap_uf is None:
                    cap_uf = p_uf
                if cap_v_rat is None:
                    cap_v_rat = p_vr
            cap_disp = format_capacitance_uf(cap_uf)
            op_entry = schematic.sim_operating_point.get(comp.reference) or {}
            if "V" in op_entry:
                v_app = round(abs(float(op_entry["V"])), 3)
            elif comp.operating_voltage_v is not None:
                v_app = round(abs(float(comp.operating_voltage_v)), 3)
            if v_app is not None and cap_v_rat and cap_v_rat > 0:
                v_util_pct = round((v_app / cap_v_rat) * 100.0, 1)

        results.append(
            ThermalResult(
                reference=comp.reference,
                value=comp.value,
                category=comp.category.value,
                package=pkg_label,
                power_w=power_w,
                power_source=p_src,
                rated_power_w=round(rated_p, 6),
                power_utilization_pct=util_pct,
                rth_ja_c_per_w=round(rth_ja, 2),
                delta_t_c=delta_t,
                estimated_temp_c=est_temp,
                max_allowed_temp_c=round(max_temp, 1),
                thermal_margin_c=margin,
                status=status,
                recommendation=recommendation,
                optimum_limit_w=optimum_limit_w,
                ambient_temp_c=round(cfg.ambient_temp_c, 2),
                power_display=format_power_display(power_w),
                capacitance_uf=cap_uf,
                capacitance_display=cap_disp,
                voltage_rating_v=cap_v_rat,
                applied_voltage_v=v_app,
                voltage_utilization_pct=v_util_pct,
            )
        )

    # Sort hotspots first in report (or keep ref order? hotspots descending makes summary clearer)
    results.sort(key=lambda r: (-r.estimated_temp_c, r.reference))

    total_power = round(sum(r.power_w for r in results), 6)
    pass_count = sum(1 for r in results if r.status == Severity.PASS)
    warn_count = sum(1 for r in results if r.status == Severity.WARN)
    fail_count = sum(1 for r in results if r.status == Severity.FAIL)

    if results:
        hottest = max(results, key=lambda r: r.estimated_temp_c)
        max_temp_val = hottest.estimated_temp_c
        max_temp_ref = f"{hottest.reference} ({hottest.value})"
    else:
        max_temp_val = cfg.ambient_temp_c
        max_temp_ref = "N/A"

    recommended_copper = cfg.copper_oz
    if total_power >= 5.0 or fail_count > 0:
        recommended_copper = max(cfg.copper_oz, 2.0)

    if fail_count > 0:
        cooling_rec = (
            f"{fail_count} component(s) exceed thermal/derating limits. Recommend 2 oz copper, "
            "thermal via arrays, and package/topology mitigation on flagged hotspots."
        )
    elif warn_count > 0:
        cooling_rec = (
            f"{warn_count} component(s) near derating threshold. Ensure solid ground planes "
            "and thermal stitching under power devices."
        )
    else:
        cooling_rec = "Natural convection on standard FR4 is sufficient for estimated dissipation."

    summary = ThermalSummary(
        total_components=len(schematic.components),
        active_bom_components=len(bom_components),
        total_dissipated_power_w=total_power,
        max_estimated_temp_c=max_temp_val,
        max_temp_component=max_temp_ref,
        pass_count=pass_count,
        warn_count=warn_count,
        fail_count=fail_count,
        recommended_copper_oz=recommended_copper,
        cooling_recommendation=cooling_rec,
    )
    return results, summary
