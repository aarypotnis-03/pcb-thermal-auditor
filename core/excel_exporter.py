"""Excel exporter facade wrapping core.excel_reporter.write_excel_report."""

from __future__ import annotations

from pathlib import Path
from typing import Union

from core.excel_reporter import write_excel_report
from core.models import AuditReport


def export_audit_to_excel(report: AuditReport, output_path: Union[str, Path]) -> Path:
    """Write a complete AuditReport workbook to disk and return its Path."""
    return write_excel_report(report, Path(output_path))
