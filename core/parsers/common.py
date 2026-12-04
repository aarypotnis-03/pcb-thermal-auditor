"""Shared parsing utilities for engineering units, packages, and component types."""

from __future__ import annotations

import re
from typing import Dict, Optional, Sequence, Tuple

from core.models import ComponentCategory


_SI_MULTIPLIERS: Dict[str, float] = {
    "f": 1e-15,
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "µ": 1e-6,
    "μ": 1e-6,
    "m": 1e-3,
    "k": 1e3,
    "K": 1e3,
    "meg": 1e6,
    "M": 1e6,
    "G": 1e9,
    "T": 1e12,
}

_UNIT_VALUE_RE = re.compile(
    r"^\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(meg|MEG|Meg|[fpnuµμmkKMGT])?(?:[a-zA-ZΩω°%]+)?(?:[\s/]+.*)?$"
)
_RKM_RE = re.compile(r"^\s*(\d+)\s*([RrKkMm])\s*(\d+)\s*(?:Ω|ohm|ohms)?(?:[\s/]+.*)?$")
_RAIL_VOLT_RE = re.compile(r"^[+-]?(\d+)[Vv](\d+)?$")


def parse_si_number(text: str, unit_hint: str = "") -> Optional[float]:
    """Parse an engineering value string such as '10k', '4.7uF', '250mW', '0R1', '500uA'.

    Returns None if the string cannot be interpreted as a numeric value.
    """
    if not text:
        return None
    cleaned = text.replace("\u00b5", "u").replace("\u03bc", "u").strip()
    if not cleaned:
        return None

    # Handle RKM notation with explicit fractional digits like 4R7, 0R1, 4K7, 1M2, 0m5
    if unit_hint in ("", "ohm", "R"):
        rkm = _RKM_RE.match(cleaned)
        if rkm:
            whole, mult_char, frac = rkm.groups()
            base = float(f"{whole}.{frac}")
            if mult_char in ("r", "R"):
                mult = 1.0
            elif mult_char in ("k", "K"):
                mult = 1e3
            elif mult_char == "M":
                mult = 1e6
            else:  # lowercase 'm' in e.g. 0m5 / 4m7 means milliohms
                mult = 1e-3
            return base * mult

    # When unit_hint is explicit (e.g., "W", "V", "A", "F"), check inline unit-matched token first
    # so multi-token strings like "12V 250mW" or "10uF 35V" match their target unit cleanly.
    if unit_hint and unit_hint not in ("ohm", "R"):
        inline_hint = re.search(
            r"([+-]?\d+(?:\.\d+)?)\s*(meg|MEG|Meg|[fpnuµμmkKMGT])?\s*"
            + re.escape(unit_hint)
            + r"(?:\b|(?=[^a-zA-Z]|$))",
            cleaned,
            re.IGNORECASE,
        )
        if inline_hint:
            num_str, prefix = inline_hint.groups()
            val = float(num_str)
            if prefix:
                mult = _SI_MULTIPLIERS.get(prefix) or _SI_MULTIPLIERS.get(prefix.lower(), 1.0)
                val *= mult
            return val

    match = _UNIT_VALUE_RE.match(cleaned)
    if match:
        num_str, prefix = match.groups()
        try:
            val = float(num_str)
        except ValueError:
            return None
        if prefix:
            mult = _SI_MULTIPLIERS.get(prefix)
            if mult is None:
                mult = _SI_MULTIPLIERS.get(prefix.lower(), 1.0)
            val *= mult
        return val

    # Handle inline power/voltage/current annotations like "Vin=12V", "3.3V", "250mW" embedded in text
    inline = re.search(
        r"([+-]?\d+(?:\.\d+)?)\s*(meg|MEG|Meg|[fpnuµμmkKMGT])?\s*"
        + (re.escape(unit_hint) if unit_hint else r"[VWAvwa]"),
        cleaned,
    )
    if inline:
        num_str, prefix = inline.groups()
        val = float(num_str)
        if prefix:
            mult = _SI_MULTIPLIERS.get(prefix) or _SI_MULTIPLIERS.get(prefix.lower(), 1.0)
            val *= mult
        return val

    return None


def parse_rail_voltage(net_name: str) -> Optional[float]:
    """Infer nominal DC voltage from net names like '+3V3', '5V', '+12V_IN', 'VBUS_20V'."""
    if not net_name:
        return None
    upper = net_name.strip().upper()
    if upper in {"GND", "AGND", "DGND", "PGND", "VSS", "0"}:
        return 0.0

    # Direct 3V3 / 1V8 notation
    for token in re.split(r"[_\s/]+", upper):
        m = _RAIL_VOLT_RE.match(token)
        if m:
            whole, frac = m.groups()
            return float(f"{whole}.{frac}" if frac else whole)

    m2 = re.search(r"([+-]?\d+(?:\.\d+)?)\s*V(?:DC|AC)?\b", upper)
    if m2:
        try:
            return abs(float(m2.group(1)))
        except ValueError:
            return None
    if "VBUS" in upper or "USB" in upper:
        return 5.0
    if "VBAT" in upper:
        return 3.7
    return None


def extract_package_from_footprint(footprint: str, symbol_name: str = "") -> str:
    """Normalize KiCad footprint or LTspice symbol text into a standard package name."""
    combined = f"{footprint} {symbol_name}".strip()
    if not combined:
        return ""

    # Strip KiCad library prefix "Resistor_SMD:R_0603_1608Metric"
    fp_short = footprint.split(":")[-1] if ":" in footprint else footprint

    patterns: Tuple[Tuple[str, str], ...] = (
        (r"\b(0201|0402|0603|0805|1206|1210|1812|2010|2512)\b", ""),
        (r"_(0201|0402|0603|0805|1206|1210|1812|2010|2512)_", ""),
        (r"\b(SOT-?23(?:-\d+)?)\b", ""),
        (r"\b(SOT-?223)(?:-\d+)?\b", "SOT-223"),
        (r"\b(SOT-?89(?:-\d+)?)\b", ""),
        (r"\b(TO-?220(?:-\d+)?)\b", ""),
        (r"\b(TO-?252|DPAK)\b", "TO-252 (DPAK)"),
        (r"\b(TO-?263|D2PAK)\b", "TO-263 (D2PAK)"),
        (r"\b(TO-?92)\b", "TO-92"),
        (r"\b(TO-?247)\b", "TO-247"),
        (r"(?<![A-Za-z0-9])(SOIC-?\d+|SO-?\d+)(?![A-Za-z0-9])", ""),
        (r"(?<![A-Za-z0-9])(TSSOP-?\d+)(?![A-Za-z0-9])", ""),
        (r"(?<![A-Za-z0-9])(MSOP-?\d+)(?![A-Za-z0-9])", ""),
        (r"(?<![A-Za-z0-9])(QFN-?\d+|DFN-?\d+|VQFN-?\d+|WQFN-?\d+)(?![A-Za-z0-9])", ""),
        (r"(?<![A-Za-z0-9])(LQFP-?\d+|TQFP-?\d+|QFP-?\d+)(?![A-Za-z0-9])", ""),
        (r"(?<![A-Za-z0-9])(BGA-?\d+|WLCSP-?\d+)(?![A-Za-z0-9])", ""),
        (r"(?<![A-Za-z0-9])(DIP-?\d+)(?![A-Za-z0-9])", ""),
        (r"(?<![A-Za-z0-9])(DO-?214AA|SMB)(?![A-Za-z0-9])", "SMB (DO-214AA)"),
        (r"(?<![A-Za-z0-9])(DO-?214AB|SMC)(?![A-Za-z0-9])", "SMC (DO-214AB)"),
        (r"(?<![A-Za-z0-9])(DO-?214AC|SMA)(?![A-Za-z0-9])", "SMA (DO-214AC)"),
        (r"(?<![A-Za-z0-9])(SOD-?\d+)(?![A-Za-z0-9])", ""),
    )

    for regex, override_name in patterns:
        m = re.search(regex, fp_short, re.IGNORECASE)
        if m:
            return override_name if override_name else m.group(1).upper()

    if "THT" in combined.upper() or "AXIAL" in combined.upper():
        return "Axial THT"
    if "RADIAL" in combined.upper():
        return "Radial THT"
    return fp_short[:32] if fp_short else ""


def classify_component(
    reference: str,
    symbol_name: str = "",
    value: str = "",
    description: str = "",
) -> ComponentCategory:
    """Determine ComponentCategory from reference prefix, symbol, and value."""
    ref_upper = reference.strip().upper()
    sym_upper = symbol_name.strip().upper()
    val_upper = value.strip().upper()
    desc_upper = description.strip().upper()

    if ref_upper.startswith("#PWR") or ref_upper.startswith("#FLG") or sym_upper.startswith("POWER:"):
        return ComponentCategory.POWER_SOURCE

    prefix_match = re.match(r"^([A-Z]+)", ref_upper)
    prefix = prefix_match.group(1) if prefix_match else ""

    if prefix in {"V", "I"} and sym_upper in {"VOLTAGE", "CURRENT", "BV", "BI", "CELL", "BATTERY"}:
        return ComponentCategory.POWER_SOURCE
    if prefix in {"R", "RN", "RV", "RT"}:
        return ComponentCategory.RESISTOR
    if prefix in {"C", "CP"}:
        return ComponentCategory.CAPACITOR
    if prefix in {"L", "FB"}:
        return ComponentCategory.INDUCTOR
    if prefix in {"D", "DZ", "LED"}:
        return ComponentCategory.DIODE
    if prefix in {"Q", "M", "T"}:
        return ComponentCategory.TRANSISTOR
    if prefix in {"VR", "REG", "LDO"}:
        return ComponentCategory.IC_REGULATOR
    if prefix in {"U", "IC"}:
        regulator_hints = (
            "REGULATOR",
            "LDO",
            "BUCK",
            "BOOST",
            "PMIC",
            "AMS1117",
            "LM78",
            "LM1117",
            "LM2596",
            "TPS",
            "MP158",
            "LT3",
            "LT8",
            "LTC",
            "MCP17",
            "XC6206",
            "AP2112",
            "DC-DC",
            "CONVERTER",
            "STEP-DOWN",
            "SYNCHRONOUS",
            "SWITCHING",
            "MAX17",
            "LM5",
            "XL4",
            "SY8",
        )
        blob = f"{sym_upper} {val_upper} {desc_upper}"
        if any(h in blob for h in regulator_hints):
            return ComponentCategory.IC_REGULATOR
        return ComponentCategory.IC
    if prefix in {"J", "P", "CN", "CON", "X"}:
        return ComponentCategory.CONNECTOR
    if prefix in {"SW", "S", "K", "RLY"}:
        return ComponentCategory.SWITCH_RELAY
    if prefix in {"Y", "XTAL", "OSC"}:
        return ComponentCategory.CRYSTAL
    if prefix in {"F", "PTC", "TVS", "MOV"}:
        return ComponentCategory.FUSE_PROTECTION
    if prefix in {"V", "BT", "BAT"}:
        return ComponentCategory.POWER_SOURCE

    return ComponentCategory.OTHER


_DEFAULT_CAP_V_NOTE_RE = re.compile(
    r"(?:rated\s+voltages?\s+(?:of\s+(?:the\s+)?)?capacitors?\s+(?:are|is)|capacitors?\s+rated(?:\s+at)?)"
    r"\s*(\d+(?:\.\d+)?)\s*v\b",
    re.IGNORECASE,
)


def parse_capacitance_and_voltage(
    value_str: str,
    properties: Optional[Dict[str, str]] = None,
    schematic_texts: Optional[Sequence[str]] = None,
    footprint: str = "",
    package: str = "",
) -> Tuple[Optional[float], Optional[float]]:
    """Parse capacitor value normalized to microfarads (uF) and DC voltage rating (V)."""
    raw = (value_str or "").replace("\u00b5", "u").replace("\u03bc", "u").strip()
    cap_farads = parse_si_number(raw, unit_hint="F")
    if cap_farads is None or cap_farads <= 0:
        # Handle tokens like '10u/35V' where '/' separates cap and voltage
        lead = re.split(r"[\s/,]+", raw)[0] if raw else ""
        cap_farads = parse_si_number(lead, unit_hint="F") if lead else None

    cap_uf: Optional[float] = None
    if cap_farads is not None and 1e-13 <= cap_farads <= 1.0:
        cap_uf = round(cap_farads * 1e6, 6)

    # Extract explicit capacitor voltage rating (e.g., '47uF 35V', '10uF/16V', properties)
    v_rating: Optional[float] = None
    m_v = re.search(r"(\d+(?:\.\d+)?)\s*V(?:DC|AC|RMS|PK)?\b", raw, re.IGNORECASE)
    if m_v:
        try:
            cand_v = float(m_v.group(1))
            if 1.0 <= cand_v <= 2000.0:
                v_rating = cand_v
        except ValueError:
            pass

    if v_rating is None and properties:
        for key in ("Vmax", "VoltageRating", "Voltage", "Vpk", "spice_vpk", "spice_v"):
            pv = properties.get(key, "")
            if pv:
                parsed_v = parse_si_number(pv, unit_hint="V")
                if parsed_v is not None and 1.0 <= parsed_v <= 2000.0:
                    v_rating = parsed_v
                    break

    if v_rating is None and schematic_texts:
        for note in schematic_texts:
            mn = _DEFAULT_CAP_V_NOTE_RE.search(note or "")
            if mn:
                try:
                    v_rating = float(mn.group(1))
                    break
                except ValueError:
                    pass

    if v_rating is None:
        blob = f"{footprint} {package} {raw}".upper()
        if any(k in blob for k in ("ELEC", "AL", "RADIAL", "CP", "C_POL")):
            v_rating = 25.0
        elif any(k in blob for k in ("1206", "1210", "1812")):
            v_rating = 25.0
        else:
            v_rating = 16.0

    return cap_uf, round(v_rating, 2) if v_rating is not None else None


def estimate_capacitor_esr_ohm(
    cap_uf: Optional[float],
    package: str = "",
    value: str = "",
    symbol_name: str = "",
) -> float:
    """Estimate realistic ESR (Ohm) from capacitance (uF) and dielectric/package type."""
    blob = f"{package} {value} {symbol_name}".upper()
    c_val = cap_uf if (cap_uf is not None and cap_uf > 0) else 1.0
    if any(k in blob for k in ("ELEC", "AL", "RADIAL", "POLARIZED", "CP_")):
        return round(max(0.08, min(1.5, 4.5 / (max(c_val, 1.0) ** 0.6))), 4)
    # Ceramic MLCC ESR inversely scales with capacitance & case size
    pkg_factor = 1.35 if "0402" in blob else (1.0 if "0603" in blob else 0.75)
    if c_val >= 10.0:
        return round(0.015 * pkg_factor, 4)
    if c_val >= 1.0:
        return round(0.032 * pkg_factor, 4)
    if c_val >= 0.05:
        return round(0.085 * pkg_factor, 4)
    return round(0.22 * pkg_factor, 4)


def format_capacitance_uf(cap_uf: Optional[float]) -> Optional[str]:
    """Format capacitance strictly in microfarads with 3-decimal precision."""
    if cap_uf is None:
        return None
    return f"{cap_uf:.3f} µF"


def format_power_display(power_w: Optional[float]) -> str:
    """Auto-scale power dissipation across W, mW, and uW cleanly."""
    p = abs(float(power_w or 0.0))
    if p >= 1.0:
        return f"{p:.3f} W"
    if p >= 0.001:
        return f"{p * 1000.0:.2f} mW"
    if p > 0.0:
        return f"{p * 1_000_000.0:.2f} µW"
    return "0.00 µW"
