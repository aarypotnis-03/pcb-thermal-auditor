"""Unit tests for KiCad and LTspice schematic parsers."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from core.models import ComponentCategory, SchematicFormat
from core.parsers import parse_schematic
from core.parsers.common import parse_si_number


FIXTURES = Path(__file__).resolve().parent / "fixtures"


class TestParsers(unittest.TestCase):
    def test_parse_kicad_schematic(self) -> None:
        sch = parse_schematic(FIXTURES / "sample_regulator.kicad_sch")
        self.assertEqual(sch.schematic_format, SchematicFormat.KICAD)
        self.assertEqual(sch.title, "24V to 5V LDO + Sense Stage")
        self.assertEqual(sch.revision, "1.2")
        self.assertIn("+24V", sch.power_rails)
        self.assertAlmostEqual(sch.power_rails["+24V"], 24.0)
        self.assertAlmostEqual(sch.power_rails["+5V"], 5.0)

        by_ref = {c.reference: c for c in sch.components}
        self.assertTrue(by_ref["#PWR01"].is_virtual)
        self.assertEqual(by_ref["U1"].category, ComponentCategory.IC_REGULATOR)
        self.assertEqual(by_ref["U1"].package, "SOT-223")
        self.assertEqual(by_ref["U1"].pins_count, 3)
        self.assertAlmostEqual(by_ref["U1"].operating_current_a or 0.0, 0.25)

        self.assertAlmostEqual(by_ref["R1"].estimated_power_w or 0.0, 0.25)
        self.assertEqual(by_ref["R1"].package, "0603")
        self.assertTrue(by_ref["R3"].dnp)

    def test_parse_kicad_hierarchical_subsheet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_dir = Path(tmp)
            sub_file = root_dir / "power_stage.kicad_sch"
            sub_file.write_text(
                '(kicad_sch (version 20231120)\n'
                '  (symbol (lib_id "Device:R") (at 10 10 0) (in_bom yes) (on_board yes)\n'
                '    (property "Reference" "R99")\n'
                '    (property "Value" "4R7")\n'
                '    (property "Footprint" "Resistor_SMD:R_1206_3216Metric")\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            top_file = root_dir / "top.kicad_sch"
            top_file.write_text(
                '(kicad_sch (version 20231120)\n'
                '  (sheet (at 20 20 0) (size 10 10)\n'
                '    (property "Sheetname" "PowerStage")\n'
                '    (property "Sheetfile" "power_stage.kicad_sch")\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            parsed = parse_schematic(top_file)
            self.assertEqual(parsed.sheet_count, 2)
            refs = [c.reference for c in parsed.components]
            self.assertIn("R99", refs)
            self.assertEqual(parsed.components[0].sheet_path, "/PowerStage")

    def test_parse_ltspice_schematic_and_utf16(self) -> None:
        sch = parse_schematic(FIXTURES / "sample_buck.asc")
        self.assertEqual(sch.schematic_format, SchematicFormat.LTSPICE)
        self.assertIn("+12V", sch.power_rails)
        self.assertIn("+3V3", sch.power_rails)
        self.assertIn(".tran 5m", sch.spice_directives)

        by_ref = {c.reference: c for c in sch.components}
        self.assertTrue(by_ref["V1"].is_virtual)
        self.assertEqual(by_ref["L1"].category, ComponentCategory.INDUCTOR)
        self.assertAlmostEqual(by_ref["L1"].rated_power_w or 0.0, 1.5)
        self.assertEqual(by_ref["R1"].package, "0805")
        self.assertEqual(by_ref["D1"].package, "SMC (DO-214AB)")

        # Verify UTF-16LE LTspice file decoding works
        with tempfile.TemporaryDirectory() as tmp:
            u16 = Path(tmp) / "utf16_test.asc"
            content = "VERSION 4\nSYMBOL res 0 0 R0\nSYMATTR InstName R10\nSYMATTR Value 10µ\n"
            u16.write_bytes(content.encode("utf-16"))
            parsed_u16 = parse_schematic(u16)
            self.assertEqual(parsed_u16.components[0].reference, "R10")

    def test_si_unit_scaling(self) -> None:
        self.assertAlmostEqual(parse_si_number("250mW", unit_hint="W") or 0.0, 0.25)
        self.assertAlmostEqual(parse_si_number("10m") or 0.0, 0.01)
        self.assertAlmostEqual(parse_si_number("500uA", unit_hint="A") or 0.0, 5e-4)
        self.assertAlmostEqual(parse_si_number("4.7kOhm", unit_hint="ohm") or 0.0, 4700.0)
        self.assertAlmostEqual(parse_si_number("10Meg", unit_hint="ohm") or 0.0, 1e7)
        self.assertAlmostEqual(parse_si_number("0m5", unit_hint="ohm") or 0.0, 5e-4)
        self.assertAlmostEqual(parse_si_number("0R1", unit_hint="ohm") or 0.0, 0.1)
        self.assertAlmostEqual(parse_si_number("12V 250mW", unit_hint="W") or 0.0, 0.25)
        self.assertAlmostEqual(parse_si_number("100nF/50V") or 0.0, 1e-7)


if __name__ == "__main__":
    unittest.main()
