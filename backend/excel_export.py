#!/usr/bin/env python3
"""Optional Excel workbook export (keeps CSVs as the canonical outputs)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping


def _clean_cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        value = json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, str):
        # Excel forbids most C0 control characters and cells cap at 32,767.
        value = "".join(ch for ch in value if ch in "\n\r\t" or ord(ch) >= 32)
        return value[:32_000]
    return value


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _force_text_cell(cell: Any, value: Any) -> None:
    """Write untrusted text as text, never as an executable formula."""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        cell.value = value
        cell.data_type = "s"
    else:
        cell.value = value


def export_workbook(
    path: str | Path,
    sheets: Iterable[tuple[str, list[dict[str, Any]], list[str]]],
    *,
    notes: list[str] | None = None,
    sheet_notes: Mapping[str, str] | None = None,
) -> bool:
    """Write a multi-sheet workbook. Returns False if openpyxl is unavailable."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except Exception:
        return False

    workbook = Workbook()
    readme = workbook.active
    readme.title = "Read Me"
    readme["A1"] = "RentalYield v3 — evidence, credibility and project rankings"
    readme["A1"].font = Font(bold=True, size=14)
    readme.append([])
    for note in notes or []:
        readme.append([note])
    readme.column_dimensions["A"].width = 120
    readme.freeze_panes = "A2"

    notes_by_sheet = dict(sheet_notes or {})
    for title, rows, fields in sheets:
        sheet = workbook.create_sheet(title=title[:31])
        sheet.append(fields)
        header_fill = PatternFill("solid", fgColor="1F4E78")
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = header_fill
            cell.alignment = Alignment(vertical="top", wrap_text=True)
        sheet.freeze_panes = "A2"
        first_data_row = 2
        sheet_note = notes_by_sheet.get(title) or notes_by_sheet.get(title[:31])
        if sheet_note:
            # A visible qualification notice is required when a qualified
            # sheet is empty (or to state why zero rows are shown).  It is a
            # merged note row, never a fake property/project record.
            sheet.cell(row=2, column=1, value=str(sheet_note))
            sheet.cell(row=2, column=1).font = Font(bold=True, color="9C0006")
            sheet.cell(row=2, column=1).alignment = Alignment(wrap_text=True)
            if len(fields) > 1:
                sheet.merge_cells(
                    start_row=2, start_column=1,
                    end_row=2, end_column=len(fields),
                )
            sheet.row_dimensions[2].height = 42
            first_data_row = 3
            sheet.freeze_panes = "A3"
        if rows:
            sheet.auto_filter.ref = (
                f"A1:{get_column_letter(len(fields))}"
                f"{first_data_row + len(rows) - 1}"
            )
        for row_number, row in enumerate(rows, first_data_row):
            values = [_clean_cell(row.get(field)) for field in fields]
            # Avoid sheet.max_row here: openpyxl scans every cell to compute
            # it, making a large workbook loop quadratic.  Row 1 is the header.
            for column_index, value in enumerate(values, 1):
                cell = sheet.cell(row=row_number, column=column_index)
                _force_text_cell(cell, value)
        for index, field in enumerate(fields, 1):
            if any(key in str(field).lower() for key in ("url",)):
                width = 52
            elif any(key in str(field).lower() for key in ("prompt", "evidence", "description")):
                width = 60
            else:
                width = min(36, max(12, len(str(field)) + 2))
            sheet.column_dimensions[get_column_letter(index)].width = width
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=False)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return True


__all__ = ["export_workbook"]
