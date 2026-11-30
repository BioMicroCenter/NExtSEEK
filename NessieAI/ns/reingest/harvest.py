"""Walk an allowlisted file set and build the RunManifest.

`harvest_local` works on a directory already on this filesystem. The op layer
stages the allowlisted files off Luria and then calls this, which is the whole
reason the harvester is testable against a fixture with no cluster access.

multiqc_data.json is deliberately NOT in the allowlist. It carries the same
numbers as the .txt tables at several MB instead of tens of KB, and reading it
would put the harvest outside the CC turn budget.
"""
from __future__ import annotations

import csv
import fnmatch
import io
import json
import os
from collections import Counter
from pathlib import Path
from typing import Callable

from NessieAI.ns.reingest import derived, manifest, mapper, maps, parsers

# Each of these is used verbatim below -- never retyped as a second, separate
# literal -- so the allowlist and what harvest_local actually reads can never
# drift apart. That drift is exactly what let the two RSeQC patterns go
# missing from GENERIC_GLOBS for a while: the run-harvest op (Task 9) stages
# files off the cluster by iterating GENERIC_GLOBS over SSH, so a pattern
# harvest_local reads but GENERIC_GLOBS omits is a pattern that is never
# staged, and every real run's per-sample `derived` would silently come back
# empty. test_every_glob_the_harvester_reads_is_in_generic_globs guards this.
#
# Verified against a real nf-core/rnaseq 3.22.2 run. Each line here was wrong
# in the version written from documentation; see the fixture README.
_PARAMS_GLOB = "pipeline_info/params*.json"
_SOFTWARE_VERSIONS_GLOB = "pipeline_info/*software*versions*.yml"  # nf_core_<pipeline>_software_mqc_versions.yml
# nf-core/differentialabundance 1.5.0 writes the same softwareVersionsToYAML
# content under this name instead. Read only when the file above is absent.
_COLLATED_VERSIONS_GLOB = "pipeline_info/collated_versions.yml"
_EXECUTION_TRACE_GLOB = "pipeline_info/execution_trace*.txt"
# the input samplesheet, beside nextflow.config -- ABSENT in nf-core/rnaseq
# 3.22, which writes no validated samplesheet into the results directory
# (see the fixture README). When missing, sample identity falls back to the
# general-stats rows.
#
# A bare "*.csv" glob is not enough by itself: with `--outdir .` the results
# root IS the run dir, and the fetchngs pre-stage can write its own `ids.csv`
# there too. `sorted(["samplesheet.csv", "ids.csv"])[0]` is `ids.csv` --
# picked silently, ahead of the real samplesheet, by a `first()` that only
# sorts alphabetically. `_find_samplesheet` below is the guard: it prefers an
# exact `samplesheet.csv`, then any `samplesheet*.csv`, before falling back to
# whatever else this glob matched, and it rejects any candidate whose header
# has no `sample` column -- `ids.csv` (empty, or one bare accession per line)
# never has one, so it is never mistaken for the real thing even when it
# sorts first.
_SAMPLESHEET_GLOB = "*.csv"
# multiqc_report_data's flat text tables. A single "*" here does NOT
# distinguish MultiQC's per-module summary tables from its `*_plot_*.txt`
# series files -- this also matches e.g. multiqc_featurecounts_biotype_plot.txt.
# That is fine: harvest_local below only ever picks out multiqc_general_stats.txt
# by name (first_named), so the breadth here just means the allowlist stages
# (and this could, in future, read) the other per-module tables too, per the
# fixture README's note that they are the preferred source over the
# per-sample RSeQC files. multiqc_data.json is excluded separately -- 11.8 MB
# against general_stats' 10.5 KB.
_MULTIQC_TXT_GLOB = "multiqc*/**/*_data/multiqc_*.txt"
# Per-module MultiQC tables read for tools that put nothing in general stats:
# {file name: (key namespace, Sample-column suffix, shape, columns)}. Each column (each of
# `columns` when the map names some) becomes the
# metric `<namespace>-<column>`, the same shape as a general-stats key; general
# stats wins where both have one. nf-core/hlatyping's OptiType alleles are only
# in multiqc_optitype.txt, whose Sample column keeps OptiType's "_result"
# (verified on a real 2.2.0 run). Staged by _MULTIQC_TXT_GLOB, so no new glob.
_MODULE_TABLES: dict[str, tuple] = {
    "multiqc_optitype.txt": ("optitype", "_result", "table", (), ()),
}
# Where a module table is looked for, by its file name: a MultiQC data folder. A map's own
# tables (`module_tables`) may be .yaml, which only that map's harvest_globs stage.
_MULTIQC_DATA_DIR = "multiqc*/**/*_data/"
_RSEQC_READ_DISTRIBUTION_GLOB = "*/rseqc/read_distribution/*.read_distribution.txt"
_RSEQC_INFER_EXPERIMENT_GLOB = "*/rseqc/infer_experiment/*.infer_experiment.txt"
# STAR's own per-sample summary. In GENERIC_GLOBS because it is PARSED
# (parse_star_log -> unaligned_reads), not merely staged: every map already
# named it in harvest_globs, but nothing read that field, so the file was
# never fetched and UnalignedReads could never be produced.
_STAR_LOG_GLOB = "*/log/*.Log.final.out"
# nf-core/differentialabundance's contrasts file, at the run folder's top level
# (where `--outdir .` launches keep it). A .csv one is already staged by
# _SAMPLESHEET_GLOB; these add the .tsv and YAML forms 2.0.0 also accepts.
# harvest_local reads only the one file params.contrasts names.
_CONTRASTS_TSV_GLOB = "*.tsv"
_CONTRASTS_YAML_GLOB = "*.y*ml"
# Nessie's own launch files, beside pipeline_info/ (its run.sh launches with
# `--outdir .`): the run's params, for a release that writes no params JSON
# (parsers.parse_launch_params).
_LAUNCH_PARAMS_GLOB = "params.yml"
_LAUNCH_SCRIPT_GLOB = "run.sh"

GENERIC_GLOBS: tuple[str, ...] = (
    _PARAMS_GLOB,
    _SOFTWARE_VERSIONS_GLOB,
    _COLLATED_VERSIONS_GLOB,
    _EXECUTION_TRACE_GLOB,
    _SAMPLESHEET_GLOB,
    _MULTIQC_TXT_GLOB,
    _RSEQC_READ_DISTRIBUTION_GLOB,
    _RSEQC_INFER_EXPERIMENT_GLOB,
    _STAR_LOG_GLOB,
    _CONTRASTS_TSV_GLOB,
    _CONTRASTS_YAML_GLOB,
    _LAUNCH_PARAMS_GLOB,
    _LAUNCH_SCRIPT_GLOB,
)

# Not a glob: the stage script (granular._STAGE_SCRIPT) reads Nextflow's
# completion verdict out of the newest pipeline_info/execution_report*.html on
# the cluster and writes {"path", "verdict"} under this name at the staged
# root. The report itself is never staged: it embeds every task's data and can
# exceed MAX_FILE_BYTES. Absent when the run has no report.
RUN_VERDICT_NAME = "__nextseek_run_verdict__.json"

def staged_globs() -> tuple[str, ...]:
    """What the remote stager copies: GENERIC_GLOBS plus every map's harvest_globs.

    `GENERIC_GLOBS` is the generic core every pipeline shares (params, software
    versions, execution trace, samplesheet, MultiQC tables). `harvest_globs` is
    each map's own per-pipeline list -- STAR logs, samtools stats, Picard
    duplication metrics, qualimap results, featureCounts summaries, tx2gene --
    which sat in the map files read by nothing at all, so the files someone had
    identified as wanted were never fetched.

    GENERIC_GLOBS stays the authority for what this module PARSES; this function
    is only what gets copied. A staged file with no parser costs staging budget
    and yields nothing, so adding a pattern to a map's harvest_globs is a real
    cost, not free.

    A map pattern whose FILENAME part is one `inventory_globs()` already claims is
    dropped, because staging and inventory are mutually exclusive by design:
    inventory files are listed and checksummed in place, never transferred. The
    scrnaseq map declares `**/*.h5ad` among its harvest_globs, and honouring that
    literally would try to copy single-cell matrices off the cluster -- the
    4 MB per-file cap would reject most of them, but "rejected by a cap" is not
    the same as "never asked for", and a small one would come across as binary
    nothing parses. Inventory owns those extensions; this list is text.

    Map patterns are brace-expanded here, before they leave the server and
    before the inventory check. The stage script matches with pathlib's glob,
    which has no ``{a,b}`` syntax, so a braced pattern reached it literally and
    matched nothing: on a real rnaseq run,
    ``{star_salmon,star_rsem,hisat2}/samtools_stats/*.{flagstat,idxstats,stats}``
    matched 0 files and its plain forms 15. The inventory check compares file
    names, so it must see ``*.flagstat``, not ``*.{flagstat,idxstats,stats}``.
    The maps keep the braced form, which their output rules share.
    test_no_staged_pattern_still_has_braces guards this.
    """
    inventory_names = {pattern.rsplit("/", 1)[-1] for pattern in inventory_globs()}
    extra = tuple(
        pattern
        for braced in maps.all_harvest_globs()
        for pattern in mapper._expand_braces(braced)
        if pattern.rsplit("/", 1)[-1] not in inventory_names)
    return tuple(dict.fromkeys((*GENERIC_GLOBS, *extra)))


# A sibling to GENERIC_GLOBS, but for a completely different purpose:
# GENERIC_GLOBS is small QC/metadata TEXT that gets staged (copied) and read
# for content; the inventory is never staged (never copied back) -- it is
# LISTED (name + real size) by granular.py's _STAGE_SCRIPT, which walks the
# run directory remotely and emits one inventory entry per match, subject to
# the SAME containment guards (no symlinks, no escapes, no hardlinks) as
# staging, plus its own file-count cap (MAX_INVENTORY_FILES). A match small
# enough to fit granular.py's hashing ceilings is additionally read in place
# to md5 it -- read remotely, never transferred. See MAX_INVENTORY_FILES
# below for the ceilings, and _stage_run_dir's docstring for why.
#
# The inventory is two lists. CORE_INVENTORY_GLOBS, below, is the generic part
# every pipeline shares: the file classes that can become primary data (A.ALN,
# A.VCF, ...) or a named single-file link (multiqc_report_html, kraken2_report,
# deseq2_dds_rdata -- see _NAMED_OUTPUT_MATCHERS): alignment files and their
# indexes, single-cell/R objects, VCFs, the MultiQC html report, and
# contaminant-screening reports. Deliberately broad ("**"). Everything specific
# to one pipeline is that pipeline map's own `inventory_globs`, and
# inventory_globs() returns the union of the two -- the list the stager uses.
CORE_INVENTORY_GLOBS: tuple[str, ...] = (
    # Alignment files and their indexes.
    "**/*.bam",
    "**/*.bam.bai",
    "**/*.cram",
    "**/*.cram.crai",
    # Single-cell / R objects that become primary data or a named link.
    "**/*.h5ad",
    "**/*.mtx",
    "**/*.mtx.gz",
    "**/*.rds",
    "**/*.RData",
    # Variant calls.
    "**/*.vcf",
    "**/*.vcf.gz",
    # The MultiQC html report -- named link $outputs.multiqc_report_html.
    # "*" before the name: nf-core/scrnaseq prefixes it with the run name
    # (M188_multiqc_report.html).
    "multiqc*/**/*multiqc_report.html",
    # nf-core/rnavar >=1.3 publishes its report under reports/, which the
    # pattern above (anchored at a top-level multiqc* folder) never reaches.
    "**/reports/multiqc/*multiqc_report.html",
    # Contaminant screening reports -- named link $outputs.kraken2_report.
    "**/*.kraken2.report.txt",
    # Pipeline-specific patterns live in each map's inventory_globs.
)


def matrix_globs() -> tuple[str, ...]:
    """What the stager copies whole under the matrix caps: every map's
    ``count_matrix_globs``, brace-expanded, best first within each map."""
    return tuple(dict.fromkeys(
        p for braced in maps.all_count_matrix_globs() for p in maps.expand_braces(braced)))


def _gene_count_summary(base: Path, pipeline_map, caps, sources: dict[str, str],
                        warnings: list[str]):
    """The first of the map's count matrices present in the staged copy, reduced
    (``derived.summarize_count_matrix``), or None. Over MAX_MATRIX_BYTES it is
    recorded in ``caps.truncated`` and left unread; an empty file (a placeholder
    from fetch_run.sh) is skipped for the next candidate."""
    if pipeline_map is None:
        return None
    for braced in pipeline_map.count_matrix_globs:
        for pattern in maps.expand_braces(braced):
            for path in sorted(base.glob(pattern)):
                if not path.is_file() or path.is_symlink():
                    continue
                rel = str(path.relative_to(base))
                size = path.stat().st_size
                if size == 0:
                    continue
                if size > MAX_MATRIX_BYTES:
                    caps.truncated.append(rel)
                    continue
                with open(path, encoding="utf-8", errors="replace") as handle:
                    summary = derived.summarize_count_matrix(handle)
                if summary is None:
                    warnings.append(f"{rel}: not a genes-by-samples count matrix; "
                                    "GenesDetected and Top30CountPercent left blank")
                    continue
                sources[f"metrics_{derived.GENE_COUNTS_NAMESPACE}"] = rel
                return summary
    return None


def inventory_globs() -> tuple[str, ...]:
    """What the stager lists (names and sizes, never copies): the shared core
    plus every map's own ``inventory_globs``, brace-expanded because the stage
    script uses pathlib's glob."""
    extra = (p for braced in maps.all_inventory_globs() for p in maps.expand_braces(braced))
    return tuple(dict.fromkeys((*CORE_INVENTORY_GLOBS, *extra)))


MAX_FILE_BYTES = int(os.environ.get("NEXTSEEK_HARVEST_MAX_FILE_BYTES", 4_000_000))
MAX_TOTAL_BYTES = int(os.environ.get("NEXTSEEK_HARVEST_MAX_TOTAL_BYTES", 32_000_000))
MAX_FILES = int(os.environ.get("NEXTSEEK_HARVEST_MAX_FILES", 500))
# Gene count matrices (maps' count_matrix_globs) are copied whole under caps of
# their own: a mouse genes-by-12-samples matrix is ~7 MB, past MAX_FILE_BYTES, and
# grows with the sample count. Read a line at a time, never held in memory.
MAX_MATRIX_BYTES = int(os.environ.get("NEXTSEEK_HARVEST_MAX_MATRIX_BYTES", 128_000_000))
MAX_MATRIX_TOTAL_BYTES = int(os.environ.get("NEXTSEEK_HARVEST_MAX_MATRIX_TOTAL_BYTES", 256_000_000))
# The inventory lists names and sizes for every match; nothing is
# transferred, but a match cheap enough to fit under granular.py's own
# `_HARVEST_CHECKSUM_MAX_FILE_BYTES`/`_HARVEST_CHECKSUM_MAX_TOTAL_BYTES`
# ceilings IS read and hashed in place (see `_stage_run_dir`'s docstring and
# `_STAGE_SCRIPT`). The inventory listing itself still needs no byte ceiling
# of its own, only this count cap, the same idiom as the other caps above.
MAX_INVENTORY_FILES = int(os.environ.get("NEXTSEEK_HARVEST_MAX_INVENTORY_FILES", 500))

# MultiQC's per-read rows (`<sample>_1`, `<sample>_2`) populate only these
# modules' columns; every other module (star, salmon, samtools_*, qualimap_*,
# ...) is per-sample and leaves them blank. See _classify_general_stats_row.
_PER_READ_ROW_PREFIXES = ("fastqc_raw-", "fastqc_trimmed-", "cutadapt-")


def harvest_local(root: str, *, inventory=None, lookup_by_fastq=None,
                   sample_type_lookup=None,
                   run_dir: str | None = None) -> manifest.RunManifest:
    """`root` stays the filesystem read root -- it is where every glob below
    actually looks for files, local disk only, no SSH, no network.

    `run_dir` is a LABEL for provenance and lookup, not a path this function
    reads from: it is what the caller staged `root` FROM (e.g. the cluster
    run directory), used for `RunManifest.run_dir`, `PipelineInfo.run_name`,
    and as the key `uid_resolve.resolve` looks up `PipelineRun.run_dir`
    against. It defaults to `str(root)` so an existing local-directory caller
    (or test) that never passes it keeps today's behavior unchanged. A
    caller that stages into a `tempfile.TemporaryDirectory()` and forgets to
    pass the real `run_dir` gets a manifest labeled with the temp path --
    which never matches any `PipelineRun` row, so the launch record (the
    primary UID source) silently resolves nothing.

    `inventory` is the OUTPUT-file listing (`[{"path", "bytes"}, ...]`) a
    caller gathered remotely by matching inventory_globs() against the real
    run directory -- see granular.py's `_STAGE_SCRIPT`. This function stays
    local-only and never sees that real directory (only `root`, a staged
    temp copy of the small GENERIC_GLOBS text files), so it cannot gather
    the inventory itself; it only turns the given listing into
    `RunManifest.outputs` and, from that, `RunManifest.named_outputs`.
    Defaults to `None` (treated as empty) so a purely local caller -- one
    with no remote listing to pass, e.g. an existing test or a
    local-directory caller -- still works, just with no outputs recorded.

    `lookup_by_fastq(path, types)` is the fastq-path fallback UID lookup
    (see `uid_resolve`'s module docstring for when it is tried at all); its
    contract now takes a second argument, the tuple of sample-type codes to
    search, because a run's pipeline map may declare a wider
    `accepts_parent_types` than the default `("D.SEQ",)` (see
    `maps.PipelineMap.accepts_parent_types`). This function is the one that
    resolves the map: it knows `out.pipeline.name` (parsed from
    software_versions, above) and `uid_resolve` does not, so `uid_resolve`
    itself keeps its original one-argument `Callable[[str], list[str]]`
    contract unchanged -- what it receives below is a closure that has
    already bound in the resolved `types` for this run. Defaults to `None`
    (treated as never matching anything) so a caller with nothing to look up
    against -- an existing test, or a local-directory caller with no D.SEQ
    catalog at hand -- still works.

    `sample_type_lookup(uids)` is the batched SampleType-title lookup (see
    `nextseek_api.services.reingest_lookups.sample_types_for_uids`), called
    ONCE for every resolved parent UID in the whole run -- never once per
    sample. Its result fills `SampleRecord.parent_sample_type`, which
    `mapper.py` uses to build the QC backfill row for the parent's REAL type
    instead of a hardcoded guess (see that module's docstring for why: a
    parent found by launch record or path can now legitimately be an
    already-analysed A.* sample, not only D.SEQ, and the UID's own prefix is
    not a reliable enough signal to parse instead of asking the database).
    Kept as an injected callable, the same reason `lookup_by_fastq` is: this
    module stays free of any import of the Django host (see
    NessieAI/tests/api/test_nessie_boundaries.py's back-edge allowlist), so
    the caller supplies the query rather than this function reaching for it
    directly. Defaults to `None` (treated as resolving nothing) so a caller
    with no way to reach the lookup -- an existing test, or a caller wired
    before this parameter existed -- still works, just with every sample's
    `parent_sample_type` left at `""` ("not known"); `mapper.py` is the layer
    that decides what an unknown parent type means for the backfill, never
    this one.
    """
    base = Path(root)
    resolved_run_dir = run_dir if run_dir is not None else str(base)
    caps = manifest.CapsInfo()
    sources: dict[str, str] = {}
    warnings: list[str] = []

    def read(rel: str) -> str | None:
        path = base / rel
        if not path.is_file():
            return None
        size = path.stat().st_size
        if size > MAX_FILE_BYTES or caps.bytes_read + size > MAX_TOTAL_BYTES \
                or caps.files_read >= MAX_FILES:
            caps.truncated.append(rel)
            return None
        caps.files_read += 1
        caps.bytes_read += size
        return path.read_text(encoding="utf-8", errors="replace")

    def first(pattern: str) -> tuple[str, str] | None:
        for path in sorted(base.glob(pattern)):
            rel = str(path.relative_to(base))
            text = read(rel)
            if text is not None:
                return rel, text
        return None

    def newest(pattern: str, what: str) -> tuple[str, str] | None:
        """The newest readable match: the last attempt of a restarted run.

        `nextflow run -resume` in the same folder (Nessie's own launch
        template does this) writes one timestamped params file and one
        execution trace per attempt, and nf-core's timestamps sort
        chronologically. The first match is the first attempt, whose
        parameters and failures no longer describe the run, so the last one
        is read and the ignored attempts are named in a warning.
        """
        paths = [str(path.relative_to(base)) for path in sorted(base.glob(pattern))]
        for i in range(len(paths) - 1, -1, -1):
            text = read(paths[i])
            if text is not None:
                if len(paths) > 1:
                    warnings.append(
                        f"{len(paths)} {what}, one per attempt of a restarted run: "
                        f"using the newest, {paths[i]}; ignored "
                        + ", ".join(p for p in paths if p != paths[i]))
                return paths[i], text
        return None

    def all_named(pattern: str, filename: str) -> list[str]:
        """Every allowlisted path named exactly `filename`, sorted.

        `_MULTIQC_TXT_GLOB` is deliberately broader than "just general
        stats" (see its comment above), so the specific file this stage
        wants is picked out by name from that same allowlisted glob, rather
        than a second, narrower glob pattern typed separately that could
        drift from GENERIC_GLOBS.

        Returns EVERY match rather than the first, because a run that set
        both `--aligner` and `--pseudo_aligner` publishes one MultiQC tree
        per quantification route and the sorted-first one is the wrong
        answer: `multiqc/salmon/` sorts before `multiqc/star_salmon/`, so
        every QC number would silently come from pseudo-alignment. The
        choice belongs to `_pick_metrics_source`, which reads the run's own
        declared aligner instead of guessing.
        """
        return [
            str(path.relative_to(base))
            for path in sorted(base.glob(pattern))
            if path.name == filename
        ]

    out = manifest.RunManifest(run_dir=resolved_run_dir)

    found = newest(_PARAMS_GLOB, "params files")
    if found:
        sources["params"], text = found[0], found[1]
        out.params = parsers.parse_params(text)
    else:
        # nf-core/atacseq 2.1.2 writes no params JSON: rebuild the params from the
        # files Nessie launched it with, so $params.genome and $params.aligner resolve.
        launch = [f for f in (first(_LAUNCH_PARAMS_GLOB), first(_LAUNCH_SCRIPT_GLOB)) if f]
        if launch:
            texts = {rel: text for rel, text in launch}
            out.params = parsers.parse_launch_params(texts.get(_LAUNCH_PARAMS_GLOB),
                                                     texts.get(_LAUNCH_SCRIPT_GLOB))
            sources["params"] = " + ".join(texts)

    _read_contrasts(out, base, read, sources, warnings)

    found = first(_SOFTWARE_VERSIONS_GLOB) or first(_COLLATED_VERSIONS_GLOB)
    has_versions = found is not None
    if found:
        sources["software_versions"], text = found[0], found[1]
        out.software_versions = parsers.parse_software_versions(text)
        by_process = parsers.parse_software_versions_by_process(text)
        out.software_versions_by_process = by_process

        # Wire up the conflict warning: the flat map above keeps only the
        # last-seen version for a tool reported at several distinct versions
        # across processes (e.g. "star" at 2.7.10a under
        # MAKE_TRANSCRIPTS_FASTA and 2.7.11b under STAR_ALIGN in the 3.22
        # fixture). software_version_conflicts() names exactly what that
        # flattening discarded; surface it so a reader of `software_versions`
        # alone is warned it may not be the whole picture.
        for tool, versions in sorted(parsers.software_version_conflicts(text).items()):
            warnings.append(
                f"{tool}: conflicting versions across processes "
                f"({', '.join(versions)})")

        workflow_block = by_process.get("Workflow", {})
        pipeline_name = next((k for k in workflow_block if k != "Nextflow"), "")
        out.pipeline = manifest.PipelineInfo(
            name=pipeline_name or _pipeline_name(out.params),
            version=str(workflow_block.get(pipeline_name, "")
                        or out.params.get("pipeline_version", "")),
            nextflow_version=str(workflow_block.get("Nextflow", "")),
            run_name=Path(resolved_run_dir).name,
        )

    # Which sample types this run's own pipeline may point back to as a
    # parent -- see maps.PipelineMap.accepts_parent_types. `out.pipeline.name`
    # is only just now known (parsed from software_versions just above; it is ""
    # when that file never arrived), so this is the first point in the
    # harvest where the map CAN be resolved -- not at this function's own
    # call site (the caller stages files and invokes harvest_local before
    # any pipeline identity is known at all). An unrecognised or not-yet-
    # committed pipeline name (UnknownPipelineMap, or "" itself) falls back
    # to the same ("D.SEQ",) scope this lookup always used, rather than
    # raising out of a read-only harvest step.
    try:
        pipeline_map = maps.load(out.pipeline.name) if out.pipeline.name else None
    except maps.UnknownPipelineMap:
        pipeline_map = None
    # A release that publishes MultiQC below the run root (cutandrun's 04_reporting/)
    # names its data folders in the map; they are searched beside the generic ones.
    multiqc_dirs = [_MULTIQC_DATA_DIR, *(pipeline_map.multiqc_data_dirs if pipeline_map is not None else ())]

    def multiqc_named(filename: str) -> list[str]:
        return sorted(dict.fromkeys(p for d in multiqc_dirs for p in all_named(d + filename, filename)))

    found = newest(_EXECUTION_TRACE_GLOB, "execution traces")
    has_execution = found is not None
    if found:
        sources["execution"], text = found[0], found[1]
        trace = parsers.parse_execution_trace(text)
        recovered_tasks = trace.pop("recovered_tasks")
        out.execution = manifest.ExecutionInfo(**trace)
        _apply_run_verdict(out.execution, recovered_tasks, found[0],
                           _read_run_verdict(base), warnings)

    stats: dict[str, dict] = {}
    stats_source: str | None = None
    candidates = multiqc_named("multiqc_general_stats.txt")
    picked = _pick_metrics_source(candidates, out.params, warnings)
    text = read(picked) if picked else None
    if text is not None:
        stats_source = picked
        sources["metrics"] = stats_source
        stats = parsers.parse_general_stats(text)
    elif not candidates:
        warnings.append("no multiqc general stats found; QC metrics unavailable")
    else:
        warnings.append(
            f"multiqc general stats at {picked} could not be read; "
            "QC metrics unavailable")

    from NessieAI.ns.reingest import uid_resolve

    accepts_parent_types = (
        tuple(pipeline_map.accepts_parent_types) if pipeline_map is not None
        else ("D.SEQ",))

    module_tables: dict[str, tuple[str, dict[str, dict]]] = {}
    wanted_tables = dict(_MODULE_TABLES)
    if pipeline_map is not None:
        wanted_tables.update({name: (table.namespace, table.suffix, table.shape, tuple(table.columns),
                                     tuple(table.mates))
                              for name, table in pipeline_map.module_tables.items()})
    for filename, (namespace, suffix, shape, columns, *rest) in wanted_tables.items():
        mates = rest[0] if rest else ()
        if namespace in module_tables:
            continue  # the same table as .txt and as .yaml: the first one read wins
        path = _pick_module_table(multiqc_named(filename), picked, warnings)
        text = read(path) if path else None
        if text is not None:
            sources[f"metrics_{namespace}"] = path
            parse = (parsers.parse_multiqc_yaml_table if filename.endswith((".yaml", ".yml"))
                     else parsers.parse_general_stats)
            table = parse(text)
            if columns:
                table = {row: {c: v for c, v in values.items() if c in columns}
                         for row, values in table.items()}
            module_tables[namespace] = (suffix, parsers.bargraph_values(table)
                                        if shape == "bargraph" else table, mates)

    sample_column = pipeline_map.samplesheet_sample_column if pipeline_map is not None else "sample"
    sheet = _find_samplesheet(base, read, sample_column)
    rows: list[dict] = []
    if sheet:
        candidate_rel, text = sheet
        candidate_rows = parsers.parse_samplesheet(text)
        if sample_column != "sample":
            # cutandrun's `group`: every reader below names a row by `sample`. The
            # original column stays for `$samplesheet.<column>` and parents_by_samplesheet.
            candidate_rows = [{**row, "sample": row.get(sample_column) or ""}
                              for row in candidate_rows]
        if candidate_rows:
            sources["samples"], rows = candidate_rel, candidate_rows
            # Only a samplesheet names the reads a parent is matched by;
            # run-harvest requires one for a run with no launch record.
            sources["samplesheet"] = candidate_rel
        else:
            # Found and named right (it passed _find_samplesheet's header
            # check), but parsed to zero data rows. A "successful" read of an
            # empty samplesheet must not look identical to a genuinely absent
            # one -- that would leave `manifest.samples` empty with no
            # warning at all. Fall through to the general-stats fallback
            # below exactly as if no samplesheet had matched, but say why.
            warnings.append(
                f"{candidate_rel}: samplesheet matched but parsed to zero "
                "rows; falling back to multiqc general stats for sample names")
            sheet = None
    if not sheet:
        if stats:
            # No validated samplesheet in this run (nf-core/rnaseq 3.22
            # writes none into the results directory -- see
            # _SAMPLESHEET_GLOB above), or the one that matched parsed to
            # zero rows (see above). Fall back to the general-stats sample
            # rows themselves: MultiQC also emits a per-read row for each
            # mate (`<sample>_1`, `<sample>_2`), so a row is excluded only
            # when it is confidently classified as one of those per-read
            # rows -- not merely because its populated columns are
            # exclusively ones MultiQC fills for per-read rows, which a real
            # sample whose alignment step failed also has (see
            # _classify_general_stats_row for how the two are told apart, and
            # why a same-named row existing is not by itself the test -- that
            # would also wrongly drop a real replicate sample legitimately
            # named e.g. "A_1" alongside "A"). Anything left ambiguous is
            # kept as a sample and warned about rather than silently dropped.
            if stats_source:
                sources["samples"] = stats_source
            warnings.append(
                "no validated samplesheet; sample names came from multiqc "
                "general stats, so fastq-based D.SEQ UID resolution is "
                "unavailable for them")
            sample_names = []
            for name in sorted(stats):
                classification = _classify_general_stats_row(name, stats[name], stats)
                if classification == "per_read":
                    continue
                if classification == "ambiguous":
                    warnings.append(
                        f"{name}: only fastqc/cutadapt columns are populated and "
                        "no sibling per-sample row was found under its stripped "
                        "_1/_2 base name; kept as a sample rather than risk "
                        "silently dropping a real sample whose alignment failed "
                        "(see _classify_general_stats_row)")
                sample_names.append(name)
            rows = [{"sample": name, "fastq_1": "", "fastq_2": "", "strandedness": ""}
                    for name in sample_names]
        else:
            warnings.append("no validated samplesheet; samples cannot be resolved")

    # A replicate-keyed map (atacseq, chipseq): one sample per biological
    # replicate, `<sample>_REP<replicate>`, as nf-core names its files. Every
    # other map keeps one sample per samplesheet `sample` -- see
    # maps.PipelineMap.replicate_samples.
    if pipeline_map is not None and pipeline_map.replicate_samples and rows:
        rows, out.replicate_groups = uid_resolve.key_by_replicate(
            rows, pipeline_map.replicate_name)
        if not out.replicate_groups:
            warnings.append(
                f"{out.pipeline.name} names its files per replicate, but the samplesheet "
                "has no integer `replicate` column on every row; samples are keyed by "
                "`sample` alone, so replicates sharing a name are one multi-run sample")

    # `uid_resolve.resolve` keeps its original one-argument
    # Callable[[str], list[str]] contract (see its own module docstring) --
    # this closure is what "builds" the callable it actually receives,
    # binding in `accepts_parent_types` so `uid_resolve` never has to know
    # about maps or types scoping at all.
    base_lookup = lookup_by_fastq or (lambda path, types: [])

    def _scoped_lookup(path: str) -> list[str]:
        return base_lookup(path, accepts_parent_types)

    # `multirun_resolved_rows` is filled in as a side effect: {sample:
    # resolved_row_count}, the number of a multi-run sample's OWN
    # contributing rows that resolved to a UID, counted before
    # `uid_resolve`'s own first-occurrence de-duplication into `parents`
    # collapses same-UID rows together. The partial-resolution warning below
    # needs that un-collapsed count, not len(parents) -- see
    # uid_resolve._resolve_multirun_parents.
    multirun_resolved_rows: dict[str, int] = {}
    resolved = uid_resolve.resolve(
        rows, resolved_run_dir, _scoped_lookup,
        multirun_resolved_rows=multirun_resolved_rows)
    by_sample = {name: (uid, how, parents) for name, uid, how, parents in resolved}
    # A multi-run sample has several samplesheet ROWS sharing one name, but
    # must become exactly ONE SampleRecord -- one A.ALN child, not several
    # identical ones -- so rows are walked in order and every name after its
    # first occurrence is skipped. This is a no-op for every non-multi-run
    # sample, which by construction (uid_resolve's own Counter check) never
    # has a second row to skip.
    seen_samples: set[str] = set()
    gene_counts = _gene_count_summary(base, pipeline_map, caps, sources, warnings)
    row_counts = Counter(str(row.get("sample") or "") for row in rows)
    sheet_columns = pipeline_map.samplesheet_columns() if pipeline_map is not None else set()

    for row in rows:
        name = str(row.get("sample") or "")
        if name in seen_samples:
            continue
        seen_samples.add(name)
        uid, how, parents = by_sample.get(
            name, (None, manifest.RESOLUTION_UNRESOLVED, ()))
        if how == manifest.RESOLUTION_MULTIRUN:
            # Compare RESOLVED ROWS against the raw row count, not
            # de-duplicated parents against it: two rows resolving to the
            # SAME D.SEQ (one record whose File_PrimaryData lists both
            # lanes, say) collapses len(parents) below row_counts[name] even
            # though every row resolved -- that is a complete Parent list,
            # not a partial one. multirun_resolved_rows carries the
            # un-collapsed count; len(parents) is only a fallback for a name
            # that somehow never made it into that dict.
            resolved_rows = multirun_resolved_rows.get(name, len(parents))
            if 0 < resolved_rows < row_counts[name]:
                # Some, but not all, of this sample's contributing rows
                # resolved to a D.SEQ -- a real, honest partial parent list
                # (see uid_resolve._resolve_multirun_parents), not a bug.
                # Surfaced here, not silently: this is the layer that knows
                # how many rows SHOULD have contributed and so can tell
                # "partial" apart from "none of them resolved", which
                # uid_resolve cannot on its own.
                warnings.append(
                    f"{name}: multi-run sample resolved {resolved_rows} of "
                    f"{row_counts[name]} contributing D.SEQ parents; Parent "
                    "will be a partial list")
            elif resolved_rows == row_counts[name] and len(parents) == 1:
                # Every contributing row resolved, and all to the SAME D.SEQ:
                # one library sequenced more than once, with every FASTQ on one
                # record. nf-core's merged QC then has exactly one record it can
                # belong to, so the sample takes that single parent (and with it
                # the QC backfill) instead of staying multi-run. Two or more
                # distinct D.SEQ, or any row unresolved, stays MULTIRUN.
                uid, how, parents = parents[0], manifest.RESOLUTION_MULTIRUN_ONE_PARENT, ()
        metrics = {**_module_metrics(name, module_tables),
                   **_sample_file_metrics(base, name, pipeline_map, read, sources),
                   **_sample_metrics(name, stats, sample_names=set(row_counts),
                                     claimed=mapper.claimed_raw_keys(pipeline_map),
                                     row_suffixes=tuple(pipeline_map.qc_row_suffixes)
                                     if pipeline_map is not None else ())}
        out.samples.append(manifest.SampleRecord(
            nfcore_sample=name,
            fastq_1=str(row.get("fastq_1") or ""),
            fastq_2=str(row.get("fastq_2") or "") or None,
            d_seq_uid=uid,
            d_seq_uid_multirun=list(parents),
            uid_resolution=how,
            strandedness_declared=str(row.get("strandedness") or "") or None,
            metrics=metrics,
            # A per-sample tool file (RSeQC, the STAR log) wins over a value
            # derived from a general-stats column (Salmon's library type).
            derived={**derived.from_metrics(metrics), **_derived_for(base, name, read),
                     **derived.gene_count_metrics(
                         gene_counts.samples.get(name) if gene_counts else None,
                         gene_counts.n_genes if gene_counts else None)},
            samplesheet=_samplesheet_cells(row, sheet_columns),
        ))

    # A replicate group's merged row has metrics of its own in some module tables (atacseq's
    # merged-replicate FRiP and peak count); no sample carries them, so the group does.
    for group in out.replicate_groups:
        group_metrics = _module_metrics(group, module_tables)
        if group_metrics:
            out.group_metrics[group] = group_metrics

    # SampleRecord.parent_sample_type: one batched call for every resolved
    # parent UID in the whole run, first-occurrence de-duplicated -- never
    # once per sample (see this function's docstring on `sample_type_lookup`
    # and reingest_lookups.sample_types_for_uids' own docstring on why a
    # UID's prefix is never parsed instead). `sample_type_lookup` defaults to
    # `None` when the caller has no way to reach it, in which case every
    # sample's `parent_sample_type` stays at its `""` default -- exactly the
    # same degrade-and-carry-on this function already applies to
    # `lookup_by_fastq`. A UID the lookup could not resolve is simply absent
    # from its result (`dict.get` below then leaves `""`), never guessed.
    resolved_uids = sorted({s.d_seq_uid for s in out.samples if s.d_seq_uid})
    types_by_uid = (
        sample_type_lookup(resolved_uids)
        if sample_type_lookup is not None and resolved_uids else {})
    for sample in out.samples:
        if sample.d_seq_uid:
            sample.parent_sample_type = types_by_uid.get(sample.d_seq_uid, "")

    # The inventory is gathered elsewhere (remotely, against the real run
    # directory -- see this function's docstring) and handed in whole; it is
    # never globbed or read here. Each entry becomes one `outputs` record,
    # attributed to a sample where derivable; `named_outputs` is then
    # resolved from that same list.
    # A replicate group's own name attributes its group-level files (atacseq's
    # merged replicates); the longest match still wins, so `<sample>_REP1.*`
    # stays the replicate's.
    sample_names = [s.nfcore_sample for s in out.samples] + [
        g for g in out.replicate_groups if g not in {s.nfcore_sample for s in out.samples}]
    for entry in inventory or []:
        rel = str((entry or {}).get("path") or "")
        if not rel:
            continue
        out.outputs.append(manifest.OutputRecord(
            path=rel, bytes=int((entry or {}).get("bytes") or 0),
            sample=_sample_for_output_path(rel, sample_names)))
        # granular.py's `_STAGE_SCRIPT` computes "checksum" for any
        # inventoried output cheap enough to fit under its own per-file/
        # total-byte hashing budget, during this same remote inventory walk
        # -- never a second round trip -- and this folds it straight into
        # `RunManifest.checksums`, keyed by the SAME run-relative path as
        # `OutputRecord.path` -- exactly like `granular._run_checksum`'s own
        # merge, so `mapper._attach_checksum` reads it the same way
        # regardless of which op actually produced the digest. A missing
        # "checksum" key (over the auto-hash ceiling, or the budget already
        # spent) means nothing to fold -- never a guess.
        checksum = (entry or {}).get("checksum")
        if checksum:
            out.checksums[rel] = checksum
    out.named_outputs, out.named_outputs_by_sample = (
        _resolve_named_outputs(out.outputs))

    # Complete requires BOTH the versions file present AND the trace showing
    # no non-terminal process. A trace that never arrived (not staged,
    # deleted, or cap-truncated) must not read as "no non-terminal processes
    # found" -- that would wave through a run whose completion was never
    # actually observed.
    out.run_status = (manifest.RUN_COMPLETE
                      if has_versions and has_execution and out.execution.non_terminal == 0
                      else manifest.RUN_INCOMPLETE)
    out.sources = sources
    out.warnings = warnings
    out.caps = caps
    return out


def _samplesheet_header(text: str) -> list[str]:
    """The raw first row of a CSV -- field names, unparsed as data. Used to
    check for a `sample` column before trusting a `*.csv` match is the real
    samplesheet, without fully parsing it through `parsers.parse_samplesheet`
    (that happens once the candidate is accepted)."""
    return next(csv.reader(io.StringIO(text)), [])


def _read_contrasts(out: manifest.RunManifest, base: Path, read,
                    sources: dict[str, str], warnings: list[str]) -> None:
    """Fill ``out.contrasts`` from the contrasts file ``params.contrasts`` names.

    Only the run folder's top level is read (a launch with ``--outdir .``
    keeps the file there). Older runs keep it in the launch folder above the
    results, which the harvest never reads -- the stage script refuses any
    path outside the run folder -- so the direction stays blank and the
    manifest says so, instead of guessing it from a contrast id.
    """
    named = str((out.params or {}).get("contrasts") or "").strip()
    if not named:
        return
    name = Path(named).name
    if not (base / name).is_file():
        warnings.append(
            f"contrasts file {name} is not in the run folder; contrast direction "
            "(variable, reference, target) left blank")
        return
    text = read(name)
    if text is None:
        warnings.append(f"contrasts file {name} could not be read; contrast direction left blank")
        return
    parsed = parsers.parse_contrasts(text, name)
    if not parsed:
        warnings.append(f"{name} is not a contrasts file; contrast direction left blank")
        return
    out.contrasts = parsed
    sources["contrasts"] = name


def _find_samplesheet(base: Path, read, sample_column: str = "sample") -> tuple[str, str] | None:
    """Pick the samplesheet among every `_SAMPLESHEET_GLOB` ("*.csv") match.

    `--outdir .` makes the results root the run dir itself, so an unrelated
    CSV the fetchngs pre-stage writes there (`ids.csv`) can sort ahead of the
    real `samplesheet.csv` in a plain alphabetical `first()`. Two guards fix
    that, applied together rather than either alone:

    1. Name preference: an exact `samplesheet.csv` first, then any
       `samplesheet*.csv`, and only then whatever else this glob matched.
    2. Header validation: a candidate whose first row has no `sample` column (the
       map's `samplesheet_sample_column`: cutandrun's is `group`) is rejected
       outright -- `ids.csv` (empty, or one bare SRA accession per
       line with no header at all) never has one, so even a pipeline variant
       that names its real samplesheet something else entirely does not get
       silently matched against a file that cannot be the samplesheet.

    Every rejected candidate is still read through `read()`, so it counts
    against the same byte/file caps as everything else this harvester reads.
    """
    def _priority(name: str) -> int:
        if name == "samplesheet.csv":
            return 0
        if fnmatch.fnmatch(name, "samplesheet*.csv"):
            return 1
        return 2

    candidates = sorted(base.glob(_SAMPLESHEET_GLOB),
                         key=lambda p: (_priority(p.name), str(p)))
    for path in candidates:
        rel = str(path.relative_to(base))
        text = read(rel)
        if text is None:
            continue
        if sample_column not in _samplesheet_header(text):
            continue
        return rel, text
    return None


def _pick_metrics_source(
    candidates: list[str], params: dict, warnings: list[str]
) -> str | None:
    """Which MultiQC general-stats file the QC numbers come from.

    A run that sets both ``--aligner`` and ``--pseudo_aligner`` publishes a
    MultiQC tree per quantification route, and the two disagree on every
    number: alignment-based quantification is not pseudo-alignment. Sorting
    picks the wrong one (``multiqc/salmon/`` < ``multiqc/star_salmon/``), so
    the run's own ``params.aligner`` decides instead -- it is the authoritative
    statement of which route the run was for, and it is already parsed by the
    time this is called.

    Matching is on a whole path COMPONENT, never a substring: ``"salmon" in
    "star_salmon"`` is true, so a substring test would happily hand back the
    pseudo-aligned tree for an ``--aligner star_salmon`` run -- the exact bug
    this function exists to prevent.

    Every multi-candidate outcome is appended to ``warnings``, including the
    one that resolved cleanly. A curator checking a workbook cannot see which
    of two trees was read, and the QC block is where a wrong choice hides
    best, so the resolution is stated rather than left to be inferred from the
    Provenance sheet's ``Source file`` column.
    """
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    aligner = str((params or {}).get("aligner") or "").strip()
    if aligner:
        matched = [c for c in candidates if aligner in Path(c).parts]
        if len(matched) == 1:
            warnings.append(
                f"{len(candidates)} multiqc general-stats files "
                f"({', '.join(candidates)}); read the one under {aligner!r} "
                "as declared by params.aligner")
            return matched[0]
        if len(matched) > 1:
            warnings.append(
                f"{len(matched)} multiqc general-stats files under the declared "
                f"aligner {aligner!r} ({', '.join(matched)}); read the first. "
                "QC numbers may come from the wrong one -- check Source file "
                "on the Provenance sheet")
            return matched[0]
        warnings.append(
            f"params.aligner is {aligner!r} but no multiqc general-stats file "
            f"sits under it ({', '.join(candidates)}); read {candidates[0]}. "
            "QC numbers may come from the wrong quantification route")
        return candidates[0]

    warnings.append(
        f"{len(candidates)} multiqc general-stats files "
        f"({', '.join(candidates)}) and params.aligner is unset; "
        f"read {candidates[0]}. QC numbers may come from the wrong "
        "quantification route")
    return candidates[0]


def _pick_module_table(candidates: list[str], stats_path: str | None,
                       warnings: list[str]) -> str | None:
    """The per-module table from the same MultiQC tree as the general stats
    that were read, else the only one there is. Several with none beside the
    general stats is a guess this does not make: it warns and reads none."""
    if not candidates:
        return None
    if stats_path:
        beside = [c for c in candidates if Path(c).parent == Path(stats_path).parent]
        if len(beside) == 1:
            return beside[0]
    if len(candidates) == 1:
        return candidates[0]
    warnings.append(
        f"{len(candidates)} {Path(candidates[0]).name} files ({', '.join(candidates)}) "
        "and none beside the general stats that were read; read none of them")
    return None


def _samplesheet_cells(row: dict, columns: set[str]) -> dict[str, str]:
    """A samplesheet row's cells for `SampleRecord.samplesheet`: only the `columns` the
    run's map reads (`PipelineMap.samplesheet_columns`, chipseq's `antibody`), each
    non-empty and no path or URL. The manifest is stored and handed to Container-CC
    whole, so a column no map reads (sarek's sex and status, a lab's clinical
    columns) is never kept."""
    cells: dict[str, str] = {}
    for column in sorted(columns):
        text = str(row.get(column) or "").strip()
        if not text or text.startswith(("/", "~", "${")) or "://" in text:
            continue
        cells[column] = text
    return cells


def _module_metrics(name: str, module_tables: dict[str, tuple]) -> dict:
    """`name`'s row from each per-module table, keyed `<namespace>-<column>`.
    The row is `name` plus the table's Sample suffix, else `name` itself. A table with
    `mates` (maps.ModuleTable) gives each mate row's columns as `@R1`/`@R2` keys instead,
    and falls back to `name`'s own row when there are none (single-end)."""
    metrics: dict = {}
    for namespace, (suffix, table, mates) in module_tables.items():
        mate_rows = [(tag, table.get(f"{name}{m}")) for tag, m in zip(("@R1", "@R2"), mates)]
        if any(row is not None for _, row in mate_rows):
            for tag, row in mate_rows:
                for column, value in (row or {}).items():
                    metrics[f"{namespace}-{column}{tag}"] = value
            continue
        row = table.get(f"{name}{suffix}") if suffix else None
        for column, value in (row if row is not None else table.get(name, {})).items():
            metrics[f"{namespace}-{column}"] = value
    return metrics


_SAMPLE_FILE_READERS = {
    "value": parsers.parse_mqc_value,
    "table": parsers.parse_sample_row,
    "ataqv": lambda text, sample: parsers.parse_ataqv_metrics(text),
    "featurecounts_summary": lambda text, sample: parsers.parse_featurecounts_summary(text),
}


def _sample_file_metrics(base: Path, name: str, pipeline_map, read, sources: dict) -> dict:
    """`name`'s values from the map's per-sample QC files (`maps.SampleFile`), keyed
    `<namespace>-<column>`. The first file the glob matches for `name` is read; a file over
    the harvest caps is recorded in `caps.truncated` by `read`, and leaves no value."""
    metrics: dict = {}
    for namespace, spec in (pipeline_map.sample_files.items() if pipeline_map is not None else ()):
        pattern = spec.glob.replace(maps.SAMPLE_PLACEHOLDER, name)
        match = next(iter(sorted(base.glob(pattern))), None)
        if match is None:
            continue
        rel = str(match.relative_to(base))
        text = read(rel)
        if not text:
            continue
        values = _SAMPLE_FILE_READERS[spec.reader](text, name)
        if spec.columns:
            values = {c: v for c, v in values.items() if c in spec.columns}
        if values:
            sources.setdefault(f"metrics_{namespace}", spec.glob)
        metrics.update({f"{namespace}-{column}": value for column, value in values.items()})
    return metrics


def _pipeline_name(params: dict) -> str:
    return str(params.get("pipeline") or "")


def _read_run_verdict(base: Path) -> dict | None:
    """The stage script's {"path", "verdict"} record, or None if it wrote none."""
    path = base / RUN_VERDICT_NAME
    if not path.is_file():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _attempt_stamp(rel_path: str, prefix: str) -> str:
    """"_2025-11-16_05-29-45" from ".../execution_report_2025-11-16_05-29-45.html":
    one launch writes its report and its trace under the same timestamp."""
    stem = Path(rel_path).name.rsplit(".", 1)[0]
    return stem[len(prefix):] if stem.startswith(prefix) else stem


def _apply_run_verdict(execution: manifest.ExecutionInfo, recovered_tasks: list[str],
                       trace_path: str, record: dict | None, warnings: list[str]) -> None:
    """Settle `execution.failed` with Nextflow's own verdict where there is one.

    The trace's rule (a task name's last row decides; see
    parsers.parse_execution_trace) is a guess, because two inputs can share a
    name. Nextflow's report is not: "completed successfully!" means no failure
    was ignored and the run passed, so every failed row was retried until it
    succeeded. The other two sentences mean a task's output is missing or the
    run failed, so the run stays failed whatever the trace says. A report from
    another attempt than the trace (a restart still running) is not used.
    """
    basis = "judged from the execution trace, with no Nextflow report verdict for this attempt"
    verdict = None
    if record is not None:
        report_path = str(record.get("path") or "")
        if _attempt_stamp(report_path, "execution_report") != _attempt_stamp(trace_path, "execution_trace"):
            warnings.append(
                f"the newest Nextflow report, {report_path}, is from a different attempt than "
                f"the execution trace, {trace_path}; its verdict was not used")
        elif not record.get("verdict"):
            warnings.append(
                f"Nextflow report {report_path} has no completion verdict; "
                "failures were judged from the execution trace")
        else:
            verdict = " ".join(str(record["verdict"]).split())

    kind = parsers.classify_run_verdict(verdict) if verdict else None
    if kind is not None:
        execution.nextflow_verdict = verdict
    if kind == parsers.RUN_SUCCEEDED:
        execution.recovered += execution.failed
        execution.failed = 0
        basis = f"Nextflow's report says: {verdict}"
    elif kind == parsers.RUN_SUCCEEDED_IGNORING_ERRORS:
        execution.failed = max(execution.failed, 1)
        warnings.append(
            f"Nextflow's report says a task failed and was ignored ({verdict}); "
            "its outputs may be missing")
    elif kind == parsers.RUN_FAILED:
        execution.failed = max(execution.failed, 1)
        warnings.append(f"Nextflow's report says the run failed ({verdict})")

    if execution.recovered:
        names = f" ({', '.join(recovered_tasks)})" if recovered_tasks else ""
        warnings.append(
            f"{execution.recovered} failed task attempt(s) were retried and then succeeded, "
            f"so they are not counted as failures{names}; {basis}")


def _is_multiqc_report(name: str) -> bool:
    """multiqc_report.html, or nf-core/scrnaseq's <run>_multiqc_report.html."""
    return name.lower().endswith("multiqc_report.html")


def _is_differentialabundance_report(rel_path: str) -> bool:
    """nf-core/differentialabundance's study report. 1.x writes report/<study>.html,
    named after the study, so only its place identifies it: an .html file
    directly inside the run's top-level report/ folder. 2.0.0 writes one per
    paramset, report/<paramset>/<study>_differentialabundance_report.html.
    Never one of the report/gsea/ pages (1.5 and 2.0.0)."""
    parts = Path(rel_path.lower()).parts
    if not parts or parts[0] != "report":
        return False
    if len(parts) == 2:
        return parts[1].endswith(".html")
    return len(parts) == 3 and parts[2].endswith("_differentialabundance_report.html")


def _sample_for_output_path(rel_path: str, sample_names: list[str]) -> str | None:
    """Best-effort per-sample attribution for one inventory entry, "where
    derivable" (per the design) -- never invented. A per-sample output names
    its sample in the basename (e.g. "CONTROL_REP1.markdup.sorted.bam"); a
    per-run output (e.g. a merged matrix) names no single sample at all, and
    correctly gets None here rather than a guess.

    Matching is on the basename only, and requires the sample name to be
    either the whole stem or followed by a "." or "_" separator -- a bare
    substring match would let a sample named "A" claim an output that
    actually belongs to sample "AB" ("AB.markdup.sorted.bam" contains "A" as
    a substring, but does not start with "A." or "A_"). When more than one
    known sample name matches this way (a name that is itself a prefix of
    another, e.g. "A" and "A_1"), the LONGEST match wins, so "A_1.bam" is
    attributed to "A_1", never mistakenly to "A".

    When the basename names no sample, the immediate parent folder is tried,
    by EXACT equality only: Salmon writes every sample's quantification as
    "<sample>/quant.sf", so the folder is the only carrier there. Exact,
    not prefix, because a folder is not a filename with a separator after
    the sample -- "CONTROL_REP1_extra/" is not CONTROL_REP1's. The basename
    is tried first and always wins, so no existing attribution changes.
    """
    path = Path(rel_path)
    name = path.name
    if _is_multiqc_report(name) or _is_differentialabundance_report(rel_path):
        # Always one report for the whole run. nf-core/scrnaseq names it after
        # the run, and a one-sample run shares that name with its sample;
        # differentialabundance names it after the study.
        return None
    best: str | None = None
    for sample in sample_names:
        if not sample:
            continue
        if name == sample or name.startswith(sample + ".") or name.startswith(sample + "_"):
            if best is None or len(sample) > len(best):
                best = sample
    if best is None and path.parent.name in sample_names and path.parent.name:
        best = path.parent.name
    return best


# Well-known SINGLE files the next reingest plan's map references by key --
# "$outputs.<key>" resolves against RunManifest.named_outputs (a dict), never
# against RunManifest.outputs (a list) -- see manifest.py's docstring on both
# fields and docs/superpowers/specs/2026-09-15-nfcore-reingest-design.md.
# Each matcher runs against the LOWERCASED run-relative path, over every
# inventory entry sorted by path for a deterministic pick among ties (e.g.
# two aligners' MultiQC reports both matching multiqc_report.html). Most look
# only at the basename; the differentialabundance report has no fixed name,
# so it is the one matcher that reads the folder.
_NAMED_OUTPUT_MATCHERS: tuple[tuple[str, Callable[[str], bool]], ...] = (
    ("multiqc_report_html", lambda path: _is_multiqc_report(Path(path).name)),
    ("kraken2_report", lambda path: path.endswith(".kraken2.report.txt")),
    ("deseq2_dds_rdata", lambda path: path.endswith(".dds.rdata") or path.endswith(".dds.rds")),
    ("differentialabundance_report_html", _is_differentialabundance_report),
)


def _resolve_named_outputs(
    outputs: list[manifest.OutputRecord],
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Well-known outputs by canonical name: (run-level, per-sample).

    `_NAMED_OUTPUT_MATCHERS` mixes two kinds. `multiqc_report.html` is one file
    for the whole run. `<sample>.kraken2.report.txt` is one PER SAMPLE, and
    keeping only the first (which is what this function used to do) handed every
    sample the alphabetically first sample's report -- so a row's own
    ContamPercent sat beside a link to someone else's contamination screen, and
    the disagreement was the only way to notice.

    So a key is classified by its matches rather than declared up front: when
    EVERY match carries an `OutputRecord.sample`, the key is per-sample and
    appears only in the second dict. A per_run rule referencing it then resolves
    to None -- deliberately, because there is no run-level answer to give and an
    arbitrary sample's file is worse than a blank.

    A key with any unattributed match stays run-level, which is the ordinary
    case: nothing derives a sample name from "multiqc_report.html".
    """
    run_level: dict[str, str] = {}
    per_sample: dict[str, dict[str, str]] = {}
    ordered = sorted(outputs, key=lambda o: o.path)
    for key, matches in _NAMED_OUTPUT_MATCHERS:
        hits = [o for o in ordered if matches(o.path.lower())]
        if not hits:
            continue
        for record in hits:
            if record.sample:
                per_sample.setdefault(record.sample, {}).setdefault(key, record.path)
        if not all(o.sample for o in hits):
            run_level[key] = hits[0].path
    return run_level, per_sample


#: MultiQC's per-read row name suffix, and the tag a folded column carries.
_MATE_ROWS = (("_1", "R1"), ("_2", "R2"))


def _sample_metrics(name: str, stats: dict, *, sample_names: set[str],
                    claimed: set[str], row_suffixes: tuple[str, ...] = ()) -> dict:
    """`name`'s own general-stats row, its `<name><suffix>` rows (the map's
    qc_row_suffixes, best first), and its per-read rows' columns that a map rule reads,
    as `<column>@R1` / `<column>@R2`.

    FastQC and Cutadapt run once per read file, and MultiQC writes those
    values only on `<name>_1` / `<name>_2` rows, never on the sample's own
    row. Only claimed columns are folded: an unclaimed one would just land in
    the review queue. A mate row that is itself a sample in this run (a real
    replicate named `<name>_1`) is never folded, and neither is a row with
    any column a per-read row cannot have (see `_is_per_read_column`).
    nf-core/sarek names no row after the sample at all: its alignment metrics
    sit on `<name>.recal` and `<name>.md`, which `row_suffixes` folds in whole.
    """
    metrics = dict(stats.get(name, {}))
    for suffix in row_suffixes:
        row = f"{name}{suffix}"
        if row in sample_names:
            continue
        for column, value in (stats.get(row) or {}).items():
            metrics.setdefault(column, value)
    for suffix, tag in _MATE_ROWS:
        mate = f"{name}{suffix}"
        if mate in sample_names or mate not in stats:
            continue
        columns = stats[mate]
        if not columns or not all(_is_per_read_column(c) for c in columns):
            continue
        for column, value in columns.items():
            if f"{column}@{tag}" in claimed:
                metrics[f"{column}@{tag}"] = value
    return metrics


def _is_per_read_column(column: str) -> bool:
    """A column MultiQC fills on a per-read row: FastQC or Cutadapt, under any
    of the section names pipelines give them (fastqc_raw-, fastqc_trimmed-,
    fastqc_after_trimming-, MultiQC <= 1.22's FastQC_mqc-generalstats-, ...)."""
    namespace = column.split("_mqc-generalstats-", 1)[0].split("-", 1)[0].lower()
    return namespace.startswith(("fastqc", "cutadapt"))


def _classify_general_stats_row(name: str, columns: dict, stats: dict) -> str:
    """Classify one multiqc_general_stats.txt row as "sample", "per_read", or
    "ambiguous", for the samplesheet-less fallback that must decide which
    rows are real biological samples.

    Any row with at least one column outside _PER_READ_ROW_PREFIXES is
    unambiguously "sample": those columns (star, salmon, samtools_*,
    qualimap_*, ...) are per-sample and MultiQC never fills them in for a
    per-read row.

    A row where EVERY populated column is fastqc/cutadapt-prefixed is NOT
    safely "per_read" on the column signature alone. Column signature alone
    cannot tell apart two very different rows:
      (a) MultiQC's own per-read split of a real sample -- `<sample>_1` and
          `<sample>_2` -- which sits ALONGSIDE that sample's own per-sample
          row, since fastqc/cutadapt run per-mate regardless of what happens
          downstream.
      (b) a real biological sample whose alignment step FAILED: star,
          salmon, samtools_* and qualimap_* never ran, so nothing but
          fastqc/cutadapt ever gets written for it -- the exact same column
          signature as (a), with nothing to tell them apart by columns.
    The two are told apart structurally instead: (a) is only a genuine
    MultiQC artifact when the row's name ends "_1" or "_2" AND the stripped
    base name is ALSO a row in this same table (that base row is the real
    per-sample data the mate rows split off from -- fastqc/cutadapt would
    not otherwise produce a lone "_1"/"_2" row with no sibling). Naming
    alone is still not enough either way: a samplesheet can legitimately
    name a real replicate "A_1" alongside a sample "A", which is why the
    base-row check only fires once the column signature already narrowed
    things to "nothing but fastqc/cutadapt ran" -- "A_1" with a populated
    star- column is caught by the first check above and never reaches here.
    Anything that reaches this point without a confirmed sibling -- a
    plainly-named failed sample, or one with a "_1"/"_2" suffix but no base
    row -- is "ambiguous": kept as a sample rather than risk silently
    dropping a real one, per Important 1 of the 2026-09-16 review.
    Confirmed against the real CONTROL_REP1_1/_2 and TREATED_REP1_1/_2 rows
    (case (a)) in the fixture's multiqc_general_stats.txt.
    """
    if not columns:
        return "sample"
    if any(not column.startswith(_PER_READ_ROW_PREFIXES) for column in columns):
        return "sample"
    if name.endswith(("_1", "_2")):
        base = name[:-2]
        if base and base != name and base in stats:
            return "per_read"
    return "ambiguous"


def _rseqc_glob_for_sample(pattern: str, sample: str) -> str:
    """Substitute `sample` for the trailing wildcard in a GENERIC_GLOBS RSeQC
    pattern (e.g. "*/rseqc/read_distribution/*.read_distribution.txt" ->
    "*/rseqc/read_distribution/CONTROL_REP1.read_distribution.txt"), so
    _derived_for's per-sample search is grounded in the same allowlist entry
    the run-harvest op stages against, not a second literal typed here that
    could drift from it.
    """
    directory, _, filename_glob = pattern.rpartition("/")
    suffix = filename_glob.lstrip("*")
    return f"{directory}/{sample}{suffix}"


def _derived_for(base: Path, sample: str, read) -> dict[str, float]:
    """Per-sample derived metrics from whichever per-sample QC files exist.

    `counts` stays None here: the gene metrics (genes_detected*,
    top30_count_percent) come from the run's count matrix, summarised once per
    run by `_gene_count_summary`, not per sample. `star` IS read, from the
    per-sample STAR log, which is what lets unaligned_reads be produced at all.
    """
    dist = None
    dist_pattern = _rseqc_glob_for_sample(_RSEQC_READ_DISTRIBUTION_GLOB, sample)
    match = next(iter(sorted(base.glob(dist_pattern))), None)
    if match is not None:
        # Exactly one candidate is ever tried -- a cap hit (read() returning
        # None) is recorded in caps.truncated, not retried against another
        # match.
        text = read(str(match.relative_to(base)))
        if text:
            dist = derived.parse_read_distribution(text)

    infer = None
    infer_pattern = _rseqc_glob_for_sample(_RSEQC_INFER_EXPERIMENT_GLOB, sample)
    match = next(iter(sorted(base.glob(infer_pattern))), None)
    if match is not None:
        text = read(str(match.relative_to(base)))
        if text:
            infer = derived.parse_infer_experiment(text)

    star = None
    star_pattern = _rseqc_glob_for_sample(_STAR_LOG_GLOB, sample)
    match = next(iter(sorted(base.glob(star_pattern))), None)
    if match is not None:
        text = read(str(match.relative_to(base)))
        if text:
            star = derived.parse_star_log(text)

    return derived.compute(dist, infer, star, None, None)
