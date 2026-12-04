"""End-to-end tests for autonomous Schematic-to-LTspice synthesis, simulation, and web API."""

from __future__ import annotations

import io
from pathlib import Path
import tempfile
import unittest
import zipfile

from fastapi.testclient import TestClient

from core.evaluator import evaluate_synthesized_simulation
from core.excel_exporter import export_audit_to_excel
from core.ltspice_runner import run_ltspice_simulation
from core.ltspice_synthesizer import synthesize_ltspice_circuit
from core.pipeline import run_autonomous_ltspice_audit
from web.server import app


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = PROJECT_ROOT / "samples"


class TestAutonomousLtspiceSynthesis(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)

    def test_synthesize_simulate_evaluate_export_test_kicad(self) -> None:
        kicad_path = SAMPLES_DIR / "test_kicad.kicad_sch"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            asc_out = tmp_dir / "test_kicad_synthesized.asc"
            xlsx_out = tmp_dir / "test_kicad_audit.xlsx"

            circuit = synthesize_ltspice_circuit(
                kicad_path,
                ambient_temp_c=25.0,
                output_asc_path=asc_out,
            )
            self.assertTrue(asc_out.is_file())
            self.assertIn("VERSION 4", circuit.asc_text)
            self.assertIn("SHEET 1 ", circuit.asc_text)
            self.assertIn("SYMBOL voltage ", circuit.asc_text)
            self.assertIn(".options gmin=1e-10 reltol=0.005", circuit.netlist_text)
            self.assertIn(".op", circuit.netlist_text)
            self.assertIn("D1N5819", circuit.netlist_text)
            self.assertIn("LDO_AMS1117_5_0", circuit.netlist_text)

            # Verify no two synthesized components share identical (x, y) grid coordinates
            coords = [(c.x, c.y) for c in circuit.components]
            self.assertEqual(len(coords), len(set(coords)), f"Overlapping coords: {coords}")

            # Run headless solver (LTspice -b or built-in MNA fallback)
            sim_res = run_ltspice_simulation(circuit, work_dir=tmp_dir)
            self.assertTrue(sim_res.converged)
            self.assertAlmostEqual(sim_res.node_voltages.get("+24V", 0.0), 24.0, places=1)
            self.assertAlmostEqual(sim_res.node_voltages.get("+5V", 0.0), 5.0, places=1)
            self.assertGreater(sim_res.component_powers.get("U1", 0.0), 4.0)
            self.assertGreater(sim_res.component_powers.get("D1", 0.0), 0.05)

            # Pass into evaluator and excel_exporter
            report = evaluate_synthesized_simulation(circuit, sim_res)
            export_audit_to_excel(report, xlsx_out)
            self.assertTrue(xlsx_out.is_file())
            self.assertEqual(report.fab_summary.readiness.value, "BLOCKED")

            by_ref = {r.reference: r for r in report.thermal_results}
            self.assertEqual(by_ref["U1"].status.value, "FAIL")
            self.assertEqual(by_ref["U1"].power_source, "ltspice_sim")
            self.assertEqual(by_ref["R1"].status.value, "FAIL")
            self.assertEqual(by_ref["R2"].status.value, "WARN")
            self.assertEqual(by_ref["D1"].status.value, "PASS")

            with zipfile.ZipFile(xlsx_out, "r") as zf:
                xml_blob = "\n".join(
                    zf.read(n).decode("utf-8", errors="replace")
                    for n in zf.namelist()
                    if n.endswith(".xml")
                )
                self.assertIn("AMS1117-5.0", xml_blob)
                self.assertIn("BLOCKED", xml_blob)

    def test_rail_override_reduces_ldo_dissipation(self) -> None:
        kicad_path = SAMPLES_DIR / "test_kicad.kicad_sch"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            payload_24v, _, sim_24v, _ = run_autonomous_ltspice_audit(
                kicad_path,
                output_xlsx=tmp_dir / "out24.xlsx",
                output_asc=tmp_dir / "out24.asc",
                work_dir=tmp_dir / "sim24",
            )
            payload_7v, _, sim_7v, _ = run_autonomous_ltspice_audit(
                kicad_path,
                rail_overrides={"+24V": 7.0},
                output_xlsx=tmp_dir / "out7.xlsx",
                output_asc=tmp_dir / "out7.asc",
                work_dir=tmp_dir / "sim7",
            )
            p_u1_24 = sim_24v.component_powers["U1"]
            p_u1_7 = sim_7v.component_powers["U1"]
            self.assertGreater(p_u1_24, p_u1_7 * 4.0)
            u1_row_7 = next(r for r in payload_7v["thermal_table"] if r["reference"] == "U1")
            u1_row_24 = next(r for r in payload_24v["thermal_table"] if r["reference"] == "U1")
            self.assertLess(u1_row_7["estimated_temp_c"], u1_row_24["estimated_temp_c"])

    def test_web_synthesize_and_run_and_download_asc(self) -> None:
        # 1. Verify UI includes rail overrides & Download .asc button
        idx = self.client.get("/")
        self.assertEqual(idx.status_code, 200)
        self.assertIn("download-asc-btn", idx.text)
        self.assertIn("rails-editor-list", idx.text)

        js = self.client.get("/static/app.js")
        self.assertEqual(js.status_code, 200)
        self.assertIn("/api/synthesize-and-run", js.text)

        # 2. Run /api/synthesize-and-run on samples/test_kicad.kicad_sch
        resp = self.client.post(
            "/api/synthesize-and-run",
            json={
                "sample_name": "test_kicad.kicad_sch",
                "ambient_temp": 30.0,
                "rail_overrides": {"+24V": 24.0},
            },
        )
        self.assertEqual(resp.status_code, 200, msg=resp.text)
        data = resp.json()
        self.assertEqual(data["feasibility_verdict"], "BLOCKED")
        self.assertIn("synthesis", data)
        self.assertTrue(data["synthesis"]["converged"])
        self.assertIn("+24V", data["synthesis"]["node_voltages"])
        self.assertIn("download_asc_url", data)

        # 3. Download synthesized .asc
        asc_resp = self.client.get(data["download_asc_url"])
        self.assertEqual(asc_resp.status_code, 200)
        self.assertIn("VERSION 4", asc_resp.text)
        self.assertIn("SYMBOL voltage", asc_resp.text)
        self.assertIn("test_kicad_synthesized.asc", asc_resp.headers.get("content-disposition", ""))

        # 4. Download generated .xlsx
        xlsx_resp = self.client.get(data["download_url"])
        self.assertEqual(xlsx_resp.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(xlsx_resp.content), "r") as zf:
            self.assertIn("xl/workbook.xml", zf.namelist())

        # 5. Re-run with tweaked rail override via report_id
        tweak_resp = self.client.post(
            "/api/synthesize-and-run",
            json={
                "report_id": data["report_id"],
                "ambient_temp": 30.0,
                "rail_overrides": {"+24V": 8.0},
            },
        )
        self.assertEqual(tweak_resp.status_code, 200, msg=tweak_resp.text)
        tweak_data = tweak_resp.json()
        self.assertAlmostEqual(tweak_data["synthesis"]["node_voltages"]["+24V"], 8.0, places=1)


if __name__ == "__main__":
    unittest.main()
