"""choose_params: the parameter-choice call, the menu check on its answer, and how configure_run
applies it. No model is called: a stand-in client returns the answer under test."""
import json
from types import SimpleNamespace

import pytest

from chat_nextseek.pipeline import agent_tools as at
from chat_nextseek.pipeline import param_choice as pc


class _Client:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def chat(self, **kw):
        self.calls.append(kw)
        if isinstance(self.answer, Exception):
            raise self.answer
        return SimpleNamespace(content=self.answer if isinstance(self.answer, str) else json.dumps(self.answer))


def _decide(answer, question="Which genes change between treated and control?"):
    client = _Client(answer)
    return pc.decide(client=client, model="m", budget=None, pipeline_key="rnaseq", payload="P",
                     question=question), client


THREE_PRIME = {
    "changes": [{"param": "extra_salmon_quant_args", "value": "--noLengthCorrection",
                 "reason": "QuantSeq 3' FWD reads only 3' ends", "evidence": "protocol: Lexogen QuantSeq 3' mRNA-Seq FWD"}],
    "asks": [],
    "summary": "3' tag library: no length correction.",
}


# --- the menu check on the model's answer ---

def test_a_valid_change_is_kept_with_its_reason_and_evidence():
    choice, client = _decide(THREE_PRIME)
    assert choice.ok and choice.dropped == []
    assert choice.changes == {"extra_salmon_quant_args": {
        "value": "--noLengthCorrection", "reason": "QuantSeq 3' FWD reads only 3' ends",
        "evidence": "protocol: Lexogen QuantSeq 3' mRNA-Seq FWD"}}
    sent = client.calls[0]
    assert sent["temperature"] == 0 and sent["messages"][0]["content"] == pc.SYSTEM_PROMPT
    assert "Which genes change" in sent["messages"][1]["content"]


def test_values_arrive_in_the_menus_type():
    choice, _ = _decide({"changes": [
        {"param": "pseudo_aligner_kmer_size", "value": "23", "reason": "50 bp reads", "evidence": "F_bp 50"},
        {"param": "skip_preseq", "value": "false", "reason": "low input", "evidence": "protocol"},
    ], "asks": []})
    assert choice.changes["pseudo_aligner_kmer_size"]["value"] == 23
    assert choice.changes["skip_preseq"]["value"] is False


@pytest.mark.parametrize("item,why", [
    ({"param": "bowtie_mode", "value": True, "reason": "x"}, "not in the rnaseq menu"),
    ({"param": "trimmer", "value": "cutadapt", "reason": "x"}, "must be one of"),
    ({"param": "additional_fasta", "value": "/net/ercc.fa", "reason": "ERCC"}, "only the user can give"),
    ({"param": "remove_ribo_rna", "value": True, "reason": ""}, "no reason"),
])
def test_an_invalid_change_is_dropped_and_reported(item, why):
    choice, _ = _decide({"changes": [item], "asks": []})
    assert choice.ok and choice.changes == {}
    assert len(choice.dropped) == 1 and why in choice.dropped[0]


def test_restating_a_default_is_not_a_change():
    choice, _ = _decide({"changes": [{"param": "aligner", "value": "star_salmon", "reason": "standard"}], "asks": []})
    assert choice.changes == {} and choice.dropped == []


def test_asks_are_kept_and_an_ask_about_an_unknown_param_dropped():
    choice, _ = _decide({"changes": [], "asks": [
        {"param": "additional_fasta", "question": "Where is the ERCC FASTA on Luria?", "why": "ERCC in protocol"},
        {"param": "nonsense", "question": "?", "why": ""},
        {"param": None, "question": "Is the UMI 6 or 8 nt?", "why": "protocol says UMI"},
    ]})
    assert [a["param"] for a in choice.asks] == ["additional_fasta", None]
    assert any("nonsense" in d for d in choice.dropped)


@pytest.mark.parametrize("answer,error", [
    ("not json at all", "usable JSON"),
    ({"changes": "x", "asks": []}, "must both be lists"),
    ({"changes": [{"param": "skip_qc", "value": True, "reason": "r"}] * (pc.MAX_CHANGES + 1), "asks": []},
     "not a choice"),
    (RuntimeError("503"), "model call failed"),
])
def test_a_failure_degrades_and_never_raises(answer, error):
    choice, _ = _decide(answer)
    assert choice.ok is False and error in choice.error and choice.changes == {}


def test_a_fenced_answer_still_parses():
    choice, _ = _decide("```json\n" + json.dumps(THREE_PRIME) + "\n```")
    assert "extra_salmon_quant_args" in choice.changes


def test_payload_puts_menu_then_digest_then_run():
    digest = {"n_uids": 2, "protocol_text_status": {"n_failed": 1, "n_protocols": 1, "failure_reasons": ["404"]}}
    facts = pc.run_facts([{"sample": "D.SEQ-1", "fastq_1": "a", "fastq_2": ""},
                          {"sample": "D.SEQ-2", "fastq_1": "b", "fastq_2": ""}])
    payload = pc.build_payload("rnaseq", digest, facts)
    assert payload.index("## PARAMETER MENU") < payload.index("## SAMPLE DIGEST") < payload.index("## RUN")
    assert pc.UNAVAILABLE_ADVICE in payload           # its own advice, not selection's fork advice
    assert "return each candidate as a fork" not in payload
    assert facts == {"n_samples": 2, "n_rows": 2, "read_layout": {"paired_end_rows": 0, "single_end_rows": 2}}


# --- the tool, and configure_run applying its answer ---

def _sheet(tmp_path, rows=("D.SEQ-1", "D.SEQ-2")):
    sheet = tmp_path / "samplesheet.csv"
    sheet.write_text("sample,fastq_1,fastq_2,strandedness\n" + "".join(f"{r},,,auto\n" for r in rows))
    return sheet


def _state(tmp_path, **extra):
    sheet = _sheet(tmp_path)
    return {"pipeline_key": "rnaseq", "bundle_key": "GRCm39", "messages": [{"role": "user", "content": "go"}],
            "artifacts": {"samplesheet": str(sheet), "base_dir": str(tmp_path)}, **extra}


class _Cfg:
    LOG_DIR = "/tmp"

    def __init__(self, answer):
        self.client = _Client(answer)

    def get_agent_model(self, key):
        assert key == "pipeline_agent"
        return self.client, "m", None


@pytest.fixture
def digest(monkeypatch):
    seen = {}

    def fake(config, uids, **kw):
        seen["uids"] = uids
        return {"n_uids": len(uids), "protocols": {"P1": {"attachments": [{"text": "Lexogen QuantSeq FWD"}]}}}
    monkeypatch.setattr(at, "build_sample_digest", fake)
    return seen


@pytest.fixture
def hermetic_schema(monkeypatch):
    monkeypatch.setattr(at, "check_params", lambda *a, **k: ([], None))
    monkeypatch.setattr(at, "check_reference_flags", lambda *a, **k: [])
    monkeypatch.setattr(at, "missing_required", lambda *a, **k: ([], None))


def test_choose_params_profiles_the_runs_own_samples(tmp_path, digest):
    state = _state(tmp_path)
    cfg = _Cfg(THREE_PRIME)
    out = json.loads(at.tool_choose_params(cfg, state, {"question": "which genes change?"}))
    assert out["ok"] is True and out["status"] == "chosen"
    assert digest["uids"] == ["D.SEQ-1", "D.SEQ-2"]
    assert out["changes"] == [{"param": "extra_salmon_quant_args", "value": "--noLengthCorrection", "default": "",
                               "reason": THREE_PRIME["changes"][0]["reason"],
                               "evidence": THREE_PRIME["changes"][0]["evidence"]}]
    assert "Lexogen QuantSeq FWD" in cfg.client.calls[0]["messages"][1]["content"]
    assert state["param_choice"]["samplesheet"] == state["artifacts"]["samplesheet"]


def test_choose_params_needs_the_question_and_a_samplesheet(tmp_path):
    assert json.loads(at.tool_choose_params(_Cfg({}), _state(tmp_path), {}))["ok"] is False
    state = _state(tmp_path)
    state["artifacts"].pop("samplesheet")
    assert "write_samplesheet" in json.loads(at.tool_choose_params(_Cfg({}), state, {"question": "q"}))["error"]


def test_choose_params_refuses_a_pipeline_without_a_menu(tmp_path):
    state = _state(tmp_path, pipeline_key="crisprseq")
    out = json.loads(at.tool_choose_params(_Cfg({}), state, {"question": "q"}))
    assert out["ok"] is False and "no parameter menu" in out["error"]


def test_a_failed_profile_leaves_the_defaults(tmp_path, monkeypatch):
    def boom(config, uids, **kw):
        raise at.DigestError("metadata fetch failed")
    monkeypatch.setattr(at, "build_sample_digest", boom)
    state = _state(tmp_path)
    out = json.loads(at.tool_choose_params(_Cfg(THREE_PRIME), state, {"question": "q"}))
    assert out["ok"] is True and out["status"] == "unavailable" and "metadata fetch failed" in out["reason"]
    assert state["param_choice"]["ok"] is False


def test_configure_run_refuses_until_choose_params_has_run(tmp_path, hermetic_schema):
    out = json.loads(at.tool_configure_run(_Cfg({}), _state(tmp_path), {"pipeline_key": "rnaseq"}, str(tmp_path)))
    assert out["ok"] is False and "choose_params" in out["error"]


def test_configure_run_applies_the_chosen_changes_and_reports_them(tmp_path, digest, hermetic_schema):
    state = _state(tmp_path)
    at.tool_choose_params(_Cfg(THREE_PRIME), state, {"question": "q"})
    out = json.loads(at.tool_configure_run(_Cfg({}), state, {"pipeline_key": "rnaseq", "params": {}}, str(tmp_path)))
    assert out["ok"] is True, out
    assert out["resolved_params"]["extra_salmon_quant_args"] == "--noLengthCorrection"
    assert out["param_changes"][0]["param"] == "extra_salmon_quant_args"
    assert "noLengthCorrection" in (tmp_path / "params.yml").read_text()


def test_a_value_the_agent_sends_wins_and_is_reported(tmp_path, digest, hermetic_schema):
    state = _state(tmp_path)
    at.tool_choose_params(_Cfg(THREE_PRIME), state, {"question": "q"})
    out = json.loads(at.tool_configure_run(_Cfg({}), state, {
        "pipeline_key": "rnaseq", "params": {"extra_salmon_quant_args": ""}}, str(tmp_path)))
    assert out["ok"] is True, out
    assert out["resolved_params"]["extra_salmon_quant_args"] == ""
    assert out["param_changes_overridden"] == [
        {"param": "extra_salmon_quant_args", "chosen": "--noLengthCorrection", "sent": ""}]


def test_open_questions_hold_configure_run_until_the_user_replies(tmp_path, digest, hermetic_schema):
    state = _state(tmp_path)
    ask = {"changes": [{"param": "extra_salmon_quant_args", "value": "", "reason": "TruSeq Stranded mRNA, full length"}],
           "asks": [{"param": "additional_fasta", "question": "Where is the ERCC FASTA?",
                                    "why": "ERCC spike-ins in the protocol"}]}
    out = json.loads(at.tool_choose_params(_Cfg(ask), state, {"question": "q"}))
    assert out["asks"] and "STOP" in out["message"]
    held = json.loads(at.tool_configure_run(_Cfg({}), state, {"pipeline_key": "rnaseq"}, str(tmp_path)))
    assert held["ok"] is False and held["needs_user_input"] == ["additional_fasta"]
    assert "ERCC FASTA" in held["ask_the_user"]
    state["messages"].append({"role": "user", "content": "skip the spike-ins"})
    out = json.loads(at.tool_configure_run(_Cfg({}), state, {"pipeline_key": "rnaseq"}, str(tmp_path)))
    assert out["ok"] is True, out


def test_a_rebuilt_samplesheet_needs_a_new_choice(tmp_path, digest, hermetic_schema):
    state = _state(tmp_path)
    at.tool_choose_params(_Cfg(THREE_PRIME), state, {"question": "q"})
    rebuilt = tmp_path / "rebuilt"
    rebuilt.mkdir()
    state["artifacts"]["samplesheet"] = str(_sheet(rebuilt))
    out = json.loads(at.tool_configure_run(_Cfg({}), state, {"pipeline_key": "rnaseq"}, str(tmp_path)))
    assert out["ok"] is False and "choose_params" in out["error"]


def test_resolve_samples_points_a_menu_pipeline_at_choose_params(monkeypatch):
    monkeypatch.setattr(at, "fetch_reporter_metadata", lambda config, uids: {"ok": True, "uids": list(uids)})
    monkeypatch.setattr(at, "annotate_metadata_with_sampletypes", lambda config, raw: raw)
    monkeypatch.setattr(at, "enumerate_lineage_leaves", lambda annotated, accepted_types=None: [
        {"uid": "D.SEQ-1", "sample_type": "D.SEQ", "assay": "", "source_uid": "D.SEQ-1", "metadata": {}}])
    monkeypatch.setattr(at, "build_metadata_summary", lambda x: {"by_sample_type": {}, "_uid_index": {}})
    monkeypatch.setattr(at, "filter_summary_to_sequencing_lineage", lambda s: s)
    out = json.loads(at.tool_resolve_samples(SimpleNamespace(LOG_DIR="/tmp"), {}, {},
                                             {"kind": "explicit_uids", "uids": ["D.SEQ-1"]}, "rnaseq"))
    assert out["parameter_choice"] == "choose_params"


# --- every pipeline: must_choose, the template's narrower options, kept answers, typed values ---

from chat_nextseek.seqera import param_menu as pm  # noqa: E402


def test_a_must_choose_param_left_unset_is_named():
    assert [n for n, _ in pm.unchosen("chipseq", {})] == ["read_length"]
    assert pm.unchosen("chipseq", {"read_length": 75}) == []
    assert pm.unchosen("chipseq", {"macs_gsize": 2.7e9}) == []          # the other way to a genome size
    assert [n for n, _ in pm.unchosen("scrnaseq", {})] == ["protocol"]   # 'auto' stops a simpleaf run
    # Lab rule: every rnaseq run settles 3' tag versus full length, and the empty value is an answer.
    assert [n for n, _ in pm.unchosen("rnaseq", {})] == ["extra_salmon_quant_args"]
    assert pm.unchosen("rnaseq", {"extra_salmon_quant_args": ""}) == []
    assert pm.unchosen("rnaseq", {"extra_salmon_quant_args": "--noLengthCorrection"}) == []
    # rnafusion 4.2.0 defaults genomes_base to an S3 copy: the run must name the Luria bundle.
    assert [n for n, _ in pm.unchosen("rnafusion", {})] == ["genomes_base"]
    assert pm.unchosen("rnafusion", {"genomes_base": "/net/refs/rnafusion"}) == []


def test_blank_is_a_choice_must_be_a_boolean(tmp_path, monkeypatch):
    bad = {"params": {"x": {"type": "string", "risk": "silent", "does": "a flag", "default": "",
                            "must_choose": {"why": "w", "blank_is_a_choice": "yes"}}}}
    monkeypatch.setattr(pm, "MENU_DIR", tmp_path)
    (tmp_path / "demo.json").write_text(json.dumps(bad))
    pm.load_menu.cache_clear()
    try:
        with pytest.raises(pm.ParamMenuError, match="blank_is_a_choice"):
            pm.load_menu("demo")
    finally:
        pm.load_menu.cache_clear()


def test_a_must_choose_default_backed_by_evidence_counts_as_chosen():
    """raredisease's analysis_type defaults to wgs and must be chosen: a whole-genome cohort's wgs
    is kept as a choice, or configure_run would ask about every whole-genome run."""
    choice = pc.check_proposals("raredisease", {"changes": [
        {"param": "analysis_type", "value": "wgs", "reason": "LibraryStrategy WGS"}], "asks": []})
    assert choice.changes["analysis_type"]["value"] == "wgs"
    assert pm.unchosen("raredisease", {"analysis_type": "wgs"}) == []


def test_a_value_the_template_does_not_offer_is_dropped():
    """methylseq's schema lists four aligners; the launcher offers only the template's two."""
    choice = pc.check_proposals("methylseq", {"changes": [
        {"param": "aligner", "value": "bismark_hisat", "reason": "splice-aware"}], "asks": []})
    assert choice.changes == {} and "not offered here" in choice.dropped[0]


def _menu_state(tmp_path, key, header, rows, **choice):
    sheet = tmp_path / "samplesheet.csv"
    sheet.write_text(header + "\n" + "".join(r + "\n" for r in rows))
    return {"pipeline_key": key, "bundle_key": "GRCh38", "messages": [{"role": "user", "content": "go"}],
            "artifacts": {"samplesheet": str(sheet), "base_dir": str(tmp_path)},
            "param_choice": {"pipeline_key": key, "samplesheet": str(sheet), "ok": True,
                             "changes": {}, "asks": [], **choice}}


def test_configure_run_asks_for_an_unchosen_must_choose_param(tmp_path, hermetic_schema):
    state = _menu_state(tmp_path, "chipseq", "sample,fastq_1,fastq_2,replicate,antibody,control,control_replicate",
                        ["S1,,,1,H3K27ac,,"])
    out = json.loads(at.tool_configure_run(_Cfg({}), state, {"pipeline_key": "chipseq"}, str(tmp_path)))
    assert out["ok"] is False and out["needs_user_input"] == ["read_length"]


def test_configure_run_asks_where_rnafusions_reference_bundle_is(tmp_path, hermetic_schema):
    """rnafusion 4.2.0's genomes_base defaults to the public S3 copy, which a Luria job would
    download on every run; configure_run asks for the Luria copy until one is sent."""
    state = _menu_state(tmp_path, "rnafusion", "sample,fastq_1,fastq_2,strandedness", ["S1,,,reverse"])
    out = json.loads(at.tool_configure_run(_Cfg({}), state, {"pipeline_key": "rnafusion"}, str(tmp_path)))
    assert out["ok"] is False and out["needs_user_input"] == ["genomes_base"], out
    assert "S3" in out["ask_the_user"] and out["ask_the_user"].endswith("Where is it on Luria?")
    out = json.loads(at.tool_configure_run(_Cfg({}), state, {
        "pipeline_key": "rnafusion", "params": {"genomes_base": "/net/refs/rnafusion"}}, str(tmp_path)))
    assert "genomes_base" not in (out.get("needs_user_input") or []), out


def test_chosen_numbers_and_booleans_reach_params_yml_typed(tmp_path, hermetic_schema):
    """A model's "75" or "true" must not reach nf-schema as a string."""
    state = _menu_state(tmp_path, "methylseq", "sample,fastq_1,fastq_2,genome", ["S1,,,"],
                        changes={"rrbs": {"value": True, "reason": "MspI RRBS", "evidence": "SequencingType"}})
    out = json.loads(at.tool_configure_run(_Cfg({}), state, {"pipeline_key": "methylseq",
                                                             "params": {"min_depth": "3"}}, str(tmp_path)))
    assert out["ok"] is True, out
    assert out["resolved_params"]["rrbs"] is True
    if "min_depth" in pm.menu_params("methylseq") and "min_depth" not in at.load_pipeline_context("methylseq")["params"]:
        assert out["resolved_params"]["min_depth"] == 3


def test_an_answer_the_agent_sent_is_kept_for_later_calls(tmp_path, hermetic_schema):
    state = _menu_state(tmp_path, "chipseq", "sample,fastq_1,fastq_2,replicate,antibody,control,control_replicate",
                        ["S1,,,1,H3K27ac,,"])
    first = json.loads(at.tool_configure_run(_Cfg({}), state, {
        "pipeline_key": "chipseq", "params": {"read_length": 75}}, str(tmp_path)))
    assert first["ok"] is True, first
    again = json.loads(at.tool_configure_run(_Cfg({}), state, {
        "pipeline_key": "chipseq", "params": {"narrow_peak": True}}, str(tmp_path)))
    assert again["ok"] is True, again
    assert again["resolved_params"]["read_length"] == 75 and again["resolved_params"]["narrow_peak"] is True


def test_with_umi_is_refused_for_a_paired_end_samplesheet():
    """Lab rule: UMIs are handled for single-end libraries only."""
    pe = [{"sample": "A", "fastq_1": "/net/a_R1.fastq.gz", "fastq_2": "/net/a_R2.fastq.gz"}]
    se = [{"sample": "B", "fastq_1": "/net/b.fastq.gz", "fastq_2": ""}]
    errs = at._rnaseq_paired_umi_errors(True, pe + se)
    assert len(errs) == 1 and "single-end" in errs[0] and "A" in errs[0]
    assert at._rnaseq_paired_umi_errors("true", pe)
    assert at._rnaseq_paired_umi_errors(True, se) == []
    assert at._rnaseq_paired_umi_errors(False, pe) == []
    assert at._rnaseq_paired_umi_errors(True, [{"sample": "SRR1", "fastq_1": "", "fastq_2": ""}]) == []
