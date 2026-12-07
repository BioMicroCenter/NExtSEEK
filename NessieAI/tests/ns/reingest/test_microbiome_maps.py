"""nf-core/ampliseq 3.1.0 and nf-core/mag 5.5.0: read columns, and maps with no output rule.

mag's samplesheet names the reads otherwise than fastq_1/fastq_2 (assets/schema_input.json at the
pinned release: short_reads_1 and short_reads_2), and the launch record and the parent lookup match
a row by fastq_1, so its map's `samplesheet_read_columns` copies the reads under those names.
ampliseq 2.10.0 did the same with sampleID, forwardReads and reverseReads; 3.0.0 moved to the
standard sample, fastq_1 and fastq_2, so its map needs no renaming and covers 3.1 only.
No output of either has a sample type yet (README "Outputs with no rule yet"), so each map
registers nothing and links the MultiQC report to every D.SEQ.
"""
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from NessieAI.ns.reingest import harvest, manifest, maps

pytestmark = pytest.mark.django_db

FIXTURES = Path(__file__).resolve().parents[2] / "chat_nextseek" / "fixtures" / "nfcore"


def _fq(name, read=1):
    return f"/net/fq/{name}_R{read}.fastq.gz"


UIDS = {_fq("s1"): "D.SEQ-1", _fq("s2"): "D.SEQ-2"}
SHEETS = {
    "ampliseq": ("sample,fastq_1,fastq_2\n"
                 f"D_SEQ_1,{_fq('s1')},{_fq('s1', 2)}\nD_SEQ_2,{_fq('s2')},{_fq('s2', 2)}\n"),
    "mag": ("sample,group,short_reads_1,short_reads_2,short_reads_platform\n"
            f"s1,s1,{_fq('s1')},{_fq('s1', 2)},ILLUMINA\ns2,s2,{_fq('s2')},{_fq('s2', 2)},ILLUMINA\n"),
}
VERSIONS = {"ampliseq": "3.1.0", "mag": "5.5.0"}


def _harvest(root, pipeline):
    (root / "pipeline_info").mkdir(parents=True)
    (root / "pipeline_info" / f"nf_core_{pipeline}_software_mqc_versions.yml").write_text(
        f"Workflow:\n  nf-core/{pipeline}: v{VERSIONS[pipeline]}\n  Nextflow: 24.10.0\n")
    (root / "samplesheet.csv").write_text(SHEETS[pipeline])
    return harvest.harvest_local(
        str(root), inventory=[{"path": "multiqc/multiqc_report.html", "bytes": 1}],
        lookup_by_fastq=lambda path, types=None: [UIDS[path]] if path in UIDS else [],
        sample_type_lookup=lambda found: {u: "D.SEQ" for u in found})


@pytest.mark.parametrize("pipeline, names", [("ampliseq", ["D_SEQ_1", "D_SEQ_2"]), ("mag", ["s1", "s2"])])
def test_each_sample_finds_its_d_seq_through_its_read_columns(tmp_path, pipeline, names):
    run = _harvest(tmp_path, pipeline)
    assert [(s.nfcore_sample, s.fastq_1, s.d_seq_uid, s.uid_resolution) for s in run.samples] == [
        (names[0], _fq("s1"), "D.SEQ-1", manifest.RESOLUTION_FASTQ_EXACT),
        (names[1], _fq("s2"), "D.SEQ-2", manifest.RESOLUTION_FASTQ_EXACT)]
    assert run.samples[0].fastq_2 == _fq("s1", 2)


@pytest.mark.parametrize("pipeline, columns", [
    ("ampliseq", {"sample": "sample", "fastq_1": "fastq_1", "fastq_2": "fastq_2"}),
    ("mag", {"sample": "sample", "fastq_1": "short_reads_1", "fastq_2": "short_reads_2"}),
])
def test_the_maps_name_the_pinned_input_schemas_columns(pipeline, columns):
    m = maps.load(pipeline)
    items = json.loads((FIXTURES / f"{pipeline}.schema_input.json").read_text())["items"]
    assert m.samplesheet_sample_column == columns["sample"]
    # A read column under its own name needs no copy: ampliseq 3.x's map renames nothing.
    assert {k: v for k, v in columns.items() if k != "sample" and k != v} == m.samplesheet_read_columns
    assert set(columns.values()) <= set(items["properties"])
    # Only FASTQ columns: the input schema takes no BAM, CRAM or VCF, so D.SEQ is the one parent.
    assert all("f(ast)?q" in items["properties"][c].get("pattern", "")
               for c in columns.values() if c != columns["sample"])
    assert m.accepts_parent_types == ["D.SEQ"]


def test_the_ampliseq_map_does_not_claim_a_2_10_run_whose_sheet_it_cannot_read():
    """2.10.0's samplesheet names a sample sampleID and its reads forwardReads/reverseReads."""
    m = maps.load("ampliseq")
    assert m.covers_revision("3.1.0") and not m.covers_revision("2.10.0")


@pytest.mark.parametrize("pipeline", ["ampliseq", "mag"])
def test_no_output_has_a_sample_type_yet_so_the_map_registers_nothing(pipeline):
    m = maps.load(pipeline)
    assert m.outputs == [] and set(m.qc_attributes) == {"Link_QC"}


BASE = {"map_version": 2, "pipeline": "nf-core/x", "outputs": []}


@pytest.mark.parametrize("value", [{"fastq_3": "x"}, {"fastq_1": "two words"}, {"fastq_1": ""}])
def test_bad_read_columns_fail_to_load(value):
    with pytest.raises(ValidationError):
        maps.PipelineMap.model_validate({**BASE, "samplesheet_read_columns": value})


def test_a_map_without_read_columns_reads_fastq_1_as_before():
    assert maps.PipelineMap.model_validate(BASE).samplesheet_read_columns == {}
