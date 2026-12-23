"""The GEO workbook inserts each block of rows with one ``insert_rows`` call. openpyxl shifts every cell below on
each call, so one call per row made the time grow with the square of the sample count. The workbook must be the one
row-by-row inserts give, cell by cell. All data here is synthetic."""
import json
from pathlib import Path

import pytest
from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from chat_nextseek.reports.exporters import geo_xlsx

TEMPLATE = Path(geo_xlsx.__file__).resolve().parents[1] / "templates" / "GEO_template.xlsx"
_INSERT = Worksheet.insert_rows


def _report(samples: int, paired: int, steps: int) -> dict:
    return {"all_samples": {"report_type": "GEO", "report": {
        "study": {"*title": "A study", "*summary (abstract)": "Summary", "contributor": ["A, B", "C, D"]},
        "samples": [{"*library name": f"LIB-{i}", "*title": f"title {i}", "*library strategy": "RNA-Seq",
                     "*organism": "Mus musculus", "*molecule": "polyA RNA", "*single or paired-end": "paired-end",
                     "processed data file": f"p{i}.csv", "*raw file": f"r{i}_1.fq", "raw file": f"r{i}_2.fq"}
                    for i in range(samples)],
        "protocols": {"growth protocol": "grown", "data processing step": [f"step {i}" for i in range(steps)],
                      "*genome build/assembly": "GRCm39", "*processed data files format and content": "counts"},
        "paired_end_experiments": [{"file name 1": f"r{i}_1.fq", "file name 2": f"r{i}_2.fq"}
                                   for i in range(paired)],
        "checksums": {"raw_data_files": [{"file name": "r0_1.fq", "file checksum": "abc"}]},
    }}}


def _export(report: dict, out: Path) -> Path:
    out.mkdir()
    (out / "report.json").write_text(json.dumps(report))
    [path] = geo_xlsx.export_geo_report_to_seq_xlsx(str(out / "report.json"), str(TEMPLATE), str(out),
                                                    one_workbook_per_uid=False)
    return Path(path)


def _dump(path: Path) -> dict:
    """Everything a sheet shows: cells with their styles, row and column sizes, merges, validations, formats."""
    sheets, styles = {}, {}

    def style(c):  # one repr per distinct style: per cell it is most of the test's time
        key = repr(getattr(c, "_style", None))  # None on a merged cell
        if key not in styles:
            styles[key] = (repr(c.font), repr(c.fill), repr(c.border), repr(c.alignment), repr(c.protection),
                           c.number_format)
        return styles[key]

    for ws in load_workbook(path).worksheets:
        sheets[ws.title] = {
            "cells": {c.coordinate: (c.value, style(c), c.comment and c.comment.text,
                                     c.hyperlink and c.hyperlink.target)
                      for row in ws.iter_rows() for c in row},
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


# 14 samples fill the template; 15 is the first that inserts.
@pytest.mark.parametrize("samples, paired, steps", [
    (1, 0, 0), (13, 1, 1), (14, 2, 4), (15, 0, 9), (49, 49, 3), (141, 141, 12), (15, 1, 0)])
def test_block_inserts_give_the_same_workbook_as_row_by_row(monkeypatch, tmp_path, samples, paired, steps):
    block = _dump(_export(_report(samples, paired, steps), tmp_path / "block"))
    monkeypatch.setattr(Worksheet, "insert_rows", _one_row_per_call)
    by_row = _dump(_export(_report(samples, paired, steps), tmp_path / "by_row"))
    assert block.keys() == by_row.keys()
    for sheet in by_row:
        for part, expected in by_row[sheet].items():
            assert block[sheet][part] == expected, (sheet, part)


def test_the_number_of_insert_calls_does_not_grow_with_the_samples(monkeypatch, tmp_path):
    calls = {}
    for n in (49, 141):
        made = []
        monkeypatch.setattr(Worksheet, "insert_rows",
                            lambda ws, idx, amount=1: made.append(amount) or _INSERT(ws, idx, amount))
        _export(_report(n, n, 12), tmp_path / str(n))
        calls[n] = len(made)
    assert calls[49] == calls[141] <= 3
