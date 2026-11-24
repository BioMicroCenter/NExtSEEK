"""The D.SEQ gene metrics from the run's count matrix, the D.SEQ Genome from @genome_name,
and the Protocol of the A.ALN and A.GEX samples from @protocol_sop (the generated SOP).

GenesDetected, GenesDetectedPercent and Top30CountPercent come from nf-core's
``*.merged.gene_counts.tsv``. A map names it in ``count_matrix_globs``; the stager copies it
whole under the matrix caps (it outgrows the small-file ones), and harvest reduces it one
line at a time to three numbers per sample.
"""
from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from NessieAI.ns.reingest import bundle, derived, harvest, manifest, mapper, maps
from NessieAI.ns.reingest.pipelines import common
from NessieAI.tests.ns.reingest.test_chat_bundle import _basic, _stage, _tar_gz
from NessieAI.tests.ns.reingest.test_harvest import _single_sample_run
from NessieAI.tests.ns.reingest.test_mapper import _run
from NessieAI.tests.ns.reingest.test_run_harvest_op import _run_stage_script_locally

MATRIX = "star_salmon/salmon.merged.gene_counts.tsv"


def _matrix(rows: dict[str, list[float]], samples=("CONTROL_REP1", "TREAT_REP1")) -> str:
    lines = ["gene_id\tgene_name\t" + "\t".join(samples)]
    lines += [f"{gene}\t{gene.lower()}\t" + "\t".join(str(v) for v in values)
              for gene, values in rows.items()]
    return "\n".join(lines) + "\n"


# --- derived: the matrix, reduced ---------------------------------------------------------

def test_a_matrix_reduces_to_detected_total_and_top_30_per_sample():
    rows = {f"G{i}": [float(i), 0.0] for i in range(1, 41)}  # 40 genes, all counted in S1
    rows.update({"Z1": [0.0, 5.0], "Z2": [0.0, 0.0]})
    summary = derived.summarize_count_matrix(io.StringIO(_matrix(rows)))
    assert summary.n_genes == 42
    s1 = summary.samples["CONTROL_REP1"]
    assert s1.detected == 40
    assert s1.total == sum(range(1, 41))
    assert s1.top == sum(range(11, 41))  # the 30 largest
    s2 = summary.samples["TREAT_REP1"]
    assert (s2.detected, s2.total, s2.top) == (1, 5.0, 5.0)


def test_the_metrics_match_the_per_gene_path_they_replace():
    counts = {f"G{i}": float(i % 7) * 1.5 for i in range(200)}
    rows = {g: [v, 0.0] for g, v in counts.items()}
    summary = derived.summarize_count_matrix(io.StringIO(_matrix(rows)))
    from_matrix = derived.gene_count_metrics(summary.samples["CONTROL_REP1"], summary.n_genes)
    from_counts = derived.compute(None, None, None, counts, len(counts))
    assert from_matrix == from_counts
    assert set(from_matrix) == {"genes_detected", "genes_detected_percent", "top30_count_percent"}


def test_fractional_salmon_counts_and_bad_cells_are_read_as_given():
    text = "gene_id\tgene_name\tS1\nA\ta\t0.25\nB\tb\tNA\nC\tc\t0\n"
    summary = derived.summarize_count_matrix(io.StringIO(text))
    assert summary.n_genes == 3
    assert summary.samples["S1"].detected == 1  # NA and 0 are not detected
    assert derived.gene_count_metrics(summary.samples["S1"], 3)["genes_detected_percent"] == 33.3333


@pytest.mark.parametrize("text", ["", "S1\tS2\n1\t2\n", "gene_id\tgene_name\n"])
def test_a_file_that_is_not_a_genes_by_samples_matrix_gives_nothing(text):
    assert derived.summarize_count_matrix(io.StringIO(text)) is None


def test_a_sample_missing_from_the_matrix_gets_no_gene_metrics():
    assert derived.gene_count_metrics(None, 100) == {}


# --- harvest: the first matrix present, once per run ------------------------------------

def _harvest(root):
    """harvest_local looks the run up as a launched one first, hence the db mark below."""
    return harvest.harvest_local(str(root), lookup_by_fastq=lambda p, types=None: [])


@pytest.mark.django_db
def test_harvest_fills_the_gene_metrics_from_the_staged_matrix(tmp_path):
    root = tmp_path / "run"
    _single_sample_run(root)
    (root / "star_salmon").mkdir()
    (root / MATRIX).write_text(_matrix({"A": [10.0, 1.0], "B": [0.0, 1.0], "C": [30.0, 0.0]}))
    got = _harvest(root)
    sample = got.samples[0]
    assert sample.derived["genes_detected"] == 2.0
    assert sample.derived["genes_detected_percent"] == round(2 / 3 * 100, 4)
    assert sample.derived["top30_count_percent"] == 100.0
    assert got.sources["metrics_gene_counts"] == MATRIX


@pytest.mark.django_db
def test_the_aligners_matrix_wins_over_the_pseudo_aligners(tmp_path):
    root = tmp_path / "run"
    _single_sample_run(root)
    (root / "star_salmon").mkdir()
    (root / "salmon").mkdir()
    (root / MATRIX).write_text(_matrix({"A": [1.0, 0.0]}))
    (root / "salmon/salmon.merged.gene_counts.tsv").write_text(_matrix({"A": [1.0, 0.0], "B": [1.0, 0.0]}))
    assert _harvest(root).samples[0].derived["genes_detected_percent"] == 100.0


@pytest.mark.django_db
def test_an_empty_placeholder_matrix_is_passed_over_for_the_next(tmp_path):
    root = tmp_path / "run"
    _single_sample_run(root)
    (root / "star_salmon").mkdir()
    (root / "salmon").mkdir()
    (root / MATRIX).write_text("")  # fetch_run.sh's stand-in for a file it did not copy
    (root / "salmon/salmon.merged.gene_counts.tsv").write_text(_matrix({"A": [1.0, 0.0], "B": [0.0, 0.0]}))
    got = _harvest(root)
    assert got.samples[0].derived["genes_detected_percent"] == 50.0
    assert got.sources["metrics_gene_counts"] == "salmon/salmon.merged.gene_counts.tsv"


@pytest.mark.django_db
def test_a_matrix_over_the_matrix_cap_is_left_unread_and_recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(harvest, "MAX_MATRIX_BYTES", 10)
    root = tmp_path / "run"
    _single_sample_run(root)
    (root / "star_salmon").mkdir()
    (root / MATRIX).write_text(_matrix({"A": [1.0, 0.0]}))
    got = _harvest(root)
    assert "genes_detected" not in got.samples[0].derived
    assert MATRIX in got.caps.truncated


def test_the_d_seq_backfill_carries_the_gene_metrics_with_the_matrix_as_their_source():
    run = _run(derived={"genes_detected": 2.0, "genes_detected_percent": 66.6667,
                        "top30_count_percent": 100.0})
    run.sources["metrics_gene_counts"] = MATRIX
    dseq = next(r for r in mapper.apply(run, maps.load("rnaseq")).rows if r.sample_type == "D.SEQ")
    assert dseq.attributes["GenesDetected"].value == 2.0
    assert dseq.attributes["GenesDetectedPercent"].value == 66.6667
    assert dseq.attributes["Top30CountPercent"].value == 100.0
    assert dseq.attributes["GenesDetected"].source_file == MATRIX


# --- the stager and the bundle copy matrices under their own caps -----------------------

def _members(tar_bytes: bytes) -> dict[str, int]:
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r|") as tar:
        return {m.name: m.size for m in tar}


def _report(tar_bytes: bytes) -> dict:
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r|") as tar:
        for m in tar:
            if m.name.endswith("_stage_report__.json"):
                return json.loads(tar.extractfile(m).read())
    return {}


def test_the_stager_copies_a_matrix_past_the_small_file_cap(tmp_path):
    run_dir = tmp_path / "runs" / "a_run"
    (run_dir / "star_salmon").mkdir(parents=True)
    (run_dir / MATRIX).write_text("x" * 500)
    out = _run_stage_script_locally(str(run_dir), [], max_file_bytes=100,
                                    matrix_patterns=list(harvest.matrix_globs()))
    assert _members(out)[MATRIX] == 500


def test_the_stager_skips_a_matrix_over_the_matrix_cap_with_a_reason(tmp_path):
    run_dir = tmp_path / "runs" / "a_run"
    (run_dir / "star_salmon").mkdir(parents=True)
    (run_dir / MATRIX).write_text("x" * 500)
    out = _run_stage_script_locally(str(run_dir), [], max_matrix_bytes=100,
                                    matrix_patterns=list(harvest.matrix_globs()))
    assert MATRIX not in _members(out)
    assert any(s["path"] == MATRIX and "matrix" in s["reason"] for s in _report(out)["skipped"])


def test_the_stager_will_not_follow_a_symlinked_matrix(tmp_path):
    outside = tmp_path / "elsewhere.tsv"
    outside.write_text("secret")
    run_dir = tmp_path / "runs" / "a_run"
    (run_dir / "star_salmon").mkdir(parents=True)
    (run_dir / MATRIX).symlink_to(outside)
    out = _run_stage_script_locally(str(run_dir), [], matrix_patterns=list(harvest.matrix_globs()))
    assert MATRIX not in _members(out)
    assert any(s["path"] == MATRIX and "symlink" in s["reason"] for s in _report(out)["skipped"])


def test_a_bundle_unpacks_a_matrix_past_the_small_file_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(harvest, "MAX_FILE_BYTES", 100)
    staged_bundle, staged = _stage(_tar_gz(_basic(more=[(MATRIX, b"x" * 500)])), tmp_path)
    assert (staged / MATRIX).stat().st_size == 500


def test_a_bundle_matrix_over_the_matrix_cap_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(harvest, "MAX_MATRIX_BYTES", 100)
    staged_bundle, staged = _stage(_tar_gz(_basic(more=[(MATRIX, b"x" * 500)])), tmp_path)
    assert not (staged / MATRIX).exists()
    assert any(s["path"] == MATRIX for s in staged_bundle.skipped)


def test_the_rnaseq_matrices_are_staged_aligner_first():
    globs = harvest.matrix_globs()
    assert globs.index(MATRIX.replace("salmon.merged", "*.merged")) < \
        globs.index("salmon/*.merged.gene_counts.tsv")


# --- D.SEQ Genome: @genome_name, so a --fasta run still names its assembly ---------------

def test_the_d_seq_genome_falls_back_to_the_assembly_in_the_fasta_name():
    run = _run(params={"aligner": "star_salmon", "genome": None,
                       "fasta": "/refs/mm39_ens113/Mus_musculus.GRCm39.dna.primary_assembly.fa"})
    run.sources["params"] = "pipeline_info/params.json"
    dseq = next(r for r in mapper.apply(run, maps.load("rnaseq")).rows if r.sample_type == "D.SEQ")
    assert dseq.attributes["Genome"].value == "GRCm39"
    assert dseq.attributes["Genome"].raw_key == "@genome_name"
    assert dseq.attributes["Genome"].source_file == "pipeline_info/params.json"


def test_every_maps_d_seq_genome_reads_the_genome_name_token():
    for pipeline in maps.available():
        rule = maps.load(pipeline).qc_attributes.get("Genome")
        if rule is not None:
            assert rule.from_key == "@genome_name", pipeline


def test_an_unknown_token_in_a_qc_rule_fails_map_load():
    raw = maps.load("rnaseq").model_dump(by_alias=True)
    raw["qc_attributes"]["Genome"]["from"] = "@no_such_token"
    with pytest.raises(ValueError, match="no_such_token"):
        maps.PipelineMap.model_validate(raw)


# --- Protocol: the pipeline's own page for the release that ran -------------------------

def _protocol(name, version):
    run = manifest.RunManifest(run_dir="/r", pipeline=manifest.PipelineInfo(name=name, version=version))
    return common._computed_pipeline_protocol(run, None, None)


@pytest.mark.parametrize("version, expected", [
    ("3.22.2", "https://nf-co.re/rnaseq/3.22.2"),
    ("v3.22.2", "https://nf-co.re/rnaseq/3.22.2"),
    ("v3.22.2-g3816d48", "https://nf-co.re/rnaseq/3.22.2"),
    ("3.22.2-5-gabc1234", "https://github.com/nf-core/rnaseq/tree/abc1234"),
    ("3.23.0dev", None),
    ("", None),
])
def test_the_protocol_names_the_release_that_ran(version, expected):
    assert _protocol("nf-core/rnaseq", version) == expected


def test_a_pipeline_outside_nf_core_gets_no_protocol():
    assert _protocol("my-lab/rnaseq", "1.0.0") is None


def test_the_rnaseq_alignment_and_expression_rows_carry_the_protocol():
    run = _run()
    run.outputs = [manifest.OutputRecord(path="star_salmon/CONTROL_REP1.markdup.sorted.bam",
                                         bytes=1, sample="CONTROL_REP1"),
                   manifest.OutputRecord(path=MATRIX, bytes=1)]
    title = "P.XYZ-250314-V1_nf-core-rnaseq-3.18.0.docx"
    rows = mapper.apply(run, maps.load("rnaseq"), context={"protocol_sop_title": title}).rows
    for sample_type in ("A.ALN", "A.GEX"):
        row = next(r for r in rows if r.sample_type == sample_type)
        assert row.attributes["Protocol"].value == title
    # Outside a build there is no generated SOP, so Protocol stays blank.
    bare = mapper.apply(run, maps.load("rnaseq")).rows
    assert all("Protocol" not in r.attributes for r in bare)


def test_every_rule_whose_type_has_protocol_names_the_protocol_token():
    """Every output rule of every map, not only rnaseq's: a type that has Protocol in
    the catalog snapshot names the generated SOP; one without (A.MSEQ) gets none."""
    catalog = json.loads((Path(__file__).resolve().parents[1] / "fixtures"
                          / "sampletype_attributes.json").read_text())["sample_types"]
    checked = set()
    for pipeline in maps.available():
        pipeline_map = maps.load(pipeline)
        rules = list(pipeline_map.outputs) + [r for o in pipeline_map.versions for r in o.outputs]
        for rule in rules:
            if "Protocol" in catalog.get(rule.sample_type, []):
                assert rule.attributes.get("Protocol") == "@protocol_sop", (pipeline, rule.id)
                checked.add(rule.sample_type)
            else:
                assert "Protocol" not in rule.attributes, (pipeline, rule.id)
    assert {"A.ALN", "A.GEX", "A.ATAC", "A.CHRM", "A.HLA", "A.SCXP", "A.VCF"} <= checked
