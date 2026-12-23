"""The GEO workbook inserts each block of rows with one ``insert_rows`` call. openpyxl shifts every cell below on
each call, so one call per row made the time grow with the square of the sample count. The workbook must be the one
row-by-row inserts give, cell by cell. All data here is synthetic."""
import json
from pathlib import Path

import pytest
from openpyxl import load_workbook

from chat_nextseek.reports.exporters import geo_xlsx
from NessieAI.tests.chat_nextseek._xlsx_same import assert_same_as_row_by_row, count_insert_calls

TEMPLATE = Path(geo_xlsx.__file__).resolve().parents[1] / "templates" / "GEO_template.xlsx"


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


# Below, at and above the 14 samples that fill the template; 0, 1 and many paired rows; steps that fit and that
# insert; the last shape inserts many rows in all three blocks at once.
@pytest.mark.parametrize("samples, paired, steps", [(13, 0, 0), (14, 1, 1), (15, 2, 4), (30, 16, 12)])
def test_block_inserts_give_the_same_workbook_as_row_by_row(monkeypatch, tmp_path, samples, paired, steps):
    assert_same_as_row_by_row(monkeypatch,
                              lambda name: _export(_report(samples, paired, steps), tmp_path / name))


def test_the_number_of_insert_calls_does_not_grow_with_the_samples(monkeypatch, tmp_path):
    calls = {n: count_insert_calls(monkeypatch, lambda name: _export(_report(n, n, 12), tmp_path / name), str(n))
             for n in (15, 30)}
    assert calls[15] == calls[30] <= 3


def test_every_template_row_lands_where_the_inserted_rows_put_it(tmp_path):
    """The comparison above cannot see a wrong position or amount: both of its workbooks would have it. Here the
    template itself gives each row: 52 is the row before the first insert, the last step row and the first paired row
    are found by their labels, and an inserted row looks like the row it was copied from."""
    samples, paired, steps = 30, 16, 12
    old = load_workbook(TEMPLATE)["Metadata"]
    label = {r: str(old.cell(r, 1).value or "").strip().lstrip("*# ").lower() for r in range(1, old.max_row + 1)}
    library = next(r for r in label if label[r] == "library name")
    step_rows = [r for r in label if label[r] == "data processing step"]
    pair = next(r for r in label if label[r] == "file name 1") + 1
    source = [*range(1, 53), *[52] * (samples - (52 - library)), *range(53, step_rows[-1] + 1),
              *[step_rows[-1]] * (steps - len(step_rows)), *range(step_rows[-1] + 1, pair + 1),
              *[pair] * (paired - 1), *range(pair + 1, old.max_row + 1)]
    report = _report(samples, paired, steps - 1)
    report["all_samples"]["report"]["protocols"]["*data processing step"] = "first step"  # both keys, as the coder writes
    new = load_workbook(_export(report, tmp_path / "out"))["Metadata"]
    look = lambda ws, r: [(repr(c.font), repr(c.fill), repr(c.border), c.number_format) for c in ws[r]]  # noqa: E731
    looks = {r: look(old, r) for r in set(source)}
    for row, src in enumerate(source, start=1):
        assert look(new, row) == looks[src], (row, src)
        if label[src] and not library < src < 53 and src != pair:
            assert str(new.cell(row, 1).value).strip().lstrip("*# ").lower() == label[src], (row, src)
    assert new.max_row == len(source)
    assert new.cell(library + samples, 1).value == f"LIB-{samples - 1}"
    last_pair = max(r for r, src in enumerate(source, start=1) if src == pair)
    assert new.cell(last_pair, 1).value == f"r{paired - 1}_1.fq" and not new.cell(last_pair + 1, 1).value
