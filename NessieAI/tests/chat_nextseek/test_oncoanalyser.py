"""nf-core/oncoanalyser 3.0.0: its catalog entry, long-format samplesheet, launch on Luria and
template, checked against the pinned upstream files.

dev's own launch checks (the WGS tumour/normal ruling, the unstaged GRCh38_hmf bundle) are in
test_new_dna_rna_launches.py. The pinned upstream files are the five fixtures/nfcore/oncoanalyser.*
copies (byte-identical to nf-core/oncoanalyser at the 3.0.0 tag)."""
import csv
import json
from pathlib import Path

import pytest

from NessieAI.paths import CHAT_NEXTSEEK_DIR
from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG
from chat_nextseek.seqera.emitter import emit_nfcore_artifacts
from chat_nextseek.seqera.pipeline_params import build_run_params
from chat_nextseek.seqera.schema_check import check_params

KEY = "oncoanalyser"
FIXTURES = Path(__file__).parent / "fixtures" / "nfcore"
TEMPLATE = json.loads((CHAT_NEXTSEEK_DIR / "src/chat_nextseek/reports/templates/nfcore"
                       / f"{KEY}.json").read_text())
SCHEMA = json.loads((FIXTURES / f"{KEY}.nextflow_schema.json").read_text())
INPUT = json.loads((FIXTURES / f"{KEY}.schema_input.json").read_text())["items"]
HEADER = ["group_id", "subject_id", "sample_id", "sample_type", "sequence_type", "filetype",
          "info", "filepath"]

T, N = "D.SEQ-260711ENG-1-PUB", "D.SEQ-260711ENG-2-PUB"
META = {
    T: {"Link_PrimaryData": "/net/bmc-pub10/x/T_S1_L002_R1_001.fastq.gz",
        "Link_SecondaryData": "/net/bmc-pub10/x/T_S1_L002_R2_001.fastq.gz"},
    N: {"Link_PrimaryData": "/net/bmc-pub10/x/N_R1.fastq.gz",
        "Link_SecondaryData": "/net/bmc-pub10/x/N_R2.fastq.gz"},
}


@pytest.fixture(autouse=True)
def _pinned_schemas(monkeypatch):
    """configure_run checks params against the pinned schema fixtures, never GitHub."""
    from chat_nextseek.seqera import schema_check

    monkeypatch.setattr(schema_check, "get_schema", lambda p, r: {
        "nextflow_schema": json.loads((FIXTURES / f"{p}.nextflow_schema.json").read_text())})


def _row(uid, sample_type, sequence_type="dna", group="PAT-260711ENG-9-PUB"):
    return {"sample": uid, "group_id": group, "sample_type": sample_type,
            "sequence_type": sequence_type}


def _emit(tmp_path, rows, meta=META):
    result = emit_nfcore_artifacts(tmp_path, pipeline=KEY, samplesheet_rows=rows, resolutions=[],
                                   launch_plan=None, tower_env=None, accession_metadata=meta)
    return result, (tmp_path / "samplesheet.csv").read_text().splitlines()


# --- catalog -------------------------------------------------------------------------------

def test_the_catalog_pins_3_0_0_and_names_the_schemas_required_columns():
    entry = NFCORE_PIPELINE_CATALOG[KEY]
    assert entry["default_revision"] == "3.0.0"
    assert entry["samplesheet_input_kind"] == "fastq"
    assert entry["accepted_leaf_sample_types"] == ["D.SEQ"]
    assert set(entry["required_columns"]) == set(INPUT["required"])
    assert set(TEMPLATE["pipeline"]["required_columns"]) == set(INPUT["required"])
    assert entry["reference_cli_flags"] == ["genome"]
    assert "genome" in json.dumps(SCHEMA) and '"fasta"' not in json.dumps(SCHEMA["$defs"]["reference_data_options"])


# --- the long-format sheet -----------------------------------------------------------------

def test_each_sample_becomes_one_long_format_row_with_its_fastq_pair(tmp_path):
    result, lines = _emit(tmp_path, [_row(T, "tumor"), _row(N, "normal")])
    assert lines[0].split(",") == HEADER
    rows = list(csv.DictReader(lines))
    tumour = next(r for r in rows if r["sample_id"] == T)
    assert tumour["filetype"] == "fastq"
    assert tumour["filepath"] == (META[T]["Link_PrimaryData"] + ";" + META[T]["Link_SecondaryData"])
    assert tumour["info"] == f"library_id:{T};lane:002"          # the L002 token of the file name
    assert tumour["subject_id"] == tumour["group_id"] == "PAT-260711ENG-9-PUB"
    normal = next(r for r in rows if r["sample_id"] == N)
    assert normal["info"] == f"library_id:{N};lane:001"          # no lane token: 001
    assert result.missing_input_files == []


def test_the_sheet_uses_only_columns_and_values_the_input_schema_allows(tmp_path):
    _, lines = _emit(tmp_path, [_row(T, "tumor"), _row(N, "normal", group="P2", )])
    for row in csv.DictReader(lines):
        assert set(row) <= set(INPUT["properties"])
        assert row["sample_type"] in INPUT["properties"]["sample_type"]["enum"]
        assert row["sequence_type"] in INPUT["properties"]["sequence_type"]["enum"]
        assert all(v and " " not in v for k, v in row.items()), row


def test_a_given_subject_id_is_kept(tmp_path):
    _, lines = _emit(tmp_path, [dict(_row(T, "tumor"), subject_id="SUBJ1")])
    assert next(csv.DictReader(lines))["subject_id"] == "SUBJ1"


def test_cohort_json_still_names_each_samples_uid_and_reads(tmp_path):
    _emit(tmp_path, [_row(T, "tumor"), _row(N, "normal")])
    cohort = json.loads((tmp_path / "cohort.json").read_text())
    assert [(c["d_seq_uid"], c["fastq_1"]) for c in cohort] == [
        (T, META[T]["Link_PrimaryData"]), (N, META[N]["Link_PrimaryData"])]


# --- launch on Luria -------------------------------------------------------------------------

def test_run_sh_passes_the_hartwig_genome_and_no_fasta():
    from chat_nextseek.luria.run_script import luria_run_genome, render_run_script
    assert luria_run_genome("nf-core/oncoanalyser", "GRCh38") == "GRCh38_hmf"
    sh = render_run_script(job_name="j", pipeline="nf-core/oncoanalyser", revision="3.0.0",
                           run_dir="/w/runs/r", work_dir="/w/work/r",
                           singularity_cache="/w/singularity_cache",
                           genome=luria_run_genome("nf-core/oncoanalyser", "GRCh38"),
                           resources=None, refs_root="/w/refs", reference_cli_flags=["genome"])
    assert "--genome GRCh38_hmf" in sh and "--fasta" not in sh and "--igenomes_ignore" not in sh
    assert "NXF_VER" not in sh


# --- template ------------------------------------------------------------------------------

def _schema(_p, _r):
    return {"nextflow_schema": SCHEMA}


def test_curated_defaults_pass_the_pinned_schema():
    merged, errors, _ = build_run_params(KEY, {}, "GRCh38")
    assert errors == []
    merged.pop("genome")                          # the launcher passes it, aliased
    errs, skipped = check_params(KEY, "3.0.0", merged, schema_getter=_schema)
    assert skipped is None and errs == []


def test_every_menu_param_is_one_the_pinned_schema_declares():
    errs, skipped = check_params(KEY, "3.0.0", {n: None for n in TEMPLATE["params"]},
                                 required=False, schema_getter=_schema)
    assert skipped is None and errs == []


def test_template_rows_use_only_input_schema_columns():
    for row in TEMPLATE["samplesheet_template"]:
        assert set(row) <= set(INPUT["properties"]), set(row) - set(INPUT["properties"])


# --- atlas ---------------------------------------------------------------------------------

def test_the_dna_atlas_entry_is_human_only_and_points_at_sarek_both_ways():
    from chat_nextseek.seqera.nfcore_atlas import DNA_ATLAS_PATH, load_atlas
    dna = load_atlas(DNA_ATLAS_PATH)["pipelines"]
    entry = dna[KEY]
    assert entry["revision"] == "3.0.0" and "human only" in entry["species_constraint"].lower()
    assert entry["versus"]["sarek"]["ask_user"] and dna["sarek"]["versus"][KEY]["ask_user"]

