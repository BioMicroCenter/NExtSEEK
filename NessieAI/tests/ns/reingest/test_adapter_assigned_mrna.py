"""D.SEQ AdapterPercent, AssignedPercent and MRNAPercent from an nf-core/rnaseq run:
Trim Galore's reads with adapters (MultiQC's cutadapt table, per mate), featureCounts'
assigned share (its per-sample summary) and RSeQC's CDS plus UTR share."""
from __future__ import annotations

import pytest

from NessieAI.ns.reingest import derived, harvest, mapper, maps, parsers
from NessieAI.tests.ns.reingest.test_mapper import _run

SUMMARY = ("Status\t/work/CONTROL_REP1.markdup.sorted.bam\nAssigned\t8000\nUnassigned_Unmapped\t500\n"
           "Unassigned_NoFeatures\t1200\nUnassigned_Ambiguity\t300\nUnassigned_MultiMapping\t0\n")


def test_the_featurecounts_summary_reads_assigned_over_every_category():
    assert parsers.parse_featurecounts_summary(SUMMARY) == {"assigned": 8000, "total": 10000}


@pytest.mark.parametrize("text", ["", "Status\tx.bam\n", "Status\tx.bam\nAssigned\t0\nUnassigned_Unmapped\t0\n"])
def test_a_summary_with_nothing_counted_gives_nothing(text):
    assert parsers.parse_featurecounts_summary(text) == {}


def test_mate_rows_of_a_module_table_become_r1_and_r2_keys():
    table = {"CONTROL_REP1_1": {"r_processed": 100.0, "r_with_adapters": 40.0},
             "CONTROL_REP1_2": {"r_processed": 100.0, "r_with_adapters": 44.0},
             "CONTROL_REP10_1": {"r_processed": 1.0, "r_with_adapters": 1.0}}
    metrics = harvest._module_metrics("CONTROL_REP1", {"cutadapt_reads": ("", table, ("_1", "_2"))})
    assert metrics == {"cutadapt_reads-r_processed@R1": 100.0, "cutadapt_reads-r_with_adapters@R1": 40.0,
                       "cutadapt_reads-r_processed@R2": 100.0, "cutadapt_reads-r_with_adapters@R2": 44.0}


def test_a_single_end_sample_is_read_from_its_own_row():
    table = {"S1": {"r_processed": 50.0, "r_with_adapters": 5.0}}
    assert harvest._module_metrics("S1", {"cutadapt_reads": ("", table, ("_1", "_2"))}) == {
        "cutadapt_reads-r_processed": 50.0, "cutadapt_reads-r_with_adapters": 5.0}


def test_adapter_pct_pools_both_mates():
    out = derived.from_metrics({"cutadapt_reads-r_processed@R1": 1000000, "cutadapt_reads-r_with_adapters@R1": 400000,
                                "cutadapt_reads-r_processed@R2": 1000000, "cutadapt_reads-r_with_adapters@R2": 440000})
    assert out["adapter_pct"] == round((400000 + 440000) / (2 * 1000000) * 100, 4)


def test_adapter_pct_single_end_and_missing():
    assert derived.from_metrics({"cutadapt_reads-r_processed": 200, "cutadapt_reads-r_with_adapters": 50})[
        "adapter_pct"] == 25.0
    assert "adapter_pct" not in derived.from_metrics({"cutadapt_reads-r_processed@R1": 0})


def test_assigned_pct_from_the_summary_counts():
    assert derived.from_metrics({"featurecounts-assigned": 8000, "featurecounts-total": 10000})["assigned_pct"] == 80.0
    assert "assigned_pct" not in derived.from_metrics({"featurecounts-assigned": 8000})


def test_mrna_pct_is_cds_plus_utr():
    out = derived.compute({"cds_pct": 60.25, "utr_pct": 20.5, "intron_pct": 5.0, "intergenic_pct": 1.0},
                          None, None, None, None)
    assert out["mrna_pct"] == 80.75
    assert "mrna_pct" not in derived.compute({"cds_pct": 70.0}, None, None, None, None)


def test_the_three_reach_the_d_seq_row_with_their_source_files():
    run = _run(derived={"adapter_pct": 41.5, "assigned_pct": 80.0, "mrna_pct": 80.75})
    run.sources.update({"metrics_cutadapt_reads": "multiqc/star_salmon/multiqc_report_data/multiqc_cutadapt.txt",
                        "metrics_featurecounts": "*/featurecounts/<sample>.featureCounts.*.summary"})
    dseq = next(r for r in mapper.apply(run, maps.load("rnaseq")).rows if r.sample_type == "D.SEQ")
    assert {k: dseq.attributes[k].value for k in ("AdapterPercent", "AssignedPercent", "MRNAPercent")} == {
        "AdapterPercent": 41.5, "AssignedPercent": 80.0, "MRNAPercent": 80.75}
    assert dseq.attributes["AdapterPercent"].source_file.endswith("multiqc_cutadapt.txt")


def test_the_new_inputs_are_claimed_not_left_unmapped():
    claimed = mapper.claimed_raw_keys(maps.load("rnaseq"))
    assert {"cutadapt_reads-r_with_adapters@R1", "cutadapt_reads-r_processed@R2",
            "featurecounts-assigned", "featurecounts-total"} <= claimed
