"""API route tests for web/server.py against sample schematics."""

from __future__ import annotations

import io
from pathlib import Path
import unittest
import zipfile

from fastapi.testclient import TestClient

from web.server import app


SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"


class TestWebApi(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)

    def test_index_and_static_assets(self) -> None:
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("pcb-thermal-auditor", resp.text)
        self.assertIn("/static/app.js", resp.text)
        self.assertIn("workbench-grid", resp.text)
        self.assertIn("pipeline-tree", resp.text)
        self.assertIn("schematic-svg", resp.text)
        self.assertIn("inspector-pane", resp.text)

        css = self.client.get("/static/styles.css")
        self.assertEqual(css.status_code, 200)
        self.assertIn("#0d1117", css.text)
        self.assertIn("#161a20", css.text)
        self.assertIn("#1e242d", css.text)
        self.assertIn("#262e3a", css.text)
        self.assertNotIn("position: fixed", css.text)

        js = self.client.get("/static/app.js")
        self.assertEqual(js.status_code, 200)
        self.assertIn("/api/analyze-sample", js.text)

    def test_status_and_samples_routes(self) -> None:
        status_resp = self.client.get("/api/status")
        self.assertEqual(status_resp.status_code, 200)
        status_data = status_resp.json()
        self.assertEqual(status_data["status"], "ok")
        for tool_key in ("kicad_cli", "ltspice", "ngspice"):
            self.assertIn(tool_key, status_data["tools"])
            self.assertIn("available", status_data["tools"][tool_key])

        samples_resp = self.client.get("/api/samples")
        self.assertEqual(samples_resp.status_code, 200)
        names = [s["name"] for s in samples_resp.json()["samples"]]
        self.assertIn("buck_converter_3v3.asc", names)
        self.assertIn("ldo_24v_to_5v_stress.kicad_sch", names)
        self.assertIn("led_driver_mixed.kicad_sch", names)

    def test_analyze_sample_and_download_all_samples(self) -> None:
        expected = {
            "buck_converter_3v3.asc": "REVIEW_REQUIRED",
            "ldo_24v_to_5v_stress.kicad_sch": "BLOCKED",
            "led_driver_mixed.kicad_sch": "REVIEW_REQUIRED",
        }
        for sample_name, verdict in expected.items():
            resp = self.client.post(
                "/api/analyze-sample",
                json={"sample_name": sample_name, "ambient_temp": 50.0},
            )
            self.assertEqual(resp.status_code, 200, msg=f"{sample_name}: {resp.text}")
            payload = resp.json()
            self.assertEqual(payload["feasibility_verdict"], verdict)
            self.assertEqual(payload["settings"]["ambient_temp_c"], 50.0)
            self.assertEqual(payload["input_filename"], sample_name)
            self.assertTrue(payload["report_id"])
            self.assertTrue(payload["thermal_table"])

            dl = self.client.get(payload["download_url"])
            self.assertEqual(dl.status_code, 200)
            disp = dl.headers.get("content-disposition", "")
            self.assertIn(f"{Path(sample_name).stem}_thermal_fab_report.xlsx", disp)
            with zipfile.ZipFile(io.BytesIO(dl.content), "r") as zf:
                self.assertIn("xl/workbook.xml", zf.namelist())

    def test_upload_analyze_kicad_and_asc(self) -> None:
        for sample_name in ("ldo_24v_to_5v_stress.kicad_sch", "buck_converter_3v3.asc"):
            raw = (SAMPLES_DIR / sample_name).read_bytes()
            resp = self.client.post(
                "/api/analyze",
                files={"file": (sample_name, raw, "application/octet-stream")},
                data={"ambient_temp": "85.0"},
            )
            self.assertEqual(resp.status_code, 200, msg=resp.text)
            payload = resp.json()
            self.assertEqual(payload["settings"]["ambient_temp_c"], 85.0)
            self.assertEqual(payload["input_filename"], sample_name)
            dl = self.client.get(payload["download_url"])
            self.assertEqual(dl.status_code, 200)

        bad = self.client.post(
            "/api/analyze",
            files={"file": ("notes.txt", b"hello", "text/plain")},
            data={"ambient_temp": "25.0"},
        )
        self.assertEqual(bad.status_code, 400)

    def test_ratings_and_export_modified_workflow(self) -> None:
        ratings_resp = self.client.get("/api/ratings")
        self.assertEqual(ratings_resp.status_code, 200)
        pkgs = ratings_resp.json()["packages"]
        self.assertIn("0603", pkgs)
        self.assertIn("2512", pkgs)
        self.assertIn("TO-252 (DPAK)", pkgs)
        self.assertIn("TO-220", pkgs)

        # Analyze ldo_24v_to_5v_stress.kicad_sch (initially BLOCKED: R1 0603 FAIL, U1 SOT-223 FAIL)
        init_resp = self.client.post(
            "/api/analyze-sample",
            json={"sample_name": "ldo_24v_to_5v_stress.kicad_sch", "ambient_temp": 25.0},
        )
        self.assertEqual(init_resp.status_code, 200)
        init_data = init_resp.json()
        self.assertEqual(init_data["feasibility_verdict"], "BLOCKED")
        report_id = init_data["report_id"]

        # Upgrade R1 0603 -> 2512 (1.0W max, 55 C/W) and export modified .xlsx
        mod_resp = self.client.post(
            "/api/export-modified",
            json={
                "report_id": report_id,
                "package_overrides": {"R1": "2512", "R2": "1206"},
            },
        )
        self.assertEqual(mod_resp.status_code, 200, msg=mod_resp.text)
        disp = mod_resp.headers.get("content-disposition", "")
        self.assertIn("ldo_24v_to_5v_stress_modified_thermal_fab_report.xlsx", disp)
        with zipfile.ZipFile(io.BytesIO(mod_resp.content), "r") as zf:
            xml_blob = "\n".join(
                zf.read(n).decode("utf-8", errors="replace")
                for n in zf.namelist()
                if n.endswith(".xml")
            )
            self.assertIn("2512", xml_blob)
            self.assertIn("What-If Override: R1", xml_blob)

        # On led_driver_mixed.kicad_sch (initially REVIEW_REQUIRED due to U1 SOIC-8 WARN),
        # upgrading U1 SOIC-8 -> TO-252 (DPAK) should resolve the warning to READY!
        led_resp = self.client.post(
            "/api/analyze-sample",
            json={"sample_name": "led_driver_mixed.kicad_sch", "ambient_temp": 25.0},
        )
        self.assertEqual(led_resp.status_code, 200)
        self.assertEqual(led_resp.json()["feasibility_verdict"], "REVIEW_REQUIRED")
        led_mod = self.client.post(
            "/api/export-modified",
            json={
                "report_id": led_resp.json()["report_id"],
                "package_overrides": {"U1": "TO-252 (DPAK)"},
            },
        )
        self.assertEqual(led_mod.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(led_mod.content), "r") as zf:
            xml_blob = "\n".join(
                zf.read(n).decode("utf-8", errors="replace")
                for n in zf.namelist()
                if n.endswith(".xml")
            )
            self.assertIn("TO-252 (DPAK)", xml_blob)
            self.assertIn("READY", xml_blob)

        # Verify /api/whatif live re-analysis endpoint updates ambient_temp & overrides
        whatif_resp = self.client.post(
            "/api/whatif",
            json={
                "report_id": led_resp.json()["report_id"],
                "ambient_temp": 50.0,
                "package_overrides": {"U1": "TO-252 (DPAK)"},
            },
        )
        self.assertEqual(whatif_resp.status_code, 200, msg=whatif_resp.text)
        whatif_data = whatif_resp.json()
        self.assertEqual(whatif_data["settings"]["ambient_temp_c"], 50.0)
        self.assertEqual(whatif_data["feasibility_verdict"], "READY")


if __name__ == "__main__":
    unittest.main()
