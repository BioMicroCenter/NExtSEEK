"""Per-pipeline output maps: the only place a raw key becomes a sample attribute.

A map is data, not code. `$`-prefixed values are LOOKUPS into a named manifest
section and nothing else — there is no evaluation, no attribute traversal beyond
one dotted key, and no way to reach a Python object. That is what makes a map
file reviewable in a diff rather than a security surface.
"""
from __future__ import annotations

import fnmatch
import re
import string
from pathlib import Path
from typing import Literal

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAPS_DIR = Path(__file__).resolve().parent.parent / "reingest_maps"

# The only sections a $-ref may name. "outputs" reads RunManifest.named_outputs
# (well-known single files by key), never RunManifest.outputs (the file
# inventory, which is a list and has no .get(key)). "checksums" reads
# RunManifest.checksums directly (path -> hex digest) -- a run-scoped bag
# like the others, not a per-sample one, since a checksum is keyed by the
# file's path, not by which sample it belongs to. It resolves to None until
# run-checksum has actually hashed that path (see manifest.py's docstring on
# the field); a map rule referencing it before that is an ordinary miss, not
# an error.
#
# No committed map (rnaseq.outputs.json included) actually spells a
# "$checksums.<path>" ref today, and none is expected to: an output rule's
# `candidates` match a harvest-time path that varies per run (per sample, even),
# so no map file authored ahead of time can name it literally. That is
# exactly why `Checksum_PrimaryData` is wired the other way --
# `mapper._attach_checksum` re-derives the SAME path from the rule's own
# `candidates`/`primary_data` and looks it up in `RunManifest.checksums` directly,
# bypassing `resolve_ref` entirely -- and is the checksum wiring's real,
# reachable, tested consumer (test_mapper.py, and the rendered-workbook
# round-trip in test_build_upload_manifest.py). "checksums" stays in
# `_RUN_SECTIONS` for the one thing `resolve_ref` DOES support today and
# `test_maps.py` exercises directly (`test_resolve_ref_reads_a_checksum_by_path`):
# a literal, hand-typed "$checksums.<path>" naming a path that genuinely is
# fixed ahead of time -- there is no such path anywhere in a committed map
# today, but the mechanism is real, not aspirational.
#
# It does NOT, despite an earlier version of this comment's claim, cover
# `named_outputs` keys like `deseq2_dds_rdata` as "a narrower future use one
# map edit away": those are resolved by `harvest._NAMED_OUTPUT_MATCHERS`
# matching a SUFFIX against whatever the run's inventory actually contains
# (e.g. anything ending `.dds.rdata` or `.dds.rds`), so
# `deseq2_dds_rdata`'s real path is exactly as run-time-variable as an
# output rule's own `candidates` match -- no committed map can spell it literally
# any more than it can spell a per-sample BAM path. A future
# "DESeqFile_Checksum" entry would need a deref form this module does not
# have, e.g. `$checksums.$outputs.deseq2_dds_rdata` (look up
# `named_outputs["deseq2_dds_rdata"]` first, then use THAT as the checksums
# key) -- `resolve_ref` below only ever does one dotted lookup, never a
# lookup-of-a-lookup, so this is a real gap to design around, not one edit
# away.
# Map values beginning "@" are computed tokens, declared and implemented in the
# `pipelines` package (not looked up like a `$ref`); the validator below checks them.
_RUN_SECTIONS = ("params", "pipeline", "software_versions", "outputs", "checksums")
_SAMPLE_SECTIONS = ("metrics", "derived")
# A sample's own samplesheet cells (SampleRecord.samplesheet). On a row with no sample
# in scope (per_run, per_file) it resolves to the value every sample of the run shares,
# else None; a per_file rule with `parents_by_samplesheet` narrows the run to its parents.
_SAMPLESHEET_SECTION = "samplesheet"
_RUN_SECTION_ATTR = {"outputs": "named_outputs"}


class UnknownPipelineMap(LookupError):
    """No committed map file for this pipeline."""


def expand_braces(pattern: str) -> list[str]:
    """Expand every non-nested ``{a,b,c}`` group into every literal variant.

    ``fnmatch`` and ``pathlib`` have no brace syntax. Groups expand left to
    right and cross-multiply; a pattern with no ``{`` passes through.
    """
    if "{" not in pattern:
        return [pattern]
    before, _, rest = pattern.partition("{")
    body, _, after = rest.partition("}")
    return [expanded
            for alt in body.split(",")
            for expanded in expand_braces(before + alt + after)]


_RULE_ID = re.compile(r"[a-z][a-z0-9_]*")

# nf-core's "-g<short commit>" version suffix; see effective().
_COMMIT_SUFFIX = re.compile(r"-g[0-9a-f]{7,40}$")


class Companion(BaseModel):
    """A file derived from a rule's primary output: a subset, an index, other
    units, a model object. Never its own row. Placed by mapper in this order:
    ``slot`` if set and the row's type has it, then ``File_SecondaryData``,
    then appended to ``Notes`` (spec G-3)."""
    model_config = ConfigDict(extra="forbid")
    glob: str
    slot: str | None = None


class OutputRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Short name for the rule, unique in its map. Version overrides and fixture
    # snapshots refer to rules by it. v1 maps get rule0, rule1, ... at load.
    id: str = ""
    # Ordered by preference, most-processed first. The first pattern with a
    # match supplies the row's primary file; files matched by a later pattern
    # become companions (spec G-4). v1's single `glob` reads as a one-item list.
    candidates: list[str] = Field(min_length=1)
    sample_type: str
    # A typo here must fail map load loudly, not fall through to one branch
    # silently -- this repo has already been bitten by exactly that class of
    # bug (an unrecognised status value silently read as "complete").
    # per_sample: one row per resolved sample, from that sample's own file.
    # per_run: one row for the run, from the single matching file (the first,
    #   if several match), parented by every resolved sample.
    # per_file: one row per matching file, each parented like a per_run row.
    #   For outputs a run writes once per contrast, comparison or condition,
    #   where per_run would keep the first and silently drop the rest.
    cardinality: Literal["per_sample", "per_run", "per_file"] = "per_sample"
    primary_data: bool = False
    companions: list[Companion] = Field(default_factory=list)
    # A flag-dependent output (--cram, --tools salmon). Matching nothing is
    # expected, so it is not reported as a miss (spec G-10).
    optional: bool = False
    # Optional per_sample rules only: a sample with no file for this rule gets no
    # row, and the skip is logged. For outputs some samples never have by design,
    # such as a germline caller's VCF for the tumours of a tumour/normal run.
    # Unset, such a sample gets a fileless row, whose hard block on the upload is
    # what makes a genuinely missing file (hlatyping's OptiType call) visible.
    skip_samples_without_file: bool = False
    # Optional primary rules only, per_sample or per_file, two or more to a group,
    # all of one sample type and cardinality: rules naming one group are
    # alternative outputs, of which one launch writes at most one per sample
    # (methylseq's Bismark coverage, MethylDackel bedGraph or methylKit; atacseq's
    # narrow or broad peaks), or per file stem for per_file rules (chipseq's narrow
    # or broad consensus of one antibody). A sample (or replicate group, or stem)
    # with rows from two of them got files from two launches in one reused run
    # folder (nf-core never deletes a stale output): every row is kept, and the
    # mapper warns and tells the curator. None for an output that coexists with its
    # siblings of the same type (a bigwig beside peaks, sarek's callers).
    alternative_group: str | None = None
    # A value is one source, or a non-empty list of sources tried in order:
    # the first that resolves to a non-empty value wins, like a qc_attributes
    # rule's `from` then `alternates`. Readers go through `ref_options`.
    attributes: dict[str, str | list[str]] = Field(default_factory=dict)
    # Whether this rule's rows also receive the map's `provenance_attributes`
    # (mapper.apply merges that one flat dict into every row of every output
    # rule that opts in). Default False is deliberate: provenance_attributes
    # is shared across the whole map, but sample types differ in which
    # attributes they even have -- e.g. in the rnaseq map, A.GEX carries the
    # pipeline/reference/DESeq provenance set and A.ALN does not have most of
    # those attributes at all. A new output rule must opt IN to inherit that
    # set rather than silently receiving attributes that may not exist on
    # its sample type, which would break the upload at runtime.
    include_provenance: bool = False
    # Whether the files this rule's later candidates matched, which lost to the row's
    # own file, are named on the row (File_SecondaryData if the type has it and it is
    # empty, else "Also in run: ..." in Notes). False drops them from the row; they are
    # still in the run inventory, and still in the build's alternative-picks report.
    # rnaseq's A.GEX rules turn it off: the pseudo-aligner's copy of each matrix is not
    # a note the curator needs on every expression row.
    note_losing_candidates: bool = True
    # The HOUSE assay this rule's samples belong to, by internal assay title
    # (`internal_assays.internal_assay_title`) -- e.g. "Genome Alignment" for
    # A.ALN, "Gene Expression Analysis" for A.GEX. A NAME, never an id: the
    # integer the ASSAY sheet needs is a study-scoped `assays.id`, and one
    # internal assay maps to many of them (Gene Expression Analysis to eight,
    # Genome Alignment to three). The id is resolved per run from the parent
    # D.SEQ samples' study, so a committed id would attach samples to whatever
    # project happened to be first. None means emit no ASSAY rows for this
    # rule -- the pre-existing behaviour, not an error.
    assay: str | None = None
    # per_file only: a samplesheet column whose value names the row's file (its
    # @file_stem). The row is parented only by the samples whose column holds that
    # value, not by every sample of the run: nf-core/chipseq writes one consensus
    # peak set per `antibody`, which its controls and the other antibodies' samples
    # did not make.
    parents_by_samplesheet: str | None = None
    # With parents_by_samplesheet: the @file_stem that names no single value but the
    # whole run (nf-core/cutandrun's `all_samples` consensus, `--consensus_peak_mode all`).
    # That file's row is parented by every sample of the run except its controls.
    every_sample_stem: str | None = None
    # With every_sample_stem: a samplesheet column naming each sample's control by its
    # parents_by_samplesheet value (cutandrun's `control`). A sample whose value some
    # sample names there is a control, and is not a parent of the whole-run row.
    controls_by_samplesheet: str | None = None

    @field_validator("attributes")
    @classmethod
    def _fallback_lists_are_not_empty(cls, value):
        empty = sorted(name for name, ref in value.items() if isinstance(ref, list) and not ref)
        if empty:
            raise ValueError(f"an attribute's source list must not be empty: {empty}")
        return value

    @model_validator(mode="before")
    @classmethod
    def _v1_aliases(cls, data):
        """v1 spelled one pattern as `glob` and one companion as
        `secondary_data_glob`. Both still load, folded into the v2 fields."""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        if "glob" in data:
            if "candidates" in data:
                raise ValueError("an output rule takes glob or candidates, not both")
            data["candidates"] = [data.pop("glob")]
        if "secondary_data_glob" in data:
            secondary = data.pop("secondary_data_glob")
            if secondary:
                data["companions"] = [{"glob": secondary}, *data.get("companions", [])]
        return data

    @model_validator(mode="after")
    def per_file_rules(self):
        """A per_file rule counts its rows by the files it matches, so it must
        declare primary data. It takes exactly one candidate pattern: per-stem
        candidate fallback is not supported. Companions pair with each row's
        file by its stem (see mapper._pairs_with_row_file)."""
        if self.skip_samples_without_file and not (
                self.optional and self.cardinality == "per_sample" and self.primary_data):
            raise ValueError(f"rule {self.id!r}: skip_samples_without_file is for optional "
                             "per_sample rules that set primary_data (the mapper's skip "
                             "guard reads the primary file)")
        if self.parents_by_samplesheet and self.cardinality != "per_file":
            raise ValueError(f"rule {self.id!r}: parents_by_samplesheet is for per_file rules")
        if self.every_sample_stem is not None and not (self.parents_by_samplesheet and self.every_sample_stem):
            raise ValueError(f"rule {self.id!r}: every_sample_stem is a non-empty stem, with "
                             "parents_by_samplesheet")
        if self.controls_by_samplesheet and not self.every_sample_stem:
            raise ValueError(f"rule {self.id!r}: controls_by_samplesheet is for every_sample_stem")
        if self.alternative_group is not None and not (
                self.alternative_group and self.optional
                and self.cardinality in ("per_sample", "per_file") and self.primary_data):
            raise ValueError(f"rule {self.id!r}: alternative_group must be a non-empty name, "
                             "on an optional per_sample or per_file rule that sets "
                             "primary_data (a launch writes at most one of a group's outputs)")
        if self.cardinality == "per_file":
            if not self.primary_data:
                raise ValueError(f"per_file rule {self.candidates[0]!r} must set primary_data")
            if len(self.candidates) != 1:
                raise ValueError(
                    f"per_file rule {self.candidates[0]!r} takes exactly one candidate pattern")
        return self


class AttributeRule(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_key: str = Field(alias="from")
    target: str
    datatype: str = "string"
    alternates: list[str] = Field(default_factory=list)
    note: str = ""
    provenance: str = ""


class UnmappedRuling(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str
    why: str


class UnmappedFiles(BaseModel):
    """Run files no rule registers, on purpose, each with its reason (`unmapped_files` in
    NessieAI/ns/reingest_maps/README.md). The mapper drops a matching file before any rule
    sees it, so it is never a candidate or companion; with claims_every_file set, the
    fixture test also counts it as claimed."""
    model_config = ConfigDict(extra="forbid")
    glob: str
    why: str
    #: Files `glob` also matches that this ruling leaves to the rules. fnmatch cannot say
    #: "a .bam that is not a .sorted.bam", and bwa-meth writes its raw alignment as
    #: `alignments/<sample>.bam` beside the `<sample>.sorted.bam` a rule reads.
    except_globs: list[str] = Field(default_factory=list)

    def rules_out(self, path: str) -> bool:
        """Whether this ruling drops `path`: `fnmatch` (whose `*` crosses `/`) over the
        brace-expanded glob, unless an `except_globs` pattern matches it too."""
        def matches(pattern: str) -> bool:
            return any(fnmatch.fnmatch(path, g) for g in expand_braces(pattern))
        return matches(self.glob) and not any(matches(e) for e in self.except_globs)


class ModuleTable(BaseModel):
    """A per-module MultiQC data file this map's pipeline writes, read like the harvest's
    own `_MODULE_TABLES`: each column becomes the metric `<namespace>-<column>`, from the
    row named `<sample><suffix>`, else `<sample>`. For a pipeline that writes no
    general-stats table (atacseq and chipseq exclude it), this is where its QC is.

    `shape: bargraph` is MultiQC's custom-content bar graph written as a table (atacseq's
    `multiqc_mlib_frip_score-plot.txt`): one row per sample with its one value under a
    column named after that row or its file, every other cell blank. It reads as the single
    metric `<namespace>-value`.

    `columns`, when set, are the only columns read; the table's others never become
    metrics (samtools flagstat writes some 35, of which a map wants one).

    `mates`, when set, are the Sample suffixes of a paired run's two mate rows, read 1
    first (MultiQC's cutadapt table names them `<sample>_1` and `<sample>_2`): each mate's
    columns become `<namespace>-<column>@R1` and `@R2`, as folded general-stats columns
    are. A sample with no mate rows (single-end) is read from its own row, unsuffixed."""
    model_config = ConfigDict(extra="forbid")
    namespace: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    suffix: str = ""
    shape: Literal["table", "bargraph"] = "table"
    columns: list[str] = Field(default_factory=list)
    mates: list[str] = Field(default_factory=list, max_length=2)


SAMPLE_PLACEHOLDER = "<sample>"


class SampleFile(BaseModel):
    """A per-sample QC file a tool writes outside MultiQC's tables, found by `glob` with
    `<sample>` standing for the sample's name (`<` and `>` are not glob or brace syntax,
    so the stager copies the pattern with `*` in its place). Its values become the
    sample's metrics `<namespace>-<column>`, like a module table's:

    - `value`: a MultiQC custom-content file, `<name>\t<value>` under `#` header lines
      (chipseq's `<sample>.FRiP_mqc.tsv`, `.spp_nsc_mqc.tsv`): the column `value`;
    - `table`: a tab-separated table with a `Sample` header, read from the row named
      `<sample>` or `<sample>.<anything>` (deepTools plotFingerprint's qcmetrics, which
      also holds the control's row);
    - `ataqv`: ataqv's JSON, its `metrics` scalars.

    `columns`, when set, are the only ones read."""
    model_config = ConfigDict(extra="forbid")
    glob: str
    reader: Literal["value", "table", "ataqv", "featurecounts_summary"]
    columns: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _names_the_sample(self):
        if SAMPLE_PLACEHOLDER not in self.glob:
            raise ValueError(f"a sample file's glob must contain {SAMPLE_PLACEHOLDER}: {self.glob}")
        return self

    def staged_glob(self) -> str:
        return self.glob.replace(SAMPLE_PLACEHOLDER, "*")


class VersionOverride(BaseModel):
    """Rules for one release range. An output with an existing id replaces that
    base rule, a new id adds a rule, and `drop` removes base rules by id."""
    model_config = ConfigDict(extra="forbid")
    range: str
    outputs: list[OutputRule] = Field(default_factory=list)
    drop: list[str] = Field(default_factory=list)


class PipelineMap(BaseModel):
    model_config = ConfigDict(extra="forbid")
    map_version: int = 1
    pipeline: str
    applies_to_versions: str = ""
    harvest_globs: list[str] = Field(default_factory=list)
    #: MultiQC data folders below the run root, as run-relative globs ending in "/", for a
    #: release that does not publish MultiQC in a top-level `multiqc*/` folder (cutandrun:
    #: `04_reporting/multiqc/multiqc_data/`). Their `multiqc_*.txt` tables are staged and read
    #: like the generic ones: general stats and module tables are looked for in both.
    multiqc_data_dirs: list[str] = Field(default_factory=list)
    derived_metrics: list[str] = Field(default_factory=list)
    outputs: list[OutputRule] = Field(default_factory=list)
    # This map's own inventory patterns (listed by name and size, never copied).
    # The stager lists the shared core plus every map's list (spec §4.1).
    inventory_globs: list[str] = Field(default_factory=list)
    #: Gene count matrices (genes by samples), best first. Copied whole under their own
    #: caps (harvest.MAX_MATRIX_BYTES, MAX_MATRIX_TOTAL_BYTES), not the small-file ones,
    #: and read for GenesDetected, GenesDetectedPercent and Top30CountPercent: harvest
    #: summarises the first one present and keeps no per-gene value. A matrix may also
    #: be inventoried, as a sample's primary file.
    count_matrix_globs: list[str] = Field(default_factory=list)
    #: Run parameters the generated SOP lists under "Run settings", in this order, each only
    #: when the run set it (NessieAI/ns/reingest/protocol_sop.py). The settings that change
    #: results; paths are left out (the SOP names reference files by file name).
    protocol_params: list[str] = Field(default_factory=list)
    # Merged into every output rule's attributes before the rule's own; an
    # attribute the row's type lacks is dropped at map time (spec G-9).
    row_defaults: dict[str, str] = Field(default_factory=dict)
    versions: list[VersionOverride] = Field(default_factory=list)
    # Which sample types this pipeline's samplesheet can legitimately point
    # back to as a PARENT. `nextseek_api.services.reingest_lookups.
    # uids_by_primary_data`, the fastq-path fallback used when a run has no
    # Nessie launch record, used to search only D.SEQ -- so a run whose input
    # was already-analysed data (an A.* sample fed into a downstream
    # pipeline, e.g. hlatyping's `bam` column, or rnavar's `vcf` column)
    # could never be found by path and fell through to RESOLUTION_UNRESOLVED
    # even though its real parent exists and is findable. This field lets a
    # map opt into searching wider, but ONLY among types its own pinned
    # samplesheet schema actually declares as acceptable input -- never an
    # unscoped string search across the whole ~101-type catalog, where a
    # wrong-but-plausible match would be indistinguishable from a right one
    # and would write a fabricated lineage into a database of record. The
    # default, ["D.SEQ"], is deliberately the narrow, pre-existing behavior:
    # an undeclared map (or one nobody has verified against a wider set)
    # must keep searching exactly what it always searched, not silently
    # widen. Must be non-empty -- see test_map_contract.py's
    # test_accepts_parent_types_is_never_empty for why an empty list is
    # illegal rather than a silent no-op.
    accepts_parent_types: list[str] = Field(
        default_factory=lambda: ["D.SEQ"], min_length=1)
    provenance_attributes: dict[str, str] = Field(default_factory=dict)
    qc_attributes: dict[str, AttributeRule] = Field(default_factory=dict)
    deliberately_unmapped: list[UnmappedRuling] = Field(default_factory=list)
    #: MultiQC general-stats rows that belong to a sample but are named <sample><suffix>
    #: (sarek: "<sample>.recal", "<sample>.md"), best first. Their columns join the sample's
    #: metrics; a column the sample's own row or an earlier suffix already holds is kept.
    qc_row_suffixes: list[str] = Field(default_factory=list)
    #: MultiQC data files, by file name (`multiqc_picard_dups.yaml`), read as module
    #: tables on top of the harvest's own `_MODULE_TABLES`. A `.yaml` name (MultiQC's
    #: `data_format: yaml`) also needs a `harvest_globs` entry: only `.txt` tables are
    #: staged for every pipeline.
    module_tables: dict[str, ModuleTable] = Field(default_factory=dict)
    #: Per-sample QC files outside MultiQC's tables, by metric namespace (chipseq's
    #: phantompeakqualtools coefficients, deepTools fingerprint metrics, ataqv's TSS
    #: enrichment). Staged with `<sample>` as `*`; see `SampleFile`.
    sample_files: dict[str, SampleFile] = Field(default_factory=dict)
    #: When true, the fixture contract test requires every file in a run to be a rule's
    #: candidate or companion, or to match an `unmapped_files` glob.
    claims_every_file: bool = False
    unmapped_files: list[UnmappedFiles] = Field(default_factory=list)
    #: When true, a samplesheet `replicate` column splits each `sample` into one sample per
    #: biological replicate, `<sample>_REP<replicate>` (the id nf-core/atacseq and
    #: nf-core/chipseq give each replicate's files), with the samplesheet's `sample` kept
    #: as the replicate group (`RunManifest.replicate_groups`). Off for every other map:
    #: a `replicate` column there is sample metadata, and rows sharing a `sample` stay
    #: one multi-run sample.
    replicate_samples: bool = False
    #: The samplesheet column that names a sample (or, with `replicate_samples`, a
    #: replicate group). nf-core/cutandrun calls it `group`; the harvest copies it into
    #: `sample` on every row, keeping the original column for `$samplesheet` refs.
    samplesheet_sample_column: str = Field(default="sample", pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    #: With `replicate_samples`, how nf-core names a replicate's files: `{sample}` is the
    #: group (spaces made "_"), `{replicate}` the integer. cutandrun: `{sample}_R{replicate}`.
    replicate_name: str = "{sample}_REP{replicate}"

    @model_validator(mode="after")
    def multiqc_data_dirs_are_relative_folders(self):
        """A MultiQC data folder is a run-relative glob that names a folder."""
        for folder in self.multiqc_data_dirs:
            if not folder.endswith("/") or folder.startswith("/") or ".." in folder.split("/"):
                raise ValueError(f"multiqc_data_dirs entry {folder!r} must be a relative folder ending in '/'")
        return self

    @model_validator(mode="after")
    def replicate_name_has_both_fields(self):
        """A replicate name must hold the group and the replicate, and nothing else."""
        fields = {f for _, f, _, _ in string.Formatter().parse(self.replicate_name) if f is not None}
        if fields != {"sample", "replicate"}:
            raise ValueError("replicate_name must use exactly {sample} and {replicate}")
        return self

    def samplesheet_columns(self) -> set[str]:
        """The samplesheet columns this map reads: every `$samplesheet.<column>` in a
        rule's attributes, a version override's, `row_defaults` or
        `provenance_attributes`, and every rule's `parents_by_samplesheet` and
        `controls_by_samplesheet`. The harvest
        keeps only these cells (`SampleRecord.samplesheet`), so a column no map reads
        (sarek's sex or status) never reaches the stored manifest."""
        rules = list(self.outputs) + [r for o in self.versions for r in o.outputs]
        values = [option for rule in rules for v in rule.attributes.values()
                  for option in ref_options(v)]
        values += list(self.row_defaults.values()) + list(self.provenance_attributes.values())
        prefix = f"${_SAMPLESHEET_SECTION}."
        columns = {v[len(prefix):] for v in values
                   if isinstance(v, str) and v.startswith(prefix) and len(v) > len(prefix)}
        return (columns | {r.parents_by_samplesheet for r in rules if r.parents_by_samplesheet}
                | {r.controls_by_samplesheet for r in rules if r.controls_by_samplesheet})

    def ruled_out(self) -> set[str]:
        """Keys someone already decided not to map. Never re-proposed."""
        return {entry.key for entry in self.deliberately_unmapped}

    @model_validator(mode="after")
    def sample_file_namespaces(self):
        """A metric key is `<namespace>-<column>`, split at its first `-`, so a sample
        file's namespace has a module table's shape and is not also a module table's."""
        tables = {t.namespace for t in self.module_tables.values()}
        for namespace in self.sample_files:
            if not re.fullmatch(r"[a-z][a-z0-9_]*", namespace) or namespace in tables:
                raise ValueError(f"sample file namespace {namespace!r} must be lower_snake_case "
                                 "and not a module table's")
        return self

    @model_validator(mode="after")
    def computed_names_must_exist(self):
        """An unknown or foreign "@name" fails map load rather than resolving to
        None. A map may use the common tokens and its own pipeline's only."""
        from NessieAI.ns.reingest.pipelines import token_names_for
        known = token_names_for(self.pipeline)
        rules = list(self.outputs) + [r for o in self.versions for r in o.outputs]
        values = [(f"{r.sample_type}::{a}", option) for r in rules
                  for a, v in r.attributes.items() for option in ref_options(v)]
        values += [(f"provenance_attributes::{a}", v) for a, v in self.provenance_attributes.items()]
        values += [(f"row_defaults::{a}", v) for a, v in self.row_defaults.items()]
        values += [(f"qc_attributes::{a}", key) for a, r in self.qc_attributes.items()
                   for key in (r.from_key, *r.alternates)]
        bad = [f"{where} = {value!r}" for where, value in values
               if isinstance(value, str) and value.startswith("@") and value[1:] not in known]
        if bad:
            raise ValueError(
                f"unknown computed value(s) for {self.pipeline}; known: "
                f"{', '.join('@' + n for n in known)} -- got " + "; ".join(bad))
        return self

    @model_validator(mode="after")
    def rule_ids_and_ranges(self):
        if self.map_version >= 2:
            missing = [r.candidates[0] for r in self.outputs if not r.id]
            if missing:
                raise ValueError(f"every v2 output rule needs an id; missing on {missing}")
        else:
            for index, rule in enumerate(self.outputs):
                if not rule.id:
                    rule.id = f"rule{index}"
        ids = [r.id for r in self.outputs]
        bad = [i for i in ids if not _RULE_ID.fullmatch(i)]
        if bad:
            raise ValueError(f"rule id must be lowercase word characters: {bad}")
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate rule id(s): {dupes}")
        types_by_group: dict[str, set[str]] = {}
        ids_by_group: dict[str, set[str]] = {}
        kinds_by_group: dict[str, set[str]] = {}
        for rule in self.outputs + [r for o in self.versions for r in o.outputs]:
            if rule.alternative_group:
                types_by_group.setdefault(rule.alternative_group, set()).add(rule.sample_type)
                ids_by_group.setdefault(rule.alternative_group, set()).add(rule.id)
                kinds_by_group.setdefault(rule.alternative_group, set()).add(rule.cardinality)
        mixed = sorted(g for g, types in types_by_group.items() if len(types) > 1)
        if mixed:
            raise ValueError(f"alternative_group(s) {mixed} hold rules of more than one "
                             "sample type")
        mixed = sorted(g for g, kinds in kinds_by_group.items() if len(kinds) > 1)
        if mixed:
            raise ValueError(f"alternative_group(s) {mixed} mix per_sample and per_file rules")
        alone = sorted(g for g, ids in ids_by_group.items() if len(ids) < 2)
        if alone:
            raise ValueError(f"alternative_group(s) {alone} name only one rule; a group "
                             "needs two or more")
        for spec in [self.applies_to_versions] if self.applies_to_versions else []:
            _specifier(spec)
        known = set(ids)
        for override in self.versions:
            _specifier(override.range)
            unknown = [d for d in override.drop if d not in known]
            if unknown:
                raise ValueError(f"override {override.range!r} drops unknown rule(s) {unknown}")
            replaced = {r.id for r in override.outputs}
            if not all(replaced):
                raise ValueError(f"override {override.range!r}: every output needs an id")
            both = sorted(replaced & set(override.drop))
            if both:
                raise ValueError(
                    f"override {override.range!r} both drops and replaces {both}")
            # Validate override output ids match the rule id pattern
            bad_ids = [r.id for r in override.outputs if not _RULE_ID.fullmatch(r.id)]
            if bad_ids:
                raise ValueError(f"rule id must be lowercase word characters: {bad_ids}")
            # Check for duplicate ids within the override
            override_ids = [r.id for r in override.outputs]
            override_dupes = sorted({i for i in override_ids if override_ids.count(i) > 1})
            if override_dupes:
                raise ValueError(f"duplicate rule id(s) in override {override.range!r}: {override_dupes}")
        return self


def _slug(pipeline: str) -> str:
    return pipeline.split("/")[-1].strip().lower()


def _specifier(text: str) -> SpecifierSet:
    try:
        return SpecifierSet(text)
    except InvalidSpecifier as exc:
        raise ValueError(f"not a version range: {text!r}") from exc


def available() -> list[str]:
    return sorted(p.name[: -len(".outputs.json")]
                  for p in MAPS_DIR.glob("*.outputs.json"))


def load(pipeline: str) -> PipelineMap:
    path = MAPS_DIR / f"{_slug(pipeline)}.outputs.json"
    if not path.is_file():
        raise UnknownPipelineMap(
            f"no map for {pipeline!r}; have {', '.join(available()) or 'none'}")
    return PipelineMap.model_validate_json(path.read_text(encoding="utf-8"))


def effective(pipeline_map: PipelineMap, version: str) -> tuple[PipelineMap, list[str]]:
    """The rules to apply to a run of ``version``, and a warning if it is unchecked.

    Base rules, then the first ``versions`` override whose range contains the
    version: an override output replaces the base rule with its id, a new id is
    added, ``drop`` removes. A version outside ``applies_to_versions`` that no
    override covers, or no usable version at all, still applies the base rules,
    with one warning (spec G-2). Never raises on the version itself.

    A trailing ``-g<commit>`` is dropped first: nf-core appends the short
    commit to its version string for a run launched from a git checkout
    ("v4.1.0-gf7bf36d"), and PEP 440 has no reading of it.
    """
    from packaging.version import InvalidVersion, Version

    text = _COMMIT_SUFFIX.sub("", str(version or "").strip()).lstrip("vV")
    try:
        parsed = Version(text) if text else None
    except InvalidVersion:
        parsed = None
    name = pipeline_map.pipeline
    if parsed is None:
        return pipeline_map, [
            f"{name}: no usable pipeline version ({version!r}); rules applied unchecked"]

    def contains(spec: str) -> bool:
        return _specifier(spec).contains(parsed, prereleases=True)

    override = next((o for o in pipeline_map.versions if contains(o.range)), None)
    checked = pipeline_map.applies_to_versions
    warnings: list[str] = []
    if override is None and not (checked and contains(checked)):
        warnings.append(f"{name} {text} is outside the checked range "
                        f"{checked or '(none)'}; rules applied unchecked")
    if override is None:
        return pipeline_map, warnings
    replacing = {rule.id: rule for rule in override.outputs}
    outputs = []
    for rule in pipeline_map.outputs:
        if rule.id in override.drop:
            continue
        outputs.append(replacing.pop(rule.id, rule))
    outputs.extend(replacing.values())
    return pipeline_map.model_copy(update={"outputs": outputs}), warnings


def all_harvest_globs() -> tuple[str, ...]:
    """Every committed map's ``harvest_globs``, ``multiqc_data_dirs`` (their ``multiqc_*.txt``)
    and ``sample_files`` (each with ``*`` for ``<sample>``), deduplicated, in a stable order.

    The UNION across pipelines, not one map's list, because staging happens
    before the pipeline is known: `run-harvest` copies files off the cluster and
    only then reads `software_versions.yml` to find out what produced them.
    Selecting a single map's list would need either a second SSH round trip or a
    caller-supplied pipeline name that can be wrong.

    The union is naturally scoped anyway -- these patterns name pipeline-specific
    directories (`{star_salmon,star_rsem,hisat2}/log/*.Log.final.out`), so a run
    from another pipeline simply matches none of them. And the remote stager
    deduplicates matches by relative path, so a file two patterns both match is
    staged once and counted against the caps once.

    A map that fails to load is skipped rather than fatal: one broken map must
    not stop every other pipeline's files being staged.
    """
    seen: dict[str, None] = {}
    for pipeline in available():
        try:
            pipeline_map = load(pipeline)
        except Exception:
            continue
        for pattern in pipeline_map.harvest_globs:
            seen.setdefault(pattern, None)
        for folder in pipeline_map.multiqc_data_dirs:
            seen.setdefault(f"{folder}multiqc_*.txt", None)
        for sample_file in pipeline_map.sample_files.values():
            seen.setdefault(sample_file.staged_glob(), None)
    return tuple(seen)


def all_inventory_globs() -> tuple[str, ...]:
    """Every committed map's ``inventory_globs``, deduplicated, stable order.
    The union, for the same reason as ``all_harvest_globs``: the stager lists
    files before the pipeline is known. A map that fails to load is skipped."""
    seen: dict[str, None] = {}
    for pipeline in available():
        try:
            for pattern in load(pipeline).inventory_globs:
                seen.setdefault(pattern, None)
        except Exception:
            continue
    return tuple(seen)


def all_count_matrix_globs() -> tuple[str, ...]:
    """Every committed map's ``count_matrix_globs``, deduplicated, stable order. The
    union, for the same reason as ``all_harvest_globs``. A map that fails to load is
    skipped."""
    seen: dict[str, None] = {}
    for pipeline in available():
        try:
            for pattern in load(pipeline).count_matrix_globs:
                seen.setdefault(pattern, None)
        except Exception:
            continue
    return tuple(seen)


def ref_options(value) -> list:
    """The sources an output-rule attribute names, in preference order: a
    single value becomes a one-item list. Every reader of
    `OutputRule.attributes` values (resolution, claimed keys, run-sourced
    attributes, map validation) goes through this, so none can miss a source
    that sits second in a list."""
    return list(value) if isinstance(value, list) else [value]


def resolve_ref(ref: str, run_manifest, sample=None):
    """Resolve one map value. A non-`$` value is a literal and passes through.

    Only `$<section>.<key>` and bare `$<section>` resolve, and only for the
    section names above. Anything else returns None rather than reaching into
    an object.
    """
    if not isinstance(ref, str) or not ref.startswith("$"):
        return ref
    body = ref[1:]
    section, _, key = body.partition(".")

    if section == _SAMPLESHEET_SECTION:
        if not key:
            return None
        if sample is not None:
            return (getattr(sample, "samplesheet", None) or {}).get(key) or None
        values = {(getattr(s, "samplesheet", None) or {}).get(key) or None
                  for s in getattr(run_manifest, "samples", None) or []}
        return values.pop() if len(values) == 1 else None
    if section in _SAMPLE_SECTIONS:
        if sample is None:
            return None
        bag = getattr(sample, section, None) or {}
        return bag.get(key) if key else bag
    if section in _RUN_SECTIONS:
        # `$outputs.<key>` is the one run section with a per-SAMPLE half. When a
        # sample is in scope and it has its own copy of this named output, that
        # copy wins: a per_sample row must never be handed another sample's file,
        # which is what a purely run-scoped `named_outputs` did for per-sample
        # outputs like <sample>.kraken2.report.txt. Falls through to the
        # run-level dict when the sample has no copy (an ordinary run-level
        # output such as multiqc_report.html), so nothing else changes.
        if section == "outputs" and sample is not None and key:
            own = (getattr(run_manifest, "named_outputs_by_sample", None) or {}).get(
                getattr(sample, "nfcore_sample", "") or "", {})
            if key in own:
                return own[key]
        attr = _RUN_SECTION_ATTR.get(section, section)
        bag = getattr(run_manifest, attr, None)
        if bag is None:
            return None
        if not key:
            return bag
        if isinstance(bag, dict):
            return bag.get(key)
        if isinstance(bag, BaseModel) and key in type(bag).model_fields:
            return getattr(bag, key, None)
        return None
    return None
