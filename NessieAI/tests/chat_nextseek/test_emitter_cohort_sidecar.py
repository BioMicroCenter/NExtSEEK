import csv
import json


def _sheet_header(out_dir):
    with (out_dir / "samplesheet.csv").open(newline="") as fh:
        return next(csv.reader(fh))


def test_the_sidecar_survives_a_pipeline_that_renames_sample_away(tmp_path):
    """Regression for the post-remap sidecar bug.

    bacass renames `sample` -> `ID` on the CSV (PIPELINE_COLUMN_ALIASES). ampliseq did
    (`sampleID`) until 3.0.0 moved it to the standard columns.
    Before the fix, emit_nfcore_artifacts built the sidecar from the post-remap
    rows, so `row.get("sample")` was always missing and every nfcore_sample came
    out "" — silently converting "this run processed these samples" into "this
    run processed nothing" for PipelineRun.knows_sample/uid_for. This exercises
    the real emission path (not _write_cohort_sidecar directly) so it fails
    before the emitter.py fix and passes after.
    """
    from chat_nextseek.seqera.emitter import emit_nfcore_artifacts

    rows = [{"sample": "REAL_SAMPLE_A", "accession": "D.SEQ-EXAMPLE-9"}]
    meta = {"D.SEQ-EXAMPLE-9": {"Link_PrimaryData": "/net/bmc-lab/REAL_SAMPLE_A_R1.fastq.gz",
                                "Link_SecondaryData": "/net/bmc-lab/REAL_SAMPLE_A_R2.fastq.gz"}}
    res = emit_nfcore_artifacts(tmp_path, pipeline="bacass", samplesheet_rows=rows,
                                resolutions=[], accession_metadata=meta, launch_plan=None,
                                tower_env={}, selector_rationale="t")

    # Confirm this actually exercised the aliased path: the CSV really did rename
    # `sample` away, and the real name is nowhere in the CSV headers/columns.
    header = _sheet_header(tmp_path)
    assert "ID" in header and "sample" not in header

    cohort = json.loads((tmp_path / "cohort.json").read_text())
    assert len(cohort) == 1
    assert cohort[0]["nfcore_sample"] == "REAL_SAMPLE_A"
    assert cohort[0]["d_seq_uid"] == "D.SEQ-EXAMPLE-9"
    assert cohort[0]["fastq_1"] == "/net/bmc-lab/REAL_SAMPLE_A_R1.fastq.gz"
    assert cohort[0]["fastq_2"] == "/net/bmc-lab/REAL_SAMPLE_A_R2.fastq.gz"
    assert res.samplesheet_row_count == 1


def test_the_sidecar_carries_the_uid_and_the_csv_does_not(tmp_path):
    from chat_nextseek.seqera import emitter

    rows = [{"sample": "CONTROL_REP1", "fastq_1": "/net/cluster/fastq/a_R1.fastq.gz",
             "fastq_2": "/net/cluster/fastq/a_R2.fastq.gz",
             "strandedness": "auto", "accession": "D.SEQ-EXAMPLE-1"}]
    sheet = tmp_path / "samplesheet.csv"
    emitter._write_csv(sheet, rows, ["sample", "fastq_1", "fastq_2", "strandedness"])
    emitter._write_cohort_sidecar(sheet, rows)

    # The UID must NOT reach the samplesheet nf-core consumes.
    assert "D.SEQ-EXAMPLE-1" not in sheet.read_text()

    entries = json.loads((tmp_path / "cohort.json").read_text())
    assert entries == [{"d_seq_uid": "D.SEQ-EXAMPLE-1", "nfcore_sample": "CONTROL_REP1",
                        "fastq_1": "/net/cluster/fastq/a_R1.fastq.gz",
                        "fastq_2": "/net/cluster/fastq/a_R2.fastq.gz"}]


def test_a_row_with_no_accession_is_recorded_with_a_null_uid(tmp_path):
    from chat_nextseek.seqera import emitter

    rows = [{"sample": "S1", "fastq_1": "/x_R1.fastq.gz", "fastq_2": ""}]
    sheet = tmp_path / "samplesheet.csv"
    emitter._write_cohort_sidecar(sheet, rows)
    entries = json.loads((tmp_path / "cohort.json").read_text())
    assert entries[0]["d_seq_uid"] is None
    assert entries[0]["nfcore_sample"] == "S1"


def test_genomeassembler_cohort_entry_keeps_fastq_1_despite_platform_column_rename(tmp_path):
    """Regression for the platform-column sidecar bug.

    _apply_platform_columns renames/pops fastq_1 -> ontreads (or hifireads) for every
    genomeassembler row, because PIPELINE_PLATFORM_COLUMNS.get("genomeassembler") is
    truthy regardless of which platform was actually detected — the "for leftover in
    (fastq_1, fastq_2): row.pop(...)" cleanup runs unconditionally once the table
    exists. Before the fix, cohort_rows captured the row AFTER that call, so every
    genomeassembler cohort entry had fastq_1 == "". This exercises the real emission
    path so it fails before the emitter.py fix and passes after.
    """
    from chat_nextseek.seqera.emitter import emit_nfcore_artifacts

    rows = [{"sample": "LONGREAD_A", "accession": "D.SEQ-EXAMPLE-42"}]
    meta = {"D.SEQ-EXAMPLE-42": {"Instrument": "Nanopore GridION",
                                  "Link_PrimaryData": "/net/bmc-lab/LONGREAD_A_R1.fastq.gz"}}
    res = emit_nfcore_artifacts(tmp_path, pipeline="genomeassembler", samplesheet_rows=rows,
                                resolutions=[], accession_metadata=meta, launch_plan=None,
                                tower_env={}, selector_rationale="t")

    # Confirm the platform rename actually happened: the CSV carries ontreads
    # (nanopore's read column), not fastq_1.
    sheet_text = (tmp_path / "samplesheet.csv").read_text()
    assert "ontreads" in sheet_text

    cohort = json.loads((tmp_path / "cohort.json").read_text())
    assert len(cohort) == 1
    assert cohort[0]["fastq_1"] == "/net/bmc-lab/LONGREAD_A_R1.fastq.gz"
    assert res.samplesheet_row_count == 1


def test_bamtofastq_cohort_entry_keeps_the_real_sample_name(tmp_path):
    """Same-shaped regression test for the alignment-input branch.

    bamtofastq is the only catalogued pipeline whose samplesheet_input_kind is "bam",
    so every row for it routes through emit_nfcore_artifacts's alignment branch (not
    the Luria-default branch the other cohort-sidecar tests exercise), and its column
    alias renames `sample` -> `sample_id`. This pins that the cohort_rows capture in
    that branch (already before _remap_row_for_pipeline) keeps carrying the real
    sample name rather than "".
    """
    from chat_nextseek.seqera.emitter import emit_nfcore_artifacts

    rows = [{"sample": "ALIGNED_SAMPLE_A", "accession": "A.ALN-EXAMPLE-7"}]
    meta = {"A.ALN-EXAMPLE-7": {"File_PrimaryData": "/net/bmc-lab/ALIGNED_SAMPLE_A.bam"}}
    res = emit_nfcore_artifacts(tmp_path, pipeline="bamtofastq", samplesheet_rows=rows,
                                resolutions=[], accession_metadata=meta, launch_plan=None,
                                tower_env={}, selector_rationale="t")

    sheet_text = (tmp_path / "samplesheet.csv").read_text()
    assert "sample_id" in sheet_text

    cohort = json.loads((tmp_path / "cohort.json").read_text())
    assert len(cohort) == 1
    assert cohort[0]["nfcore_sample"] == "ALIGNED_SAMPLE_A"
    assert res.samplesheet_row_count == 1


def test_ena_fanout_cohort_entry_keeps_the_real_sample_name(tmp_path):
    """Same-shaped regression test for the ENA fan-out branch.

    Dormant on the Luria path (resolutions=[] there), but reachable directly by
    constructing a non-missing ENAResolution/ENARun, which is plain dataclass
    construction — no network. Pipeline bacass is reused so the alias rename
    (`sample` -> `ID`) is also exercised in this branch.
    """
    from chat_nextseek.seqera.emitter import emit_nfcore_artifacts
    from chat_nextseek.seqera.ena import ENAResolution, ENARun

    rows = [{"sample": "ENA_SAMPLE_A", "accession": "SRR0000001"}]
    resolutions = [ENAResolution(accession="SRR0000001", runs=[
        ENARun(run_accession="SRR0000001",
               fastq_1="https://ftp.sra.ebi.ac.uk/SRR0000001_1.fastq.gz",
               fastq_2="https://ftp.sra.ebi.ac.uk/SRR0000001_2.fastq.gz",
               layout="PAIRED"),
    ])]
    res = emit_nfcore_artifacts(tmp_path, pipeline="bacass", samplesheet_rows=rows,
                                resolutions=resolutions, accession_metadata={}, launch_plan=None,
                                tower_env={}, selector_rationale="t")

    header = _sheet_header(tmp_path)
    assert "ID" in header and "sample" not in header

    cohort = json.loads((tmp_path / "cohort.json").read_text())
    assert len(cohort) == 1
    assert cohort[0]["nfcore_sample"] == "ENA_SAMPLE_A"
    assert cohort[0]["fastq_1"] == "https://ftp.sra.ebi.ac.uk/SRR0000001_1.fastq.gz"
    assert res.samplesheet_row_count == 1


def test_an_sra_backed_row_records_its_sample_as_the_uid(tmp_path):
    # A sample whose reads come from SRA carries the run accession for the Luria fetch
    # step and its NExtSEEK UID as `sample`. Recording the accession as d_seq_uid left
    # reingest with parent "SRR33048850", whose sample type nothing knows (seen live).
    from chat_nextseek.seqera import emitter

    rows = [{"sample": "D.SEQ-250409KAM-1-PUB", "fastq_1": "", "fastq_2": "",
             "accession": "SRR33048850"},
            {"sample": "my_label", "fastq_1": "", "fastq_2": "", "accession": "SRX25141024"}]
    sheet = tmp_path / "samplesheet.csv"
    emitter._write_cohort_sidecar(sheet, rows)
    entries = json.loads((tmp_path / "cohort.json").read_text())
    assert entries[0]["d_seq_uid"] == "D.SEQ-250409KAM-1-PUB"
    # An archive accession is never a UID; a sample that is not one either records none.
    assert entries[1]["d_seq_uid"] is None
