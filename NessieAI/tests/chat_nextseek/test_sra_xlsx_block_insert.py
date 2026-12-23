"""The SRA workbooks insert their extra rows with one ``insert_rows`` call, and are the workbooks row-by-row inserts
give. All data here is synthetic."""
import json
from pathlib import Path

import pytest
from openpyxl import load_workbook

from chat_nextseek.reports.exporters import sra_xlsx
from chat_nextseek.reports.exporters.geo_xlsx import _copy_row_format, _write_cell
from NessieAI.tests.chat_nextseek._xlsx_same import assert_same_as_row_by_row, count_insert_calls

TEMPLATES = Path(sra_xlsx.__file__).resolve().parents[1] / "templates"
KINDS = {  # section: template, sheet (None: the first), header row, exporter
    "libraries": ("SRA_metadata.xlsx", "SRA_data", 1, sra_xlsx.export_sra_report_to_xlsx),
    "biosamples": ("SRA_biosample.xlsx", None, 12, sra_xlsx.export_sra_biosample_report_to_xlsx),
}


def _export(section: str, rows: int, out: Path) -> Path:
    template, sheet, header_row, export = KINDS[section]
    wb = load_workbook(TEMPLATES / template)
    headers = sra_xlsx._worksheet_headers(wb[sheet or wb.sheetnames[0]], header_row=header_row)
    out.mkdir()
    (out / "report.json").write_text(json.dumps({"U-1": {"report_type": "SRA", "report": {
        section: [{h: f"{h} {i}" for h in headers} for i in range(rows)]}}}))
    [path] = export(str(out / "report.json"), str(TEMPLATES / template), out)
    return Path(path)


def _write_rows_one_by_one(wb, *, sheet_name, header_row, template_row, rows):
    """The exporter's writer as it was, one insert per row: the reference for where the rows go."""
    ws = wb[sheet_name]
    for at in range(template_row + 1, template_row + len(rows)):
        ws.insert_rows(at)
        _copy_row_format(ws, template_row, at)
    for r, row in enumerate(rows, start=template_row):
        for c, header in enumerate(sra_xlsx._worksheet_headers(ws, header_row=header_row), start=1):
            _write_cell(ws, r, c, row.get(header))


# 1 row inserts nothing and 2 is the first insert. SRA_data is preformatted and validated down to row 286, which is
# 285 data rows. The biosample sheet has nothing below its header. No rows writes no workbook.
@pytest.mark.parametrize("section, rows", [
    ("libraries", 1), ("libraries", 2), ("libraries", 285), ("libraries", 286), ("libraries", 400),
    ("biosamples", 1), ("biosamples", 2), ("biosamples", 141)])
def test_block_inserts_give_the_same_workbook_as_row_by_row(monkeypatch, tmp_path, section, rows):
    assert_same_as_row_by_row(
        monkeypatch, lambda name: _export(section, rows, tmp_path / name),
        lambda: monkeypatch.setattr(sra_xlsx, "_write_template_rows", _write_rows_one_by_one))


@pytest.mark.parametrize("section", KINDS)
def test_the_number_of_insert_calls_does_not_grow_with_the_rows(monkeypatch, tmp_path, section):
    calls = {n: count_insert_calls(monkeypatch, lambda name: _export(section, n, tmp_path / name), str(n))
             for n in (2, 141)}
    assert calls == {2: 1, 141: 1}
