"""The report code path marks each step on the op's scope (the op_timing line), and logs why an attempt failed
without the values the error carries."""
import logging
from unittest.mock import MagicMock

from chat_nextseek import call_scope
from chat_nextseek.reports import outputs as outmod
from chat_nextseek.schemas import ReportCoderOutput
from chat_nextseek.schemas.chat import ReporterPlan

N = 12


def _metadata() -> dict:
    samples = [{"metadata": {"UID": f"D.SEQ-{i}"}} for i in range(N)]
    return {"data": {"data": [{"sample_type": "D.SEQ", "samples": samples}]}}


_ROWS = ReportCoderOutput(extraction_code=(
    "result = {'samples': [{'*library name': s['metadata']['UID']} "
    "for g in data['data']['data'] for s in g['samples']]}\n"))
# Fails on a sample's own value: the error text then carries it.
_KEY_ERROR = ReportCoderOutput(extraction_code=(
    "seen = {}\n"
    "result = seen[data['data']['data'][0]['samples'][0]['metadata']['UID']]\n"))

_TWO_ATTEMPTS = [f"{step}{n}_{edge}" for n in (1, 2) for step in ("coder", "run") for edge in ("start", "end")]


def _produce(coder):
    return outmod._produce_report_output(
        config=MagicMock(), user_query="GEO report", report_type_value="GEO", reporter_context={},
        template_for_llm={"samples": [{}]}, metadata=_metadata(), report_writer_fn=MagicMock(),
        report_coder_fn=coder, log_dir="/tmp")


def test_each_coder_call_and_code_run_is_marked_and_the_first_failure_logged(caplog):
    caplog.set_level(logging.WARNING, logger=outmod.logger.name)
    with call_scope.scope() as scope:
        _produce(MagicMock(side_effect=[_KEY_ERROR, _ROWS]))
    assert [name for name, _ in scope.marks] == _TWO_ATTEMPTS
    [line] = [r.getMessage() for r in caplog.records if r.name == outmod.logger.name]
    assert "step run1 failed" in line and "ReportCodeError" in line and "KeyError" in line
    assert "D.SEQ-0" not in line


def test_a_coder_call_that_raises_is_still_marked_and_its_message_is_redacted(caplog):
    caplog.set_level(logging.WARNING, logger=outmod.logger.name)
    boom = ValueError("could not convert string to float: 'Jane Roe' for D.SEQ-7")
    with call_scope.scope() as scope:
        _produce(MagicMock(side_effect=[boom, _ROWS]))
    assert [name for name, _ in scope.marks][:3] == ["coder1_start", "coder1_end", "coder2_start"]
    line = caplog.records[0].getMessage()
    assert "ValueError: could not convert string to float:" in line
    assert "Jane" not in line and "D.SEQ-7" not in line


def test_the_file_writing_is_marked(monkeypatch, tmp_path):
    monkeypatch.setattr(outmod, "fetch_reporter_metadata", lambda config, uids: _metadata())
    monkeypatch.setattr(outmod, "annotate_metadata_with_sampletypes", lambda config, md: md)
    monkeypatch.setattr(outmod, "load_report_template", lambda config, t: {"samples": [{}]})
    monkeypatch.setattr(outmod, "export_geo_report_to_seq_xlsx", lambda *a, **k: [])
    with call_scope.scope() as scope:
        outmod.generate_report_outputs(
            config=MagicMock(), user_query="GEO report", parser_plan={"report_type": "GEO"},
            reporter_plan=ReporterPlan(report_type="GEO", uids=["D.SEQ-0"], reporter_mode="report_generation"),
            uids=["D.SEQ-0"], log_dir=tmp_path, report_writer_fn=MagicMock(),
            report_coder_fn=MagicMock(return_value=_ROWS), per_sample_reports=False)
    names = [name for name, _ in scope.marks]
    assert names[-4:] == ["files_start", "workbook_start", "workbook_end", "files_end"] and "run1_end" in names
