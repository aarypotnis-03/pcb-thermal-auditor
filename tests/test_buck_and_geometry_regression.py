"""Regression tests for switching regulator synthesis, plausibility guard, and PCB/schematic coordinates."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.evaluator import evaluate_synthesized_simulation
from core.ltspice_runner import LtspiceSimulationResult
from core.ltspice_synthesizer import synthesize_ltspice_circuit
from core.models import AuditSettings, FabReadiness, Severity
from core.parsers.kicad_parser import parse_kicad_schematic
from core.parsers.kicad_pcb_parser import enrich_schematic_with_pcb, parse_kicad_pcb
from core.pipeline import run_autonomous_ltspice_audit


_MINI_BUCK_KICAD = """(kicad_sch (version 20231120) (generator eeschema)
  (text "Input: 12V fused\\nOutput: 5V 1A max" (at 120 40 0))
  (wire (pts (xy 100 100) (xy 130 100)))
  (wire (pts (xy 150 100) (xy 180 100)))
  (wire (pts (xy 220 100) (xy 250 100)))
  (wire (pts (xy 290 100) (xy 320 100)))
  (label "12V_fused" (at 100 100 0))
  (label "12V_filtered" (at 165 100 0))
  (label "+5V" (at 320 100 0))
  (symbol (lib_id "Device:L") (at 140 100 0) (property "Reference" "L1") (property "Value" "15u") (property "Footprint" "Inductor_SMD:L_Coilcraft_XAL4040") (pin "1" (uuid "l1-1")) (pin "2" (uuid "l1-2")))
  (symbol (lib_id "Regulator_Switching:MAX17574") (at 200 100 0) (property "Reference" "U1") (property "Value" "MAX17574") (property "Footprint" "Package_DFN_QFN:QFN-24") (pin "1" (uuid "u1-1")) (pin "2" (uuid "u1-2")) (pin "3" (uuid "u1-3")))
  (symbol (lib_id "Device:L") (at 270 100 0) (property "Reference" "L2") (property "Value" "33u") (property "Footprint" "Inductor_SMD:L_Coilcraft_XAL6060") (pin "1" (uuid "l2-1")) (pin "2" (uuid "l2-2")))
  (symbol (lib_id "power:GND") (at 200 130 0) (property "Reference" "#PWR01") (property "Value" "GND") (pin "1" (uuid "g1")))
)
"""

_MINI_PCB = """(kicad_pcb (version 20240108) (generator pcbnew)
  (net 0 "")
  (net 1 "+5V")
  (net 2 "N_LX")
  (gr_line (start 100 50) (end 165 50) (layer "Edge.Cuts"))
  (gr_line (start 165 50) (end 165 92) (layer "Edge.Cuts"))
  (gr_line (start 165 92) (end 100 92) (layer "Edge.Cuts"))
  (gr_line (start 100 92) (end 100 50) (layer "Edge.Cuts"))
  (segment (start 132.5 71.0) (end 145.0 71.0) (width 0.8) (layer "F.Cu") (net 2))
  (segment (start 145.0 71.0) (end 155.0 71.0) (width 0.8) (layer "B.Cu") (net 1))
  (via (at 145.0 71.0) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))
  (zone (net 1) (net_name "+5V") (layer "F.Cu")
    (polygon (pts (xy 140 65) (xy 160 65) (xy 160 77) (xy 140 77)))
  )
  (footprint "Package_DFN_QFN:QFN-24" (layer "F.Cu") (at 132.5 71.0 90)
    (fp_text reference "U1" (at 0 -3))
    (fp_text value "MAX17574" (at 0 3))
    (fp_rect (start -2.2 -2.2) (end 2.2 2.2) (layer "F.CrtYd"))
    (pad "1" smd rect (at -1.8 0) (size 0.8 0.4) (layers "F.Cu") (net 1 "+5V"))
  )
  (footprint "Inductor_SMD:L_Coilcraft_XAL6060" (layer "B.Cu") (at 145.0 71.0 180)
    (fp_text reference "L2" (at 0 -4))
    (fp_text value "33u" (at 0 4))
    (pad "1" smd rect (at -2.4 0) (size 1.6 4.8) (layers "B.Cu") (net 1 "+5V"))
    (pad "2" smd rect (at 2.4 0) (size 1.6 4.8) (layers "B.Cu") (net 2 "N_LX"))
  )
)
"""


class TestBuckAndGeometryRegression(unittest.TestCase):
    def test_buck_rails_and_switching_dissipation(self) -> None:
        sample = Path(__file__).resolve().parents[1] / "uploads" / "0b110c732a30" / "buck-converter-automotive.kicad_sch"
        self.assertTrue(sample.exists(), "Expected uploaded automotive buck schematic fixture on disk")

        with tempfile.TemporaryDirectory() as tmp:
            out_xlsx = Path(tmp) / "buck.xlsx"
            out_asc = Path(tmp) / "buck.asc"
            payload, circuit, sim, written_xlsx = run_autonomous_ltspice_audit(
                sample,
                settings=AuditSettings(ambient_temp_c=25.0),
                output_xlsx=out_xlsx,
                output_asc=out_asc,
            )
            self.assertNotEqual(payload["feasibility_verdict"], "BLOCKED")
            rails_by_name = {r["name"]: r for r in payload["synthesis"]["rails"]}
            self.assertEqual(rails_by_name["12V_fused"]["source_kind"], "injected_dc_source")
            self.assertEqual(rails_by_name["12V_filtered"]["source_kind"], "regulated_rail")
            self.assertIsNone(rails_by_name["12V_filtered"]["source_ref"])
            self.assertEqual(rails_by_name["+5V"]["source_kind"], "regulated_rail")
            self.assertIsNone(rails_by_name["+5V"]["source_ref"])

            by_ref = {r["reference"]: r for r in payload["thermal_table"]}
            self.assertLess(by_ref["L2"]["power_w"], 0.2)
            self.assertLess(by_ref["L1"]["power_w"], 0.2)
            self.assertGreater(by_ref["U1"]["power_w"], 0.2)
            self.assertLess(by_ref["U1"]["power_w"], 1.5)
            self.assertTrue(len(payload.get("schematic_layout") or []) >= 20)

    def test_solver_plausibility_guard_clamps_spike_to_warn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sch_path = Path(tmp) / "mini_buck.kicad_sch"
            sch_path.write_text(_MINI_BUCK_KICAD, encoding="utf-8")
            parsed = parse_kicad_schematic(sch_path)
            circuit = synthesize_ltspice_circuit(parsed, ambient_temp_c=25.0)
            bogus_sim = LtspiceSimulationResult(
                asc_path=sch_path,
                solver_mode="built_in_mna_spice_solver",
                used_external_ltspice=False,
                converged=True,
                node_voltages={"12V_fused": 12.0, "+5V": 5.0},
                branch_currents={"U1": 0.5, "L1": 0.5, "L2": 20.0},
                component_powers={"U1": 0.55, "L1": 0.02, "L2": 85.0},
                operating_point={
                    "U1": {"V": 7.0, "I": 0.5, "P": 0.55},
                    "L1": {"V": 0.02, "I": 0.5, "P": 0.02},
                    "L2": {"V": 4.25, "I": 20.0, "P": 85.0},
                },
            )
            report = evaluate_synthesized_simulation(
                circuit,
                bogus_sim,
                settings=AuditSettings(ambient_temp_c=25.0),
            )
            self.assertNotEqual(report.fab_summary.readiness, FabReadiness.BLOCKED)
            solver_checks = [c for c in report.fab_summary.checks if c.check_id == "SOLVER_CHECK"]
            self.assertEqual(len(solver_checks), 1)
            self.assertEqual(solver_checks[0].status, Severity.WARN)
            l2_res = next(r for r in report.thermal_results if r.reference == "L2")
            self.assertLessEqual(l2_res.power_w, 50.0)
            self.assertLessEqual(l2_res.estimated_temp_c, 500.0)

    def test_pcb_edge_cuts_segments_and_footprint_bbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb_path = Path(tmp) / "board.kicad_pcb"
            sch_path = Path(tmp) / "board.kicad_sch"
            pcb_path.write_text(_MINI_PCB, encoding="utf-8")
            sch_path.write_text(_MINI_BUCK_KICAD, encoding="utf-8")

            pcb_parsed = parse_kicad_pcb(pcb_path)
            self.assertEqual(len(pcb_parsed.pcb_board_outline.get("segments", [])), 4)
            u1_pcb = next(c for c in pcb_parsed.components if c.reference == "U1")
            l2_pcb = next(c for c in pcb_parsed.components if c.reference == "L2")
            self.assertAlmostEqual(u1_pcb.pcb_width_mm or 0.0, 4.4, places=2)
            self.assertAlmostEqual(u1_pcb.pcb_height_mm or 0.0, 4.4, places=2)
            self.assertGreater(l2_pcb.pcb_width_mm or 0.0, 5.0)
            self.assertEqual(l2_pcb.pcb_layer, "B.Cu")

            sch_parsed = parse_kicad_schematic(sch_path)
            enrich_schematic_with_pcb(sch_parsed, pcb_path)
            u1_sch = next(c for c in sch_parsed.components if c.reference == "U1")
            self.assertAlmostEqual(u1_sch.pcb_x_mm or 0.0, 132.5, places=2)
            self.assertAlmostEqual(u1_sch.pcb_width_mm or 0.0, 4.4, places=2)
            self.assertIsNotNone(u1_sch.sch_x)

            # Verify pcb_geometry tracks, vias, zones, and transformed pads
            pcb_geo = pcb_parsed.pcb_geometry or {}
            self.assertEqual(len(pcb_geo.get("tracks", [])), 2)
            self.assertEqual(len(pcb_geo.get("vias", [])), 1)
            self.assertEqual(len(pcb_geo.get("zones", [])), 1)
            self.assertEqual(len(pcb_geo.get("pads", [])), 3)
            u1_pad = next(p for p in pcb_geo["pads"] if p["ref"] == "U1")
            self.assertEqual(u1_pad["net"], "+5V")
            self.assertAlmostEqual(u1_pad["x_mm"], 132.5, places=2)
            self.assertAlmostEqual(u1_pad["y_mm"], 72.8, places=2)

    def test_buck_and_ltspice_schematic_geometry_payload(self) -> None:
        from core.pipeline import analyze_schematic

        root_dir = Path(__file__).resolve().parents[1]
        buck_path = root_dir / "uploads" / "0b110c732a30" / "buck-converter-automotive.kicad_sch"
        asc_path = root_dir / "samples" / "test_ltspice.asc"

        with tempfile.TemporaryDirectory() as tmp:
            payload, _, _, _ = run_autonomous_ltspice_audit(
                buck_path,
                settings=AuditSettings(ambient_temp_c=25.0),
                output_xlsx=Path(tmp) / "buck_geo.xlsx",
            )
            sg = payload.get("schematic_geometry") or {}
            self.assertGreater(len(sg.get("wires", [])), 100)
            self.assertGreater(len(sg.get("junctions", [])), 20)
            self.assertGreaterEqual(len(sg.get("no_connects", [])), 1)
            self.assertGreaterEqual(len(sg.get("labels", [])), 4)
            self.assertGreaterEqual(len(sg.get("power_ports", [])), 15)
            u1 = next(c for c in sg["components"] if c["reference"] == "U1")
            lx_pin = next(p for p in u1["pins"] if p["name"] == "LX")
            self.assertAlmostEqual(lx_pin["voltage"], 5.0, places=1)

            asc_payload = analyze_schematic(asc_path, output_xlsx=Path(tmp) / "asc_geo.xlsx")
            asc_sg = asc_payload.get("schematic_geometry") or {}
            self.assertGreaterEqual(len(asc_sg.get("wires", [])), 3)
            self.assertGreaterEqual(len(asc_sg.get("labels", [])), 2)

    def test_capacitor_microfarad_voltage_and_microwatt_precision(self) -> None:
        import zipfile
        from core.parsers.common import format_power_display, parse_capacitance_and_voltage

        # Verify Unicode u00b5, u03bc, and ASCII u normalization with trailing voltage ratings
        for s, exp_uf, exp_v in (
            ("10\u00b5F 35V", 10.0, 35.0),
            ("10\u03bcF 35V", 10.0, 35.0),
            ("47uF 35V", 47.0, 35.0),
            ("4.7uF", 4.7, 6.3),
            ("100nF", 0.1, 6.3),
        ):
            uf, vr = parse_capacitance_and_voltage(
                s,
                schematic_texts=["Unless otherwise specified, the rated voltages of the capacitors are 6.3v"],
            )
            self.assertAlmostEqual(uf or 0.0, exp_uf, places=4)
            self.assertAlmostEqual(vr or 0.0, exp_v, places=2)

        self.assertEqual(format_power_display(1.245), "1.245 W")
        self.assertEqual(format_power_display(0.0854), "85.40 mW")
        self.assertEqual(format_power_display(0.0000485), "48.50 \u00b5W")

        buck_path = Path(__file__).resolve().parents[1] / "uploads" / "0b110c732a30" / "buck-converter-automotive.kicad_sch"
        with tempfile.TemporaryDirectory() as tmp:
            xlsx_out = Path(tmp) / "buck_caps.xlsx"
            payload, _, _, written = run_autonomous_ltspice_audit(
                buck_path,
                settings=AuditSettings(ambient_temp_c=25.0),
                output_xlsx=xlsx_out,
            )
            caps = [r for r in payload["thermal_table"] if r["reference"].startswith("C")]
            # C11 is DNP in buck-converter-automotive.kicad_sch -> 12 active BOM capacitors
            self.assertEqual(len(caps), 12)
            for cap in caps:
                self.assertIsNotNone(cap["capacitance_uf"])
                self.assertTrue(str(cap["capacitance_display"]).endswith("µF"))
                self.assertIn(cap["voltage_rating_v"], (6.3, 35.0))
                self.assertGreater(cap["power_w"], 0.0)
                self.assertTrue(cap["power_display"].endswith("µW") or cap["power_display"].endswith("mW"))

            with zipfile.ZipFile(written, "r") as zf:
                styles_xml = zf.read("xl/styles.xml").decode("utf-8", errors="replace")
                shared_xml = zf.read("xl/sharedStrings.xml").decode("utf-8", errors="replace")
                sheet2_xml = zf.read("xl/worksheets/sheet2.xml").decode("utf-8", errors="replace")
                self.assertIn("0.000000", styles_xml)
                self.assertIn("Power (Auto)", shared_xml)
                self.assertIn("Capacitance (µF)", shared_xml)
                self.assertIn("Cap Voltage Margin", shared_xml)
                # Confirm raw microwatt floats exist in Thermal Analysis sheet XML
                self.assertTrue(any(f"{c['power_w']}" in sheet2_xml or f"{c['power_w']:.6f}" in sheet2_xml for c in caps))


if __name__ == "__main__":
    unittest.main()
