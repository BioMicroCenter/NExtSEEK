"""The writer is told how a report's lab and year counts sit against its total.

A reply said the lab and year counts "add up to more than the total, so a sample can be counted under more than one
lab" when both added up to it exactly. Nothing in its input said either way; the sums are now computed for it.
"""
from __future__ import annotations

import types

import pytest

from chat_nextseek.reports import runners


def _summary(monkeypatch, tmp_path, mode, total, labs, years):
    block = {"ok": True, "rows_returned": total, "labs_table": labs, "years_table": years, "sampletypes_table": {},
             "months_table": {}}
    monkeypatch.setattr(runners, "run_project_sample_report", lambda *a, **k: block)
    monkeypatch.setattr(runners, "run_project_protocols_report", lambda *a, **k: block)
    monkeypatch.setattr(runners, "run_project_published_report",
                        lambda *a, **k: {"ok": True, "samples": block, "protocols": block})
    plan = types.SimpleNamespace(project="Project one", years=[], month_range=None, day_range=None, summary_mode=mode,
                                 reporter_context=None)
    return runners.run_reporter_summary(types.SimpleNamespace(), plan, tmp_path)[2]


@pytest.mark.parametrize("total, labs, years, lab_line, year_line", [
    # the reported turn's numbers: both splits are exact
    (7345, {"AAA": 7218, "BBB": 86, "CCC": 34, "DDD": 7}, {"23": 1169, "24": 3924, "25": 2252},
     "equal to the total of 7,345", "equal to the total of 7,345"),
    # real overlap: a row counted under two labs
    (10, {"AAA": 8, "BBB": 5}, {"23": 4, "24": 6}, "13, more than the total of 10", "equal to the total of 10"),
    # rows with no lab or year
    (42, {"AAA": 30, "BBB": 2}, {"23": 40, "24": 1}, "32, less than the total of 42",
     "41, less than the total of 42"),
])
def test_each_split_is_stated_against_the_total(monkeypatch, tmp_path, total, labs, years, lab_line, year_line):
    lines = _summary(monkeypatch, tmp_path, "samples", total, labs, years)["split_totals"]
    assert lines[0].startswith("all lab counts together add up to ") and lines[0].endswith(lab_line)
    assert lines[1].startswith("all year counts together add up to ") and lines[1].endswith(year_line)


def test_every_lab_is_summed_not_only_the_top_five(monkeypatch, tmp_path):
    labs = {f"L{i}": 1 for i in range(8)}
    lines = _summary(monkeypatch, tmp_path, "samples", 8, labs, {})["split_totals"]
    assert lines == ["all lab counts together add up to 8, equal to the total of 8"]


def test_a_single_lab_is_not_offered_as_a_breakdown(monkeypatch, tmp_path):
    assert "split_totals" not in _summary(monkeypatch, tmp_path, "samples", 5, {"AAA": 5}, {})


@pytest.mark.parametrize("mode, path", [("protocols", ()), ("RPPR", ("samples",)), ("RPPR", ("protocols",)),
                                        ("published", ("samples",))])
def test_every_report_mode_states_it(monkeypatch, tmp_path, mode, path):
    block = _summary(monkeypatch, tmp_path, mode, 12, {"AAA": 9, "BBB": 3}, {})
    for key in path:
        block = block[key]
    assert block["split_totals"] == ["all lab counts together add up to 12, equal to the total of 12"]
