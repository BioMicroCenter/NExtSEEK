"""The workbook an exporter writes with its block inserts must be the one row-by-row ``insert_rows`` calls give."""
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

_INSERT = Worksheet.insert_rows


def _dump(path: Path) -> dict:
    """Everything a sheet shows: cells with their styles, row and column sizes, merges, validations, formats."""
    sheets, styles = {}, {}

    def style(c):  # one repr per distinct style: per cell it is most of the test's time
        key = getattr(c, "_style", None)  # None on a merged cell
        key = None if key is None else key.tobytes()
        if key not in styles:
            styles[key] = (repr(c.font), repr(c.fill), repr(c.border), repr(c.alignment), repr(c.protection),
                           c.number_format)
        return styles[key]

    for ws in load_workbook(path).worksheets:
        sheets[ws.title] = {
            "cells": {(c.row, c.column): (c.value, style(c), c.comment and c.comment.text,
                                     c.hyperlink and c.hyperlink.target)
                      for c in ws._cells.values()},  # those in the file; iter_rows would make all
            "rows": {k: (d.height, d.hidden) for k, d in ws.row_dimensions.items() if d.height or d.hidden},
            "columns": {k: (d.width, d.hidden) for k, d in ws.column_dimensions.items()},
            "merged": sorted(str(r) for r in ws.merged_cells.ranges),
            "validations": sorted((str(v.sqref), v.type, v.formula1, v.prompt, v.promptTitle)
                                  for v in ws.data_validations.dataValidation),
            "conditional": sorted((str(cf.sqref), [repr(r) for r in cf.rules]) for cf in ws.conditional_formatting),
            "freeze": ws.freeze_panes,
        }
    return sheets


def _one_row_per_call(ws, idx, amount=1):
    for offset in range(amount):
        _INSERT(ws, idx + offset)


def assert_same_as_row_by_row(monkeypatch, export, before_reference=lambda: None):
    """``export(name)`` writes one workbook into its own ``name`` folder and returns the path.
    ``before_reference`` can patch more before the row-by-row workbook is written."""
    block = _dump(export("block"))
    monkeypatch.setattr(Worksheet, "insert_rows", _one_row_per_call)
    before_reference()
    by_row = _dump(export("by_row"))
    assert block.keys() == by_row.keys()
    for sheet in by_row:
        for part, expected in by_row[sheet].items():
            assert block[sheet][part] == expected, (sheet, part)


def count_insert_calls(monkeypatch, export, name):
    made = []
    monkeypatch.setattr(Worksheet, "insert_rows",
                        lambda ws, idx, amount=1: made.append(amount) or _INSERT(ws, idx, amount))
    export(name)
    return len(made)
