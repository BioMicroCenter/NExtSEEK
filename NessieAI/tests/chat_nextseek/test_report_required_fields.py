"""Every required field a submission package leaves empty is named to the user, on both paths.

A GEO package once came back with its extract protocol, data processing step and genome build empty, and the reply
said nothing about it. Required fields are read off the template (one leading ``*``), so GEO, SRA and PRIDE count.
"""
from unittest.mock import MagicMock

from chat_nextseek.reports import outputs as outmod
from chat_nextseek.schemas import ReportCoderOutput, ReportWriterOutput, ReportWriterOutputGEO


def _metadata(n: int) -> dict:
    return {"data": {"data": [{"sample_type": "D.SEQ", "samples": [{"metadata": {"UID": f"SEQ-{i}"}} for i in range(n)]}]}}


_GEO_TEMPLATE = {
    "study": {"*title": None, "*summary (abstract)": None, "contributor": []},
    "samples": [{"*library name": None, "*raw file": None, "**tissue": None, "description": None}],
    "protocols": {"growth protocol": None, "*extract protocol": None, "*genome build/assembly": None},
}


def _geo_code(extract: str | None, raw_missing: int) -> str:
    return (
        "rows=[]\n"
        "for g in data['data']['data']:\n"
        "    if g['sample_type']=='D.SEQ':\n"
        "        for i, s in enumerate(g['samples']):\n"
        f"            rows.append({{'*library name': s['metadata']['UID'], '*raw file': None if i < {raw_missing} else 'r.fq'}})\n"
        f"result={{'study': {{'*title': 'T', '*summary (abstract)': 'S', 'contributor': []}}, 'samples': rows,\n"
        f"        'protocols': {{'growth protocol': None, '*extract protocol': {extract!r}, '*genome build/assembly': ''}}}}\n"
    )


def test_required_fields_the_code_path_left_empty_are_named_in_the_reply_and_notes():
    md = _metadata(12)
    coder = MagicMock(return_value=ReportCoderOutput(extraction_code=_geo_code(None, raw_missing=2)))
    out = outmod._produce_report_output(
        config=MagicMock(), user_query="GEO report", report_type_value="GEO", reporter_context={},
        template_for_llm=_GEO_TEMPLATE, metadata=md, report_writer_fn=MagicMock(), report_coder_fn=coder,
        log_dir="/tmp",
    )
    for said in (out.narrative, out.notes):
        assert "extract protocol" in said and "genome build/assembly" in said
        assert "raw file (2 of 12 samples)" in said
        assert "growth protocol" not in said and "summary" not in said and "tissue" not in said


def test_a_package_with_every_required_field_filled_adds_no_flag():
    md = _metadata(12)
    code = _geo_code("Total RNA.", raw_missing=0).replace("'*genome build/assembly': ''", "'*genome build/assembly': 'ASM-1'")
    coder = MagicMock(return_value=ReportCoderOutput(extraction_code=code))
    out = outmod._produce_report_output(
        config=MagicMock(), user_query="GEO report", report_type_value="GEO", reporter_context={},
        template_for_llm=_GEO_TEMPLATE, metadata=md, report_writer_fn=MagicMock(), report_coder_fn=coder,
        log_dir="/tmp",
    )
    assert "left empty" not in (out.narrative or "") and "left empty" not in (out.notes or "")


def test_the_writer_path_is_flagged_too_on_another_report_type():
    """Ten or fewer samples take the writer; an SRA biosample row missing a required field is named the same way."""
    template = {"biosamples": [{"*sample_name": None, "*organism": None, "sample_title": None}]}
    written = ReportWriterOutput(report_type="SRA", report={"biosamples": [
        {"*sample_name": "a", "*organism": "Mus musculus"}, {"*sample_name": "b", "*organism": None}]},
        narrative="SRA package.", notes="")
    out = outmod._produce_report_output(
        config=MagicMock(), user_query="SRA report", report_type_value="SRA", reporter_context={},
        template_for_llm=template, metadata={"data": {"data": []}},
        report_writer_fn=MagicMock(return_value=written), report_coder_fn=MagicMock(), log_dir="/tmp",
    )
    assert "organism (1 of 2 samples)" in out.narrative and "sample_name" not in out.narrative
    assert out.narrative.startswith("SRA package.")


def test_the_geo_model_keeps_its_type_when_flagged():
    written = ReportWriterOutputGEO(report_type="GEO", report={"protocols": {"*extract protocol": None}},
                                    narrative="GEO package.", notes="")
    out = outmod._produce_report_output(
        config=MagicMock(), user_query="GEO report", report_type_value="GEO", reporter_context={},
        template_for_llm={"protocols": {"*extract protocol": None}}, metadata={"data": {"data": []}},
        report_writer_fn=MagicMock(return_value=written), report_coder_fn=MagicMock(), log_dir="/tmp",
    )
    assert isinstance(out, ReportWriterOutputGEO) and "extract protocol" in out.narrative


# ── review round 1 (12-04) ────────────────────────────────────────────────────────────────────────────────────────

def test_a_field_written_under_its_bare_name_counts_as_filled():
    """The exporters accept the key without its '*', so the flag must too."""
    template = {"samples": [{"*library name": None}], "protocols": {"*extract protocol": None}}
    missing = outmod._required_left_empty({"samples": [{"library name": "L1"}],
                                           "protocols": {"extract protocol": "Total RNA."}}, template)
    assert missing == []


def test_a_placeholder_list_of_empty_terms_counts_as_empty():
    """PRIDE's template seeds a term list whose every value is null; the exporter writes that cell blank."""
    template = {"sample_metadata": [{"*species": [{"cv_label": None, "name": None}]}]}
    report = {"sample_metadata": [{"*species": [{"cv_label": None, "accession": None, "name": None, "value": None}]},
                                  {"*species": [{"cv_label": "NEWT", "name": "Homo sapiens"}]}]}
    assert outmod._required_left_empty(report, template) == ["species (1 of 2 samples)"]


def test_a_row_section_with_no_rows_is_named():
    template = {"biosamples": [{"*sample_name": None, "sample_title": None}], "libraries": [{"title": None}]}
    assert outmod._required_left_empty({"biosamples": []}, template) == ["biosamples (no rows)"]


def test_a_field_listed_twice_in_a_template_is_named_once():
    template = {"file_mapping": [{"*file_id": None}], "sample_metadata": [{"*file_id": None}]}
    report = {"file_mapping": [{"*file_id": None}], "sample_metadata": [{"*file_id": None}]}
    assert outmod._required_left_empty(report, template) == ["file_id (1 of 1 samples)"]
