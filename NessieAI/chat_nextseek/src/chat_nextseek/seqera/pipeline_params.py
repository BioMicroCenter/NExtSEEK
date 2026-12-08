"""Curated per-pipeline params, the species->bundle reference registry, and the
deterministic helpers configure_run uses to assemble params.yml values.

Data lives in reports/templates/nfcore/<key>.json (+ reference_bundles.json),
loaded package-relative and cached. No config dependency -> import-time testable.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..luria.run_script import has_local_luria_ref
from .param_menu import coerce_value, menu_params

_NFCORE_DIR = Path(__file__).resolve().parent.parent / "reports" / "templates" / "nfcore"


@lru_cache(maxsize=None)
def load_pipeline_context(pipeline_key: str) -> dict[str, Any]:
    """Curated context for a pipeline: {'params': {...}, 'reference_resources': [...]}.
    Returns {'params': {}, 'reference_resources': []} when the file or keys are absent."""
    path = _NFCORE_DIR / f"{(pipeline_key or '').strip().lower()}.json"
    if not path.exists():
        return {"params": {}, "reference_resources": []}
    doc = json.loads(path.read_text())
    return {"params": doc.get("params") or {}, "reference_resources": list(doc.get("reference_resources") or [])}


@lru_cache(maxsize=None)
def _load_pipeline_doc(pipeline_key: str) -> dict[str, Any]:
    """Full curated JSON for a pipeline ({} if absent)."""
    path = _NFCORE_DIR / f"{(pipeline_key or '').strip().lower()}.json"
    return json.loads(path.read_text()) if path.exists() else {}


# Pulling a run's SRA accessions before the pipeline starts (the fetchngs pre-stage).
# Fixed start-up, once per run; and, for a run ENA gave no size for, a per-accession range
# that only ever held for small runs (about 1 M reads).
_SRA_FETCH_MINUTES = (5, 10)
_SRA_FETCH_PER_SAMPLE_MINUTES = (2, 10)
# Each sample downloads at about 1 MB/s, side by side with the others. Measured from the
# fetchngs execution traces on Luria (SRA_FASTQ_FTP, bytes written over task time), ENA's FTP
# to a Luria job, July to October 2026: 0.91-1.03 MB/s per sample with four at once (3.0-4.7 GB
# each, 2026-07-23), 1.16-1.17 (two Kamm runs, 0.1-0.2 GB, 2026-10-19) and 1.21-1.38 (two
# MDA-MB-231 runs, 1.6-1.7 GB, 2026-10-20). Four at once each kept that rate. A sample's
# download is one task, both mates in turn, so its time is its FASTQ size over this rate.
_SRA_BYTES_PER_SECOND = 10 ** 6
# How many samples download at once: fetchngs' SRA_FASTQ_FTP is a process_low task (2 CPUs)
# in the 16-CPU job run.sh requests (run_script.DEFAULT_RESOURCES), so 8. More than four at
# once has not been measured; six ran side by side on 2026-10-20.
_SRA_PARALLEL_DOWNLOADS = 8
# A sample whose own download takes longer than this is named in a warning: a transfer that
# breaks restarts from zero (three 17-21 GB downloads broke after 2.5-3.2 h, 2026-10-20).
_LONG_DOWNLOAD_MINUTES = 120


def _half_hours(minutes: float) -> str:
    value = round(minutes / 30) / 2
    return f"{value:g}"


def _five_minutes(minutes: float) -> int:
    return int(5 * round(minutes / 5))


def _gb(n_bytes: int) -> str:
    return f"{n_bytes / 10 ** 9:.1f} GB"


def _duration(minutes: float) -> str:
    if minutes < 90:
        return f"about {max(_five_minutes(minutes), 5)} minutes"
    return f"about {_half_hours(minutes)} hours"


def _download_minutes(sizes: list[int]) -> float:
    """How long downloads of these FASTQ sizes take, _SRA_PARALLEL_DOWNLOADS at a time at
    _SRA_BYTES_PER_SECOND each: the largest first, each to the slot that frees up soonest."""
    slots = [0.0] * _SRA_PARALLEL_DOWNLOADS
    for size in sorted(sizes, reverse=True):
        slots[slots.index(min(slots))] += size / _SRA_BYTES_PER_SECOND / 60
    return max(slots)


def _sra_download(n_fetch: int, fetch_sizes: dict[str, dict] | None) -> dict[str, Any]:
    """What the estimate adds for the SRA pre-stage: low and high minutes, the ``include``
    line, and a ``warning`` or None.

    A run ENA sized is timed at _SRA_BYTES_PER_SECOND, _SRA_PARALLEL_DOWNLOADS at a time. A
    run it gave no size for keeps the small-run range, and the warning says so."""
    sizes = {acc: s for acc, s in (fetch_sizes or {}).items() if s and s.get("fastq_bytes")}
    total = sum(s["fastq_bytes"] for s in sizes.values())
    unknown = max(n_fetch - len(sizes), 0)
    sized_minutes = _download_minutes([s["fastq_bytes"] for s in sizes.values()]) if sizes else 0.0
    low = _SRA_FETCH_MINUTES[0] + sized_minutes + unknown * _SRA_FETCH_PER_SAMPLE_MINUTES[0]
    high = _SRA_FETCH_MINUTES[1] + sized_minutes + unknown * _SRA_FETCH_PER_SAMPLE_MINUTES[1]
    plural = "s" if n_fetch != 1 else ""
    warnings: list[str] = []
    if sizes:
        at_once = min(len(sizes), _SRA_PARALLEL_DOWNLOADS)
        detail = (f"{_gb(total)} of FASTQ, {_duration(sized_minutes)} at about 1 MB/s per "
                  f"sample, {at_once} at a time")
        if unknown:
            detail += f"; {unknown} of unknown size, timed as small runs"
        acc, biggest = max(sizes.items(), key=lambda kv: kv[1]["fastq_bytes"])
        own = biggest["fastq_bytes"] / _SRA_BYTES_PER_SECOND / 60
        if own > _LONG_DOWNLOAD_MINUTES:
            reads = biggest.get("read_count")
            unit = "read pairs" if biggest.get("paired") else "reads"
            depth = f", {reads / 10 ** 6:.0f} M {unit}" if reads else ""
            warnings.append(
                f"The largest run, {acc} ({_gb(biggest['fastq_bytes'])}{depth}), takes "
                f"{_duration(own)} to download on its own at about 1 MB/s. A transfer that "
                "breaks starts again from zero, so it can take longer.")
    else:
        detail = "timed as small runs; ENA gave no size for them"
    if unknown:
        warnings.append(
            f"ENA gave no size for {unknown} of the {n_fetch} SRA runs, so their download is "
            "timed as small runs (about 1 M reads). A deep run takes much longer: about an "
            "hour per 3.6 GB of FASTQ.")
    return {"low": low, "high": high,
            "include": f"downloading {n_fetch} sample{plural} from SRA first ({detail})",
            "summary": {"runs": n_fetch, "sized": len(sizes), "fastq_bytes": total,
                        "download_minutes": round(sized_minutes)},
            "warning": " ".join(warnings) or None}


def runtime_estimate(pipeline_key: str, n_samples: int, n_fetch: int = 0,
                     fetch_sizes: dict[str, dict] | None = None) -> dict[str, Any] | None:
    """A rough range for how long a run takes once its job starts on Luria, or None when
    the pipeline's curated JSON has no ``runtime`` block.

    The block holds ``setup_minutes`` (fixed work such as building the genome index, which
    every run with local references repeats), ``base_minutes`` (per-run steps: MultiQC and
    the like) and ``per_sample_minutes``, each a [low, high] pair, and ``basis`` saying
    where the numbers come from. Samples fetched from SRA add download time: from
    ``fetch_sizes`` ({accession: {"fastq_bytes", "read_count", "paired"}}, from ENA) at
    about 1 MB/s per sample (_SRA_BYTES_PER_SECOND), or as small runs where ENA gave no size,
    and ``warning`` names a very long download or a missing size. Queue time before the job
    starts is not included, and the text says so.
    """
    block = _load_pipeline_doc(pipeline_key).get("runtime")
    if not block:
        return None
    n_samples = max(int(n_samples or 0), 0)
    n_fetch = max(int(n_fetch or 0), 0)
    setup = block.get("setup_minutes") or [0, 0]
    base = block.get("base_minutes") or [0, 0]
    per_sample = block.get("per_sample_minutes") or [0, 0]
    low = setup[0] + base[0] + n_samples * per_sample[0]
    high = setup[1] + base[1] + n_samples * per_sample[1]
    includes = []
    if setup[1] and block.get("setup_label"):
        includes.append(f"{block['setup_label']} (about {setup[0]}–{setup[1]} min)")
    includes.append(f"{n_samples} sample{'s' if n_samples != 1 else ''} "
                    f"at about {per_sample[0]}–{per_sample[1]} min each")
    download = _sra_download(n_fetch, fetch_sizes) if n_fetch else None
    if download:
        low += download["low"]
        high += download["high"]
        includes.append(download["include"])
    if high < 90:
        text = f"about {_five_minutes(low)}–{_five_minutes(high)} minutes"
    else:
        text = f"about {_half_hours(low)}–{_half_hours(high)} hours"
    out = {"low_minutes": low, "high_minutes": high, "text": text, "includes": includes,
           "excludes": "time waiting in the Slurm queue before the job starts",
           "basis": block.get("basis", "")}
    if download:
        out["sra_download"] = download["summary"]
        if download["warning"]:
            out["warning"] = download["warning"]
    return out


def process_args_for(pipeline_key: str, protocol: str | None) -> dict[str, str]:
    """{process_name: ext_args} the curated JSON declares a protocol needs — e.g. scrnaseq 2.7.1
    declared 'dropseq' -> {'SIMPLEAF_QUANT': '-r cr-like --knee'}. Read from <key>.json
    'protocol_process_args'.
    Data-driven (the JSON owns which protocol needs which process args); {} when none."""
    if not protocol:
        return {}
    table = _load_pipeline_doc(pipeline_key).get("protocol_process_args") or {}
    entry = table.get(str(protocol).strip()) or {}
    return {k: v for k, v in entry.items() if not str(k).startswith("_")}


@lru_cache(maxsize=1)
def load_reference_bundles() -> dict[str, Any]:
    """Load the species->bundle reference registry; empty registry if the file is absent."""
    path = _NFCORE_DIR / "reference_bundles.json"
    if not path.exists():
        return {"store_root": None, "species_to_bundle": {}, "bundles": {}}
    return json.loads(path.read_text())


def resolve_bundle_for_species(species: str | None) -> str | None:
    """Map a free-text species value to a bundle key (case-insensitive). None if unknown."""
    if not species:
        return None
    table = {k.lower(): v for k, v in (load_reference_bundles().get("species_to_bundle") or {}).items()}
    return table.get(str(species).strip().lower())


def gencode_for_genome_key(genome_key: str | None) -> bool:
    """True if the bundle whose igenomes_key == genome_key is GENCODE-formatted.

    Used by the Luria backend: its local reference genomes (luria.config) are
    GENCODE GTFs for human/mouse but Ensembl for the macaques, so `--gencode`
    must follow the genome. This is deliberately NOT applied on the Tower path,
    where the same key resolves to (non-GENCODE) AWS iGenomes references.
    """
    if not genome_key:
        return False
    for bundle in (load_reference_bundles().get("bundles") or {}).values():
        if bundle.get("igenomes_key") == genome_key:
            return bool(bundle.get("gencode"))
    return False


def build_reference_params(pipeline_key: str, bundle_key: str | None) -> tuple[dict[str, Any], str]:
    """Return (reference_params, reference_status) for a pipeline + bundle.

    status: 'local_luria'            -> genome key has a local Luria ref (LURIA_GENOMES) -> {'genome': key}
            'configured'             -> store_root set, explicit resource paths emitted
            'igenomes_fallback'      -> store_root unset, bundle has igenomes_key, NO local ref -> {'genome': key}
            'unconfigured_no_fallback' -> store_root unset and no igenomes_key (e.g. PDX combo)
            'no_bundle'              -> bundle_key is None/unknown
    """
    if not bundle_key:
        return {}, "no_bundle"
    reg = load_reference_bundles()
    bundle = (reg.get("bundles") or {}).get(bundle_key)
    if not bundle:
        return {}, "no_bundle"
    store_root = reg.get("store_root")
    ctx = load_pipeline_context(pipeline_key)
    wanted = set(ctx.get("reference_resources") or [])
    igenomes_key = bundle.get("igenomes_key")
    # Local Luria reference wins: the submit path injects it as --fasta/--gtf
    # (path > iGenomes), so report it honestly rather than as an iGenomes fallback.
    if igenomes_key and has_local_luria_ref(igenomes_key):
        return {"genome": igenomes_key}, "local_luria"
    if store_root:
        params: dict[str, Any] = {}
        for name, templated in (bundle.get("resources") or {}).items():
            if name in wanted and isinstance(templated, str):
                params[name] = templated.replace("{store_root}", str(store_root).rstrip("/"))
        # Stamp the bundle's gencode flag when set (a GENCODE GTF needs --gencode), but
        # only for pipelines that actually accept a gencode param.
        if bundle.get("gencode") and "gencode" in (ctx.get("params") or {}):
            params["gencode"] = bundle["gencode"]
        return params, "configured"
    # store_root unset: fall back to the iGenomes genome key, or flag honestly.
    if bundle.get("igenomes_key"):
        return {"genome": bundle["igenomes_key"]}, "igenomes_fallback"
    return {}, "unconfigured_no_fallback"


_STRIP_KEYS = ("input", "outdir")

# nf-core modules splice some string params (multiqc_title, *_args) into bash script blocks, so a value the
# chat can steer must not carry shell syntax.
# ponytail: a character denylist, not per-param patterns; a regex-style barcode pattern with ( ) { } is refused too.
_SHELL_META = re.compile(r"""[$`;|&<>(){}\\"'\n\r]""")
# The *_args params are appended unquoted to a tool's command line: each token must be a plain flag, so no
# paths, globs or ~ (an output-file flag could overwrite lab storage).
_ARG_TOKEN = re.compile(r"^(-{0,2}[A-Za-z][A-Za-z0-9_.-]*(=[A-Za-z0-9_.,:+-]*)?|[A-Za-z0-9_][A-Za-z0-9_.,:+-]*)$")


def refuse_shell_syntax(params: dict[str, Any]) -> None:
    """Raise ValueError naming every string param that carries shell syntax.

    The last check before a params file is written, whichever path built the params; build_run_params gives the
    user the readable refusal first.
    """
    bad = sorted(k for k, v in params.items() if isinstance(v, str) and _SHELL_META.search(v))
    if bad:
        raise ValueError(f"params with shell characters refused: {', '.join(bad)}")


def agent_param_names(pipeline_key: str) -> set[str]:
    """The params the agent may send for a pipeline: its curated menu, its parameter menu
    (seqera/param_menus/, when it has one), its reference resources and 'genome'."""
    ctx = load_pipeline_context(pipeline_key)
    return (set(ctx.get("params") or {}) | set(menu_params(pipeline_key))
            | set(ctx.get("reference_resources") or []) | {"genome"})


# nf-core/rnaseq 3.28.0 validateInputParameters stops at start for these combinations of parameters the agent can
# send (lines cited from subworkflows/local/utils_nfcore_rnaseq_pipeline/main.nf at 3.28.0). Checked on the merged
# params, so a curated empty default counts as empty. Bool-typed params may arrive as strings from the agent.
# 3.18.0 also refused with_umi with aligner star_rsem; 3.23.0 made that combination work (nf-core/rnaseq PR #1707).
# nf-core/ampliseq 3.1.0's validateInputParameters likewise: see _ampliseq_errors.
_CROSS_CHECKED_PIPELINES = {"rnaseq", "ampliseq"}


def _on(v: Any) -> bool:
    return v if isinstance(v, bool) else str(v or "").strip().lower() in {"true", "1", "yes"}


def _blank(v: Any) -> bool:
    return not str(v or "").strip()


def _cross_param_errors(params: dict[str, Any], pipeline_key: str) -> list[str]:
    if pipeline_key not in _CROSS_CHECKED_PIPELINES:
        return []
    if pipeline_key == "ampliseq":
        return _ampliseq_errors(params)
    errors = _contaminant_screening_errors(params) + _lab_rule_errors(params)
    # main.nf:373-375
    if _on(params.get("use_rustqc")) and _on(params.get("skip_markduplicates")):
        errors.append("use_rustqc needs duplicate-marked BAMs: it cannot be combined with skip_markduplicates.")
    if not _on(params.get("with_umi")):
        return errors
    # main.nf:377-381
    if (not _on(params.get("skip_umi_extract"))
            and not str(params.get("umitools_bc_pattern") or "").strip()
            and not str(params.get("umitools_bc_pattern2") or "").strip()):
        sendable = agent_param_names(pipeline_key)
        hint = (" (or umitools_bc_pattern2 for a UMI in read 2)" if "umitools_bc_pattern2" in sendable else "") + \
            (" (or skip_umi_extract when the UMI is already in the read names)" if "skip_umi_extract" in sendable else "")
        errors.append("with_umi is set but umitools_bc_pattern is empty: UMI extraction needs a barcode pattern" + hint + ".")
    # main.nf:383-385
    if (params.get("umi_dedup_tool") == "umicollapse"
            and params.get("umitools_grouping_method") not in ("directional", "adjacency", "cluster")):
        errors.append(f"umitools_grouping_method {params.get('umitools_grouping_method')!r} is unsupported for "
                      "umicollapse; use cluster, adjacency or directional.")
    return errors


def _ampliseq_errors(params: dict[str, Any]) -> list[str]:
    """Combinations nf-core/ampliseq 3.1.0 stops on at start (lines cited from
    subworkflows/local/utils_nfcore_ampliseq_pipeline/main.nf at 3.1.0). The primer checks
    (main.nf:240, 341, 345) are left to required_user_params, which asks for the primers."""
    errors = []
    seq_type = params.get("sequencing_type") or "illumina_pe"
    asv_calling = params.get("asv_calling") or "auto"
    # main.nf:244-246
    if not _blank(params.get("binned_quality")) and seq_type == "pacbio":
        errors.append("binned_quality cannot be combined with sequencing_type pacbio: when PacBio data has "
                      "binned quality scores, ampliseq takes binned_quality in place of sequencing_type pacbio.")
    # main.nf:248-260
    if asv_calling == "savont" or (asv_calling == "auto" and seq_type == "nanopore"):
        if params.get("sample_inference") == "pseudo":
            errors.append("sample_inference pseudo does not work with Savont (asv_calling savont, or auto "
                          "with sequencing_type nanopore): use pooled or independent.")
        if seq_type == "illumina_pe":
            errors.append("asv_calling savont needs single-end data, but sequencing_type is illumina_pe: "
                          "use asv_calling dada2 or auto for paired-end reads.")
        if not _blank(params.get("multiregion")):
            errors.append("multiregion needs DADA2, but Savont would call the ASVs (asv_calling savont, or "
                          "auto with sequencing_type nanopore): set asv_calling dada2.")
    # main.nf:270-272
    if _on(params.get("double_primer")) and _on(params.get("retain_untrimmed")):
        errors.append("double_primer and retain_untrimmed cannot be set together.")
    # main.nf:278-280
    if _on(params.get("skip_dada_quality")) and (params.get("trunclenf") is None or params.get("trunclenr") is None):
        errors.append("skip_dada_quality needs trunclenf and trunclenr both set: without the quality "
                      "profiles nothing else picks the truncation lengths.")
    # main.nf:349-351
    if not _blank(params.get("qiime_ref_taxonomy")) and not _blank(params.get("qiime_classifier")):
        errors.append("qiime_ref_taxonomy trains a classifier and qiime_classifier gives one: use only one.")
    # main.nf:373-375
    if not _blank(params.get("filter_ssu")) and _on(params.get("skip_barrnap")):
        errors.append("filter_ssu needs Barrnap: it cannot be combined with skip_barrnap.")
    # main.nf:377-389: only GloSED, of the DADA2 databases, has no species-hypothesis files.
    dada_dbs = [db.strip().split("=")[0] for db in str(params.get("dada_ref_taxonomy") or "").split(",")]
    if _on(params.get("addsh")) and "glosed" in dada_dbs:
        errors.append("addsh needs UNITE species-hypothesis files, which glosed does not have: use "
                      "unite-fungi or unite-alleuk for dada_ref_taxonomy, or leave addsh off.")
    # main.nf:401-416
    if not _blank(params.get("multiregion")):
        if (not _blank(params.get("dada_ref_taxonomy")) or not _blank(params.get("dada_ref_tax_custom"))) \
                and not _on(params.get("skip_dada_taxonomy")):
            errors.append("multiregion does not work with DADA2 taxonomy, and dada_ref_taxonomy always has "
                          "a value: set skip_dada_taxonomy true (Sidle classifies the regions instead).")
        if str(params.get("cut_its") or "none") != "none":
            errors.append("multiregion does not work with cut_its: leave cut_its none.")
    return errors


def _lab_rule_errors(params: dict[str, Any]) -> list[str]:
    """Rules the lab's rnaseq setup holds to that nf-core itself does not stop on (the reasons are in
    param_menus/rnaseq.json: aligner, pseudo_aligner, skip_stringtie)."""
    errors = []
    if params.get("aligner") == "hisat2" and not _blank(params.get("pseudo_aligner")):
        errors.append("aligner hisat2 runs without a pseudo-aligner: leave pseudo_aligner unset or null. A HISAT2 "
                      "run gives alignments only, no gene counts.")
    if "--noLengthCorrection" in str(params.get("extra_salmon_quant_args") or "") \
            and not _on(params.get("skip_stringtie")):
        errors.append("a 3' tag library (extra_salmon_quant_args --noLengthCorrection) always skips StringTie: "
                      "set skip_stringtie true. Assembling transcripts from 3' ends gives meaningless output.")
    return errors


def _contaminant_screening_errors(params: dict[str, Any]) -> list[str]:
    tool = params.get("contaminant_screening")
    if _blank(tool):
        return []
    errors = []
    reads = params.get("contaminant_screening_input") or "unmapped"
    # main.nf:437-445
    if reads == "unmapped" and _on(params.get("skip_alignment")):
        errors.append("contaminant_screening_input unmapped needs alignment: with skip_alignment, screen raw, "
                      "trim_only or trimmed reads instead.")
    elif reads == "unmapped" and params.get("aligner") not in (None, "star_salmon", "star_rsem", "hisat2"):
        errors.append(f"contaminant_screening_input unmapped is not supported with aligner {params.get('aligner')!r}; "
                      "screen raw, trim_only or trimmed reads instead.")
    # main.nf:446-448
    if reads == "trim_only" and _on(params.get("skip_trimming")):
        errors.append("contaminant_screening_input trim_only needs trimming: with skip_trimming, use raw.")
    # The database paths (kraken_db; sylph_db and sylph_taxonomy) are ask_only menu entries the user supplies,
    # so they are not checked here.
    return errors


def build_run_params(
    pipeline_key: str,
    agent_params: dict[str, Any] | None,
    bundle_key: str | None,
) -> tuple[dict[str, Any], list[str], str]:
    """Assemble final params.yml values + validation errors + reference_status.

    Merge order: curated defaults <- bundle/reference params <- agent overrides.
    Validation: an agent key is allowed if it is in the curated params menu OR the
    pipeline's reference_resources OR is 'genome'. Only enum *values* are validated
    (against 'allowed'); bool/string values pass through to the emitter / Nextflow
    schema. 'input'/'outdir' are stripped (the emitter owns them). On any error the
    return is ({}, errors, "invalid") so the caller surfaces errors and never an
    incomplete params set.
    """
    menu = load_pipeline_context(pipeline_key).get("params") or {}
    full_menu = menu_params(pipeline_key)
    allowed_keys = agent_param_names(pipeline_key)

    agent_params = dict(agent_params or {})
    for k in _STRIP_KEYS:
        agent_params.pop(k, None)

    errors: list[str] = []
    for key, value in list(agent_params.items()):
        if key not in allowed_keys:
            errors.append(f"unknown param {key!r} — not in the curated menu for {pipeline_key}.")
            continue
        spec = menu.get(key)
        full_spec = full_menu.get(key)
        if spec is None and full_spec is not None and full_spec.get("type") != "path":
            # A parameter-menu entry the template does not carry: typed by the menu, so a model's
            # "true" or "150" reaches params.yml as the boolean or number nf-schema expects.
            value, why = coerce_value(full_spec, value)
            if why:
                errors.append(f"param {key!r} {why}.")
                continue
            agent_params[key] = value
        if spec and spec.get("type") == "enum" and value not in (spec.get("allowed") or []):
            errors.append(f"param {key!r} value {value!r} not allowed (choose from {spec.get('allowed')}).")
        elif value is not None and not isinstance(value, (str, bool, int, float)):
            errors.append(f"param {key!r} must be a plain value, not {type(value).__name__}.")
        elif isinstance(value, str) and _SHELL_META.search(value):
            errors.append(f"param {key!r} contains shell characters ($ ` ; | & < > ( ) {{ }} quotes, backslash or a "
                          "line break); use plain text.")
        elif isinstance(value, str) and key.endswith("_args") and not all(_ARG_TOKEN.match(t) for t in value.split()):
            errors.append(f"param {key!r} takes plain flags only (like --flag or name=value, no paths or globs).")
    if errors:
        return {}, errors, "invalid"

    # curated defaults
    merged: dict[str, Any] = {k: spec.get("default") for k, spec in menu.items()
                              if spec.get("default") is not None}
    # bundle/reference params
    ref_params, status = build_reference_params(pipeline_key, bundle_key)
    merged.update(ref_params)
    # agent overrides win
    merged.update(agent_params)
    if (pipeline_key in _CROSS_CHECKED_PIPELINES and merged.get("aligner") == "hisat2"
            and "pseudo_aligner" not in agent_params):
        # Lab rule (param_menus/rnaseq.json, pseudo_aligner): a HISAT2 run skips the pseudo-aligner, so
        # choosing hisat2 drops the curated salmon default. Sending one with hisat2 is still refused below.
        merged["pseudo_aligner"] = None
    from .pipeline_checks import param_errors  # combinations a pipeline refuses only mid-run
    errors = _cross_param_errors(merged, pipeline_key) + param_errors(pipeline_key, merged)
    if errors:
        return {}, errors, "invalid"
    return merged, [], status
