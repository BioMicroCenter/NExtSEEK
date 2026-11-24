"""The SOP a reingest build writes for an nf-core run, names in every Protocol cell, and
upload-reingest creates in SEEK before the samples (NessieAI/ns/reingest/protocol_sop.py)."""
from __future__ import annotations

import io
import re
import zipfile
from unittest.mock import MagicMock, patch

import openpyxl
import pytest

from NessieAI.ns.reingest import build_records, manifest, maps, protocol_sop, upload
from NessieAI.ns.reingest import store as store_mod
from NessieAI.tests.ns.reingest.test_upload_assays import (  # noqa: F401 -- fixture
    PAIRS, TO_CREATE, _record, _run, env,
)

VERSIONS = {"Nextflow": "25.10.2", "nf-core/rnaseq": "v3.22.2-g3816d48", "fastqc": "0.12.1",
            "trimgalore": "0.6.10", "cutadapt": "4.9", "star": "2.7.11b", "salmon": "1.10.3",
            "picard": "3.1.1", "rseqc": "5.0.2", "qualimap": "2.3", "samtools": "1.21",
            "bioconductor-tximeta": "1.20.1", "bioconductor-deseq2": "1.46.0", "r-base": "4.4.2",
            "pigz": "2.8", "gawk": "5.1.0"}
PARAMS = {"aligner": "star_salmon", "pseudo_aligner": "salmon", "trimmer": "trimgalore",
          "min_trimmed_reads": 10000, "with_umi": False, "genome": None,
          "trace_report_suffix": "2025-03-14_09-30-00",
          "extra_salmon_quant_args": "--noLengthCorrection",
          "fasta": "/net/site/home/someone/Genomes/mm39_ens113/Mus_musculus.GRCm39.dna.primary_assembly.fa",
          "gtf": "/net/site/home/someone/Genomes/mm39_ens113/Mus_musculus.GRCm39.113.gtf"}
TITLE = "P.XYZ-250314-V1_nf-core-rnaseq-3.22.2.docx"


def _code(uid):
    hit = re.match(r"^[A-Z]+\.[A-Z]+-\d{6}([A-Z]+)-", uid)
    return hit.group(1) if hit else None


def _run_manifest(uids=("D.SEQ-250301XYZ-1", "D.SEQ-250301XYZ-2"), *, name="nf-core/rnaseq",
                  version="v3.22.2-g3816d48", params=None):
    return manifest.RunManifest(
        run_dir="/net/cluster/runs/r", params=dict(PARAMS if params is None else params),
        software_versions=dict(VERSIONS),
        pipeline=manifest.PipelineInfo(name=name, version=version, nextflow_version="25.10.2"),
        samples=[manifest.SampleRecord(nfcore_sample=f"S{i}", d_seq_uid=u,
                                       uid_resolution=manifest.RESOLUTION_LAUNCH_RECORD)
                 for i, u in enumerate(uids)])


def _build(run=None, existing=None, **kw):
    run = run or _run_manifest()
    return protocol_sop.build(run, maps.load(run.pipeline.name), code_of=_code,
                              existing=existing or (lambda titles: {}), **kw)


def _text(docx: bytes) -> str:
    xml = zipfile.ZipFile(io.BytesIO(docx)).read("word/document.xml").decode()
    return " ".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", xml))


# --- the document --------------------------------------------------------------------------

def test_the_rnaseq_sop_reads_as_a_house_methods_paragraph():
    sop = _build()
    assert sop.title == TITLE
    text = _text(sop.docx)
    for phrase in ("nf-core/rnaseq version 3.22.2 (Nextflow 25.10.2; https://nf-co.re/rnaseq/3.22.2)",
                   "FastQC 0.12.1", "Trim Galore 0.6.10 (Cutadapt 4.9)", "fewer than 10,000 reads",
                   "STAR 2.7.11b", "Salmon 1.10.3", "--noLengthCorrection",
                   "the GRCm39 genome (Mus_musculus.GRCm39.dna.primary_assembly.fa)",
                   "Mus_musculus.GRCm39.113.gtf", "Picard 3.1.1", "DESeq2 1.46.0 (R 4.4.2)"):
        assert phrase in text, phrase


def test_the_sop_names_reference_files_by_file_name_only():
    text = _text(_build().docx)
    assert "/net/" not in text and "someone" not in text


def test_settings_list_what_the_run_set_and_leave_out_false_and_unset():
    paras = _build().paragraphs
    settings = next(p for p in paras if p.startswith("Run settings:"))
    assert "min_trimmed_reads=10000" in settings
    assert "with_umi" not in settings  # False
    assert "remove_ribo_rna" not in settings  # unset


def test_plumbing_tools_are_left_out_of_the_versions():
    versions = next(p for p in _build().paragraphs if p.startswith("Software versions:"))
    assert "salmon 1.10.3" in versions
    assert "pigz" not in versions and "gawk" not in versions and "Nextflow" not in versions


def test_the_same_run_gives_byte_identical_documents():
    assert _build().docx == _build().docx


def test_a_pipeline_without_its_own_paragraph_gets_the_generic_one():
    run = _run_manifest(name="nf-core/sarek", version="3.10.0",
                        params={"trace_report_suffix": "2026-02-01_10-00-00", "genome": "GATK.GRCh38"})
    text = _text(_build(run).docx)
    assert "Data were processed with nf-core/sarek version 3.10.0" in text
    assert "https://nf-co.re/sarek/3.10.0" in text


# --- the title -------------------------------------------------------------------------------

def test_parents_of_two_labs_or_none_take_the_core_code():
    assert _build(_run_manifest(("D.SEQ-250301XYZ-1", "D.SEQ-250301ABC-2"))).title.startswith("P.BMC-")
    assert _build(_run_manifest(("D.SEQ-EXAMPLE-1",))).title.startswith("P.BMC-")


def test_an_identical_sop_in_seek_is_reused():
    first = _build()
    again = _build(existing=lambda titles: {titles[0]: [(42, first.sha1)]})
    assert (again.title, again.reuse_id) == (TITLE, 42)


def test_a_title_held_by_another_document_takes_the_next_version():
    sop = _build(existing=lambda titles: {titles[0]: [(42, "0" * 40)]})
    assert sop.title == TITLE.replace("-V1_", "-V2_") and sop.reuse_id is None


def test_the_title_match_is_case_blind_as_graph_sync_is():
    sop = _build(existing=lambda titles: {titles[0].upper(): [(42, "0" * 40)]})
    assert "-V2_" in sop.title


def test_a_sop_this_upload_made_keeps_its_title_before_seek_hashes_it():
    sop = _build(existing=lambda titles: {titles[0]: [(42, None)]}, confirmed={TITLE: 42})
    assert (sop.title, sop.reuse_id) == (TITLE, 42)


def test_every_version_taken_refuses():
    with pytest.raises(protocol_sop.SopTitlesExhausted):
        _build(existing=lambda titles: {t: [(1, "x")] for t in titles})


def test_no_sop_for_a_run_outside_nf_core_or_with_no_start_date():
    assert _build(_run_manifest(name="my-lab/rnaseq")) is None
    assert _build(_run_manifest(params={"aligner": "star_salmon"})) is None


# --- the build -------------------------------------------------------------------------------

@pytest.mark.django_db
@patch("nextseek_api.services.context_catalog._sample_type_rows")
def test_the_build_writes_the_sop_and_names_it_in_every_protocol_cell(rows, tmp_path, monkeypatch):
    from NessieAI.tests.ns.reingest import test_build_upload_manifest as tbm

    rows.return_value = [tbm._A_ALN_ROW, tbm._A_GEX_ROW]
    mid = tbm._save_manifest(tmp_path, monkeypatch)
    run = store_mod.load_manifest(mid)
    run.params.update(trace_report_suffix="2025-03-14_09-30-00")
    run.software_versions = dict(VERSIONS)
    run.pipeline.version = "v3.22.2-g3816d48"
    mid = store_mod.save_manifest(run)
    asked = []
    monkeypatch.setattr("nextseek_api.services.reingest_lookups.sops_by_titles_strict",
                        lambda titles: asked.append(titles) or {})
    # The run date also names the A.GEX row (gex_<date>_<n>), which counts existing Names.
    monkeypatch.setattr("nextseek_api.services.reingest_lookups.next_name_ordinal_strict",
                        lambda sample_type, prefix: 1)

    result = tbm._dispatch("build-upload-xlsx", {"manifest_id": mid, "mode": "new"},
                           outputs_dir=str(tmp_path))

    title = "P.BMC-250314-V1_nf-core-rnaseq-3.22.2.docx"  # D.SEQ-EXAMPLE-1 names no lab
    assert asked and asked[0][0] == title
    docx = open(result["saved_files"]["reingest_protocol_sop"], "rb").read()
    assert "nf-core/rnaseq version 3.22.2" in _text(docx)
    for key in ("reingest_A_ALN", "reingest_A_GEX"):
        ws = openpyxl.load_workbook(result["saved_files"][key])["Samples"]
        assert set(tbm._cell_by_header(ws, "Protocol").values()) == {title}
    for stored in result["builds"]:
        assert stored["protocol_sop"]["title"] == title
        assert stored["protocol_sop"]["sha256"] == protocol_sop.hashlib.sha256(docx).hexdigest()
        assert stored["protocol_sop"]["reuse_id"] is None
    assert title in result["reply"] and "creates it in SEEK" in result["reply"]


# --- the upload --------------------------------------------------------------------------------

def _with_sop(env, *, data=b"sop-bytes", title=TITLE, **extra):
    path = env / "reingest_protocol_sop.docx"
    path.write_bytes(data)
    sop = {"title": title, "path": str(path), "sha256": build_records.sha256_of(str(path)),
           "sha1": protocol_sop.hashlib.sha1(data).hexdigest(), "reuse_id": None}
    return _record(env, protocol_sop=sop, **extra), sop


def _run_sop(record, create_sop, **kw):
    return upload.run(build_ids_raw=record["build_id"], user=_run.__globals__["USER"],
                      upload_context=_run.__globals__["CTX"],
                      dispatch=kw.pop("dispatch", MagicMock(return_value="job-1")),
                      stage=_run.__globals__["_copy_stage"], chat_turn=lambda: _run.__globals__["NOW"],
                      turn_delivered=lambda task_id: True, create_protocol_sop=create_sop, **kw)


def test_the_sop_is_created_once_before_any_job(env):
    record, sop = _with_sop(env)
    order = []
    create_sop = MagicMock(side_effect=lambda **kw: order.append("sop") or 77)
    dispatch = MagicMock(side_effect=lambda **kw: order.append("job") or "job-1")
    out = _run_sop(record, create_sop, dispatch=dispatch)
    create_sop.assert_called_once()
    assert create_sop.call_args.kwargs == {"title": TITLE, "path": sop["path"],
                                           "sha1": sop["sha1"], "project_id": 14}
    assert order[0] == "sop" and "job" in order
    assert out["protocol_sops"] == {TITLE: 77}
    assert f"{TITLE} (SOP 77)" in out["reply"]


def test_a_failed_sop_create_refuses_with_nothing_started(env):
    record, _ = _with_sop(env)
    dispatch = MagicMock()
    create_sop = MagicMock(side_effect=upload.SopCreateRefused("a different document holds it"))
    with pytest.raises(upload.UploadRefused) as caught:
        _run_sop(record, create_sop, dispatch=dispatch)
    assert "a different document holds it" in str(caught.value)
    dispatch.assert_not_called()


def test_a_server_without_the_seam_refuses_a_build_that_names_a_sop(env):
    record, _ = _with_sop(env)
    with pytest.raises(upload.UploadRefused) as caught:
        _run_sop(record, None)
    assert "cannot create the protocol SOP" in str(caught.value)


def test_a_changed_sop_document_is_refused_before_anything(env):
    record, sop = _with_sop(env)
    open(sop["path"], "wb").write(b"tampered")
    create_sop = MagicMock()
    with pytest.raises(upload.UploadRefused) as caught:
        _run_sop(record, create_sop)
    assert "protocol SOP document changed" in str(caught.value)
    create_sop.assert_not_called()


def test_the_rebuild_after_the_assays_is_told_the_sop_is_this_calls(env, monkeypatch):
    record, sop = _with_sop(env, assays_to_create=TO_CREATE, parent_assays=PAIRS)
    monkeypatch.setattr(upload.workbook_diff, "assay_only_changes", lambda a, b, ids: [])
    seen = {}

    def rebuild(rec, confirmed_sops=None):
        seen["confirmed"] = confirmed_sops
        return [_record(env, name="reingest_A_ALN_rebuilt", data=b"rebuilt", protocol_sop=sop,
                        rebuilt_from=rec["build_id"], parent_assays=[dict(PAIRS[0], assay_id=900)])]

    _run_sop(record, MagicMock(return_value=77), create_study_assay=MagicMock(return_value=900),
             rebuild=rebuild)
    assert seen["confirmed"] == {TITLE: 77}


def test_a_rebuild_naming_a_different_sop_is_refused(env, monkeypatch):
    record, sop = _with_sop(env, assays_to_create=TO_CREATE, parent_assays=PAIRS)
    monkeypatch.setattr(upload.workbook_diff, "assay_only_changes", lambda a, b, ids: [])

    def rebuild(rec, confirmed_sops=None):
        return [_record(env, name="reingest_A_ALN_rebuilt", data=b"rebuilt",
                        protocol_sop=dict(sop, title=TITLE.replace("V1", "V2")),
                        rebuilt_from=rec["build_id"], parent_assays=[dict(PAIRS[0], assay_id=900)])]

    dispatch = MagicMock()
    with pytest.raises(upload.UploadRefused) as caught:
        _run_sop(record, MagicMock(return_value=77), create_study_assay=MagicMock(return_value=900),
                 rebuild=rebuild, dispatch=dispatch)
    assert "names a different protocol SOP" in str(caught.value)
    assert "is in SEEK and is reused next time" in str(caught.value)
    dispatch.assert_not_called()
