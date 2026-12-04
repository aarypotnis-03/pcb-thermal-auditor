"""End-to-end tests for multi-format project ingestion, PCB pairing, custom .lib models, and /api/upload-analyze."""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

from fastapi.testclient import TestClient

from web.server import app


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = PROJECT_ROOT / "samples"


class TestProjectUploadAndPcbE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)

    def test_upload_analyze_user_custom_board_zip_e2e(self) -> None:
        zip_path = SAMPLES_DIR / "user_custom_board.zip"
        self.assertTrue(zip_path.is_file(), "samples/user_custom_board.zip must exist")

        # 1. Upload .zip archive to POST /api/upload-analyze
        resp = self.client.post(
            "/api/upload-analyze",
            files=[("files", ("user_custom_board.zip", zip_path.read_bytes(), "application/zip"))],
            data={"ambient_temp": "25.0"},
        )
        self.assertEqual(resp.status_code, 200, msg=resp.text)
        data = resp.json()

        self.assertEqual(data["input_filename"], "custom_power_board.kicad_sch")
        self.assertTrue(data["has_pcb_layout"])
        self.assertEqual(data["feasibility_verdict"], "BLOCKED")
        self.assertIn("custom_power_board.kicad_pcb", data["uploaded_files"])
        self.assertIn("custom_models.lib", data["uploaded_files"])

        # Verify custom .lib definitions were injected into synthesized netlist
        netlist = data["logs"]["netlist"]
        self.assertIn(".subckt MY_CUSTOM_LDO", netlist)
        self.assertIn(".model CUSTOM_SCHOTTKY", netlist)

        # Verify PCB layout coordinates & copper pour reduction on U1
        pcb = data["pcb_layout"]
        self.assertIsNotNone(pcb)
        self.assertAlmostEqual(pcb["board_outline"]["width_mm"], 80.0, places=1)
        self.assertAlmostEqual(pcb["board_outline"]["height_mm"], 50.0, places=1)
        pcb_by_ref = {c["reference"]: c for c in pcb["components"]}
        self.assertAlmostEqual(pcb_by_ref["U1"]["x_mm"], 34.0, places=1)
        self.assertAlmostEqual(pcb_by_ref["U1"]["y_mm"], 22.0, places=1)
        self.assertGreater(pcb_by_ref["U1"]["copper_pour_area_mm2"], 100.0)

        by_ref = {r["reference"]: r for r in data["thermal_table"]}
        # SOT-223 base Rth_JA is 68 C/W; 200mm2 copper pour reduces it below 68
        self.assertLess(by_ref["U1"]["rth_ja_c_per_w"], 68.0)
        self.assertEqual(by_ref["U1"]["status"], "FAIL")
        self.assertEqual(by_ref["R1"]["status"], "FAIL")
        self.assertEqual(by_ref["R2"]["status"], "PASS")

        # Verify unrecognized IC U2 (MY_TELEMETRY_MCU) is flagged cleanly
        unrec_refs = [u["reference"] for u in data.get("unrecognized_ics", [])]
        self.assertIn("U2", unrec_refs)

        # 2. Verify GET /api/recent-uploads lists the uploaded session
        recent = self.client.get("/api/recent-uploads")
        self.assertEqual(recent.status_code, 200)
        sessions = [u["session_id"] for u in recent.json()["uploads"]]
        self.assertIn(data["session_id"], sessions)

        # 3. Verify .xlsx and .asc downloads for the uploaded board
        xlsx_resp = self.client.get(data["download_url"])
        self.assertEqual(xlsx_resp.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(xlsx_resp.content), "r") as zf:
            self.assertIn("xl/workbook.xml", zf.namelist())

        asc_resp = self.client.get(data["download_asc_url"])
        self.assertEqual(asc_resp.status_code, 200)
        self.assertIn("VERSION 4", asc_resp.text)
        self.assertIn("MY_CUSTOM_LDO", asc_resp.text)

        # 4. Re-run using session_id with component_overrides (U2=0.9W) and rail_overrides (+12V=5.0V)
        rerun_resp = self.client.post(
            "/api/upload-analyze",
            data={
                "session_id": data["session_id"],
                "ambient_temp": "25.0",
                "rail_overrides": json.dumps({"+12V": 5.0}),
                "component_overrides": json.dumps({"U2": 0.9}),
            },
        )
        self.assertEqual(rerun_resp.status_code, 200, msg=rerun_resp.text)
        rerun_data = rerun_resp.json()
        rerun_by_ref = {r["reference"]: r for r in rerun_data["thermal_table"]}
        self.assertAlmostEqual(rerun_by_ref["U2"]["power_w"], 0.9, places=3)
        self.assertEqual(rerun_by_ref["U2"]["power_source"], "user_override")
        self.assertLess(rerun_by_ref["U1"]["power_w"], by_ref["U1"]["power_w"])

    def test_standalone_kicad_pcb_and_multifile_upload(self) -> None:
        zip_path = SAMPLES_DIR / "user_custom_board.zip"
        with zipfile.ZipFile(zip_path, "r") as zf:
            pcb_bytes = zf.read("custom_power_board.kicad_pcb")
            sch_bytes = zf.read("custom_power_board.kicad_sch")
            lib_bytes = zf.read("custom_models.lib")

        # 1. Standalone .kicad_pcb upload
        pcb_only = self.client.post(
            "/api/upload-analyze",
            files=[("files", ("standalone_board.kicad_pcb", pcb_bytes, "application/octet-stream"))],
            data={"ambient_temp": "25.0"},
        )
        self.assertEqual(pcb_only.status_code, 200, msg=pcb_only.text)
        pcb_data = pcb_only.json()
        self.assertEqual(pcb_data["schematic"]["format"], "kicad_pcb")
        self.assertTrue(pcb_data["has_pcb_layout"])
        self.assertIsNone(pcb_data["download_asc_url"])
        notes_blob = " ".join(pcb_data["schematic"]["parser_notes"])
        self.assertIn("requires the companion .kicad_sch or SPICE netlist", notes_blob)

        # 2. Multi-file upload (.kicad_sch + .lib uploaded together)
        multi = self.client.post(
            "/api/upload-analyze",
            files=[
                ("files", ("custom_power_board.kicad_sch", sch_bytes, "application/octet-stream")),
                ("files", ("custom_models.lib", lib_bytes, "text/plain")),
            ],
            data={"ambient_temp": "25.0"},
        )
        self.assertEqual(multi.status_code, 200, msg=multi.text)
        self.assertIn(".subckt MY_CUSTOM_LDO", multi.json()["logs"]["netlist"])

    def test_cli_input_zip_archive(self) -> None:
        zip_path = SAMPLES_DIR / "user_custom_board.zip"
        with tempfile.TemporaryDirectory() as tmp:
            out_xlsx = Path(tmp) / "custom_board_cli.xlsx"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(PROJECT_ROOT / "cli.py"),
                    "--input",
                    str(zip_path),
                    "-o",
                    str(out_xlsx),
                    "--json-summary",
                ],
                capture_output=True,
                text=True,
                check=False,
                cwd=str(PROJECT_ROOT),
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["feasibility_verdict"], "BLOCKED")
            self.assertTrue(out_xlsx.is_file())
            self.assertIsNotNone(payload["pcb_layout"])


if __name__ == "__main__":
    unittest.main()
