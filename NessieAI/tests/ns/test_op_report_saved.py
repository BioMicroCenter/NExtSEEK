"""Where a report op's time went and which step failed are saved with the chat turn (an ``op_report`` progress
event), so they outlive the container: also when the op hits its deadline, or ends after the turn did."""
from __future__ import annotations

import hashlib
import json
import uuid
from unittest.mock import MagicMock

import pytest
from django.contrib.auth import get_user_model

from chat_nextseek import call_scope
from chat_nextseek.llm_clients import LLMFatalError
from chat_nextseek.reports import outputs as outmod
from chat_nextseek.schemas import ReportCoderOutput
from NessieAI.ns import granular
from nextseek_api.assistant.models_db import CCTurn, ChatSession, QueryTask

pytestmark = pytest.mark.django_db(transaction=True)

N = 12
_ROWS = ReportCoderOutput(extraction_code=(
    "result = {'samples': [{'*library name': s['metadata']['UID']} "
    "for g in data['data']['data'] for s in g['samples']]}\n"))
_KEY_ERROR = ReportCoderOutput(extraction_code=(
    "seen = {}\nresult = seen[data['data']['data'][0]['samples'][0]['metadata']['UID']]\n"))


def _metadata():
    return {"data": {"data": [{"sample_type": "D.SEQ",
                               "samples": [{"metadata": {"UID": f"D.SEQ-{i}"}} for i in range(N)]}]}}


def _turn(status="running", progress=(), result=None) -> CCTurn:
    user = get_user_model().objects.create_user(f"op-{uuid.uuid4().hex[:8]}", password="x")
    chat = ChatSession.objects.create(user=user)
    task = QueryTask.objects.create(session=chat, user=user, query="q", status=status, progress=list(progress),
                                    result=result)
    return CCTurn.objects.create(task=task, user=user, chat=chat,
                                 pass_hash=hashlib.sha256(uuid.uuid4().bytes).hexdigest())


def _produce(coder):
    return outmod._produce_report_output(
        config=MagicMock(), user_query="GEO", report_type_value="GEO", reporter_context={},
        template_for_llm={"samples": [{}]}, metadata=_metadata(), report_writer_fn=MagicMock(),
        report_coder_fn=coder, log_dir="/tmp")


def _run(monkeypatch, turn, coder):
    monkeypatch.setitem(granular._HANDLERS, "generate-submission", lambda *a, **k: _produce(coder) and {"ok": True})
    return granular.run_op("generate-submission", {}, config=None, session=None, write_gate=lambda *a: None,
                           limit_s=150.0, turn=turn)


def _saved(turn):
    task = QueryTask.objects.get(pk=turn.task_id)
    return task, [p["data"] for p in task.progress if p["event"] == "op_report"]


def test_an_op_that_hits_its_deadline_leaves_its_steps_and_first_failure_on_the_turn(monkeypatch):
    turn = _turn(progress=[{"event": "route_decided", "data": {}}])
    late = LLMFatalError("deadline: the op's 150 s ran out during the report_coder call", agent="report_coder",
                         reason="deadline")
    with pytest.raises(LLMFatalError):
        _run(monkeypatch, turn, MagicMock(side_effect=[_KEY_ERROR, late]))
    task, [data] = _saved(turn)
    assert [p["event"] for p in task.progress] == ["route_decided", "op_report"]
    assert data["op"] == "generate-submission" and data["error"] == "LLMFatalError"
    assert list(data["steps"]) == ["coder1", "run1", "coder2"]
    assert [(f["step"], f["error"]) for f in data["failures"]] == [("run1", "ReportCodeError"),
                                                                  ("coder2", "LLMFatalError")]
    assert "KeyError" in data["failures"][0]["message"]
    assert "D.SEQ-0" not in json.dumps(data) and "seen[" not in json.dumps(data)


def test_an_op_that_ends_after_its_turn_still_saves_and_leaves_the_turn_alone(monkeypatch):
    """The caller hung up, the turn answered, and the server kept working."""
    turn = _turn(status="completed", result={"reply": "gave up"},
                 progress=[{"event": "query_complete", "data": {}}])
    _run(monkeypatch, turn, MagicMock(return_value=_ROWS))
    task, [data] = _saved(turn)
    assert (task.status, task.result) == ("completed", {"reply": "gave up"})
    assert data["error"] is None and data["failures"] == [] and list(data["steps"]) == ["coder1", "run1"]


def test_an_op_with_no_report_step_saves_nothing(monkeypatch):
    turn = _turn()
    monkeypatch.setitem(granular._HANDLERS, "graph", lambda *a, **k: {"ok": True})
    granular.run_op("graph", {}, config=None, session=None, write_gate=lambda *a: None, limit_s=90.0, turn=turn)
    assert _saved(turn)[1] == []


@pytest.mark.parametrize("codes, ok", [([_KEY_ERROR, _ROWS], True), ([_KEY_ERROR, _KEY_ERROR], False)])
def test_the_report_builder_keeps_the_log_in_the_result_its_bundle_stores(monkeypatch, tmp_path, codes, ok):
    """The NExtSEEK road: the turn's bundle stores ``session_reporter_result(reporter_result)``."""
    monkeypatch.setattr(outmod, "fetch_reporter_metadata", lambda config, uids: _metadata())
    monkeypatch.setattr(outmod, "annotate_metadata_with_sampletypes", lambda config, md: md)
    monkeypatch.setattr(outmod, "load_report_template", lambda config, t: {"samples": [{}]})
    monkeypatch.setattr(outmod, "export_geo_report_to_seq_xlsx", lambda *a, **k: [])
    with call_scope.scope():
        try:
            result, *_ = outmod.generate_report_outputs(
                config=MagicMock(), user_query="GEO", parser_plan={"report_type": "GEO"},
                reporter_plan=MagicMock(report_type="GEO", reporter_context={}, notes="",
                                        model_dump=lambda: {}),
                uids=["D.SEQ-0"], log_dir=tmp_path, report_writer_fn=MagicMock(),
                report_coder_fn=MagicMock(side_effect=codes), per_sample_reports=False)
        except outmod.ReportCodePathError as failed:
            assert not ok
            result = failed.reporter_result()
    log = outmod.session_reporter_result(result)["report_log"]
    assert log["failures"][0]["step"] == "run1" and "D.SEQ-0" not in json.dumps(log)
    assert {"prep", "coder1", "run1", "coder2", "run2"} <= set(log["steps"])
    assert ("workbook" in log["steps"]) is ok
