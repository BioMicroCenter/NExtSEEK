"""A protocols report hands over names, not only counts.

"What protocols exist for <project>" was answered with counts, "no individual protocol names were returned", and
"Download report: None": the footer read the sample report's file key, and the titles were never shown.
"""
from __future__ import annotations

import types

import pytest

from chat_nextseek.reports import runners


def _titles(lab, n):
    return [f"P.{lab}-240101-V1_Step_{i}.docx" for i in range(n)]


def _run(monkeypatch, tmp_path, titles, **extra):
    saved = tmp_path / "project_1.protocols.json"
    saved.write_text("{}")
    block = {"ok": True, "rows_returned": len(titles), "titles_saved": len(titles), "titles": titles,
             "titles_preview": titles[:10], "report_file": str(saved), "labs_table": {}, "years_table": {},
             "months_table": {}, **extra}
    monkeypatch.setattr(runners, "run_project_protocols_report", lambda *a, **k: block)
    plan = types.SimpleNamespace(project="Project one", years=[], month_range=None, day_range=None,
                                 summary_mode="protocols", reporter_context=None)
    result, files, summary = runners.run_reporter_summary(types.SimpleNamespace(), plan, tmp_path)
    footer = "\n".join(runners.reporter_reply_footer(types.SimpleNamespace(), result, files, "protocols"))
    return footer, summary, str(saved)


@pytest.mark.parametrize("lab, n", [("ABC", 68), ("XYZ", 11)])
def test_ten_titles_of_n_and_the_real_file(monkeypatch, tmp_path, lab, n):
    titles = _titles(lab, n)
    footer, summary, saved = _run(monkeypatch, tmp_path, titles)
    assert f"**Protocol titles (10 of {n}):**" in footer
    assert [t for t in titles if f"`{t}`" in footer] == titles[:10]
    assert f"**Download report:** `{saved}`" in footer
    assert summary["titles_listed_below"] == f"the first 10 of {n} protocol titles are listed under your reply"


def test_a_short_list_is_all_of_it(monkeypatch, tmp_path):
    footer, summary, _ = _run(monkeypatch, tmp_path, _titles("ABC", 3))
    assert "**Protocol titles (3 of 3):**" in footer
    assert summary["titles_listed_below"] == "all 3 protocol titles are listed under your reply"


def test_no_titles_no_list(monkeypatch, tmp_path):
    footer, summary, _ = _run(monkeypatch, tmp_path, [])
    assert "Protocol titles" not in footer and "titles_listed_below" not in summary


def test_a_lab_report_says_its_file_is_not_narrowed(monkeypatch, tmp_path):
    footer, _, _ = _run(monkeypatch, tmp_path, _titles("ABC", 2), scope={"kind": "lab", "lab_codes": ["ABC"]})
    assert "the file is not narrowed to the lab" in footer


@pytest.mark.parametrize("mode", ["protocols", "samples", "published"])
def test_no_file_no_none_link(mode):
    footer = "\n".join(runners.reporter_reply_footer(types.SimpleNamespace(), {"ok": True, "rows_returned": 0}, {},
                                                     mode))
    assert "**Download report:** none generated" in footer and "`None`" not in footer
