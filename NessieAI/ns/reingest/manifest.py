"""The RunManifest: the single structured artifact a harvest produces.

Nothing downstream reads the run directory again. `sources` maps each manifest
field to the file it came from so a surprising value is traceable without a
re-run, and `uid_resolution` records HOW each UID was matched so a weaker match
is never mistaken for a strong one.
"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

MANIFEST_VERSION = 1

# uid_resolution values, strongest first.
RESOLUTION_LAUNCH_RECORD = "launch_record"
RESOLUTION_FASTQ_EXACT = "fastq_path_exact"
RESOLUTION_FASTQ_BASENAME = "fastq_basename"
RESOLUTION_AMBIGUOUS = "ambiguous"
RESOLUTION_MULTIRUN = "multirun"
# A multi-run sample every one of whose samplesheet rows resolved to the same
# single D.SEQ (one record listing all the FASTQs): `d_seq_uid` is that D.SEQ,
# `d_seq_uid_multirun` stays empty, and it takes the QC backfill (harvest.py).
RESOLUTION_MULTIRUN_ONE_PARENT = "multirun_one_parent"
RESOLUTION_UNRESOLVED = "unresolved"

RUN_COMPLETE = "complete"
RUN_INCOMPLETE = "incomplete"


class PipelineInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = ""
    version: str = ""
    nextflow_version: str = ""
    run_name: str = ""


class SampleRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nfcore_sample: str
    fastq_1: str = ""
    fastq_2: str | None = None
    # The resolved parent's UID. The NAME is now historical: a parent found
    # through the launch record or by path can legitimately be an
    # already-analysed A.* sample (e.g. A.ALN, A.VCF), not only a raw D.SEQ
    # -- see maps.PipelineMap.accepts_parent_types -- but nothing downstream
    # depends on the name, so it is not renamed here. `parent_sample_type`
    # below carries the actual SampleType title this UID points at.
    d_seq_uid: str | None = None
    # The resolved parent's real SampleType title (e.g. "D.SEQ", "A.ALN"),
    # looked up from the database by `harvest.py` via
    # `nextseek_api.services.reingest_lookups.sample_types_for_uids` --
    # never parsed off the UID's prefix, since ~1.5% of real samples do not
    # follow that convention (free-text titles on CEL samples, measured
    # against the live database). Empty string means "not known": either no
    # lookup was reachable at harvest time, or the lookup could not resolve
    # this UID. `mapper.py` is the layer that decides what an unknown parent
    # type means for the QC backfill row -- it must never guess.
    parent_sample_type: str = ""
    # Populated only when `uid_resolution == RESOLUTION_MULTIRUN`: the D.SEQ
    # UIDs recovered for THIS sample's own contributing samplesheet rows
    # (see uid_resolve._resolve_multirun_parents), first-occurrence
    # de-duplicated, in samplesheet order. `d_seq_uid` above stays None for
    # a multi-run sample -- there is no single parent to name -- so this is
    # the only place a multi-run sample's lineage lives. Empty when none of
    # its rows resolved (a wholly-unresolved multi-run sample); a non-empty
    # but short list is a real, honest partial resolution, not an error.
    d_seq_uid_multirun: list[str] = Field(default_factory=list)
    uid_resolution: str = RESOLUTION_UNRESOLVED
    strandedness_declared: str | None = None
    strandedness_inferred: str | None = None
    metrics: dict[str, float | str] = Field(default_factory=dict)
    # int for a count (STAR's read numbers), float for a ratio or percentage:
    # a count cast to float lands in the workbook as 4763343.0. str only for
    # a verdict computed from measurements (derived.strandedness).
    derived: dict[str, int | float | str] = Field(default_factory=dict)
    # The sample's own samplesheet cells (its first row's), for a map to read as
    # `$samplesheet.<column>` (chipseq's `antibody`). Paths and URLs are left out:
    # fastq_1/fastq_2 above carry the reads, and no map reads a path from here.
    samplesheet: dict[str, str] = Field(default_factory=dict)


class OutputRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    bytes: int = 0
    sample: str | None = None


class ExecutionInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    processes: int = 0
    failed: int = 0
    non_terminal: int = 0
    # Failed tries that a retry of the same task later fixed; not in `failed`.
    recovered: int = 0
    # Nextflow's own completion sentence from the attempt's execution report,
    # when one was read; it outranks the trace when counting `failed`.
    nextflow_verdict: str | None = None


class CapsInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    files_read: int = 0
    bytes_read: int = 0
    truncated: list[str] = Field(default_factory=list)


class BundleSource(BaseModel):
    """The chat-uploaded bundle a run was harvested from (run-harvest --bundle).

    ``origin`` is where the bundle's file list says the run's files live: the
    uploader's statement, used for the data files' links, never read.
    """
    model_config = ConfigDict(extra="forbid")
    name: str
    sha256: str
    origin: str


class ForeignRun(BaseModel):
    """What a run with no launch record was taken on (#139, ruling G-1).

    Set only by run-harvest, harvested by a superuser: for a run folder under the
    runs root that has no PipelineRun, or for a bundle uploaded in the chat
    (``bundle``). The pipeline's identity and its samples come from the run's own
    files, named here so a reviewer can check what the upload rests on.
    """
    model_config = ConfigDict(extra="forbid")
    harvested_by_user_id: int
    harvested_at: str
    # The run file the pipeline's name and release were read from.
    pipeline_source: str
    # The run's own samplesheet, the only source of the samples' parents.
    samplesheet_source: str
    # Set when the run came as a bundle uploaded in the chat, not a cluster folder.
    bundle: BundleSource | None = None


class RunManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manifest_version: int = MANIFEST_VERSION
    run_dir: str
    # The PipelineRun run-harvest found for this run_dir. Set only by the
    # run-harvest op.
    launch_record_id: int | None = None
    # Set only by the run-harvest op, for a run with no PipelineRun that a
    # superuser harvested (#139). A manifest with neither this nor
    # `launch_record_id` was built some other way (local copies, fixtures, admin
    # tests) and is test-only: buildable by a superuser, never uploadable.
    foreign_run: ForeignRun | None = None
    run_status: str = RUN_INCOMPLETE
    pipeline: PipelineInfo = Field(default_factory=PipelineInfo)
    params: dict = Field(default_factory=dict)
    software_versions: dict[str, str] = Field(default_factory=dict)
    # Full fidelity for software_versions: {process: {tool: version}}, so a
    # tool reported at two different versions under two different processes
    # (see parsers.parse_software_versions_by_process) is never collapsed to
    # whichever `software_versions` happened to keep last. This is the
    # source of truth; `software_versions` above is the flat convenience view.
    software_versions_by_process: dict[str, dict[str, str]] = Field(default_factory=dict)
    samples: list[SampleRecord] = Field(default_factory=list)
    # {group: [its replicates' nfcore_sample, samplesheet order]}, filled only for a
    # map with `replicate_samples` (atacseq, chipseq): each sample record is then one
    # biological replicate, `<sample>_REP<replicate>`, and the group is the
    # samplesheet's own `sample`. A file named after the group (atacseq's merged
    # replicates, `<sample>.mRp.*`) carries the group as its `OutputRecord.sample`,
    # and the mapper registers it once for the group, parented by every replicate.
    # Empty for every other pipeline, whose samples stay keyed by `sample`.
    replicate_groups: dict[str, list[str]] = Field(default_factory=dict)
    # A replicate group's own rows in the map's module tables (atacseq's merged-replicate
    # FRiP and peak count), keyed `<namespace>-<column>` like a sample's `metrics`: the
    # metrics of the group's merged row, which no sample of the run carries.
    group_metrics: dict[str, dict] = Field(default_factory=dict)
    # `outputs` is the INVENTORY: one entry per candidate output file found by
    # matching inventory_globs() against a remote listing (see harvest.py) --
    # never the file's content, just its path and real size. The next reingest
    # plan matches its own per-pipeline globs (e.g.
    # "{star_salmon,star_rsem}/*.markdup.sorted.bam") against this list.
    # `named_outputs` is the second, different consumer: well-known SINGLE
    # files resolved from that same inventory by name (at minimum
    # `multiqc_report_html`, `kraken2_report`, `deseq2_dds_rdata`). A map
    # reference like "$outputs.multiqc_report_html" resolves against
    # `named_outputs`, never against `outputs` -- `outputs` is a list, so a
    # `bag.get(key)`-style lookup against it silently returns None for every
    # key (see the 2026-09-16 whole-branch review that found this).
    outputs: list[OutputRecord] = Field(default_factory=list)
    named_outputs: dict[str, str] = Field(default_factory=dict)
    # The per-sample half of `named_outputs`, {nfcore_sample: {key: path}}.
    #
    # Some well-known outputs are per-RUN (one multiqc_report.html) and some are
    # per-SAMPLE (one <sample>.kraken2.report.txt each). A single flat dict can
    # only hold one path per key, so a per-sample output resolved through it gave
    # every sample the same arbitrary file -- on a 24-sample run, 23 rows linked
    # to another sample's contamination report.
    #
    # `OutputRecord.sample` already carries the attribution, made once at harvest
    # time; this index is that attribution kept rather than discarded. A key whose
    # every match is sample-attributed is per-sample ONLY and is deliberately
    # absent from `named_outputs`, so a per_run rule referencing it resolves to
    # None instead of to whichever sample sorted first.
    named_outputs_by_sample: dict[str, dict[str, str]] = Field(default_factory=dict)
    # {OutputRecord.path: hex md5 digest}. Filled in two ways, both measured
    # by us (there is no separate provenance to track -- see the removed
    # `.md5`-sibling design in this branch's history for why that distinction
    # was deliberately dropped): (1) `harvest.harvest_local`, folding in
    # run-harvest's own automatic hash of any inventoried output cheap
    # enough to fit under granular.py's `_HARVEST_CHECKSUM_MAX_FILE_BYTES` /
    # `_HARVEST_CHECKSUM_MAX_TOTAL_BYTES` ceilings, computed during the same
    # SSH staging call that already produced the inventory -- never a second
    # round trip; and (2) `granular._run_checksum` with `--manifest-id`, an
    # explicit caller-requested hash of a caller-named set of files (e.g. a
    # multi-GB BAM too large for the automatic ceiling). Keyed by the SAME
    # run-relative path string as `OutputRecord.path` / `outputs[].path`, not
    # by a canonical name like `named_outputs` -- an arbitrary subset of the
    # inventory may be hashed, so there is no fixed set of keys to name in
    # advance. `mapper.apply` looks a row's own primary-output path up here
    # to fill `Checksum_PrimaryData`; a path with no entry (too large for
    # both the automatic ceiling and an explicit run-checksum call, or not
    # yet checksummed at all) simply contributes nothing, the same as any
    # other unresolved optional attribute.
    checksums: dict[str, str] = Field(default_factory=dict)
    # nf-core/differentialabundance's contrasts file, when it was staged from
    # the run folder: {contrast id: {variable, reference, target, blocking}}
    # (parsers.parse_contrasts). Empty when the file sits outside the run
    # folder, as older runs keep it -- the direction is then blank, never guessed.
    contrasts: dict[str, dict[str, str]] = Field(default_factory=dict)
    execution: ExecutionInfo = Field(default_factory=ExecutionInfo)
    # True when run-harvest took a run with failed processes because the caller sent
    # --allow-failed-run (set only there). The build says so in its reply and in each
    # build's open warnings, so the upload confirmation names it (PR 135 SF-7).
    failed_run_allowed: bool = False
    sources: dict[str, str] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    caps: CapsInfo = Field(default_factory=CapsInfo)

    @property
    def test_only(self) -> bool:
        """True unless run-harvest made this manifest: from a launch record, or
        as a foreign run. Never derived from `run_dir`."""
        return self.launch_record_id is None and self.foreign_run is None
