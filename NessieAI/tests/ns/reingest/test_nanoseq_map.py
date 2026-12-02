"""nf-core/nanoseq 3.1.0: the positional samplesheet as reingest reads it, and a map with no output
rule yet.

bin/check_samplesheet.py names each sample `<group>_R<replicate>` and reads its FASTQ from
`input_file`; the map keys samples by replicate (`samplesheet_sample_column` group,
`replicate_name`) and copies `input_file` into `fastq_1` (`samplesheet_read_columns`), the column
the launch record and the parent lookup match a row by. nf-core's AWS results for 3.1.0 keep no data
file and the release has no nf-test snapshot, so no output rule has a fixture (G-7): the map links
the MultiQC report to every D.SEQ and registers nothing else (README "nanoseq").
"""
import json

import pytest

from NessieAI.ns.reingest import harvest, manifest, maps

pytestmark = pytest.mark.django_db


def _fq(name):
    return f"/net/fq/{name}_pass.fastq.gz"


UIDS = {_fq("k1"): "D.SEQ-1", _fq("k2"): "D.SEQ-2", _fq("m1"): "D.SEQ-3"}
SHEET = ("group,replicate,barcode,input_file,fasta,gtf\n"
         f"K562,1,,{_fq('k1')},/net/refs/GRCh38.primary_assembly.genome.fa,\n"
         f"K562,2,,{_fq('k2')},/net/refs/GRCh38.primary_assembly.genome.fa,\n"
         f"MCF7,1,,{_fq('m1')},/net/refs/GRCh38.primary_assembly.genome.fa,\n")


def _run(root, sheet=SHEET):
    (root / "pipeline_info").mkdir(parents=True)
    (root / "pipeline_info" / "nf_core_nanoseq_software_mqc_versions.yml").write_text(
        "Workflow:\n  nf-core/nanoseq: v3.1.0\n  Nextflow: 23.04.1\n")
    (root / "samplesheet.csv").write_text(sheet)
    (root / "params.yml").write_text("protocol: cDNA\naligner: minimap2\nskip_demultiplexing: true\n")


def _harvest(root, uids=UIDS):
    return harvest.harvest_local(
        str(root), inventory=[{"path": "multiqc/minimap2/multiqc_report.html", "bytes": 1}],
        lookup_by_fastq=lambda path, types=None: [uids[path]] if path in uids else [],
        sample_type_lookup=lambda found: {u: "D.SEQ" for u in found})


def test_each_replicate_is_a_sample_named_as_nanoseq_names_it_and_finds_its_d_seq(tmp_path):
    _run(tmp_path)
    run = _harvest(tmp_path)
    assert [(s.nfcore_sample, s.fastq_1, s.d_seq_uid, s.uid_resolution) for s in run.samples] == [
        ("K562_R1", _fq("k1"), "D.SEQ-1", manifest.RESOLUTION_FASTQ_EXACT),
        ("K562_R2", _fq("k2"), "D.SEQ-2", manifest.RESOLUTION_FASTQ_EXACT),
        ("MCF7_R1", _fq("m1"), "D.SEQ-3", manifest.RESOLUTION_FASTQ_EXACT)]
    assert run.replicate_groups == {"K562": ["K562_R1", "K562_R2"], "MCF7": ["MCF7_R1"]}
    assert run.params.get("aligner") == "minimap2"


def test_the_emitters_cohort_record_resolves_every_row_by_launch_record(tmp_path):
    """End to end: the sheet and cohort.json the emitter writes, the reference Luria fills in, and
    the launch record made from that cohort.json resolve each replicate to its own D.SEQ."""
    from chat_nextseek.luria.run_script import fill_samplesheet_refs
    from chat_nextseek.seqera.emitter import emit_nfcore_artifacts
    from nextseek_api.assistant.models_db import PipelineRun

    built = tmp_path / "built"
    rows = [{"sample": f"D.SEQ-{i}", "accession": f"D.SEQ-{i}", "group": g}
            for i, g in ((1, "K562"), (2, "K562"), (3, "MCF7"))]
    meta = {f"D.SEQ-{i}": {"File_PrimaryData": _fq(n)} for i, n in ((1, "k1"), (2, "k2"), (3, "m1"))}
    emit_nfcore_artifacts(built, pipeline="nanoseq", samplesheet_rows=rows, resolutions=[],
                          launch_plan=None, tower_env=None, accession_metadata=meta)
    staged = fill_samplesheet_refs((built / "samplesheet.csv").read_text(), "nf-core/nanoseq",
                                   "GRCh38", "/net/lab/refs")
    run_dir = tmp_path / "run"
    _run(run_dir, staged)
    PipelineRun.objects.create(run_dir=str(run_dir), run_name="r", pipeline="nf-core/nanoseq",
                               cohort=json.loads((built / "cohort.json").read_text()))
    got = _harvest(run_dir, uids={})
    assert [(s.nfcore_sample, s.d_seq_uid, s.uid_resolution) for s in got.samples] == [
        ("K562_R1", "D.SEQ-1", manifest.RESOLUTION_LAUNCH_RECORD),
        ("K562_R2", "D.SEQ-2", manifest.RESOLUTION_LAUNCH_RECORD),
        ("MCF7_R1", "D.SEQ-3", manifest.RESOLUTION_LAUNCH_RECORD)]


def test_the_map_reads_the_columns_check_samplesheet_writes():
    m = maps.load("nanoseq")
    assert m.samplesheet_sample_column == "group" and m.replicate_samples
    assert m.replicate_name.format(sample="K562", replicate=1) == "K562_R1"
    assert m.samplesheet_read_columns == {"fastq_1": "input_file"}
    assert m.accepts_parent_types == ["D.SEQ"]


def test_no_output_has_a_fixture_yet_so_the_map_registers_nothing():
    m = maps.load("nanoseq")
    assert m.outputs == [] and set(m.qc_attributes) == {"Link_QC"}
