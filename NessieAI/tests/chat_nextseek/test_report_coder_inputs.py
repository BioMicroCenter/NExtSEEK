"""What the report coder is handed on the code path (more than 10 samples).

The code path once gave the coder the metadata only: the protocol documents the samples cite were fetched and their
text extracted, then dropped, so a GEO package's protocol fields held document names or nothing. A field whose
values sit on a related sample type, and only on some samples, showed the coder blank examples.
"""
from unittest.mock import MagicMock, patch

from chat_nextseek.agents import reporter as reporter_mod
from chat_nextseek.reports import outputs as outmod
from chat_nextseek.schemas import ReportCoderOutput


def _sop(title: str) -> dict:
    return {"ok": True, "status_code": 200, "data": {"data": {"id": "7", "type": "sops", "attributes": {"title": title}}}}


_MISSING = {"ok": False, "status_code": 404, "data": {"errors": [{"title": "SOP not found"}]}}


def _two_type_metadata(n: int, *, filled_child: int) -> dict:
    """n sequencing samples, each with one child analysis sample; only the LAST ``filled_child`` children carry
    ``RefAssembly`` (so the first five, the profile's examples, are blank)."""
    seq = [{"metadata": {"UID": f"SEQ-{i}", "Protocol": "P-LIB"}} for i in range(n)]
    child = [{"metadata": {"UID": f"AN-{i}", "Parent": f"SEQ-{i}",
                           "RefAssembly": "ASM-0042.1" if i >= n - filled_child else ""}} for i in range(n)]
    return {"data": {"data": [{"sample_type": "D.SEQ", "samples": seq}, {"sample_type": "A.ANL", "samples": child}]}}


def _run_coder_agent(**kwargs):
    cfg = MagicMock()
    cfg.REPORT_CODER_SYSTEM_PROMPT = "sys"
    cfg.LOG_DIR = "/tmp"
    cfg.get_agent_model.return_value = (MagicMock(), "model", 16000)
    seen = {}

    def fake(**kw):
        seen["messages"] = kw["messages"]
        return ReportCoderOutput(extraction_code="result = {}")

    with patch.object(reporter_mod, "call_llm_structured", side_effect=lambda **kw: fake(**kw)), \
         patch.object(reporter_mod, "log_prompt", lambda *a, **k: None):
        reporter_mod.report_coder_agent(cfg, user_query="make a submission", report_type="GEO",
                                        template={"samples": [{}]}, **kwargs)
    return "\n".join(m["content"] for m in seen["messages"])


# ── protocol documents reach the coder ────────────────────────────────────────────────────────────────────────────

def test_the_coder_prompt_carries_each_cited_documents_title_and_text():
    prompt = _run_coder_agent(
        metadata=_two_type_metadata(12, filled_child=3),
        protocols={"P-LIB": _sop("Bead capture library method"), "P-ALN": _sop("Read alignment guide")},
        protocol_files={"P-LIB": [{"filename": "lib.pdf", "text": "Beads are loaded into wells, then lysed."}],
                        "P-ALN": [{"filename": "aln.pdf", "text": "Reads are aligned with a splice-aware aligner."}]},
    )
    assert "Bead capture library method" in prompt and "Beads are loaded into wells, then lysed." in prompt
    assert "Read alignment guide" in prompt and "splice-aware aligner" in prompt


def test_a_reference_the_catalog_does_not_hold_is_named_as_not_found_and_carries_no_text():
    prompt = _run_coder_agent(
        metadata=_two_type_metadata(12, filled_child=3),
        protocols={"P-LIB": _sop("Bead capture library method"), "31415926": _MISSING,
                   "P-ZIP": _sop("Archive of forms")},
        protocol_files={"P-LIB": [{"filename": "lib.pdf", "text": "Beads are loaded."}],
                        "P-ZIP": [{"filename": "forms.zip", "text": None}]},
    )
    line = next(ln for ln in prompt.splitlines() if "31415926" in ln)
    assert "not found" in line.lower()
    zip_line = next(ln for ln in prompt.splitlines() if "Archive of forms" in ln)
    assert "no text" in zip_line.lower()


def test_protocol_text_in_the_coder_prompt_is_capped():
    big = "x" * 200_000
    prompt = _run_coder_agent(
        metadata=_two_type_metadata(12, filled_child=3),
        protocols={f"P-{i}": _sop(f"Doc {i}") for i in range(4)},
        protocol_files={f"P-{i}": [{"filename": f"d{i}.pdf", "text": big}] for i in range(4)},
    )
    assert prompt.count("x" * 1000) * 1000 <= reporter_mod._CODER_PROTOCOL_TEXT_CAP
    assert all(f"Doc {i}" in prompt for i in range(4))  # every title is still named


def test_no_protocols_adds_no_protocol_block():
    prompt = _run_coder_agent(metadata=_two_type_metadata(12, filled_child=3))
    assert "PROTOCOL DOCUMENTS" not in prompt


def test_the_code_path_hands_the_coder_the_reporter_contexts_protocols():
    protocols = {"P-LIB": _sop("Bead capture library method")}
    files = {"P-LIB": [{"filename": "lib.pdf", "text": "Beads are loaded."}]}
    md = _two_type_metadata(12, filled_child=3)
    code = ("rows=[{'*library name': s['metadata']['UID']} for g in data['data']['data'] "
            "if g['sample_type']=='D.SEQ' for s in g['samples']]\nresult={'samples': rows}\n")
    coder = MagicMock(return_value=ReportCoderOutput(extraction_code=code))
    outmod._produce_report_output(
        config=MagicMock(), user_query="GEO report", report_type_value="GEO",
        reporter_context={"protocols": protocols, "protocol_files": files}, template_for_llm={"samples": [{}]},
        metadata=md, report_writer_fn=MagicMock(), report_coder_fn=coder, log_dir="/tmp",
    )
    assert coder.call_args.kwargs["protocols"] == protocols
    assert coder.call_args.kwargs["protocol_files"] == files


# ── the field directory shows where values live ───────────────────────────────────────────────────────────────────

def test_the_field_directory_shows_a_value_held_only_by_a_related_types_later_samples():
    prompt = _run_coder_agent(metadata=_two_type_metadata(12, filled_child=3))
    line = next(ln for ln in prompt.splitlines() if ln.strip().startswith("RefAssembly "))
    assert "3/12" in line and "ASM-0042.1" in line


def test_the_field_directory_names_a_field_on_a_second_entity_too():
    md = {"data": {"data": [{"sample_type": "D.MSP", "samples": [
        {"metadata": {"UID": f"MS-{i}", "Instrument": "Orbitrap X" if i == 9 else None}} for i in range(10)]}]}}
    prompt = _run_coder_agent(metadata=md)
    line = next(ln for ln in prompt.splitlines() if ln.strip().startswith("Instrument "))
    assert "1/10" in line and "Orbitrap X" in line


# ── review round 1 (12-04) ────────────────────────────────────────────────────────────────────────────────────────

def test_only_a_404_is_called_not_found_and_any_other_failure_could_not_be_fetched():
    prompt = _run_coder_agent(
        metadata=_two_type_metadata(12, filled_child=3),
        protocols={"P-GONE": {"ok": False, "status_code": 404},
                   "P-SLOW": {"ok": False, "status_code": None, "error": "OUT_OF_TIME_NOT_SENT"},
                   "P-DENY": {"ok": False, "status_code": 403}},
    )
    lines = {ref: next(ln for ln in prompt.splitlines() if ln.startswith(f"- {ref}")) for ref in ("P-GONE", "P-SLOW", "P-DENY")}
    assert "not found" in lines["P-GONE"]
    for ref in ("P-SLOW", "P-DENY"):
        assert "could not be fetched" in lines[ref] and "not found" not in lines[ref]


def test_the_protocol_text_budget_is_shared_across_documents_not_spent_by_the_first():
    big = "y" * 30_000
    files = {f"P-{c}": [{"filename": f"{c}.pdf", "text": f"[{c}]" + big}] for c in "ABCD"}
    prompt = _run_coder_agent(metadata=_two_type_metadata(12, filled_child=3),
                              protocols={k: _sop(k) for k in files}, protocol_files=files)
    for c in "ABCD":
        assert f"[{c}]" in prompt  # every document's opening text is shown
    import re
    assert sum(len(run) for run in re.findall(r"y{100,}", prompt)) <= reporter_mod._CODER_PROTOCOL_TEXT_CAP


def test_the_field_directory_leaves_out_fields_empty_everywhere_and_says_so():
    md = {"data": {"data": [{"sample_type": "D.SEQ", "samples": [
        {"metadata": {"UID": f"S-{i}", "Unused": "", "Kit": "K1"}} for i in range(4)]}]}}
    prompt = _run_coder_agent(metadata=md)
    directory = prompt[prompt.index("FIELD DIRECTORY"):]
    assert "Unused" not in directory and "Kit 4/4" in directory
    assert "empty on every sample" in directory
