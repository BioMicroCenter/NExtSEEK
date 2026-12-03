"""Wiring: resolve_samples surfaces seq_type evidence; write_samplesheet enforces it."""
import json
from NessieAI.paths import CHAT_NEXTSEEK_DIR

import chat_nextseek.pipeline.agent_tools as at
import pytest

# Their subject is another check; the parameter-choice gate is tested in test_param_choice.py.
pytestmark = pytest.mark.usefixtures("params_already_chosen")


class _Cfg:
    LOG_DIR = "/tmp"
    TOWER_ENV = {}


def _fake_reporter(monkeypatch, leaves_meta):
    """Make tool_resolve_samples yield one leaf per (uid, metadata) with no network."""
    def fake_fetch(config, uids):
        return {"ok": True, "uids": list(uids)}
    def fake_annotate(config, raw):
        return raw
    def fake_leaves(annotated, accepted_types=None):
        return [{"uid": uid, "sample_type": "D.SEQ", "assay": "", "source_uid": uid,
                 "metadata": md} for uid, md in leaves_meta.items()]
    monkeypatch.setattr(at, "fetch_reporter_metadata", fake_fetch)
    monkeypatch.setattr(at, "annotate_metadata_with_sampletypes", fake_annotate)
    monkeypatch.setattr(at, "enumerate_lineage_leaves", fake_leaves)
    # Summary path is advisory; force the fallback so _flatten_lineage uses leaf metadata.
    monkeypatch.setattr(at, "build_metadata_summary", lambda x: {"by_sample_type": {}, "_uid_index": {}})
    monkeypatch.setattr(at, "filter_summary_to_sequencing_lineage", lambda s: s)


def test_resolve_surfaces_seq_type_verdict(monkeypatch):
    _fake_reporter(monkeypatch, {
        "D.SEQ-1": {"UID": "D.SEQ-1", "Name": "X-GEX", "File_PrimaryData": "X-GEX_R1.fastq.gz",
                    "SequencingType": "Single Cell RNAseq"},
    })
    state = {}
    out = json.loads(at.tool_resolve_samples(_Cfg(), session={}, state=state,
                                             tool_input={"kind": "explicit_uids", "uids": ["D.SEQ-1"]},
                                             pipeline_key="hlatyping"))
    leaf = out["leaves"][0]
    assert leaf["data_driven_params"]["seq_type"]["value"] == "rna"
    assert "SequencingType" in leaf["signals"]
    assert out["data_driven_params"]["seq_type"]["target"] == "row_column"
    assert state["data_driven_evidence"]["D.SEQ-1"]["seq_type"]["verdict"] in (
        "corroborated", "derived_uncorroborated")


def test_resolve_omits_data_driven_params_key_for_non_atlas_pipeline(monkeypatch):
    _fake_reporter(monkeypatch, {
        "D.SEQ-1": {"UID": "D.SEQ-1", "Name": "X", "SequencingType": "RNA-Seq"},
    })
    state = {}
    out = json.loads(at.tool_resolve_samples(_Cfg(), session={}, state=state,
                                             tool_input={"kind": "explicit_uids", "uids": ["D.SEQ-1"]},
                                             pipeline_key="ampliseq"))
    assert "data_driven_params" not in out


def _resolved_state(evidence):
    return {"resolved": {"uids": ["D.SEQ-1"], "accessions": []},
            "data_driven_evidence": evidence,
            "accession_file_paths": {}}


def test_write_samplesheet_blocks_on_conflict(monkeypatch):
    state = _resolved_state({"D.SEQ-1": {"seq_type": {"value": None, "verdict": "conflict", "evidence": "e"}}})
    out = json.loads(at.tool_write_samplesheet(_Cfg(), state,
        {"pipeline_key": "hlatyping",
         "cohorts": [{"label": "c", "rows": [{"sample": "D.SEQ-1", "seq_type": "rna"}]}]},
        log_dir="/tmp"))
    assert out["ok"] is False
    assert "seq_type" in out.get("needs_user_input", [])
    assert "ask_the_user" in out


def test_write_samplesheet_corrects_wrong_seq_type(monkeypatch):
    state = _resolved_state({"D.SEQ-1": {"seq_type": {"value": "rna", "verdict": "corroborated", "evidence": "e"}}})
    out = json.loads(at.tool_write_samplesheet(_Cfg(), state,
        {"pipeline_key": "hlatyping",
         "cohorts": [{"label": "c", "rows": [{"sample": "D.SEQ-1", "seq_type": "dna"}]}]},
        log_dir="/tmp"))
    assert out["ok"] is False
    assert any("seq_type" in e and "rna" in e for e in out["errors"])


from pathlib import Path as _P


def test_prompt_mentions_data_driven_params():
    txt = (CHAT_NEXTSEEK_DIR
           / "src" / "chat_nextseek" / "prompts" / "pipeline_agent.txt").read_text()
    assert "data_driven_params" in txt
    assert "conflict" in txt and "absent" in txt


def test_rnasplice_blocks_when_condition_is_blank():
    state = {"resolved": {"uids": ["D.SEQ-1"], "accessions": []}, "accession_file_paths": {}}
    out = json.loads(at.tool_write_samplesheet(_Cfg(), state,
        {"pipeline_key": "rnasplice",
         "cohorts": [{"label": "c", "rows": [{"sample": "D.SEQ-1", "strandedness": "auto"}]}]},
        log_dir="/tmp"))
    assert out["ok"] is False
    assert any("condition" in e for e in out["errors"])


def test_rnasplice_passes_when_condition_present():
    state = {"resolved": {"uids": ["D.SEQ-1", "D.SEQ-2"], "accessions": []}, "accession_file_paths": {}}
    out = json.loads(at.tool_write_samplesheet(_Cfg(), state,
        {"pipeline_key": "rnasplice",
         "cohorts": [{"label": "c", "rows": [
             {"sample": "D.SEQ-1", "strandedness": "auto", "condition": "treated"},
             {"sample": "D.SEQ-2", "strandedness": "auto", "condition": "control"}]}]},
        log_dir="/tmp"))
    assert out["ok"] is True


def test_rnasplice_blocks_a_condition_its_contrastsheet_cannot_name():
    """2.0.0's contrastsheet schema takes only R names as treatment and control, and both must
    be samplesheet conditions, so a condition such as "0h" could never be compared. Refused
    here, before the sheet is written, rather than when the contrasts are."""
    state = {"resolved": {"uids": ["D.SEQ-1", "D.SEQ-2"], "accessions": []}, "accession_file_paths": {}}
    out = json.loads(at.tool_write_samplesheet(_Cfg(), state,
        {"pipeline_key": "rnasplice",
         "cohorts": [{"label": "c", "rows": [
             {"sample": "D.SEQ-1", "strandedness": "reverse", "condition": "0h"},
             {"sample": "D.SEQ-2", "strandedness": "reverse", "condition": "wild-type"}]}]},
        log_dir="/tmp"))
    assert out["ok"] is False
    assert any("0h" in e and "wild-type" in e for e in out["errors"]), out


# --- configure_run must auto-fill an inferred run_param, not silently drop it --------
#
# Bug being guarded: build_run_params merges curated menu defaults <- bundle params
# <- agent_params. A data-driven run_param (scrnaseq protocol, smrnaseq
# three_prime_adapter) that the agent never set used to fall through to the curated
# default (e.g. the Illumina adapter) even when the evidence unanimously derived a
# different value (e.g. a QIAseq kit's adapter) -- defeating the whole feature.

def _configure_run_state(tmp_path, evidence):
    samplesheet = tmp_path / "s.csv"
    samplesheet.write_text("sample,fastq_1,fastq_2\n")
    return {"artifacts": {"samplesheet": str(samplesheet), "base_dir": str(tmp_path)},
            "bundle_key": None,
            "data_driven_evidence": evidence}


def test_resolve_injects_protocol_text_when_an_entry_needs_it(monkeypatch):
    # a throwaway atlas entry for a real pipeline key, referencing __protocol_text__
    import chat_nextseek.seqera.param_atlas as pa
    spec = {"target": "run_param", "scope": "sample", "allowed": ["a", "b"],
            "derive_from": {"signal": "Kit", "map": {"a": ["ka"], "b": ["kb"]}},
            "corroborate_with": [{"signal": "__protocol_text__", "a_markers": ["ka"], "b_markers": ["kb"]}],
            "ask": {"definition": "d", "on_conflict": "c", "on_absent": "e"}}
    monkeypatch.setattr(pa, "_CACHE", {})
    monkeypatch.setattr(pa, "load_param_atlas",
                        lambda path=None: {"guidance": {"notes": ["x"]},
                                           "pipelines": {"scrnaseq": {"params": {"protocol": spec}}}})
    monkeypatch.setattr(at, "gather_protocol_text",
                        lambda config, annotated, base_dir=None: {"text": "kit ka in methods", "status": {"n_ok": 1}})
    _fake_reporter(monkeypatch, {"D.SEQ-1": {"UID": "D.SEQ-1", "Kit": ""}})
    state = {}
    out = json.loads(at.tool_resolve_samples(_Cfg(), session={}, state=state,
                                             tool_input={"kind": "explicit_uids", "uids": ["D.SEQ-1"]},
                                             pipeline_key="scrnaseq"))
    leaf = out["leaves"][0]
    # the text drives the verdict but is never echoed to the model (cost: it would repeat per leaf)
    assert "__protocol_text__" not in leaf["signals"]
    assert "kit ka in methods" not in json.dumps(out)
    assert leaf["data_driven_params"]["protocol"]["value"] == "a"     # derived from protocol text
    assert "protocol_text_status" in out


def test_prompt_says_umis_are_for_single_end_libraries_only():
    """Lab rule: with_umi only on single-end data; the paired-end UMI params are not offered."""
    txt = (CHAT_NEXTSEEK_DIR
           / "src" / "chat_nextseek" / "prompts" / "pipeline_agent.txt").read_text()
    assert "SINGLE-END libraries only" in txt
    assert "Never set with_umi on paired-end data" in txt


def test_resolve_rnaseq_rows_carry_no_protocol_text(monkeypatch):
    big = "methods text " * 500
    monkeypatch.setattr(at, "gather_protocol_text",
                        lambda config, annotated, base_dir=None: {"text": big, "status": {"n_ok": 1}})
    _fake_reporter(monkeypatch, {"D.SEQ-1": {"UID": "D.SEQ-1"}, "D.SEQ-2": {"UID": "D.SEQ-2"}})
    state = {}
    raw = at.tool_resolve_samples(_Cfg(), session={}, state=state,
                                  tool_input={"kind": "explicit_uids", "uids": ["D.SEQ-1", "D.SEQ-2"]},
                                  pipeline_key="rnaseq")
    out = json.loads(raw)
    assert out["leaf_count"] == 2
    assert all("__protocol_text__" not in r.get("signals", {}) for r in out["leaves"])
    assert "methods text" not in raw


def test_gather_protocol_text_stops_at_its_deadline(monkeypatch):
    import time
    from chat_nextseek.reports import protocols as pr
    monkeypatch.setattr(pr, "extract_protocol_refs_from_metadata",
                        lambda m: [{"source": "protocol_name", "value": "P.1"}])

    def slow_fetch(config, refs, deadline=None):
        time.sleep(0.1)
        return {"P.1": {"ok": True, "data": {"data": {"attributes": {"content_blobs": [{"link": "http://x/b"}]}}}}}
    monkeypatch.setattr(pr, "fetch_protocols", slow_fetch)
    calls = []
    monkeypatch.setattr(pr.requests.Session, "get", lambda self, *a, **k: calls.append(k) or None)
    out = pr.gather_protocol_text(_Cfg(), {}, budget_s=0.05)
    assert calls == []                      # past the deadline: no download starts
    assert out["text"] == ""
    assert any("deadline" in r for r in out["status"]["failure_reasons"])


def test_download_timeout_is_cut_to_the_time_left(monkeypatch, tmp_path):
    import time
    from chat_nextseek.reports import protocols as pr
    seen = []

    class R:
        status_code = 404
        headers = {}
        content = b""
    monkeypatch.setattr(pr.requests.Session, "get", lambda self, url, timeout=None, **k: seen.append(timeout) or R())
    payload = {"P.1": {"ok": True, "data": {"data": {"attributes": {"content_blobs": [{"link": "http://x/b"}]}}}}}
    pr.download_and_extract_protocol_blobs(payload, tmp_path, deadline=time.monotonic() + 5)
    assert seen and all(0 < t <= 5 for t in seen)


def test_configure_run_records_the_user_message_count_for_the_launch_gate(tmp_path):
    state = _configure_run_state(tmp_path, {})
    state["messages"] = [{"role": "user", "content": "run it"},
                         {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "{}"}]},
                         {"role": "user", "content": "yes"}]
    out = json.loads(at.tool_configure_run(_Cfg(), state, {"pipeline_key": "smrnaseq",
                                                           "params": {"mirtrace_species": "hsa"}}, str(tmp_path)))
    assert out["ok"] is True, out
    assert state["launch_built_at_user_msgs"] == 2
