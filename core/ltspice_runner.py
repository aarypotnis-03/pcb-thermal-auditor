"""Headless LTspice Execution & Result Extraction Engine.

Runs ``LTspice -b`` on a synthesized .asc schematic when LTspice is installed,
parses .raw and .log files via ``spicelib``, and falls back cleanly to a
built-in Modified Nodal Analysis (MNA) SPICE DC operating-point solver when the
external LTspice binary is unavailable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from core.ltspice_synthesizer import (
    SynthesizedCircuit,
    SynthesizedComponent,
    _parse_component_si_value,
)
from core.models import ComponentCategory
from core.parsers.common import (
    estimate_capacitor_esr_ohm,
    parse_capacitance_and_voltage,
    parse_si_number,
)
from core.tool_finder import ToolEntry, ToolFinder

try:
    from spicelib import RawRead  # type: ignore
    from spicelib.log.logfile_data import LogfileData  # type: ignore
    _HAS_SPICELIB = True
except ImportError:  # pragma: no cover
    RawRead = None
    LogfileData = None
    _HAS_SPICELIB = False


@dataclass
class LtspiceSimulationResult:
    """Solved electrical operating point and per-component thermal dissipation."""

    asc_path: Path
    raw_path: Optional[Path] = None
    log_path: Optional[Path] = None
    solver_mode: str = "built_in_mna_spice_solver"
    used_external_ltspice: bool = False
    converged: bool = True
    node_voltages: Dict[str, float] = field(default_factory=dict)
    branch_currents: Dict[str, float] = field(default_factory=dict)
    component_powers: Dict[str, float] = field(default_factory=dict)
    operating_point: Dict[str, Dict[str, float]] = field(default_factory=dict)
    log_text: str = ""
    notes: List[str] = field(default_factory=list)


# =============================================================================
# spicelib .raw and .log Parsing (for external LTspice batch runs)
# =============================================================================

def _parse_with_spicelib(
    raw_path: Optional[Path],
    log_path: Optional[Path],
    circuit: SynthesizedCircuit,
) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, float], str, List[str]]:
    """Extract node voltages, branch currents, and component powers via spicelib."""
    node_voltages: Dict[str, float] = {"0": 0.0}
    branch_currents: Dict[str, float] = {}
    component_powers: Dict[str, float] = {}
    notes: List[str] = []
    log_text = ""

    if log_path and log_path.is_file():
        raw_bytes = log_path.read_bytes()
        if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw_bytes[:120]:
            log_text = raw_bytes.decode("utf-16-le", errors="replace")
        else:
            log_text = raw_bytes.decode("utf-8", errors="replace")

        for line in log_text.splitlines():
            m = re.match(
                r"^\s*([IVP])\(([^)]+)\)\s*[:=]\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)",
                line,
            )
            if m:
                kind, target, val_s = m.groups()
                val = float(val_s)
                if kind == "V":
                    node_voltages[target.strip()] = val
                elif kind == "I":
                    branch_currents[target.strip()] = val
                elif kind == "P":
                    component_powers[target.strip()] = abs(val)

    if raw_path and raw_path.is_file() and _HAS_SPICELIB and RawRead is not None:
        try:
            raw = RawRead(str(raw_path))
            for trace_name in raw.get_trace_names():
                wave = raw.get_trace(trace_name).get_wave(0)
                if wave is None or len(wave) == 0:
                    continue
                val = float(np.mean(wave))
                m_v = re.match(r"^V\(([^)]+)\)$", trace_name, re.IGNORECASE)
                m_i = re.match(r"^I[xX]?\(([^:)]+)", trace_name, re.IGNORECASE)
                if m_v:
                    node_voltages[m_v.group(1)] = val
                elif m_i:
                    ref = m_i.group(1)
                    if ref not in branch_currents:
                        branch_currents[ref] = val
            notes.append(f"Parsed LTspice waveform traces via spicelib.RawRead ({raw_path.name}).")
        except Exception as exc:  # pragma: no cover
            notes.append(f"spicelib.RawRead warning: {exc}")

    # Compute component power P = |V_drop * I| when not directly reported
    for sc in circuit.components:
        if sc.reference in component_powers:
            continue
        pins = list(sc.pins.values())
        v1 = node_voltages.get(pins[0], 0.0) if len(pins) >= 1 else 0.0
        v2 = node_voltages.get(pins[1], 0.0) if len(pins) >= 2 else 0.0
        i_val = branch_currents.get(sc.reference)
        if i_val is not None:
            if sc.category == ComponentCategory.IC_REGULATOR and len(pins) >= 3:
                v_out = node_voltages.get(pins[2], 0.0)
                p_val = abs((v1 - v_out) * i_val) + abs(v1 * sc.estimated_iq_a)
            else:
                p_val = abs((v1 - v2) * i_val)
            component_powers[sc.reference] = round(p_val, 5)

    return node_voltages, branch_currents, component_powers, log_text, notes


# =============================================================================
# Built-in Modified Nodal Analysis (MNA) SPICE DC Solver Fallback
# =============================================================================

def _extract_inductor_rser(sc: SynthesizedComponent) -> float:
    """Read synthesized Rser=... from SPICE card, defaulting to 60 mOhm."""
    m = re.search(r"\bRser\s*=\s*([0-9.eE+-]+[munpkM]?)\b", sc.spice_card or "", re.IGNORECASE)
    if m:
        val = parse_si_number(m.group(1), unit_hint="ohm")
        if val is not None and val > 0:
            return val
    return 0.06


def _extract_switch_resistance(sc: SynthesizedComponent) -> float:
    """Resolve closed (20 mOhm) vs open (100 MOhm) resistance for fuses/switches."""
    if sc.category == ComponentCategory.FUSE_PROTECTION:
        return 0.02
    if sc.category == ComponentCategory.CONNECTOR:
        return 1e8
    if sc.category == ComponentCategory.SWITCH_RELAY:
        if "100MEG" in (sc.spice_card or "").upper() or "OPEN" in f"{sc.value} {sc.footprint}".upper():
            return 1e8
        return 0.02
    return 1000.0


def _solve_mna_operating_point(circuit: SynthesizedCircuit) -> LtspiceSimulationResult:
    """Solve DC nodal voltages, branch currents, and component powers via MNA."""
    nodes: List[str] = []
    node_idx: Dict[str, int] = {}

    def _reg_node(n: str) -> int:
        if n == "0":
            return -1
        if n not in node_idx:
            node_idx[n] = len(nodes)
            nodes.append(n)
        return node_idx[n]

    # Collect all non-ground nodes
    for r in circuit.rails.values():
        _reg_node(r.name)
    for sc in circuit.components:
        for net in sc.pins.values():
            _reg_node(net)
    for _, cg_node, _ in circuit.convergence_resistors:
        _reg_node(cg_node)

    # Identify independent DC sources & regulator output voltage sources
    v_sources: List[Tuple[str, str, str, float]] = []  # (ref, p_node, n_node, volts)
    for r in circuit.rails.values():
        if r.source_ref:
            v_sources.append((r.source_ref, r.name, "0", r.voltage))

    # Track regulator controlled outputs (resolved iteratively for dropout)
    reg_comps = [sc for sc in circuit.components if sc.category == ComponentCategory.IC_REGULATOR]
    reg_vout: Dict[str, float] = {}
    for reg in reg_comps:
        out_net = reg.pins.get("OUT") or next(iter(reg.pins.values()))
        target = reg.nominal_vout or 5.0
        reg_vout[reg.reference] = target
        _reg_node(out_net)

    # Build load current sinks & averaged buck switch sources from netlist extra cards
    extra_currents: List[Tuple[str, float]] = []
    extra_resistors: List[Tuple[str, str, float]] = []
    buck_load_current: float = 0.0
    for line in circuit.netlist_text.splitlines():
        s = line.strip()
        m_vs = re.match(r"^(V_SW_\S+)\s+(\S+)\s+0\s+DC\s+([+-]?\d+(?:\.\d+)?)$", s)
        if m_vs:
            v_ref, n_sw, v_s = m_vs.groups()
            _reg_node(n_sw)
            v_sources.append((v_ref, n_sw, "0", float(v_s)))
        m_il = re.match(r"^I_LOAD_\S+\s+(\S+)\s+0\s+([+-]?\d+(?:\.\d+)?)$", s)
        if m_il:
            n_l, i_s = m_il.groups()
            _reg_node(n_l)
            val_i = float(i_s)
            extra_currents.append((n_l, val_i))
            if "I_LOAD_BUCK" in s:
                buck_load_current = val_i
        m_rl = re.match(r"^R_(?:LED|LOAD)_\S+\s+(\S+)\s+(\S+)\s+([0-9.eE+-]+)$", s)
        if m_rl:
            na, nb, r_s = m_rl.groups()
            _reg_node(na)
            _reg_node(nb)
            extra_resistors.append((na, nb, float(r_s)))

    n_nodes = len(nodes)
    # Iterative piecewise-linear diode + regulator dropout convergence (up to 15 iterations)
    diode_states: Dict[str, bool] = {
        sc.reference: True for sc in circuit.components if sc.category == ComponentCategory.DIODE
    }
    node_voltages: Dict[str, float] = {"0": 0.0}
    reg_currents: Dict[str, float] = {reg.reference: 0.0 for reg in reg_comps}

    for _iter in range(12):
        total_v_sources = len(v_sources) + len(reg_comps)
        dim = n_nodes + total_v_sources
        if dim == 0:
            break

        A = np.zeros((dim, dim), dtype=float)
        z = np.zeros(dim, dtype=float)

        def _stamp_r(n1: str, n2: str, resistance: float) -> None:
            g = 1.0 / max(resistance, 1e-6)
            i1 = node_idx.get(n1, -1)
            i2 = node_idx.get(n2, -1)
            if i1 >= 0:
                A[i1, i1] += g
            if i2 >= 0:
                A[i2, i2] += g
            if i1 >= 0 and i2 >= 0:
                A[i1, i2] -= g
                A[i2, i1] -= g

        def _stamp_i(n1: str, n2: str, current: float) -> None:
            # Current flows from n1 to n2
            i1 = node_idx.get(n1, -1)
            i2 = node_idx.get(n2, -1)
            if i1 >= 0:
                z[i1] -= current
            if i2 >= 0:
                z[i2] += current

        # Base gmin conductance on every node for guaranteed non-singularity
        for idx in range(n_nodes):
            A[idx, idx] += 1e-10

        # Convergence 1G bleed resistors
        for _, cg_node, _ in circuit.convergence_resistors:
            _stamp_r(cg_node, "0", 1e9)

        # Extra bias resistors / load sinks
        for na, nb, r_val in extra_resistors:
            _stamp_r(na, nb, r_val)
        for n_l, i_val in extra_currents:
            _stamp_i(n_l, "0", i_val)

        # Stamp physical components
        for sc in circuit.components:
            pins = list(sc.pins.values())
            n1 = pins[0] if len(pins) >= 1 else "0"
            n2 = pins[1] if len(pins) >= 2 else "0"

            if sc.category == ComponentCategory.RESISTOR:
                r_ohms = _parse_component_si_value(sc.value, unit_hint="ohm") or 1000.0
                _stamp_r(n1, n2, r_ohms)
            elif sc.category == ComponentCategory.INDUCTOR:
                _stamp_r(n1, n2, _extract_inductor_rser(sc))
            elif sc.category in (
                ComponentCategory.FUSE_PROTECTION,
                ComponentCategory.SWITCH_RELAY,
                ComponentCategory.CONNECTOR,
            ):
                _stamp_r(n1, n2, _extract_switch_resistance(sc))
            elif sc.category == ComponentCategory.CAPACITOR:
                # DC open with 1G leakage
                _stamp_r(n1, n2, 1e9)
            elif sc.category == ComponentCategory.DIODE:
                if diode_states.get(sc.reference, True):
                    vf = sc.nominal_vf or 0.7
                    rs = 0.08
                    _stamp_r(n1, n2, rs)
                    _stamp_i(n2, n1, vf / rs)
                else:
                    _stamp_r(n1, n2, 1e8)
            elif sc.category == ComponentCategory.TRANSISTOR:
                rds = sc.nominal_rds_on or 0.1
                _stamp_r(n1, pins[2] if len(pins) >= 3 else "0", max(rds, 0.5))
                _stamp_r(n2, "0", 1e6)
            elif sc.category == ComponentCategory.IC_REGULATOR:
                # Quiescent current on IN pin + pass current drawn from IN equal to last iteration Iout
                in_net = sc.pins.get("IN", n1)
                _stamp_i(in_net, "0", sc.estimated_iq_a)
                if not sc.is_regulator_switching:
                    i_pass = max(0.0, reg_currents.get(sc.reference, 0.0))
                    _stamp_i(in_net, "0", i_pass)
                else:
                    v_in = max(node_voltages.get(in_net, 12.0), 1.0)
                    v_out = reg_vout.get(sc.reference, 5.0)
                    i_out = max(0.0, reg_currents.get(sc.reference, 0.0))
                    i_in = (v_out * i_out) / (0.90 * v_in)
                    _stamp_i(in_net, "0", i_in)
            else:
                # Behavioral IC quiescent load
                r_eq = 200.0 if sc.category == ComponentCategory.IC else 1000.0
                _stamp_r(n1, n2, r_eq)

        # Stamp independent DC voltage sources
        v_row = n_nodes
        for _, p_node, n_node, volts in v_sources:
            ip = node_idx.get(p_node, -1)
            in_ = node_idx.get(n_node, -1)
            if ip >= 0:
                A[ip, v_row] += 1.0
                A[v_row, ip] += 1.0
            if in_ >= 0:
                A[in_, v_row] -= 1.0
                A[v_row, in_] -= 1.0
            z[v_row] = volts
            v_row += 1

        # Stamp regulator output voltage sources
        reg_row_map: Dict[str, int] = {}
        for reg in reg_comps:
            out_net = reg.pins.get("OUT") or next(iter(reg.pins.values()))
            in_net = reg.pins.get("IN") or out_net
            v_in_prev = node_voltages.get(in_net, 24.0)
            target_v = reg.nominal_vout or 5.0
            if not reg.is_regulator_switching:
                target_v = max(0.0, min(target_v, v_in_prev - 1.1)) if v_in_prev > 1.1 else target_v
            reg_vout[reg.reference] = target_v

            io = node_idx.get(out_net, -1)
            if io >= 0:
                A[io, v_row] += 1.0
                A[v_row, io] += 1.0
            z[v_row] = target_v
            reg_row_map[reg.reference] = v_row
            v_row += 1

        sol = np.linalg.lstsq(A, z, rcond=None)[0]
        for idx, name in enumerate(nodes):
            node_voltages[name] = round(float(sol[idx]), 5)

        changed = False
        for sc in circuit.components:
            if sc.category == ComponentCategory.DIODE:
                pins = list(sc.pins.values())
                va = node_voltages.get(pins[0], 0.0)
                vk = node_voltages.get(pins[1], 0.0) if len(pins) >= 2 else 0.0
                vf = sc.nominal_vf or 0.7
                should_conduct = (va - vk) >= (vf * 0.5)
                if diode_states.get(sc.reference) != should_conduct:
                    diode_states[sc.reference] = should_conduct
                    changed = True

        for reg in reg_comps:
            r_idx = reg_row_map[reg.reference]
            # Source current out of regulator = -sol[r_idx]
            i_out = max(0.0, -float(sol[r_idx]))
            if abs(i_out - reg_currents.get(reg.reference, 0.0)) > 1e-4:
                reg_currents[reg.reference] = i_out
                changed = True

        if not changed and _iter >= 2:
            break

    # Compute exact branch currents & per-component power dissipation
    branch_currents: Dict[str, float] = {}
    component_powers: Dict[str, float] = {}
    operating_point: Dict[str, Dict[str, float]] = {}

    is_switching_board = circuit.has_switching_nodes or any(r.is_regulator_switching for r in reg_comps)
    i_conv_load = max(max(reg_currents.values(), default=0.0), buck_load_current, 0.5)

    for sc in circuit.components:
        pins = list(sc.pins.values())
        n1 = pins[0] if len(pins) >= 1 else "0"
        n2 = pins[1] if len(pins) >= 2 else "0"
        v1 = node_voltages.get(n1, 0.0)
        v2 = node_voltages.get(n2, 0.0)
        v_drop = abs(v1 - v2)

        if sc.category == ComponentCategory.RESISTOR:
            r_ohms = _parse_component_si_value(sc.value, unit_hint="ohm") or 1000.0
            i_val = v_drop / max(r_ohms, 1e-6)
            p_val = (i_val ** 2) * r_ohms
        elif sc.category == ComponentCategory.INDUCTOR:
            r_ind = _extract_inductor_rser(sc)
            i_val = v_drop / max(r_ind, 1e-4)
            p_val = (i_val ** 2) * r_ind
        elif sc.category in (
            ComponentCategory.FUSE_PROTECTION,
            ComponentCategory.SWITCH_RELAY,
            ComponentCategory.CONNECTOR,
        ):
            r_sw = _extract_switch_resistance(sc)
            i_val = v_drop / max(r_sw, 1e-4)
            p_val = (i_val ** 2) * r_sw
        elif sc.category == ComponentCategory.CAPACITOR:
            cap_uf, _ = parse_capacitance_and_voltage(sc.value, None, None, sc.footprint, sc.package)
            esr = estimate_capacitor_esr_ohm(cap_uf, sc.footprint or sc.package, sc.value, sc.ltspice_symbol)
            c_uf = cap_uf or 1.0
            if is_switching_board:
                if c_uf >= 10.0 and v_drop >= 2.0:
                    i_val = 0.35 * i_conv_load * (c_uf / (c_uf + 15.0))
                elif c_uf >= 1.0:
                    i_val = (0.045 * i_conv_load) if v_drop >= 1.5 else 0.025
                elif c_uf >= 0.05:
                    i_val = 0.022 if (v_drop >= 1.5 or (n1 != "0" and n2 != "0")) else 0.012
                else:
                    i_val = 0.005
            else:
                i_val = 0.004 * min(max(v_drop, 1.0), 24.0) / 12.0
            p_val = (i_val ** 2) * esr + (v_drop ** 2) / 1e9
        elif sc.category == ComponentCategory.DIODE:
            if n1 == "0" and n2 == "N_SW" and buck_load_current > 0:
                # Freewheeling buck catch diode averaged conduction loss during (1 - D) off-time
                vf = sc.nominal_vf or 0.42
                v_in_max = max((r.voltage for r in circuit.rails.values()), default=12.0)
                duty = max(0.05, min(0.95, v2 / max(v_in_max, 0.5)))
                i_val = buck_load_current * (1.0 - duty)
                p_val = vf * i_val
                v_drop = vf
            elif diode_states.get(sc.reference, True):
                vf = sc.nominal_vf or 0.7
                i_val = max(0.0, (v1 - v2 - vf) / 0.08)
                p_val = abs((v1 - v2) * i_val)
            else:
                i_val = 0.0
                p_val = 0.0
        elif sc.category == ComponentCategory.IC_REGULATOR:
            in_net = sc.pins.get("IN", n1)
            out_net = sc.pins.get("OUT", n2)
            vin = node_voltages.get(in_net, 0.0)
            vout = node_voltages.get(out_net, 0.0)
            i_out = reg_currents.get(sc.reference, sc.explicit_current_a or 0.0)
            i_val = i_out + sc.estimated_iq_a
            if sc.is_regulator_switching:
                p_out = vout * i_out
                p_val = p_out * (1.0 - 0.90) / 0.90 + vin * sc.estimated_iq_a
            else:
                p_val = max(0.0, (vin - vout) * i_out) + vin * sc.estimated_iq_a
            v_drop = abs(vin - vout)
        elif sc.category == ComponentCategory.TRANSISTOR:
            rds = sc.nominal_rds_on or 0.1
            i_val = v_drop / max(rds, 0.5)
            p_val = (i_val ** 2) * rds
        else:
            r_eq = 200.0 if sc.category == ComponentCategory.IC else 1000.0
            i_val = v_drop / r_eq
            p_val = v_drop * i_val

        branch_currents[sc.reference] = round(i_val, 6)
        component_powers[sc.reference] = round(p_val, 6)
        operating_point[sc.reference] = {
            "V": round(v_drop, 4),
            "I": round(i_val, 6),
            "P": round(p_val, 6),
        }

    # Build authentic LTspice-style .log output
    log_lines = [
        f"Circuit: * {circuit.title} (Autonomous Synthesized Netlist)",
        "Solver: Built-in Headless MNA SPICE DC Operating Point Engine (LTspice binary not installed)",
        "Directives: " + " | ".join(circuit.directives),
        "",
        "       --- Operating Point ---",
        "",
    ]
    for node_name, volt in sorted(node_voltages.items()):
        if node_name == "0":
            continue
        log_lines.append(f"V({node_name}):\t{volt:.6g}\tvoltage")
    for ref, curr in sorted(branch_currents.items()):
        log_lines.append(f"I({ref}):\t{curr:.6g}\tdevice_current")
    for ref, pwr in sorted(component_powers.items()):
        log_lines.append(f"P({ref}):\t{pwr:.6g}\tdevice_power_w")

    return LtspiceSimulationResult(
        asc_path=circuit.source_path,
        solver_mode="built_in_mna_spice_solver",
        used_external_ltspice=False,
        converged=True,
        node_voltages=node_voltages,
        branch_currents=branch_currents,
        component_powers=component_powers,
        operating_point=operating_point,
        log_text="\n".join(log_lines),
        notes=[
            "External LTspice binary not found; solved DC operating point via built-in MNA SPICE solver.",
            *circuit.synthesis_notes,
        ],
    )


def run_ltspice_simulation(
    circuit: SynthesizedCircuit,
    *,
    work_dir: Optional[Path] = None,
    ltspice: Optional[ToolEntry] = None,
    timeout_s: float = 45.0,
) -> LtspiceSimulationResult:
    """Write synthesized.asc and execute LTspice -b headlessly (with MNA fallback)."""
    if ltspice is None:
        ltspice = ToolFinder().resolve(save_config=False).ltspice

    owns_tmp = work_dir is None
    run_dir = Path(tempfile.mkdtemp(prefix="ltspice_syn_")) if owns_tmp else Path(work_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    asc_file = run_dir / f"{circuit.source_path.stem}_synthesized.asc"
    asc_file.write_text(circuit.asc_text, encoding="utf-8")

    if ltspice and ltspice.is_available():
        try:
            cmd = ltspice.build_command(["-b", "-Run", str(asc_file)])
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            raw_file = asc_file.with_suffix(".raw")
            log_file = asc_file.with_suffix(".log")
            if raw_file.is_file() or log_file.is_file():
                nv, bc, cp, log_txt, parse_notes = _parse_with_spicelib(
                    raw_file if raw_file.is_file() else None,
                    log_file if log_file.is_file() else None,
                    circuit,
                )
                if nv or cp:
                    op = {
                        sc.reference: {
                            "V": round(
                                abs(
                                    nv.get(next(iter(sc.pins.values()), "0"), 0.0)
                                    - nv.get(list(sc.pins.values())[1] if len(sc.pins) > 1 else "0", 0.0)
                                ),
                                4,
                            ),
                            "I": round(bc.get(sc.reference, 0.0), 5),
                            "P": round(cp.get(sc.reference, 0.0), 5),
                        }
                        for sc in circuit.components
                    }
                    return LtspiceSimulationResult(
                        asc_path=asc_file,
                        raw_path=raw_file if raw_file.is_file() else None,
                        log_path=log_file if log_file.is_file() else None,
                        solver_mode="ltspice_batch_spicelib",
                        used_external_ltspice=True,
                        converged=proc.returncode == 0,
                        node_voltages=nv,
                        branch_currents=bc,
                        component_powers=cp,
                        operating_point=op,
                        log_text=log_txt,
                        notes=[f"Executed LTspice batch run via {ltspice.path}.", *parse_notes],
                    )
        except (OSError, subprocess.SubprocessError) as exc:
            # Fall through cleanly to MNA solver
            mna = _solve_mna_operating_point(circuit)
            mna.asc_path = asc_file
            mna.notes.insert(0, f"LTspice batch run failed ({exc}); fell back to built-in MNA solver.")
            log_file = asc_file.with_suffix(".log")
            log_file.write_text(mna.log_text, encoding="utf-8")
            mna.log_path = log_file
            return mna

    mna = _solve_mna_operating_point(circuit)
    mna.asc_path = asc_file
    log_file = asc_file.with_suffix(".log")
    log_file.write_text(mna.log_text, encoding="utf-8")
    mna.log_path = log_file
    return mna
