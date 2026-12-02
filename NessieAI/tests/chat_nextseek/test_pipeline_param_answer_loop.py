"""A samplesheet column the metadata cannot settle is asked once and accepted after the user answers.

Bug guarded: check_row_column_params reads only the cached per-leaf verdicts, which
resolve_samples computes once, so an absent or conflict verdict asked the user forever: the agent
relayed the question, the user answered, the agent re-sent the value, and the same ask came back
every time. (Run parameters are chosen by choose_params now: test_param_choice.py.) The gate stays fail-closed: the agent's
value is taken only for a param the tool asked about, after a user message that came later,
and only when it is one of the spec's allowed values.
"""
import json
from pathlib import Path

import chat_nextseek.pipeline.agent_tools as at
from chat_nextseek.seqera.param_atlas import (
    check_row_column_params,
    confirm_user_answer,
    data_driven_params,
    render_param_elicitation,
)


class _Cfg:
    LOG_DIR = "/tmp"
    TOWER_ENV = {}


def _absent(name="protocol"):
    return {name: {"value": None, "verdict": "absent", "evidence": "no signal"}}


def _user_says(state, text):
    state["messages"].append({"role": "assistant", "content": "Which protocol?"})
    state["messages"].append({"role": "user", "content": text})


# --- write_samplesheet (row_column: hlatyping seq_type) ----------------------------


def _hla_state():
    return {"resolved": {"uids": ["D.SEQ-1"], "accessions": []},
            "data_driven_evidence": {"D.SEQ-1": _absent("seq_type")},
            "accession_file_paths": {},
            "messages": [{"role": "user", "content": "type the HLA alleles of D.SEQ-1"}]}


def _write(state, tmp_path, seq_type):
    return json.loads(at.tool_write_samplesheet(_Cfg(), state,
        {"pipeline_key": "hlatyping",
         "cohorts": [{"label": "c", "rows": [{"sample": "D.SEQ-1", "seq_type": seq_type}]}]},
        log_dir=str(tmp_path)))


def test_samplesheet_asks_then_accepts_the_users_answer(tmp_path):
    state = _hla_state()
    out = _write(state, tmp_path, "rna")
    assert out["ok"] is False and out["needs_user_input"] == ["seq_type"]
    assert state["asked_params"]["seq_type"] == 1
    _user_says(state, "it is RNA-seq")
    out = _write(state, tmp_path, "rna")
    assert out["ok"] is True, out
    assert out["user_confirmed"] == {"seq_type": {"D.SEQ-1": "rna"}}
    verdict = state["data_driven_evidence"]["D.SEQ-1"]["seq_type"]
    assert verdict["verdict"] == "user_confirmed" and verdict["value"] == "rna"
    notes = Path(state["artifacts"]["base_dir"], "notes.md").read_text()
    assert "seq_type" in notes and "confirmed by the user" in notes


def test_samplesheet_refuses_a_row_value_with_no_new_user_message(tmp_path):
    state = _hla_state()
    _write(state, tmp_path, "rna")
    out = _write(state, tmp_path, "rna")
    assert out["ok"] is False and out["needs_user_input"] == ["seq_type"]
    assert state["data_driven_evidence"]["D.SEQ-1"]["seq_type"]["verdict"] == "absent"


def test_samplesheet_refuses_a_row_value_with_no_ask(tmp_path):
    state = _hla_state()
    _user_says(state, "go")
    out = _write(state, tmp_path, "rna")
    assert out["ok"] is False and out["needs_user_input"] == ["seq_type"]


def test_samplesheet_refuses_an_answer_outside_the_allowed_values(tmp_path):
    state = _hla_state()
    _write(state, tmp_path, "rna")
    _user_says(state, "RNA-seq")
    out = _write(state, tmp_path, "RNA-seq")
    assert out["ok"] is False
    assert "rna" in out["rejected_answers"]["seq_type"]


# --- param_atlas helpers -----------------------------------------------------------


def test_a_user_confirmed_verdict_is_decisive():
    rows = [{"sample": "D.SEQ-1", "seq_type": "rna"}]
    hla = {"D.SEQ-1": {"seq_type": {"value": "rna", "verdict": "user_confirmed", "evidence": "e"}}}
    out = check_row_column_params("hlatyping", rows, hla)
    assert out["ask_uids"] == [] and out["corrections"] == []


def test_a_row_disagreeing_with_a_user_confirmed_verdict_is_asked_not_corrected():
    rows = [{"sample": "D.SEQ-1", "seq_type": "dna"}]
    hla = {"D.SEQ-1": {"seq_type": {"value": "rna", "verdict": "user_confirmed", "evidence": "e"}}}
    out = check_row_column_params("hlatyping", rows, hla)
    assert out["ask_by_param"] == {"seq_type": ["D.SEQ-1"]} and out["corrections"] == []
    text = render_param_elicitation(out["ask_specs"], out["ask_uids"], hla)
    assert "confirmed" in text and "'rna'" in text


def test_confirm_user_answer_checks_the_allowed_values():
    spec = data_driven_params("hlatyping")["seq_type"]
    evidence = {"D.SEQ-1": {"seq_type": {"value": None, "verdict": "absent", "evidence": "no signal"}}}
    assert "rna" in confirm_user_answer(evidence, "seq_type", ["D.SEQ-1"], "both", spec)
    assert evidence["D.SEQ-1"]["seq_type"]["verdict"] == "absent"
    assert confirm_user_answer(evidence, "seq_type", ["D.SEQ-1"], "rna", spec) is None
    assert evidence["D.SEQ-1"]["seq_type"] == {
        "value": "rna", "verdict": "user_confirmed",
        "evidence": "confirmed by the user (the metadata verdict was absent: no signal)"}
