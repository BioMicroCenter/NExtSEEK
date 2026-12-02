"""Launching nf-core/nanoseq 3.1.0: the six-column samplesheet its bin/check_samplesheet.py reads,
the reference written into each row on Luria, and the checks that refuse a launch the release
would exit on or run on nothing. Every rule cites a pinned file in fixtures/nfcore/ (the checker is
nanoseq.check_samplesheet.py, copied from the release tag)."""
import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import chat_nextseek.luria.submitter as sub
from chat_nextseek.luria.run_script import LURIA_GENOMES, fill_samplesheet_refs
from chat_nextseek.pipeline import agent_tools as at
from chat_nextseek.seqera.catalog import NFCORE_PIPELINE_CATALOG
from chat_nextseek.seqera.emitter import NANOSEQ_COLUMNS, _nanoseq_rows, emit_nfcore_artifacts
from chat_nextseek.seqera.schema_check import check_params

# Their subject is another check; the parameter-choice gate is tested in test_param_choice.py.
pytestmark = pytest.mark.usefixtures("params_already_chosen")

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "nfcore"
CHECKER = FIXTURES / "nanoseq.check_samplesheet.py"
TEMPLATE = json.loads((Path(at.__file__).resolve().parents[1] / "reports" / "templates" / "nfcore"
                       / "nanoseq.json").read_text())
REFS = "/net/lab/nessie/refs"


def _emit(tmp_path, rows, meta):
    emit_nfcore_artifacts(tmp_path, pipeline="nanoseq", samplesheet_rows=rows, resolutions=[],
                          launch_plan=None, tower_env=None, accession_metadata=meta)
    text = (tmp_path / "samplesheet.csv").read_text()
    return text, list(csv.DictReader(text.splitlines()))


def _cohort(n=4, groups=("K562", "MCF7")):
    rows, meta = [], {}
    for i in range(n):
        uid = f"D.SEQ-261202BMC-{i + 1}"
        rows.append({"sample": uid, "accession": uid, "group": groups[i % len(groups)]})
        meta[uid] = {"File_PrimaryData": f"/net/bmc-pub10/fastq/ont_{i + 1}_pass.fastq.gz"}
    return rows, meta


def _run_checker(tmp_path, text):
    sheet, out = tmp_path / "staged.csv", tmp_path / "samplesheet.valid.csv"
    sheet.write_text(text)
    proc = subprocess.run([sys.executable, "-I", str(CHECKER), str(sheet), "not_changed", str(out)],
                          capture_output=True, text=True)
    return proc, (list(csv.DictReader(out.read_text().splitlines())) if out.exists() else [])


# --- the samplesheet --------------------------------------------------------------------------

def test_the_header_is_the_one_check_samplesheet_compares_by_position():
    """bin/check_samplesheet.py: HEADER = group,replicate,barcode,input_file,fasta,gtf, header[:6]."""
    source = CHECKER.read_text()
    assert 'HEADER = ["group", "replicate", "barcode", "input_file", "fasta", "gtf"]' in source
    assert list(NANOSEQ_COLUMNS) == ["group", "replicate", "barcode", "input_file", "fasta", "gtf"]
    assert NFCORE_PIPELINE_CATALOG["nanoseq"]["required_columns"] == list(NANOSEQ_COLUMNS)
    assert TEMPLATE["pipeline"]["required_columns"] == list(NANOSEQ_COLUMNS)
    assert list(TEMPLATE["samplesheet_template"][0]) == list(NANOSEQ_COLUMNS)


def test_the_release_schema_input_is_a_stub_not_the_format():
    """3.1.0's assets/schema_input.json still says sample/fastq_1; the checker and usage.md win."""
    stub = json.loads((FIXTURES / "nanoseq.schema_input.json").read_text())
    assert set(stub["items"]["required"]) == {"sample", "fastq_1"}
    assert "group,replicate,barcode,input_file,fasta,gtf" in (FIXTURES / "nanoseq.usage.md").read_text()


def test_an_emitted_sheet_passes_the_release_checker_once_luria_fills_the_reference(tmp_path):
    rows, meta = _cohort()
    text, out = _emit(tmp_path, rows, meta)
    assert text.splitlines()[0] == ",".join(NANOSEQ_COLUMNS)
    assert [(r["group"], r["replicate"]) for r in out] == [("K562", "1"), ("MCF7", "1"),
                                                          ("K562", "2"), ("MCF7", "2")]
    assert {r["barcode"] for r in out} == {""} and {r["fasta"] for r in out} == {""}
    assert out[0]["input_file"] == "/net/bmc-pub10/fastq/ont_1_pass.fastq.gz"
    staged = fill_samplesheet_refs(text, "nf-core/nanoseq", "GRCh38", REFS)
    proc, valid = _run_checker(tmp_path, staged)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert [r["sample"] for r in valid] == ["K562_R1", "K562_R2", "MCF7_R1", "MCF7_R2"]
    assert {r["fasta"] for r in valid} == {f"{REFS}/GRCh38.primary_assembly.genome.fa"}
    assert {r["gtf"] for r in valid} == {f"{REFS}/gencode.v46.basic.annotation.gtf"}


def test_the_old_sample_fastq_sheet_is_what_the_release_refuses(tmp_path):
    """The template emitted sample,fastq_1,fastq_2 before; check_samplesheet.py exits 1 on it."""
    proc, _ = _run_checker(tmp_path, "sample,fastq_1,fastq_2\nS1,/n/a.fastq.gz,\n")
    assert proc.returncode == 1 and "samplesheet header" in proc.stdout


def test_the_cohort_record_names_each_sample_as_nanoseq_does(tmp_path):
    """Reingest matches a run's sample to its D.SEQ by (nfcore_sample, fastq_1): nanoseq names it
    <group>_R<replicate>, and its read is input_file."""
    rows, meta = _cohort(2, groups=("WT",))
    _emit(tmp_path, rows, meta)
    cohort = json.loads((tmp_path / "cohort.json").read_text())
    assert [(c["d_seq_uid"], c["nfcore_sample"], c["fastq_1"]) for c in cohort] == [
        ("D.SEQ-261202BMC-1", "WT_R1", "/net/bmc-pub10/fastq/ont_1_pass.fastq.gz"),
        ("D.SEQ-261202BMC-2", "WT_R2", "/net/bmc-pub10/fastq/ont_2_pass.fastq.gz")]


def test_rows_without_a_group_are_each_their_own_group_named_by_a_space_free_uid():
    out, _ = _nanoseq_rows([{"sample": "D.SEQ-1 X", "fastq_1": "/n/a.fastq.gz"},
                            {"sample": "D.SEQ-2", "cohort": "wild type", "fastq_1": "/n/b.fastq.gz"}])
    assert [(r["group"], r["replicate"]) for r in out] == [("D.SEQ-1_X", "1"), ("wild_type", "1")]


def test_a_given_replicate_is_kept_and_the_rest_numbered_around_it():
    out, _ = _nanoseq_rows([{"sample": "A", "group": "WT", "replicate": "2"},
                            {"sample": "B", "group": "WT"}, {"sample": "C", "group": "WT"}])
    assert [r["replicate"] for r in out] == ["2", "1", "3"]


# --- the reference, written on Luria ----------------------------------------------------------

SHEET = ("group,replicate,barcode,input_file,fasta,gtf\n"
         "A,1,,/n/a.fastq.gz,,\n"
         "B,1,,/n/b.fastq.gz,GRCm39,\n"
         "C,1,,/n/c.fastq.gz,/lab/own.fa,/lab/own.gtf\n"
         "D,1,,/n/d.fastq.gz,,/lab/mine.gtf\n")


def test_fill_writes_the_run_genome_or_the_rows_own_key_as_plain_files():
    """samtools faidx (GET_CHROM_SIZES, SAMTOOLS_FAIDX) refuses a plain-gzip FASTA, so nanoseq gets
    the plain twin of each LURIA_GENOMES file; a user's path and a user's gtf are kept."""
    rows = list(csv.DictReader(fill_samplesheet_refs(SHEET, "nf-core/nanoseq", "GRCh38", REFS).splitlines()))
    assert (rows[0]["fasta"], rows[0]["gtf"]) == (f"{REFS}/GRCh38.primary_assembly.genome.fa",
                                                  f"{REFS}/gencode.v46.basic.annotation.gtf")
    assert (rows[1]["fasta"], rows[1]["gtf"]) == (f"{REFS}/GRCm39.primary_assembly.genome.fa",
                                                  f"{REFS}/gencode.vM39.basic.annotation.gtf")
    assert (rows[2]["fasta"], rows[2]["gtf"]) == ("/lab/own.fa", "/lab/own.gtf")
    assert (rows[3]["fasta"], rows[3]["gtf"]) == (f"{REFS}/GRCh38.primary_assembly.genome.fa", "/lab/mine.gtf")
    assert [r["input_file"] for r in rows] == ["/n/a.fastq.gz", "/n/b.fastq.gz", "/n/c.fastq.gz", "/n/d.fastq.gz"]


def test_fill_leaves_other_pipelines_and_unstaged_genomes_alone():
    assert fill_samplesheet_refs(SHEET, "nf-core/rnaseq", "GRCh38", REFS) == SHEET
    rows = list(csv.DictReader(fill_samplesheet_refs(SHEET, "nanoseq", "R64-1-1", REFS).splitlines()))
    assert rows[0]["fasta"] == "" and rows[1]["fasta"].endswith("GRCm39.primary_assembly.genome.fa")
    with pytest.raises(ValueError):
        fill_samplesheet_refs(SHEET, "nanoseq", "GRCh38", "/refs;rm -rf /")


def test_the_submitter_stages_the_filled_sheet_and_keeps_the_local_one(tmp_path, monkeypatch):
    sheet = tmp_path / "samplesheet.csv"
    sheet.write_text(SHEET)
    (tmp_path / "launch.yml").write_text(yaml.safe_dump({"launch": [{
        "name": "nfcore_nanoseq", "pipeline": "nf-core/nanoseq", "revision": "3.1.0"}]}))
    staged = {}
    monkeypatch.setattr(sub, "prepare_key", lambda k: str(tmp_path / "key"))
    monkeypatch.setattr(sub, "ssh_run", lambda le, cmd, *, key_path, timeout=None: "Submitted batch job 9\n")

    def fake_scp(le, local, remote, *, key_path, timeout=None):
        staged[remote.rsplit("/", 1)[1]] = Path(local).read_text()

    monkeypatch.setattr(sub, "scp_file", fake_scp)
    runs = sub.submit_luria(str(tmp_path / "launch.yml"), samplesheet_local=str(sheet), genome="GRCh38",
                            luria_env={"user": "u", "host": "h", "key": "/k", "working_path": "/net/lab/nessie"},
                            launch_params={"protocol": "cDNA", "aligner": "minimap2"})
    assert runs and runs[0]["job_id"] == "9"
    rows = list(csv.DictReader(staged["samplesheet.csv"].splitlines()))
    assert rows[0]["fasta"] == f"{REFS}/GRCh38.primary_assembly.genome.fa"
    assert sheet.read_text() == SHEET
    assert "--genome" not in staged["run.sh"] and "--fasta" not in staged["run.sh"]
    assert "genome" not in yaml.safe_load(staged["params.yml"])


# --- what configure_run refuses ---------------------------------------------------------------

def _rows(groups=(("K562", 2), ("MCF7", 2)), ext=".fastq.gz", fasta=""):
    return [{"group": g, "replicate": str(r), "barcode": "", "input_file": f"/n/{g}_{r}{ext}",
             "fasta": fasta, "gtf": ""} for g, n in groups for r in range(1, n + 1)]


def _params(**over):
    base = {k: v["default"] for k, v in TEMPLATE["params"].items() if v.get("default") is not None}
    return {**base, "genome": "GRCh38", **over}


def test_a_two_condition_cdna_run_on_the_menu_defaults_is_accepted():
    assert at._nanoseq_run_errors(_params(protocol="cDNA"), _rows()) == []


@pytest.mark.parametrize("over, rows, expect", [
    ({"protocol": "DNA"}, None, "skip_quantification=true"),
    ({"protocol": "DNA", "skip_quantification": True, "call_variants": True}, None, None),
    ({"protocol": "cDNA", "call_variants": True}, None, "call_variants runs only with protocol DNA"),
    ({"protocol": "cDNA", "skip_demultiplexing": False}, None, "skip_demultiplexing must be true"),
    ({"protocol": "cDNA", "skip_alignment": True}, None, "skip_alignment must stay false"),
    ({"protocol": "directRNA"}, None, "skip_modification_analysis=true"),
    ({"protocol": "cDNA", "genome": "GRCm39"}, None, "skip_fusion_analysis=true"),
    ({"protocol": "cDNA", "genome": "GRCm39", "skip_fusion_analysis": True}, None, None),
    ({"protocol": "cDNA"}, _rows(groups=(("D.SEQ-1", 1), ("D.SEQ-2", 1))), "skip_differential_analysis=true"),
    ({"protocol": "cDNA"}, _rows(groups=(("wt-1", 2), ("ko", 2))), "unreadable names wt-1"),
    ({"protocol": "cDNA", "skip_differential_analysis": True}, _rows(groups=(("D.SEQ-1", 1),)), None),
    ({"protocol": "cDNA"}, _rows(fasta="/lab/own.fa"), "needs a GTF on every row"),
    ({"protocol": "cDNA"}, _rows(fasta="hg19"), "neither a path nor a genome staged"),
    ({"protocol": "cDNA"}, _rows(ext=".bam"), "input_file must be a .fastq.gz or .fq.gz"),
    ({"protocol": "cDNA"}, _rows()[:1] + [{**_rows()[1], "input_file": ""}], "no FASTQ on Luria"),
    ({"protocol": "cDNA"}, _rows()[:2] + [{**_rows()[2], "input_file": "/n/x.fq.gz"}], "same extension"),
    ({"protocol": "cDNA"}, [{**r, "replicate": "3"} if i == 1 else r for i, r in enumerate(_rows())],
     "replicates must be 1 to 2"),
])
def test_nanoseq_run_errors(over, rows, expect):
    errors = at._nanoseq_run_errors(_params(**over), rows if rows is not None else _rows())
    if expect is None:
        assert errors == []
    else:
        assert any(expect in e for e in errors), errors


def _configure(tmp_path, monkeypatch, genome, bundle_key, rows):
    sheet = tmp_path / "samplesheet.csv"
    with sheet.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(NANOSEQ_COLUMNS), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    merged = {**_params(protocol="cDNA"), **({"genome": genome} if genome else {})}
    if not genome:
        merged.pop("genome")
    monkeypatch.setattr(at, "build_run_params", lambda k, ap, bk: (merged, [], "local_luria" if genome else "no_bundle"))
    state = {"artifacts": {"samplesheet": str(sheet), "base_dir": str(tmp_path)},
             "pipeline_key": "nanoseq", "bundle_key": bundle_key}
    return json.loads(at.tool_configure_run(object(), state, {"pipeline_key": "nanoseq",
                                                              "params": {"protocol": "cDNA"}}, str(tmp_path)))


def test_configure_run_asks_for_a_genome_when_the_rows_need_one_and_none_resolved(tmp_path, monkeypatch):
    out = _configure(tmp_path, monkeypatch, None, None, _rows())
    assert out["ok"] is False and out["needs_user_input"] == ["genome"]


def test_configure_run_refuses_a_genome_with_nothing_staged_on_luria(tmp_path, monkeypatch):
    out = _configure(tmp_path, monkeypatch, "R64-1-1", "R64-1-1", _rows())
    assert out["ok"] is False and "no files staged on Luria" in out["errors"][0]
    for key in LURIA_GENOMES:
        assert key in out["errors"][0]


def test_configure_run_relays_the_release_checks(tmp_path, monkeypatch):
    out = _configure(tmp_path, monkeypatch, "GRCh38", "GRCh38", _rows(groups=(("D.SEQ-1", 1), ("D.SEQ-2", 1))))
    assert out["ok"] is False and any("skip_differential_analysis" in e for e in out["errors"])


# --- the template -----------------------------------------------------------------------------

def test_every_menu_param_is_one_the_pinned_schema_declares():
    schema = json.loads((FIXTURES / "nanoseq.nextflow_schema.json").read_text())
    errors, skipped = check_params("nanoseq", "3.1.0", {name: None for name in TEMPLATE["params"]},
                                   required=False, schema_getter=lambda _p, _r: {"nextflow_schema": schema})
    assert skipped is None and errors == []


def test_the_menu_runs_aligned_and_demultiplexed_by_default():
    """With skip_demultiplexing, 3.1.0 reaches QC only through alignment (workflows/nanoseq.nf)."""
    params = TEMPLATE["params"]
    assert params["skip_demultiplexing"]["default"] is True
    assert params["skip_alignment"]["default"] is False
    assert "input_path" not in params and "barcode_kit" not in params
    assert NFCORE_PIPELINE_CATALOG["nanoseq"]["reference_cli_flags"] == []
