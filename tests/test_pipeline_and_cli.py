"""Integration tests for core.pipeline, Excel output, and cli.py."""

from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
import xml.etree.ElementTree as ET
import zipfile

import cli
from core import analyze_schematic
from core.pipeline import run_audit_and_export


FIXTURES = Path(__file__).resolve().parent / "fixtures"


class TestPipelineAndCli(unittest.TestCase):
    def _inspect_xlsx(self, xlsx_path: Path) -> tuple[list[str], str]:
        self.assertTrue(xlsx_path.is_file())
        with zipfile.ZipFile(xlsx_path, "r") as zf:
            names = zf.namelist()
            wb_xml = zf.read("xl/workbook.xml")
            root = ET.fromstring(wb_xml)
            ns = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            sheet_names = [s.attrib["name"] for s in root.findall(".//main:sheet", ns)]
            all_xml = "\n".join(
                zf.read(n).decode("utf-8", errors="replace")
                for n in names
                if n.endswith(".xml")
            )
            return sheet_names, all_xml

    def test_end_to_end_kicad_and_ltspice_anywhere_on_filesystem(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            external_dir = Path(tmp) / "external_projects" / "board_a"
            external_dir.mkdir(parents=True)
            cfg_path = Path(tmp) / "config.json"

            ext_kicad = external_dir / "design.kicad_sch"
            shutil.copy2(FIXTURES / "sample_regulator.kicad_sch", ext_kicad)
            out_xlsx = external_dir / "custom_report.xlsx"

            report, written = run_audit_and_export(
                schematic_path=ext_kicad,
                output_path=out_xlsx,
                config_path=cfg_path,
            )
            self.assertEqual(written, out_xlsx.resolve())
            self.assertTrue(cfg_path.is_file())

            sheet_names, xml_blob = self._inspect_xlsx(written)
            self.assertEqual(
                sheet_names,
                [
                    "Executive Summary",
                    "Thermal Analysis",
                    "Fabrication Feasibility",
                    "BOM & Component Map",
                    "Tooling & Assumptions",
                ],
            )
            self.assertIn("AMS1117-5.0", xml_blob)
            self.assertIn("SUM(F2:F", xml_blob)
            self.assertIn("chart", xml_blob.lower())

            # Test LTspice .asc with default output path next to schematic
            ext_asc = external_dir / "buck.asc"
            shutil.copy2(FIXTURES / "sample_buck.asc", ext_asc)
            report2, written2 = run_audit_and_export(
                schematic_path=ext_asc,
                config_path=cfg_path,
            )
            self.assertEqual(written2, (external_dir / "buck_thermal_fab_report.xlsx").resolve())
            sheet_names2, xml_blob2 = self._inspect_xlsx(written2)
            self.assertEqual(len(sheet_names2), 5)
            self.assertIn("MBRS340", xml_blob2)
            self.assertEqual(report2.schematic.title, "buck")

    def test_cli_discover_and_analyze_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.json"
            out_xlsx = root / "cli_out.xlsx"

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["discover", "--config", str(cfg_path), "--json"])
            self.assertEqual(rc, 0)
            disc = json.loads(buf.getvalue())
            self.assertIn("tools", disc)
            self.assertTrue(cfg_path.is_file())

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(
                    [
                        "analyze",
                        str(FIXTURES / "sample_regulator.kicad_sch"),
                        "-o",
                        str(out_xlsx),
                        "--config",
                        str(cfg_path),
                        "--ambient",
                        "35",
                        "--copper-oz",
                        "2",
                        "--json-summary",
                    ]
                )
            self.assertEqual(rc2, 0)
            summary = json.loads(buf2.getvalue())
            self.assertEqual(summary["schematic"]["format"], "kicad_sch")
            self.assertEqual(summary["feasibility_verdict"], "BLOCKED")
            self.assertTrue(out_xlsx.is_file())

            # Shorthand invocation without 'analyze' subcommand
            shorthand_out = root / "shorthand.xlsx"
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = cli.main(
                    [
                        str(FIXTURES / "sample_buck.asc"),
                        "-o",
                        str(shorthand_out),
                        "--config",
                        str(cfg_path),
                    ]
                )
            self.assertEqual(rc3, 0)
            self.assertTrue(shorthand_out.is_file())

            # --input flag invocation without 'analyze' subcommand
            input_flag_out = root / "input_flag.xlsx"
            buf4 = io.StringIO()
            with redirect_stdout(buf4):
                rc4 = cli.main(
                    [
                        "--input",
                        str(FIXTURES / "sample_buck.asc"),
                        "--ambient",
                        "25",
                        "--output",
                        str(input_flag_out),
                        "--config",
                        str(cfg_path),
                    ]
                )
            self.assertEqual(rc4, 0)
            self.assertTrue(input_flag_out.is_file())

    def test_analyze_schematic_single_entry_json_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ext_sch = root / "sample_buck.asc"
            shutil.copy2(FIXTURES / "sample_buck.asc", ext_sch)
            cfg_path = root / "config.json"

            # Call with exact positional/keyword signature:
            # analyze_schematic(input_path, ambient_temp=..., output_xlsx=None)
            res = analyze_schematic(
                ext_sch,
                ambient_temp=40.0,
                output_xlsx=None,
                config_path=cfg_path,
            )

            # Must be 100% JSON-serializable with standard json.dumps
            serialized = json.dumps(res)
            decoded = json.loads(serialized)

            self.assertEqual(decoded["schema_version"], 1)
            self.assertEqual(decoded["feasibility_verdict"], "REVIEW_REQUIRED")
            self.assertIsInstance(decoded["feasibility_score"], int)
            self.assertEqual(decoded["settings"]["ambient_temp_c"], 40.0)
            self.assertTrue(Path(decoded["output_xlsx"]).is_file())

            # Summary metrics
            summary = decoded["summary"]
            self.assertEqual(summary["active_bom_components"], 4)
            self.assertIn("total_dissipated_power_w", summary)
            self.assertIn("max_estimated_temp_c", summary)

            # Per-component thermal table
            table = decoded["thermal_table"]
            self.assertEqual(len(table), 4)
            for row in table:
                self.assertIn("reference", row)
                self.assertIn("power_w", row)
                self.assertIn("delta_t_c", row)
                self.assertIn("estimated_temp_c", row)
                self.assertIn("status", row)
                self.assertGreaterEqual(row["estimated_temp_c"], 40.0)

            self.assertIsInstance(decoded["fab_checks"], list)
            self.assertIsInstance(decoded["bom"], list)


if __name__ == "__main__":
    unittest.main()
