"""End-to-end tests for cli.py and web/server.py on test_ltspice.asc and test_kicad.kicad_sch."""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile

from fastapi.testclient import TestClient

import cli
from web.server import app


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = PROJECT_ROOT / "samples"
MAIN_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _parse_xlsx_sheets(xlsx_bytes: bytes) -> dict[str, ET.Element]:
    """Parse all worksheets in an .xlsx archive keyed by visible sheet name."""
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rel_map = {
            rel.attrib["Id"]: rel.attrib["Target"]
            for rel in rels_root
        }
        sheets: dict[str, ET.Element] = {}
        for sheet_el in wb_root.findall(".//m:sheet", MAIN_NS):
            name = sheet_el.attrib["name"]
            r_id = sheet_el.attrib[
                "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
            ]
            target = rel_map[r_id].lstrip("/")
            if not target.startswith("xl/"):
                target = f"xl/{target}"
            sheets[name] = ET.fromstring(zf.read(target))
        return sheets


def _extract_formulas_and_cf(ws_root: ET.Element) -> tuple[list[str], list[ET.Element]]:
    formulas = [
        f_el.text or ""
        for f_el in ws_root.findall(".//m:f", MAIN_NS)
        if f_el.text
    ]
    cf_nodes = ws_root.findall(".//m:conditionalFormatting", MAIN_NS)
    return formulas, cf_nodes


def _extract_strings(xlsx_bytes: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        parts = []
        for name in zf.namelist():
            if name.endswith(".xml"):
                parts.append(zf.read(name).decode("utf-8", errors="replace"))
        return "\n".join(parts)


class TestSamplesCliAndWebE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)

    def _assert_xlsx_integrity(
        self,
        xlsx_bytes: bytes,
        expected_verdict: str,
        expected_parts: list[str],
        ambient_temp: float,
    ) -> None:
        sheets = _parse_xlsx_sheets(xlsx_bytes)
        self.assertEqual(
            list(sheets.keys()),
            [
                "Executive Summary",
                "Thermal Analysis",
                "Fabrication Feasibility",
                "BOM & Component Map",
                "Tooling & Assumptions",
            ],
        )

        # Verify Thermal Analysis formulas and conditional formatting
        thermal_ws = sheets["Thermal Analysis"]
        formulas, cf_nodes = _extract_formulas_and_cf(thermal_ws)
        self.assertTrue(any(f.startswith("IF(G2>0,F2/G2,0)") for f in formulas), formulas)
        self.assertTrue(any(f.startswith("F2*I2") for f in formulas), formulas)
        self.assertTrue(any(f.startswith(f"{ambient_temp:g}+J2") or f.startswith(f"{ambient_temp}+J2") for f in formulas), formulas)
        self.assertTrue(any(f.startswith("L2-K2") for f in formulas), formulas)
        self.assertTrue(any(f.startswith("SUM(F2:F") for f in formulas), formulas)
        self.assertTrue(any(f.startswith("MAX(J2:J") for f in formulas), formulas)
        self.assertTrue(any(f.startswith("MAX(K2:K") for f in formulas), formulas)
        self.assertTrue(any(f.startswith("MIN(M2:M") for f in formulas), formulas)

        # Verify 3-color scale conditional formatting on temperature column K
        self.assertGreaterEqual(len(cf_nodes), 1)
        sqref = cf_nodes[0].attrib.get("sqref", "")
        self.assertIn("K2:K", sqref)

        # Verify BOM formulas
        bom_formulas, _ = _extract_formulas_and_cf(sheets["BOM & Component Map"])
        self.assertTrue(any(f.startswith("SUM(B2:B") for f in bom_formulas))
        self.assertTrue(any(f.startswith("SUM(L2:L") for f in bom_formulas))

        # Verify verdict, chart, and expected components exist in workbook XML
        xml_blob = _extract_strings(xlsx_bytes)
        self.assertIn(expected_verdict, xml_blob)
        for part in expected_parts:
            self.assertIn(part, xml_blob)
        with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
            self.assertTrue(any("charts/chart" in n for n in zf.namelist()))

    def test_cli_execution_on_test_ltspice_and_test_kicad(self) -> None:
        cases = [
            ("test_ltspice.asc", "REVIEW_REQUIRED", ["L1", "MBRS340", "1210"], 25.0),
            ("test_kicad.kicad_sch", "BLOCKED", ["AMS1117-5.0", "1R0_SENSE", "220R_BLEED"], 30.0),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.json"

            for fname, expected_verdict, expected_parts, tamb in cases:
                out_xlsx = root / f"{Path(fname).stem}_cli.xlsx"
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(PROJECT_ROOT / "cli.py"),
                        "analyze",
                        str(SAMPLES_DIR / fname),
                        "-o",
                        str(out_xlsx),
                        "--ambient",
                        str(tamb),
                        "--config",
                        str(cfg_path),
                        "--json-summary",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    cwd=str(PROJECT_ROOT),
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["feasibility_verdict"], expected_verdict)
                self.assertTrue(out_xlsx.is_file())

                if fname == "test_kicad.kicad_sch":
                    by_ref = {r["reference"]: r for r in payload["thermal_table"]}
                    self.assertEqual(by_ref["U1"]["status"], "FAIL")
                    self.assertEqual(by_ref["R1"]["status"], "FAIL")
                    self.assertEqual(by_ref["R2"]["status"], "WARN")
                    self.assertEqual(by_ref["D1"]["status"], "PASS")
                else:
                    by_ref = {r["reference"]: r for r in payload["thermal_table"]}
                    self.assertEqual(by_ref["L1"]["status"], "PASS")
                    self.assertEqual(by_ref["D1"]["status"], "PASS")

                self._assert_xlsx_integrity(
                    out_xlsx.read_bytes(),
                    expected_verdict=expected_verdict,
                    expected_parts=expected_parts,
                    ambient_temp=tamb,
                )

    def test_web_api_upload_sample_and_modified_export_on_test_files(self) -> None:
        cases = [
            ("test_ltspice.asc", "REVIEW_REQUIRED", ["L1", "MBRS340"], 25.0),
            ("test_kicad.kicad_sch", "BLOCKED", ["AMS1117-5.0", "1R0_SENSE"], 25.0),
        ]
        for fname, expected_verdict, expected_parts, tamb in cases:
            # 1. Sample analysis route
            s_resp = self.client.post(
                "/api/analyze-sample",
                json={"sample_name": fname, "ambient_temp": tamb},
            )
            self.assertEqual(s_resp.status_code, 200, msg=s_resp.text)
            s_data = s_resp.json()
            self.assertEqual(s_data["feasibility_verdict"], expected_verdict)

            dl_sample = self.client.get(s_data["download_url"])
            self.assertEqual(dl_sample.status_code, 200)
            self._assert_xlsx_integrity(
                dl_sample.content,
                expected_verdict=expected_verdict,
                expected_parts=expected_parts,
                ambient_temp=tamb,
            )

            # 2. Multipart upload route
            raw = (SAMPLES_DIR / fname).read_bytes()
            u_resp = self.client.post(
                "/api/analyze",
                files={"file": (fname, raw, "application/octet-stream")},
                data={"ambient_temp": str(tamb)},
            )
            self.assertEqual(u_resp.status_code, 200, msg=u_resp.text)
            u_data = u_resp.json()
            self.assertEqual(u_data["feasibility_verdict"], expected_verdict)

            dl_upload = self.client.get(u_data["download_url"])
            self.assertEqual(dl_upload.status_code, 200)
            self._assert_xlsx_integrity(
                dl_upload.content,
                expected_verdict=expected_verdict,
                expected_parts=expected_parts,
                ambient_temp=tamb,
            )

        # 3. Verify What-If Package Override export on test_kicad.kicad_sch
        k_resp = self.client.post(
            "/api/analyze-sample",
            json={"sample_name": "test_kicad.kicad_sch", "ambient_temp": 25.0},
        )
        k_id = k_resp.json()["report_id"]
        mod_resp = self.client.post(
            "/api/export-modified",
            json={
                "report_id": k_id,
                "package_overrides": {"R1": "2512", "R2": "1206"},
            },
        )
        self.assertEqual(mod_resp.status_code, 200, msg=mod_resp.text)
        self._assert_xlsx_integrity(
            mod_resp.content,
            expected_verdict="BLOCKED",  # U1 AMS1117-5.0 at 4.75W remains BLOCKED
            expected_parts=["2512", "1206", "What-If Override: R1"],
            ambient_temp=25.0,
        )


if __name__ == "__main__":
    unittest.main()
