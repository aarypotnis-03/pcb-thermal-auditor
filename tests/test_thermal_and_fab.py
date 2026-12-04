"""Unit tests for thermal_analyzer and fab_checker."""

from __future__ import annotations

from pathlib import Path
import unittest

from core.fab_checker import build_bom_lines, check_fabrication_feasibility
from core.models import AuditSettings, FabReadiness, Severity
from core.parsers import parse_schematic
from core.thermal_analyzer import analyze_thermal


FIXTURES = Path(__file__).resolve().parent / "fixtures"


class TestThermalAndFab(unittest.TestCase):
    def test_kicad_regulator_flags_thermal_stress_and_bom(self) -> None:
        sch = parse_schematic(FIXTURES / "sample_regulator.kicad_sch")
        settings = AuditSettings(ambient_temp_c=25.0, copper_oz=1.0)
        results, summary = analyze_thermal(sch, settings=settings)

        # DNP R3 and virtual #PWR symbols must not appear in thermal BOM results
        refs = [r.reference for r in results]
        self.assertNotIn("R3", refs)
        self.assertNotIn("#PWR01", refs)
        self.assertEqual(summary.active_bom_components, 4)

        by_ref = {r.reference: r for r in results}
        # U1: AMS1117-5.0 dropping 24V -> 5V at 0.25A => 4.75W in SOT-223 => guaranteed FAIL
        self.assertEqual(by_ref["U1"].status, Severity.FAIL)
        self.assertGreater(by_ref["U1"].estimated_temp_c, 150.0)
        # R1: 0.25W explicit on 0603 (rated 0.10W) => FAIL
        self.assertEqual(by_ref["R1"].status, Severity.FAIL)

        # 2oz copper + 4 layers reduces Rth_JA compared to 1oz 2-layer
        res_2oz, _ = analyze_thermal(
            sch, settings=AuditSettings(ambient_temp_c=25.0, copper_oz=2.0, board_layers=4)
        )
        rth_1oz = by_ref["U1"].rth_ja_c_per_w
        rth_2oz = {r.reference: r.rth_ja_c_per_w for r in res_2oz}["U1"]
        self.assertLess(rth_2oz, rth_1oz)

        fab = check_fabrication_feasibility(sch, summary, settings=settings)
        self.assertEqual(fab.readiness, FabReadiness.BLOCKED)
        self.assertEqual(fab.unassigned_footprint_count, 0)
        self.assertGreaterEqual(fab.thermal_pad_count, 1)  # SOT-223

        bom = build_bom_lines(sch, results)
        self.assertEqual(len(bom), 5)  # 4 active + 1 DNP

    def test_ltspice_buck_missing_footprints_review_required(self) -> None:
        sch = parse_schematic(FIXTURES / "sample_buck.asc")
        results, summary = analyze_thermal(sch)
        fab = check_fabrication_feasibility(sch, summary)
        # LTspice schematic has no PCB Footprint strings -> REVIEW_REQUIRED
        self.assertEqual(fab.readiness, FabReadiness.REVIEW_REQUIRED)
        self.assertEqual(fab.unassigned_footprint_count, 4)
        self.assertEqual(summary.fail_count, 0)


if __name__ == "__main__":
    unittest.main()
