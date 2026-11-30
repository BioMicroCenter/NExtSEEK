"""A.ALN and A.GEX ``Software`` from ``@file_software``: the tools that made the row's own file,
with the versions the run recorded, in prod's "Tool vX; Tool vY" form."""
from __future__ import annotations

import pytest

from NessieAI.ns.reingest import manifest, mapper, maps
from NessieAI.ns.reingest.pipelines import rnaseq, tokens_for
from NessieAI.tests.ns.reingest.test_mapper import _run

VERSIONS = {"star": "2.7.11b", "hisat2": "2.2.1", "salmon": "1.10.3", "rsem": "1.3.1", "kallisto": "0.51.1",
            "bioconductor-tximeta": "1.20.1"}


def _software(path, versions=VERSIONS):
    run = _run(software_versions=dict(versions))
    return rnaseq._computed_file_software(run, None, {"primary_path": path})


@pytest.mark.parametrize("path, expected", [
    ("star_salmon/CONTROL_REP1/quant.sf", "STAR v2.7.11b; Salmon v1.10.3"),
    ("salmon/CONTROL_REP1/quant.sf", "Salmon v1.10.3"),
    ("star_salmon/salmon.merged.gene_counts.tsv", "STAR v2.7.11b; Salmon v1.10.3; tximeta v1.20.1"),
    ("salmon/salmon.merged.gene_counts.tsv", "Salmon v1.10.3; tximeta v1.20.1"),
    ("kallisto/kallisto.merged.gene_counts.tsv", "kallisto v0.51.1; tximeta v1.20.1"),
    ("star_rsem/rsem.merged.gene_counts.tsv", "STAR v2.7.11b; RSEM v1.3.1"),
    ("star_salmon/CONTROL_REP1.markdup.sorted.bam", "STAR v2.7.11b"),
    ("star_rsem/CONTROL_REP1.markdup.sorted.bam", "STAR v2.7.11b"),
    ("hisat2/CONTROL_REP1.markdup.sorted.bam", "HISAT2 v2.2.1"),
])
def test_the_folder_of_the_rows_file_names_the_chain(path, expected):
    assert _software(path) == expected


def test_a_tool_with_no_recorded_version_is_left_out():
    assert _software("star_salmon/CONTROL_REP1/quant.sf", {"salmon": "v1.10.3"}) == "Salmon v1.10.3"


@pytest.mark.parametrize("path", [None, "", "salmon/CONTROL_REP1.bam", "hisat2/CONTROL_REP1/quant.sf", "quant.sf"])
def test_no_quantification_folder_gives_nothing(path):
    assert _software(path) is None


def test_the_token_is_rnaseqs_own_and_run_sourced():
    from NessieAI.ns.reingest.pipelines import RUN_SOURCED_TOKENS
    assert "file_software" in tokens_for("nf-core/rnaseq")
    assert "file_software" not in tokens_for("nf-core/chipseq")
    assert "file_software" in RUN_SOURCED_TOKENS


def test_both_rnaseq_expression_rows_name_the_tools_behind_their_own_files():
    """The pseudo-aligner's quant.sf and the aligner's merged matrix in one run: each
    row describes the file it carries, not the run's aligner param."""
    run = _run(software_versions=dict(VERSIONS),
               params={"genome": "GRCm39", "aligner": "star_salmon", "pseudo_aligner": "salmon"})
    run.outputs = [manifest.OutputRecord(path="salmon/CONTROL_REP1/quant.sf", bytes=1,
                                         sample="CONTROL_REP1"),
                   manifest.OutputRecord(path="star_salmon/salmon.merged.gene_counts.tsv", bytes=1)]
    rows = {r.rule_id: r for r in mapper.apply(run, maps.load("rnaseq")).rows
            if r.sample_type == "A.GEX"}
    assert rows["quant"].attributes["Software"].value == "Salmon v1.10.3"
    assert rows["gene_counts"].attributes["Software"].value == (
        "STAR v2.7.11b; Salmon v1.10.3; tximeta v1.20.1")


def test_the_alignment_row_names_its_aligner_in_the_same_form():
    run = _run(software_versions=dict(VERSIONS))
    run.outputs = [manifest.OutputRecord(path="star_salmon/CONTROL_REP1.markdup.sorted.bam",
                                         bytes=1, sample="CONTROL_REP1")]
    row = next(r for r in mapper.apply(run, maps.load("rnaseq")).rows if r.sample_type == "A.ALN")
    assert row.attributes["Software"].value == "STAR v2.7.11b"


MATRICES = ("gene_counts", "gene_counts_scaled", "gene_counts_length_scaled", "gene_lengths",
            "gene_tpm", "transcript_counts", "transcript_lengths", "transcript_tpm")


def test_every_merged_matrix_gets_its_own_row_from_the_aligners_folder_first():
    """Both the aligner's and the pseudo-aligner's merged sets are in the run: each
    matrix kind is one A.GEX row, from star_salmon/ (as gene_counts always was), named by
    its kind in Matrix."""
    run = _run(software_versions=dict(VERSIONS),
               params={"genome": "GRCm39", "aligner": "star_salmon", "pseudo_aligner": "salmon"})
    run.outputs = [manifest.OutputRecord(path=f"{folder}/salmon.merged.{kind}.tsv", bytes=1)
                   for folder in ("star_salmon", "salmon") for kind in MATRICES]
    rows = [r for r in mapper.apply(run, maps.load("rnaseq")).rows if r.sample_type == "A.GEX"]
    assert sorted(r.attributes["Matrix"].value for r in rows) == sorted(MATRICES)
    for row in rows:
        kind = row.attributes["Matrix"].value
        assert row.rule_id == kind
        assert row.attributes["File_PrimaryData"].source_file == f"star_salmon/salmon.merged.{kind}.tsv"
        assert row.attributes["Software"].value == "STAR v2.7.11b; Salmon v1.10.3; tximeta v1.20.1"


def test_a_matrix_the_run_did_not_write_gives_no_row_and_no_warning():
    """RSEM writes four merged matrices, not eight: the other four are optional."""
    run = _run(software_versions=dict(VERSIONS), params={"genome": "GRCm39", "aligner": "star_rsem"})
    run.outputs = [manifest.OutputRecord(path=f"star_rsem/rsem.merged.{kind}.tsv", bytes=1)
                   for kind in ("gene_counts", "gene_tpm", "transcript_counts", "transcript_tpm")]
    result = mapper.apply(run, maps.load("rnaseq"))
    kinds = sorted(r.attributes["Matrix"].value for r in result.rows if r.sample_type == "A.GEX")
    assert kinds == ["gene_counts", "gene_tpm", "transcript_counts", "transcript_tpm"]
    assert not [w for w in result.warnings if "matched no file" in w and "A.GEX" in w]


# --- A.ALN: @aligner_software, every map ---

from NessieAI.ns.reingest.pipelines import common  # noqa: E402

ALIGNER_VERSIONS = {"star": "2.7.11b", "bwa": "0.7.18-r1243", "bwamem2": "2.2.1",
                    "bowtie2": "2.5.4", "bismark": "0.25.1", "bwameth": "0.2.9",
                    "hisat2": "2.2.1", "chromap": "0.2.6", "dragmap": "1.3.0"}


@pytest.mark.parametrize("aligner_ref, params, expected", [
    ("$params.aligner", {"aligner": "star_salmon"}, "STAR v2.7.11b"),
    ("$params.aligner", {"aligner": "hisat2"}, "HISAT2 v2.2.1"),
    ("$params.aligner", {"aligner": "bwa-mem"}, "BWA v0.7.18-r1243"),
    ("$params.aligner", {"aligner": "bwa-mem2"}, "BWA-MEM2 v2.2.1"),
    ("$params.aligner", {"aligner": "dragmap"}, "DRAGMAP v1.3.0"),
    ("$params.aligner", {"aligner": "bismark_hisat"}, "Bismark v0.25.1"),
    ("$params.aligner", {"aligner": "bwameth"}, "bwa-meth v0.2.9"),
    ("$params.aligner", {"aligner": "chromap"}, "Chromap v0.2.6"),
    ("bowtie2", {}, "Bowtie2 v2.5.4"),
    ("bwa mem", {}, "BWA v0.7.18-r1243"),
    ("BWA-MEM2", {}, "BWA-MEM2 v2.2.1"),
    ("STAR", {}, "STAR v2.7.11b"),
    (None, {"aligner": "bwa-mem"}, "BWA v0.7.18-r1243"),
])
def test_the_rows_aligner_and_its_recorded_version(aligner_ref, params, expected):
    run = _run(software_versions=dict(ALIGNER_VERSIONS), params={"genome": "GRCm39", **params})
    assert common._computed_aligner_software(run, None, {"aligner_ref": aligner_ref}) == expected


@pytest.mark.parametrize("aligner_ref, versions", [
    ("bowtie2", {}),                      # the run recorded no version for it
    ("minimap2", {"minimap2": "2.28"}),   # an aligner not listed
    (None, dict(ALIGNER_VERSIONS)),       # nothing names the aligner
])
def test_no_aligner_or_no_version_gives_nothing(aligner_ref, versions):
    run = _run(software_versions=versions, params={"genome": "GRCm39"})  # no aligner param
    assert common._computed_aligner_software(run, None, {"aligner_ref": aligner_ref}) is None


ALN_PIPELINE_MAPS = ("chipseq", "cutandrun", "fastquorum", "methylseq", "oncoanalyser", "rnaseq",
                     "rnadnavar", "sarek")


@pytest.mark.parametrize("name", sorted(p.name.split(".")[0] for p in maps.MAPS_DIR.glob("*.outputs.json")))
def test_every_alignment_rule_names_its_aligner_in_software(name):
    for rule in maps.load(name).outputs:
        if rule.sample_type == "A.ALN":
            assert rule.attributes.get("Software") == "@aligner_software", (name, rule.id)
            assert (rule.attributes.get("Pipeline") == "$pipeline.name") == (name in ALN_PIPELINE_MAPS), (
                name, rule.id)


def test_rnaseq_expression_rows_carry_no_also_in_run_note():
    """The pseudo-aligner's copy of each matrix loses to the aligner's and is no longer
    named in A.GEX Notes; the alternative-picks report still lists it."""
    run = _run(software_versions=dict(VERSIONS),
               params={"genome": "GRCm39", "aligner": "star_salmon", "pseudo_aligner": "salmon"})
    run.outputs = [manifest.OutputRecord(path=f"{folder}/salmon.merged.{kind}.tsv", bytes=1)
                   for folder in ("star_salmon", "salmon") for kind in MATRICES]
    result = mapper.apply(run, maps.load("rnaseq"),
                          context={"has_attribute": lambda st, a: True})
    rows = [r for r in result.rows if r.sample_type == "A.GEX"]
    assert rows and all("Notes" not in r.attributes for r in rows)
    assert all("File_SecondaryData" not in r.attributes for r in rows)


def test_a_rule_that_keeps_the_default_still_notes_its_losers():
    rule = maps.OutputRule(id="x", candidates=["a/*.tsv", "b/*.tsv"], sample_type="A.GEX",
                           cardinality="per_run", primary_data=True)
    assert rule.note_losing_candidates is True
    run = _run()
    run.outputs = [manifest.OutputRecord(path="a/m.tsv", bytes=1),
                   manifest.OutputRecord(path="b/m.tsv", bytes=1)]
    assert [o.path for o in mapper._noted_losers(rule, run, None)] == ["b/m.tsv"]
    off = rule.model_copy(update={"note_losing_candidates": False})
    assert mapper._noted_losers(off, run, None) == []
