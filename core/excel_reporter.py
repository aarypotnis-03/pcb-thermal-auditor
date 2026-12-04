"""Excel (.xlsx) report generator using XlsxWriter."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import xlsxwriter

from core.models import AuditReport, FabReadiness, Severity


def _build_formats(wb: xlsxwriter.Workbook) -> Dict[str, Any]:
    base_font = "Calibri"
    return {
        "title": wb.add_format(
            {
                "bold": True,
                "font_size": 16,
                "font_name": base_font,
                "font_color": "#FFFFFF",
                "bg_color": "#1B365D",
                "align": "left",
                "valign": "vcenter",
                "indent": 1,
            }
        ),
        "subtitle": wb.add_format(
            {
                "italic": True,
                "font_size": 10,
                "font_name": base_font,
                "font_color": "#D9E1F2",
                "bg_color": "#1B365D",
                "align": "left",
                "valign": "vcenter",
                "indent": 1,
            }
        ),
        "section": wb.add_format(
            {
                "bold": True,
                "font_size": 11,
                "font_name": base_font,
                "font_color": "#1B365D",
                "bg_color": "#E9EDF4",
                "bottom": 2,
                "bottom_color": "#1B365D",
                "align": "left",
                "valign": "vcenter",
            }
        ),
        "header": wb.add_format(
            {
                "bold": True,
                "font_size": 10,
                "font_name": base_font,
                "font_color": "#FFFFFF",
                "bg_color": "#2F5597",
                "border": 1,
                "border_color": "#D9D9D9",
                "align": "center",
                "valign": "vcenter",
                "text_wrap": True,
            }
        ),
        "label": wb.add_format(
            {
                "bold": True,
                "font_size": 10,
                "font_name": base_font,
                "font_color": "#333333",
                "bg_color": "#F5F7FA",
                "border": 1,
                "border_color": "#D9D9D9",
                "valign": "vcenter",
            }
        ),
        "cell": wb.add_format(
            {
                "font_size": 10,
                "font_name": base_font,
                "border": 1,
                "border_color": "#E0E0E0",
                "valign": "vcenter",
            }
        ),
        "cell_wrap": wb.add_format(
            {
                "font_size": 10,
                "font_name": base_font,
                "border": 1,
                "border_color": "#E0E0E0",
                "valign": "vcenter",
                "text_wrap": True,
            }
        ),
        "cell_center": wb.add_format(
            {
                "font_size": 10,
                "font_name": base_font,
                "border": 1,
                "border_color": "#E0E0E0",
                "align": "center",
                "valign": "vcenter",
            }
        ),
        "num_2": wb.add_format(
            {
                "font_size": 10,
                "font_name": base_font,
                "border": 1,
                "border_color": "#E0E0E0",
                "num_format": "0.00",
                "valign": "vcenter",
            }
        ),
        "num_4": wb.add_format(
            {
                "font_size": 10,
                "font_name": base_font,
                "border": 1,
                "border_color": "#E0E0E0",
                "num_format": "0.0000",
                "valign": "vcenter",
            }
        ),
        "num_6": wb.add_format(
            {
                "font_size": 10,
                "font_name": base_font,
                "border": 1,
                "border_color": "#E0E0E0",
                "num_format": "0.000000",
                "valign": "vcenter",
            }
        ),
        "power_6": wb.add_format(
            {
                "font_size": 10,
                "font_name": base_font,
                "border": 1,
                "border_color": "#E0E0E0",
                "num_format": '[>=1]0.000" W";0.000000" W"',
                "valign": "vcenter",
            }
        ),
        "cap_3": wb.add_format(
            {
                "font_size": 10,
                "font_name": base_font,
                "border": 1,
                "border_color": "#E0E0E0",
                "num_format": '0.000" µF"',
                "valign": "vcenter",
            }
        ),
        "pct": wb.add_format(
            {
                "font_size": 10,
                "font_name": base_font,
                "border": 1,
                "border_color": "#E0E0E0",
                "num_format": "0.0%",
                "valign": "vcenter",
            }
        ),
        "int": wb.add_format(
            {
                "font_size": 10,
                "font_name": base_font,
                "border": 1,
                "border_color": "#E0E0E0",
                "num_format": "#,##0",
                "align": "center",
                "valign": "vcenter",
            }
        ),
        "total": wb.add_format(
            {
                "bold": True,
                "font_size": 10,
                "font_name": base_font,
                "bg_color": "#E9EDF4",
                "border": 1,
                "border_color": "#B4C6E7",
                "num_format": "0.000000",
                "valign": "vcenter",
            }
        ),
        "total_text": wb.add_format(
            {
                "bold": True,
                "font_size": 10,
                "font_name": base_font,
                "bg_color": "#E9EDF4",
                "border": 1,
                "border_color": "#B4C6E7",
                "valign": "vcenter",
            }
        ),
        "PASS": wb.add_format(
            {
                "bold": True,
                "font_size": 10,
                "font_name": base_font,
                "font_color": "#1E6B34",
                "bg_color": "#D4EDDA",
                "border": 1,
                "border_color": "#C3E6CB",
                "align": "center",
                "valign": "vcenter",
            }
        ),
        "WARN": wb.add_format(
            {
                "bold": True,
                "font_size": 10,
                "font_name": base_font,
                "font_color": "#856404",
                "bg_color": "#FFF3CD",
                "border": 1,
                "border_color": "#FFEEBA",
                "align": "center",
                "valign": "vcenter",
            }
        ),
        "FAIL": wb.add_format(
            {
                "bold": True,
                "font_size": 10,
                "font_name": base_font,
                "font_color": "#842029",
                "bg_color": "#F8D7DA",
                "border": 1,
                "border_color": "#F5C2C7",
                "align": "center",
                "valign": "vcenter",
            }
        ),
        "INFO": wb.add_format(
            {
                "bold": True,
                "font_size": 10,
                "font_name": base_font,
                "font_color": "#084298",
                "bg_color": "#CFE2FF",
                "border": 1,
                "border_color": "#B6D4FE",
                "align": "center",
                "valign": "vcenter",
            }
        ),
    }


def _status_format(fmt: Dict[str, Any], status: str):
    return fmt.get(status, fmt["cell_center"])


def _verdict_style(fmt: Dict[str, Any], readiness: FabReadiness):
    if readiness == FabReadiness.READY:
        return fmt["PASS"]
    if readiness == FabReadiness.REVIEW_REQUIRED:
        return fmt["WARN"]
    return fmt["FAIL"]


def write_excel_report(report: AuditReport, output_path: Path) -> Path:
    """Render an AuditReport to a formatted multi-sheet .xlsx file."""
    resolved_out = Path(output_path).expanduser().resolve()
    resolved_out.parent.mkdir(parents=True, exist_ok=True)

    wb = xlsxwriter.Workbook(str(resolved_out))
    fmt = _build_formats(wb)

    _write_executive_summary(wb, fmt, report)
    _write_thermal_sheet(wb, fmt, report)
    _write_fab_sheet(wb, fmt, report)
    _write_bom_sheet(wb, fmt, report)
    _write_tooling_sheet(wb, fmt, report)

    wb.close()
    return resolved_out


def _write_executive_summary(
    wb: xlsxwriter.Workbook, fmt: Dict[str, Any], report: AuditReport
) -> None:
    ws = wb.add_worksheet("Executive Summary")
    ws.hide_gridlines(2)
    ws.set_column("A:A", 28)
    ws.set_column("B:B", 42)
    ws.set_column("C:C", 4)
    ws.set_column("D:J", 14)

    ws.set_row(0, 28)
    ws.set_row(1, 20)
    ws.merge_range("A1:J1", "PCB Thermal & Fabrication Feasibility Audit Report", fmt["title"])
    ws.merge_range(
        "A2:J2",
        f"Schematic: {report.schematic.source_path.name}  |  Generated: {report.generated_at}",
        fmt["subtitle"],
    )

    # Metadata block
    ws.merge_range("A4:B4", "Schematic & Audit Parameters", fmt["section"])
    meta_rows = [
        ("Project / Title", report.schematic.title or report.schematic.source_path.stem),
        ("Source File", str(report.schematic.source_path)),
        ("Schematic Format", report.schematic.schematic_format.value),
        ("Revision / Sheets", f"{report.schematic.revision or 'N/A'} ({report.schematic.sheet_count} sheet(s))"),
        ("Ambient Temperature", f"{report.settings.ambient_temp_c:.1f} °C"),
        ("Copper Weight / Layers", f"{report.settings.copper_oz:.1f} oz / {report.settings.board_layers} layers"),
        ("Airflow / Fab Profile", f"{report.settings.airflow_lfm:.0f} LFM / {report.settings.fab_profile}"),
    ]
    for idx, (k, v) in enumerate(meta_rows, start=5):
        ws.write(idx, 0, k, fmt["label"])
        ws.write(idx, 1, v, fmt["cell_wrap"])

    # KPI summary block
    ts = report.thermal_summary
    fs = report.fab_summary
    ws.merge_range("A13:B13", "Key Feasibility Metrics", fmt["section"])
    kpi_rows = [
        ("Fabrication Verdict", fs.readiness.value, _verdict_style(fmt, fs.readiness)),
        ("Feasibility Score", f"{fs.feasibility_score} / 100", fmt["cell_center"]),
        ("Active BOM Components", ts.active_bom_components, fmt["int"]),
        ("Total Dissipated Power (W)", ts.total_dissipated_power_w, fmt["power_6"]),
        ("Peak Est. Temperature (°C)", ts.max_estimated_temp_c, fmt["num_2"]),
        ("Hottest Component", ts.max_temp_component, fmt["cell"]),
        ("Thermal PASS / WARN / FAIL", f"{ts.pass_count} / {ts.warn_count} / {ts.fail_count}", fmt["cell_center"]),
        ("Recommended Copper Weight", f"{fs.recommended_copper_oz:.1f} oz", fmt["cell_center"]),
        ("Estimated Minimum Layers", fs.estimated_min_layers, fmt["int"]),
    ]
    for idx, (k, v, style) in enumerate(kpi_rows, start=14):
        ws.write(idx, 0, k, fmt["label"])
        ws.write(idx, 1, v, style)

    # Recommendations
    ws.merge_range("A25:J25", "Engineering Summary & Recommendations", fmt["section"])
    ws.write(25, 0, "Thermal Mitigation", fmt["label"])
    ws.merge_range("B26:J26", ts.cooling_recommendation, fmt["cell_wrap"])
    ws.set_row(25, 30)

    # Top hotspot chart referencing Thermal Analysis sheet (top 10 rows)
    hotspot_count = min(10, len(report.thermal_results))
    if hotspot_count > 0:
        chart = wb.add_chart({"type": "bar"})
        chart.add_series(
            {
                "name": "Estimated Temp (°C)",
                "categories": ["Thermal Analysis", 1, 0, hotspot_count, 0],
                "values": ["Thermal Analysis", 1, 10, hotspot_count, 10],
                "fill": {"color": "#C55A11"},
            }
        )
        chart.add_series(
            {
                "name": "Max Allowed (°C)",
                "categories": ["Thermal Analysis", 1, 0, hotspot_count, 0],
                "values": ["Thermal Analysis", 1, 11, hotspot_count, 11],
                "fill": {"color": "#2F5597"},
            }
        )
        chart.set_title({"name": f"Top {hotspot_count} Thermal Hotspots vs. Rated Limits"})
        chart.set_x_axis({"name": "Temperature (°C)"})
        chart.set_y_axis({"reverse": True})
        chart.set_size({"width": 640, "height": 380})
        ws.insert_chart("D4", chart)


def _write_thermal_sheet(
    wb: xlsxwriter.Workbook, fmt: Dict[str, Any], report: AuditReport
) -> None:
    ws = wb.add_worksheet("Thermal Analysis")
    headers = [
        "Reference",
        "Value",
        "Category",
        "Package",
        "Power Source",
        "Power (W)",
        "Rated Power (W)",
        "Utilization (%)",
        "Rth_JA (°C/W)",
        "Delta T (°C)",
        "Est. Temp (°C)",
        "Max Allowed (°C)",
        "Margin (°C)",
        "Status",
        "Mitigation / Recommendation",
        "Power (Auto)",
        "Capacitance (µF)",
        "Cap Voltage Margin",
    ]
    widths = [12, 16, 22, 16, 13, 16, 14, 14, 14, 13, 14, 15, 13, 10, 48, 15, 16, 22]
    for col, (h, w) in enumerate(zip(headers, widths)):
        ws.set_column(col, col, w)
        ws.write(0, col, h, fmt["header"])
    ws.set_row(0, 28)
    ws.freeze_panes(1, 1)

    tamb = report.settings.ambient_temp_c
    for row_idx, item in enumerate(report.thermal_results, start=1):
        excel_row = row_idx + 1
        ws.write(row_idx, 0, item.reference, fmt["cell"])
        ws.write(row_idx, 1, item.value, fmt["cell"])
        ws.write(row_idx, 2, item.category, fmt["cell"])
        ws.write(row_idx, 3, item.package, fmt["cell"])
        ws.write(row_idx, 4, item.power_source, fmt["cell_center"])
        ws.write_number(row_idx, 5, item.power_w, fmt["power_6"])
        ws.write_number(row_idx, 6, item.rated_power_w, fmt["num_4"])
        ws.write_formula(
            row_idx,
            7,
            f"=IF(G{excel_row}>0,F{excel_row}/G{excel_row},0)",
            fmt["pct"],
            item.power_utilization_pct / 100.0,
        )
        ws.write_number(row_idx, 8, item.rth_ja_c_per_w, fmt["num_2"])
        ws.write_formula(
            row_idx,
            9,
            f"=F{excel_row}*I{excel_row}",
            fmt["num_2"],
            item.delta_t_c,
        )
        ws.write_formula(
            row_idx,
            10,
            f"={tamb}+J{excel_row}",
            fmt["num_2"],
            item.estimated_temp_c,
        )
        ws.write_number(row_idx, 11, item.max_allowed_temp_c, fmt["num_2"])
        ws.write_formula(
            row_idx,
            12,
            f"=L{excel_row}-K{excel_row}",
            fmt["num_2"],
            item.thermal_margin_c,
        )
        ws.write(row_idx, 13, item.status.value, _status_format(fmt, item.status.value))
        ws.write(row_idx, 14, item.recommendation, fmt["cell_wrap"])
        ws.write(row_idx, 15, item.power_display, fmt["cell_center"])
        if item.capacitance_uf is not None:
            ws.write_number(row_idx, 16, item.capacitance_uf, fmt["cap_3"])
        else:
            ws.write(row_idx, 16, "—", fmt["cell_center"])
        if item.voltage_rating_v is not None and item.applied_voltage_v is not None:
            pct_s = f" ({item.voltage_utilization_pct:.1f}%)" if item.voltage_utilization_pct is not None else ""
            ws.write(
                row_idx,
                17,
                f"{item.applied_voltage_v:.2f}V / {item.voltage_rating_v:g}V{pct_s}",
                fmt["cell_center"],
            )
        elif item.voltage_rating_v is not None:
            ws.write(row_idx, 17, f"Rated {item.voltage_rating_v:g}V", fmt["cell_center"])
        else:
            ws.write(row_idx, 17, "—", fmt["cell_center"])

    n_rows = len(report.thermal_results)
    if n_rows > 0:
        ws.autofilter(0, 0, n_rows, len(headers) - 1)
        tot_row = n_rows + 1
        ws.write(tot_row, 0, "TOTAL / PEAK", fmt["total_text"])
        for col in range(1, 5):
            ws.write(tot_row, col, "", fmt["total_text"])
        ws.write_formula(
            tot_row, 5, f"=SUM(F2:F{n_rows + 1})", fmt["total"], report.thermal_summary.total_dissipated_power_w
        )
        ws.write(tot_row, 6, "", fmt["total_text"])
        ws.write(tot_row, 7, "", fmt["total_text"])
        ws.write(tot_row, 8, "", fmt["total_text"])
        max_dt = max(r.delta_t_c for r in report.thermal_results)
        min_margin = min(r.thermal_margin_c for r in report.thermal_results)
        ws.write_formula(tot_row, 9, f"=MAX(J2:J{n_rows + 1})", fmt["total"], max_dt)
        ws.write_formula(
            tot_row, 10, f"=MAX(K2:K{n_rows + 1})", fmt["total"], report.thermal_summary.max_estimated_temp_c
        )
        ws.write(tot_row, 11, "", fmt["total_text"])
        ws.write_formula(tot_row, 12, f"=MIN(M2:M{n_rows + 1})", fmt["total"], min_margin)
        ws.write(tot_row, 13, "", fmt["total_text"])
        ws.write(tot_row, 14, "", fmt["total_text"])
        ws.write(tot_row, 15, "", fmt["total_text"])
        ws.write(tot_row, 16, "", fmt["total_text"])
        ws.write(tot_row, 17, "", fmt["total_text"])

        ws.conditional_format(
            1,
            10,
            n_rows,
            10,
            {
                "type": "3_color_scale",
                "min_color": "#63BE7B",
                "mid_color": "#FFEB84",
                "max_color": "#F8696B",
            },
        )


def _write_fab_sheet(
    wb: xlsxwriter.Workbook, fmt: Dict[str, Any], report: AuditReport
) -> None:
    ws = wb.add_worksheet("Fabrication Feasibility")
    fs = report.fab_summary
    widths = [12, 24, 22, 34, 12, 12, 48, 48]
    for col, w in enumerate(widths):
        ws.set_column(col, col, w)

    ws.merge_range("A1:H1", "Fabrication & DFM / DFA Feasibility Summary", fmt["section"])
    summary_pairs = [
        ("Overall Readiness", fs.readiness.value, "Feasibility Score", f"{fs.feasibility_score} / 100"),
        ("SMD Component Count", fs.smd_count, "THT Component Count", fs.tht_count),
        ("Missing Footprints", fs.unassigned_footprint_count, "Missing Values", fs.missing_value_count),
        ("Fine-Pitch / Micro Parts", fs.fine_pitch_or_micro_count, "Thermal Pad Packages", fs.thermal_pad_count),
        ("Recommended Min Layers", fs.estimated_min_layers, "Recommended Copper (oz)", fs.recommended_copper_oz),
    ]
    for idx, (k1, v1, k2, v2) in enumerate(summary_pairs, start=1):
        ws.write(idx, 0, k1, fmt["label"])
        ws.write(idx, 1, v1, _verdict_style(fmt, fs.readiness) if idx == 1 else fmt["cell_center"])
        ws.write(idx, 2, k2, fmt["label"])
        ws.write(idx, 3, v2, fmt["cell_center"])

    start_row = 8
    headers = [
        "Check ID",
        "Category",
        "Scope",
        "Check Title",
        "Status",
        "Penalty",
        "Detail",
        "Recommendation",
    ]
    ws.set_row(start_row, 26)
    for col, h in enumerate(headers):
        ws.write(start_row, col, h, fmt["header"])

    for offset, chk in enumerate(fs.checks, start=1):
        r = start_row + offset
        ws.write(r, 0, chk.check_id, fmt["cell_center"])
        ws.write(r, 1, chk.category, fmt["cell"])
        ws.write(r, 2, chk.scope, fmt["cell"])
        ws.write(r, 3, chk.title, fmt["cell_wrap"])
        ws.write(r, 4, chk.status.value, _status_format(fmt, chk.status.value))
        ws.write_number(r, 5, -chk.impact_points if chk.impact_points else 0, fmt["int"])
        ws.write(r, 6, chk.detail, fmt["cell_wrap"])
        ws.write(r, 7, chk.recommendation, fmt["cell_wrap"])


def _write_bom_sheet(
    wb: xlsxwriter.Workbook, fmt: Dict[str, Any], report: AuditReport
) -> None:
    ws = wb.add_worksheet("BOM & Component Map")
    headers = [
        "Item #",
        "Qty",
        "Designators",
        "Value",
        "Package",
        "Footprint",
        "Category",
        "Mount",
        "MPN",
        "DNP",
        "Unit Power (W)",
        "Total Power (W)",
        "Notes",
    ]
    widths = [8, 8, 28, 16, 16, 30, 22, 12, 20, 8, 14, 15, 28]
    for col, (h, w) in enumerate(zip(headers, widths)):
        ws.set_column(col, col, w)
        ws.write(0, col, h, fmt["header"])
    ws.set_row(0, 26)
    ws.freeze_panes(1, 0)

    for row_idx, line in enumerate(report.bom_lines, start=1):
        ws.write_number(row_idx, 0, line.item_no, fmt["int"])
        ws.write_number(row_idx, 1, line.quantity, fmt["int"])
        ws.write(row_idx, 2, ", ".join(line.references), fmt["cell_wrap"])
        ws.write(row_idx, 3, line.value, fmt["cell"])
        ws.write(row_idx, 4, line.package, fmt["cell"])
        ws.write(row_idx, 5, line.footprint, fmt["cell"])
        ws.write(row_idx, 6, line.category, fmt["cell"])
        ws.write(row_idx, 7, line.mount_type, fmt["cell_center"])
        ws.write(row_idx, 8, line.mpn, fmt["cell"])
        ws.write(row_idx, 9, "Yes" if line.dnp else "No", fmt["cell_center"])
        ws.write_number(row_idx, 10, line.unit_power_w, fmt["power_6"])
        ws.write_number(row_idx, 11, line.total_power_w, fmt["power_6"])
        ws.write(row_idx, 12, line.notes, fmt["cell_wrap"])

    n_rows = len(report.bom_lines)
    if n_rows > 0:
        ws.autofilter(0, 0, n_rows, len(headers) - 1)
        tot = n_rows + 1
        total_qty = sum(b.quantity for b in report.bom_lines)
        total_bom_p = round(sum(b.total_power_w for b in report.bom_lines), 6)
        ws.write(tot, 0, "TOTAL", fmt["total_text"])
        ws.write_formula(tot, 1, f"=SUM(B2:B{n_rows + 1})", fmt["total_text"], total_qty)
        for col in range(2, 11):
            ws.write(tot, col, "", fmt["total_text"])
        ws.write_formula(tot, 11, f"=SUM(L2:L{n_rows + 1})", fmt["total"], total_bom_p)
        ws.write(tot, 12, "", fmt["total_text"])


def _write_tooling_sheet(
    wb: xlsxwriter.Workbook, fmt: Dict[str, Any], report: AuditReport
) -> None:
    ws = wb.add_worksheet("Tooling & Assumptions")
    ws.set_column("A:A", 28)
    ws.set_column("B:B", 58)
    ws.set_column("C:C", 22)
    ws.set_column("D:D", 22)

    ws.merge_range("A1:D1", "Auto-Discovered System Tools (config.json)", fmt["section"])
    ws.write(1, 0, "Tool", fmt["header"])
    ws.write(1, 1, "Resolved Binary Path", fmt["header"])
    ws.write(1, 2, "Discovery Source", fmt["header"])
    ws.write(1, 3, "Version / Mode", fmt["header"])

    tools = report.tool_config.get("tools", {})
    row = 2
    for key in ("kicad_cli", "ltspice", "ngspice"):
        entry = tools.get(key, {}) if isinstance(tools, dict) else {}
        ws.write(row, 0, key, fmt["label"])
        ws.write(row, 1, entry.get("path") or "Not Found (built-in parser active)", fmt["cell_wrap"])
        ws.write(row, 2, entry.get("source") or "not_found", fmt["cell_center"])
        mode = entry.get("version") or ("Wine" if entry.get("needs_wine") else "Native")
        ws.write(row, 3, mode, fmt["cell_center"])
        row += 1

    row += 1
    ws.merge_range(row, 0, row, 3, "Detected Power Rails", fmt["section"])
    row += 1
    ws.write(row, 0, "Rail / Net Name", fmt["header"])
    ws.write(row, 1, "Nominal Voltage (V)", fmt["header"])
    row += 1
    if report.schematic.power_rails:
        for rail_name, volt in sorted(report.schematic.power_rails.items()):
            ws.write(row, 0, rail_name, fmt["cell"])
            ws.write_number(row, 1, volt, fmt["num_2"])
            row += 1
    else:
        ws.write(row, 0, "None inferred", fmt["cell"])
        ws.write(row, 1, "Default 5.0 V / 3.3 V heuristic used", fmt["cell"])
        row += 1

    row += 1
    ws.merge_range(row, 0, row, 3, "Parser Notes & SPICE Directives", fmt["section"])
    row += 1
    notes = list(report.schematic.parser_notes) + [
        f"SPICE: {d}" for d in report.schematic.spice_directives
    ]
    if not notes:
        notes = ["No parser warnings or SPICE directives."]
    for note in notes:
        ws.merge_range(row, 0, row, 3, note, fmt["cell_wrap"])
        row += 1
