"""Tools + dispatch for the full-agentic nf-core pipeline agent.

Anthropic-style tools driven by BedrockClient.chat_with_tools (submit tools exposed per config):
  - select_pipeline:   samples' own metadata/protocols + the question -> a pipeline verdict
  - resolve_samples:   UIDs/last-search -> compact leaf table (+ caches refs)
  - write_samplesheet: agent-built cohorts -> validated samplesheet CSV (CSV only)
  - choose_params:     samples' own metadata/protocols + the question -> parameter changes, for a
                       pipeline with a parameter menu (seqera/param_menus/)
  - configure_run:     curated params + chosen params + species references -> params.yml + launch.yml
  - submit_to_luria:   submit the built run to MIT's Luria SLURM cluster
  - submit_to_luria:   submit the built launch artifacts to the Luria SLURM cluster
  - conclude:          terminate the conversation (control tool, intercepted by the loop)
"""
from __future__ import annotations

import csv
import json
import re
from collections import Counter
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from ..config import ChatConfig

from ..helpers import (
    annotate_metadata_with_sampletypes,
    build_metadata_summary,
    enumerate_lineage_leaves,
    fetch_reporter_metadata,
    filter_summary_to_sequencing_lineage,
    uids_from_last_search,
)
from pathlib import Path

from ..schemas import SeqeraLaunchPlan
from ..seqera.catalog import NFCORE_PIPELINE_CATALOG
from ..seqera.emitter import emit_launch_artifacts, emit_luria_launch_artifacts, emit_nfcore_artifacts
from ..seqera.ena import extract_accessions_from_metadata, lookup_run_sizes, resolve_accessions
from ..seqera.input_kinds import check_rows as check_input_rows, input_kind, read_samplesheet
from ..seqera.pipeline_params import (
    agent_param_names,
    build_run_params,
    gencode_for_genome_key,
    load_pipeline_context,
    load_reference_bundles,
    process_args_for,
    resolve_bundle_for_species,
    runtime_estimate,
)
from ..seqera.schema_check import (check_params, check_reference_flags, genome_fills,
                                    missing_required, required_message)
from ..seqera.submitter import submit_launch
from ..seqera.user_params import (
    missing_user_params,
    render_elicitation,
    required_user_params,
    validate_user_params,
)
from ..seqera.pairing import TABLE, pairing_question, tool_names
from ..seqera.contrasts import (
    CONTRASTS_FILENAME,
    CONTRASTS_PARAM,
    R_NAME_RE,
    R_NAME_RULE,
    condition_problems,
    is_user_path,
    parse_contrasts,
    samplesheet_conditions,
    write_contrasts_csv,
)
from ..seqera import taxprofiler_databases as tax_db
from ..seqera.param_atlas import (
    FILL_VERDICTS,
    canonical_value,
    check_row_column_params,
    check_run_params,
    confirm_user_answer,
    data_driven_params,
    evaluate_leaf,
    render_param_elicitation,
    required_signals,
    typed_value,
)
from ..luria.submitter import submit_luria
from ..luria.run_script import (LURIA_GENOME_RESOURCES, LURIA_GENOMES, local_luria_ref_files,
                                 luria_run_genome)
from ..reports.protocols import gather_protocol_text
from ..helpers.tools.neo4j import tool_neo4j_query
from ..helpers.uid_check import expand_uid_prefixes, is_uid_prefix

import concurrent.futures

from . import param_choice, selection
from ..seqera.param_menu import has_menu, menu_params, unchosen
from .sample_digest import DigestError, build_sample_digest
from .selection_context import PayloadTooLargeError, build_selection_context
from ..seqera.nfcore_atlas import load_atlas

PIPELINE_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "select_pipeline",
        "description": (
            "Choose an nf-core pipeline from the samples' own metadata and protocols "
            "plus the user's question. Call this FIRST, BEFORE resolve_samples, whenever "
            "the user described what they want to LEARN rather than naming a pipeline. "
            "Do NOT call it when the user named a pipeline outright ('run rnaseq on these') "
            "— go straight to resolve_samples. Returns a verdict: 'chosen' (use it), "
            "'fork' (ask the user which), 'refused' (these samples cannot answer that — "
            "conclude(rejected)), or 'out_of_scope' (decide for yourself from the catalog, "
            "exactly as you would if this tool did not exist). It covers the pipelines in its "
            "atlas (RNA, DNA variants, HLA, chromatin, methylation, and amplicon and shotgun "
            "metagenomes); out_of_scope means the "
            "atlas cannot judge this request, which is normal."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["last_search", "explicit_uids", "accessions"]},
                "uids": {"type": "array", "items": {"type": "string"},
                         "description": "Required when kind='explicit_uids'."},
                "accessions": {"type": "array", "items": {"type": "string"},
                               "description": "Required when kind='accessions'."},
                "question": {"type": "string",
                             "description": ("The user's question in their own words, VERBATIM. "
                                             "Do not paraphrase, summarise, or translate it into "
                                             "pipeline terms — the wording is what is being judged.")},
            },
            "required": ["kind", "question"],
        },
    },
    {
        "name": "resolve_samples",
        "description": (
            "Resolve a sample reference into a per-leaf metadata table. Call this after "
            "select_pipeline, or directly when the user named the pipeline themselves. "
            "ref.kind is 'last_search' (the user's most recent search results), "
            "'explicit_uids' (uids you were given), or 'accessions' (raw GEO/ENA accessions "
            "for fetchngs). Returns each sequencing leaf with its uid, sample_type, assay, "
            "any accessions, and the grouping-candidate fields with their distinct values. "
            "Use the returned fields+values to map a group-by phrase to a real field. "
            "Pass the pipeline_key you intend to run so the right leaf sample types are eligible."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["last_search", "explicit_uids", "accessions"]},
                "uids": {"type": "array", "items": {"type": "string"},
                         "description": "Required when kind='explicit_uids'."},
                "accessions": {"type": "array", "items": {"type": "string"},
                               "description": "Required when kind='accessions'."},
                "pipeline_key": {"type": "string",
                                 "description": "the pipeline you intend to run; determines which leaf sample types are eligible."},
            },
            "required": ["kind"],
        },
    },
    {
        "name": "write_samplesheet",
        "description": (
            "Build the nf-core samplesheet(s) and launch artifacts from cohorts YOU assemble. "
            "Each cohort is one pipeline run. Put each sample in exactly one cohort. For a "
            "group-by, make one cohort per distinct field value; for a filter, make one cohort "
            "of the matching samples. Every row's 'sample' and (if present) 'accession' MUST "
            "come from a resolve_samples result — invented refs are rejected and returned to you "
            "to fix. Leave fastq_1/fastq_2 empty for SRR samples; local /net/bmc-* paths are "
            "filled from metadata and SRR accessions are fetched on-cluster (nf-core/fetchngs)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "pipeline_key": {"type": "string",
                                 "description": "Catalog key, e.g. 'rnaseq', 'scrnaseq', 'fetchngs'."},
                "cohorts": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string", "description": "kebab-case cohort label, unique."},
                            "rows": {
                                "type": "array",
                                "items": {"type": "object", "description": "samplesheet row; keys are column names."},
                            },
                        },
                        "required": ["label", "rows"],
                    },
                },
            },
            "required": ["pipeline_key", "cohorts"],
        },
    },
    {
        "name": "choose_params",
        "description": (
            "Choose this run's parameters from the samples' own metadata and protocols plus the "
            "user's question. Call it AFTER write_samplesheet and BEFORE configure_run whenever "
            "resolve_samples said parameter_choice='choose_params' for the pipeline. Returns the "
            "parameters it changes from the defaults, each with its reason and the evidence, and any "
            "questions the user must answer first. configure_run applies the changes itself: do not "
            "re-send them, only send what the user asks to change. When it returns questions, relay "
            "them in plain text and STOP before configure_run."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {"type": "string",
                             "description": ("The user's request in their own words, VERBATIM (what they "
                                             "want to learn or run). Do not paraphrase it.")},
            },
            "required": ["question"],
        },
    },
    {
        "name": "configure_run",
        "description": (
            "Build the Luria run config (params.yml + launch.yml) for the run. Call AFTER "
            "write_samplesheet (and after choose_params, when the pipeline uses it). Set pipeline "
            "params from the param_menu returned by resolve_samples; "
            "genome/reference defaults come from the samples' detected species. Returns the resolved "
            "params + reference_status so you can show the user and let them steer; re-call to change "
            "params. Does NOT submit. If a param is rejected, fix it and call again."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "pipeline_key": {"type": "string", "description": "Catalog key, e.g. 'rnaseq', 'scrnaseq'."},
                "params": {"type": "object",
                           "description": "param -> value (subset of the curated menu). May include 'genome' "
                                          "or explicit reference paths to steer references."},
                "revision": {"type": "string", "description": "pipeline revision override (-> launch.yml)."},
                "profile": {"type": "string", "description": "docker|singularity|conda (-> launch.yml)."},
                "pairing_confirmed": {"type": "boolean",
                                      "description": "sarek only: true after the user confirmed the "
                                                     "tumour/normal table configure_run showed them; "
                                                     "only after the user replied to the pairing "
                                                     "table (a confirmation sent in the same turn "
                                                     "as the question is ignored)."},
            },
            "required": ["pipeline_key"],
        },
    },
    {
        "name": "submit_to_tower",
        "description": (
            "Submit the most recently built launch artifacts to Seqera Tower. Only call this "
            "AFTER the user has confirmed they want to submit. If Tower is not configured this "
            "returns the samplesheet path instead of submitting."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "conclude",
        "description": (
            "End the conversation. Call this when the task is fully done: after a successful "
            "submit (outcome='submitted'), after answering a standalone question (outcome='answered'), "
            "when the request can't be done (outcome='rejected'), or on user cancel (outcome='cancelled'). "
            "Do NOT call conclude when you are pausing to ask the user something — just write your "
            "question as plain text and stop."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "outcome": {"type": "string", "enum": ["submitted", "rejected", "cancelled", "answered"]},
                "message": {"type": "string", "description": "final user-facing message."},
            },
            "required": ["outcome", "message"],
        },
    },
    {
        "name": "handoff",
        "description": (
            "Give the turn back to the main NExtSEEK assistant because the user's message "
            "is NOT about building, configuring or launching a pipeline. Call this for "
            "anything else they ask while a pipeline build happens to be open — a sample "
            "search, a lineage or study question, a report, an unrelated question. Do not "
            "answer it yourself and do not tell them you cannot search; just hand off and "
            "the right agent will take it. A built run stays built, so the user can still say "
            "submit after the side question. With nothing built yet, the build state is "
            "discarded, so in that case only hand off when they have genuinely moved on."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "one short phrase: what the user actually asked for.",
                },
            },
            "required": ["reason"],
        },
    },
]

SUBMIT_TO_LURIA_SCHEMA: dict[str, Any] = {
    "name": "submit_to_luria",
    "description": (
        "Submit the most recently built launch artifacts to MIT's Luria SLURM "
        "cluster (ssh + sbatch a generated run.sh wrapping `nextflow run`). Only "
        "call this AFTER the user has confirmed they want to submit. You may set "
        "SLURM resources when the user asks for them; otherwise defaults are used. "
        "If Luria is not configured this returns the samplesheet path instead."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "job_name": {"type": "string", "description": "optional SLURM job name."},
            "resources": {
                "type": "object",
                "description": "optional SLURM overrides; invalid values fall back to defaults.",
                "properties": {
                    "partition": {"type": "string"},
                    "time": {"type": "string", "description": "HH:MM:SS"},
                    "cpus": {"type": "integer"},
                    "mem": {"type": "string",
                            "description": "whole-job memory, e.g. 64G; default 8G per CPU"},
                },
            },
        },
        "required": [],
    },
}

_SCHEMA_BY_NAME = {t["name"]: t for t in PIPELINE_TOOL_SCHEMAS}


def build_pipeline_tool_schemas(config) -> list[dict[str, Any]]:
    """Expose only the submit tools whose backend env is complete (core + conclude always)."""
    tools = [
        _SCHEMA_BY_NAME["select_pipeline"],
        _SCHEMA_BY_NAME["resolve_samples"],
        _SCHEMA_BY_NAME["write_samplesheet"],
        _SCHEMA_BY_NAME["choose_params"],
        _SCHEMA_BY_NAME["configure_run"],
    ]
    # Tower/Seqera retired: Luria is the only exposed launch target. tool_submit_to_tower
    # and its schema stay in place (dormant) for a future re-enable.
    if getattr(config, "LURIA_ENV_COMPLETE", False):
        tools.append(SUBMIT_TO_LURIA_SCHEMA)
    tools.append(_SCHEMA_BY_NAME["conclude"])
    # Always available: an open build must never be able to trap the conversation.
    tools.append(_SCHEMA_BY_NAME["handoff"])
    return tools


def _accepted_types_for(pipeline_key: str) -> list[str]:
    return list(NFCORE_PIPELINE_CATALOG.get(pipeline_key, {}).get("accepted_leaf_sample_types") or [])


_ARCHIVE_ACCESSION_RE = re.compile(
    r"^(?:SRR|SRX|SRP|SRS|ERR|ERX|ERP|ERS|DRR|DRX|DRP|DRS|GSE|GSM|PRJ[A-Z]+)\d+$", re.I)

# Cap on how many sequencing leaves an interactive build will ingest. Beyond this,
# the per-leaf metadata table would blow the model's context window, so we ask the
# user to narrow the set instead (matches the "be specific / start from D.SEQ" flow).
MAX_RESOLVE_LEAVES = 75

# A record whose primary file is at GDC is a controlled-access BAM no run can read, and GDC holds no FASTQ for it,
# so it never becomes a row: the agent gets this to say instead of offering the run.
_GDC_HOST = "gdc.cancer.gov"
_GDC_BAM_NOTE = (
    "These samples link to controlled-access BAM files at GDC, so no run can read them and no FASTQ is held for them. "
    "Say so and do not offer a run on them. To make FASTQ from a BAM, see "
    "https://gdc.cancer.gov/content/how-can-i-access-gdc-sequencing-data-fastq-format"
)

_NARROW_ERROR = (
    "Resolved {n} sequencing samples — more than the "
    "{cap}-sample limit for an interactive build. Ask the user to "
    "narrow the set: specific D.SEQ UIDs, a tighter search, or a filter (e.g. one "
    "study, lab, or treatment). Large cohorts can't be assembled in a single pass yet."
)


def _fetch_failure(raw: dict) -> str:
    """Why a metadata fetch failed: its own error, else the HTTP status and the API's detail."""
    if raw.get("error"):
        return str(raw["error"])
    data = raw.get("data")
    detail = (data.get("detail") or data.get("_raw")) if isinstance(data, dict) else None
    status = raw.get("status_code")
    detail = str(detail)[:300] if detail else None  # a gateway's whole HTML page can come back as `_raw`
    return f"HTTP {status}" + (f": {detail}" if detail else "") if status else "unknown error"


def _flatten_lineage(uid: str, uid_index: dict) -> dict:
    """Merge metadata from root down to the leaf (leaf wins) via the parent chain."""
    chain, seen, cur = [], set(), uid
    while cur and cur in uid_index and cur not in seen:
        seen.add(cur)
        chain.append(uid_index[cur].get("metadata") or {})
        cur = uid_index[cur].get("parent_uid")
    merged: dict = {}
    for md in reversed(chain):  # root first, leaf last so the leaf overrides ancestors
        for k, v in md.items():
            if isinstance(v, (str, int, float, bool)) and v not in (None, ""):
                merged[k] = v
    return merged


def tool_resolve_samples(config: "ChatConfig", session, state: dict, tool_input: dict, pipeline_key: str) -> str:
    """Resolve a sample ref into a compact leaf table; cache ground-truth refs in state['resolved']."""
    # New samples make the last launch stale, even when this call is refused.
    _clear_launch(state)
    kind = tool_input.get("kind")

    if kind == "accessions":
        # NOTE: this path returns early without populating state["data_driven_evidence"],
        # so a row_column or run_param data-driven param (e.g. atlas-declared seq_type,
        # scrnaseq protocol, smrnaseq three_prime_adapter) would be silently skipped for
        # accession-only rows -- there is no leaf metadata here to derive it from. Tracked
        # gap, not unreachable: hlatyping, scrnaseq, and smrnaseq are all atlas pipelines
        # and are normally uid-based, but a build resolved purely via accessions would
        # bypass inference for any of them. Must be closed before relying on this path for
        # an atlas pipeline (or attaching a data-driven column to an accession-based one
        # like fetchngs).
        accs = [a.strip() for a in (tool_input.get("accessions") or []) if a and a.strip()]
        if not accs:
            return json.dumps({"ok": False, "error": "kind='accessions' requires a non-empty accessions list."})
        if not any(_ARCHIVE_ACCESSION_RE.match(a) for a in accs):
            return json.dumps({"ok": False, "error": (
                "Those look like NExtSEEK sample UIDs, not raw archive accessions. "
                "Call resolve_samples again with kind='explicit_uids' and put them in 'uids'. "
                "(kind='accessions' is only for raw SRA/ENA/GEO IDs like SRR.../ERR.../GSE... used with fetchngs.)")})
        state.setdefault("resolved", {"uids": [], "accessions": []})
        state["resolved"]["accessions"] = sorted(set(state["resolved"].get("accessions", [])) | set(accs))
        return json.dumps({"ok": True, "kind": "accessions", "accessions": accs, "leaf_count": 0, "leaves": []})

    if kind == "last_search":
        source_uids = uids_from_last_search(session, state.get("source_bundle_id"))
        if not source_uids:
            return json.dumps({"ok": False, "error": "No pinned search to use. Run a search first or pass explicit UIDs."})
    elif kind == "explicit_uids":
        source_uids = [u for u in (tool_input.get("uids") or []) if u]
        if not source_uids:
            return json.dumps({"ok": False, "error": "kind='explicit_uids' requires a non-empty uids list."})
    else:
        return json.dumps({"ok": False, "error": f"Unknown ref kind {kind!r}."})

    prefixes = [u for u in source_uids if is_uid_prefix(u)]
    if prefixes:
        # A run named by its common prefix is not a UID the metadata endpoint knows (it answers 404): expand it
        # to the samples it prefixes first, through the scoped graph read.
        found = expand_uid_prefixes(config, prefixes, run=tool_neo4j_query, cap=MAX_RESOLVE_LEAVES + 1)
        if found is None:
            return json.dumps({"ok": False, "error": (
                f"Could not look up the samples under {', '.join(prefixes)} in the graph. "
                "Pass their full UIDs instead.")})
        expanded = [u for p in found.values() for u in p]
        if len(expanded) > MAX_RESOLVE_LEAVES:
            # Checked before the empty prefixes: the read has one LIMIT, so a prefix that overflowed it can leave another empty.
            return json.dumps({"ok": False, "leaf_count": len(expanded), "error": _NARROW_ERROR.format(
                n=f"more than {MAX_RESOLVE_LEAVES}", cap=MAX_RESOLVE_LEAVES)})
        empty = [p for p in found if not found[p]]
        if empty:
            return json.dumps({"ok": False, "error": (
                f"No samples were found under the prefix {', '.join(e.upper() for e in empty)}.")})
        source_uids = [u for u in source_uids if not is_uid_prefix(u)] + expanded

    raw = fetch_reporter_metadata(config, source_uids)
    if not raw.get("ok"):
        return json.dumps({"ok": False, "error": f"Metadata fetch failed: {_fetch_failure(raw)}"})

    annotated = annotate_metadata_with_sampletypes(config, raw)
    leaves = enumerate_lineage_leaves(annotated, accepted_types=_accepted_types_for(pipeline_key))
    gdc_leaves = [leaf for leaf in leaves if _GDC_HOST in str((leaf.get("metadata") or {}).get("Link_PrimaryData") or "").lower()]
    if gdc_leaves:
        gdc_uids = {leaf["uid"] for leaf in gdc_leaves}
        leaves = [leaf for leaf in leaves if leaf["uid"] not in gdc_uids]

    if len(leaves) > MAX_RESOLVE_LEAVES:
        # Building the per-leaf table for this many leaves would overflow the model's
        # context. Stop here and ask the user to narrow rather than crash mid-build.
        return json.dumps({
            "ok": False,
            "leaf_count": len(leaves),
            "error": _NARROW_ERROR.format(n=len(leaves), cap=MAX_RESOLVE_LEAVES),
        })

    # Grouping-candidate fields + per-leaf lineage-flattened values, so the agent can both
    # pick a grouping field AND assign each leaf to a cohort by that field's value.
    uid_index: dict = {}
    grouping_fields: dict = {}
    try:
        summary = filter_summary_to_sequencing_lineage(build_metadata_summary({"__sample__": annotated}))
        uid_index = summary.get("_uid_index") or {}
        grouping_fields = {
            st: {f: fd.get("examples", []) for f, fd in (data.get("fields") or {}).items()}
            for st, data in (summary.get("by_sample_type") or {}).items()
        }
    except Exception as exc:  # advisory; never block resolution
        print(f"[DEBUG][PIPELINE_AGENT] summary build failed: {exc!r}")

    candidate_fields = {f for fields in grouping_fields.values() for f in fields}

    table: list[dict] = []
    all_uids: set[str] = set()
    all_accs: set[str] = set()
    species_votes: Counter = Counter()
    file_paths_by_acc: dict[str, dict] = {}
    wanted_signals = required_signals(pipeline_key)
    protocol_text = ""
    protocol_text_status = None
    if "__protocol_text__" in wanted_signals:
        _pt = gather_protocol_text(config, annotated, base_dir=None)
        protocol_text = _pt.get("text") or ""
        protocol_text_status = _pt.get("status")
        state["protocol_text_status"] = protocol_text_status
    for leaf in leaves:
        accs = extract_accessions_from_metadata(leaf.get("metadata") or {})
        all_uids.add(leaf["uid"])
        all_accs.update(accs)
        flat = _flatten_lineage(leaf["uid"], uid_index) if uid_index else (leaf.get("metadata") or {})
        # Stash the leaf's FULL metadata per accession (the emitter's lookup key) so the emitter
        # can find the fastq paths in whatever fields hold them (Link_PrimaryData / File_* / etc.)
        # by value, not a hardcoded field name. ENA URL stays the fallback when none is found.
        _meta = {**(flat if isinstance(flat, dict) else {}), **(leaf.get("metadata") or {})}
        if _meta:
            # Key by leaf UID so a sample with a local /net/bmc-* path but NO accession
            # still reaches the emitter (the samplesheet 'sample' column is the leaf UID),
            # and also by accession for the (dormant) ENA path.
            file_paths_by_acc[str(leaf["uid"])] = dict(_meta)
            for _a in accs:
                file_paths_by_acc[str(_a).strip()] = dict(_meta)
        # Generically detect species: any flattened value that maps to a reference
        # bundle is a species vote (no hardcoded field name).
        for val in flat.values():
            if isinstance(val, str) and resolve_bundle_for_species(val):
                species_votes[val.strip()] += 1
        leaf_fields = {f: flat[f] for f in candidate_fields if f in flat}
        leaf_signals = {f: flat[f] for f in wanted_signals if f in flat}
        if protocol_text:
            leaf_signals["__protocol_text__"] = protocol_text
        leaf_verdicts = evaluate_leaf(pipeline_key, leaf_signals) if wanted_signals else {}
        row = {
            "uid": leaf["uid"],
            "sample_type": leaf.get("sample_type", ""),
            "assay": leaf.get("assay", ""),
            "source_uid": leaf.get("source_uid", ""),
            "accessions": accs,
            "fields": leaf_fields,
        }
        if wanted_signals:
            row["signals"] = {k: v for k, v in leaf_signals.items() if k != "__protocol_text__"}
            row["data_driven_params"] = leaf_verdicts
            state.setdefault("data_driven_evidence", {})[str(leaf["uid"])] = leaf_verdicts
        table.append(row)

    seen_sources = {leaf.get("source_uid") for leaf in leaves}
    orphans = [u for u in source_uids if u not in seen_sources]
    accepted_types = _accepted_types_for(pipeline_key)
    # A zero-leaf resolution is almost always a type mismatch, and the agent cannot
    # see which types this pipeline filters on. Say so, or it retries the same UIDs.
    no_leaf_hint = ""
    if not table and gdc_leaves:
        no_leaf_hint = _GDC_BAM_NOTE
    elif not table:
        no_leaf_hint = (
            f"No {'/'.join(accepted_types) or 'matching'} samples were found under those UIDs. "
            f"{pipeline_key} builds its rows from {'/'.join(accepted_types) or 'archive accessions'}. "
            "If the user named samples of a different type, the ones you need may be their "
            "children (or parents) in the lineage — resolve those instead of retrying these."
        )

    prev = state.get("resolved") or {"uids": [], "accessions": []}
    state["resolved"] = {
        "uids": sorted(set(prev.get("uids") or []) | all_uids),
        "accessions": sorted(set(prev.get("accessions") or []) | all_accs),
    }
    # Merge curated fastq paths across resolve_samples calls; the emitter reads this in write_samplesheet.
    state["accession_file_paths"] = {**(state.get("accession_file_paths") or {}), **file_paths_by_acc}
    detected_species = species_votes.most_common(1)[0][0] if species_votes else None
    bundle_key = resolve_bundle_for_species(detected_species)
    # Write unconditionally so this resolution's detection (incl. None) replaces any
    # stale value cached by an earlier resolve_samples call in the same session —
    # configure_run reads state["bundle_key"] and must see the latest, not a leftover.
    state["detected_species"] = detected_species
    state["bundle_key"] = bundle_key
    ctx = load_pipeline_context(pipeline_key)
    ddp = data_driven_params(pipeline_key)
    return json.dumps({
        "ok": True,
        "kind": kind,
        "leaf_count": len(table),
        "leaves": table,
        "accepted_leaf_sample_types": accepted_types,
        "grouping_fields": grouping_fields,
        "source_uids_with_no_leaves": orphans,
        **({"no_leaf_hint": no_leaf_hint} if no_leaf_hint else {}),
        **({"excluded_gdc_bams": {
            "count": len(gdc_leaves),
            "example_uids": [leaf["uid"] for leaf in gdc_leaves[:5]],
            "note": _GDC_BAM_NOTE,
        }} if gdc_leaves else {}),
        "detected_species": detected_species,
        "bundle_key": bundle_key,
        **({"parameter_choice": "choose_params",
            "parameter_choice_note": ("This pipeline's parameters are chosen by choose_params, from the "
                                      "samples' metadata and protocols, after write_samplesheet. param_menu "
                                      "lists only Nessie's curated settings; leave them to choose_params "
                                      "unless the user asks for a value.")}
           if has_menu(pipeline_key) else {}),
        "param_menu": ctx.get("params", {}),
        "reference_resources": ctx.get("reference_resources", []),
        **({"data_driven_params": ddp} if ddp else {}),
        **({"protocol_text_status": protocol_text_status} if protocol_text_status is not None else {}),
    })


_REF_KEYS = ("sample", "Sample")
_ACC_KEYS = ("accession", "Accession", "ena_accession")


def _slugify_label(label: str, fallback: str) -> str:
    """Make an agent-supplied cohort label safe to use as a path component."""
    slug = re.sub(r"[^a-z0-9]+", "-", (label or "").strip().lower()).strip("-")
    return slug or fallback


def _validate_rows_against_resolved(cohorts: list, resolved: dict) -> list[str]:
    """Reject any row whose sample/accession the agent did not get from resolve_samples.

    A row is acceptable if its sample id is a resolved uid OR it carries a resolved
    accession. Separately, any accession present must itself be resolved. When the
    resolved set for a dimension is empty (e.g. a pure-accession fetchngs flow with no
    uids), that dimension is not enforced.
    """
    ok_uids = set(resolved.get("uids") or [])
    ok_accs = set(resolved.get("accessions") or [])
    errors: list[str] = []
    for cohort in cohorts:
        label = cohort.get("label", "?")
        for i, row in enumerate(cohort.get("rows") or []):
            sample = next((row[k] for k in _REF_KEYS if row.get(k)), None)
            acc = next((row[k] for k in _ACC_KEYS if row.get(k)), None)
            if not sample and not acc:
                errors.append(f"cohort {label!r} row {i}: row has no sample or accession.")
                continue
            sample_ok = (not sample) or (not ok_uids) or (sample in ok_uids) or (acc in ok_accs)
            acc_ok = (not acc) or (not ok_accs) or (acc in ok_accs)
            if not sample_ok:
                errors.append(f"cohort {label!r} row {i}: sample {sample!r} not in resolved samples.")
            if not acc_ok:
                errors.append(f"cohort {label!r} row {i}: accession {acc!r} not in resolved metadata.")
    return errors


def tool_write_samplesheet(config: "ChatConfig", state: dict, tool_input: dict, log_dir: str) -> str:
    """Validate agent-built cohorts against resolved refs, then emit samplesheet(s) + launch.yml."""
    # A (re)built samplesheet invalidates any prior configure_run output, refused or not, so the
    # agent must call configure_run again before submit — never submit a stale params/launch.
    _clear_launch(state)
    pipeline_key = tool_input.get("pipeline_key") or ""
    cohorts = tool_input.get("cohorts") or []
    if pipeline_key not in NFCORE_PIPELINE_CATALOG:
        return json.dumps({"ok": False, "errors": [f"Unknown pipeline {pipeline_key!r}."]})
    if not cohorts:
        return json.dumps({"ok": False, "errors": ["No cohorts provided."]})

    resolved = state.get("resolved") or {"uids": [], "accessions": []}
    errors = _validate_rows_against_resolved(cohorts, resolved)
    if errors:
        return json.dumps({"ok": False, "errors": errors})

    tower_env = dict(getattr(config, "TOWER_ENV", {}) or {})
    grouped = len(cohorts) > 1

    # ONE samplesheet for the whole build. When the agent split the samples into
    # >1 cohort, the cohort label rides along as a 'cohort' metadata COLUMN rather
    # than as separate per-cohort files/runs. nf-core ignores the extra column;
    # downstream differential/contrast steps use it to define the groups.
    merged_rows: list[dict] = []
    cohort_summaries: list[dict] = []
    for idx, cohort in enumerate(cohorts):
        label = cohort.get("label") or f"{pipeline_key}-{idx}"
        rows = cohort.get("rows") or []
        for row in rows:
            r = dict(row)
            if grouped:
                r["cohort"] = label
            merged_rows.append(r)
        cohort_summaries.append({"label": label, "row_count": len(rows)})

    # Fail-closed data-driven param check (e.g. hlatyping seq_type). A conflict or
    # absent verdict must stop the build and ask; a decisive verdict the row
    # disagrees with is returned as a fixable error. No-op when the pipeline has
    # no atlas entry (check returns empty).
    # After the user answers an ask, the agent carries the answer in the rows: it is
    # taken only under _take_user_answers' guard, then recorded as user_confirmed.
    ddp = check_row_column_params(pipeline_key, merged_rows, state.get("data_driven_evidence") or {})
    rejected: dict[str, str] = {}
    if ddp["ask_uids"]:
        # A blank cell is no answer; a run param's "" can be one, so only rows skip it.
        row_values = {name: {uid: r.get(name) for r in merged_rows for uid in uids
                             if str(r.get("sample") or r.get("Sample") or "") == uid
                             and r.get(name) not in (None, "")}
                      for name, uids in ddp["ask_by_param"].items()}
        rejected = _take_user_answers(state, ddp, row_values)
        ddp = check_row_column_params(pipeline_key, merged_rows, state.get("data_driven_evidence") or {})
    if ddp["ask_uids"]:
        return _param_ask(state, ddp, rejected,
                          "Relay `ask_the_user` to the user in plain text and STOP. Do not conclude.")
    if ddp["corrections"]:
        errors = [f"row {uid}: {param} should be {val!r} from the sample's metadata — fix the row"
                  for uid, param, val in ddp["corrections"]]
        return json.dumps({"ok": False, "errors": errors})

    # fastquorum needs every row's fgbio read structure: it places the UMI, nothing in
    # NExtSEEK's metadata records it, and a wrong one groups reads into the wrong molecules
    # without an error. Fail closed so the agent asks instead of guessing.
    if pipeline_key == "fastquorum":
        rs_errors = _fastquorum_read_structure_errors(merged_rows)
        if rs_errors:
            return json.dumps({"ok": False, "errors": rs_errors})
    pre_errors = {"variantbenchmarking": lambda rows: _variantbenchmarking_sheet_errors(rows),
                  "rnadnavar": lambda rows: _rnadnavar_status_errors(rows)}.get(pipeline_key)
    if pre_errors and (found := pre_errors(merged_rows)):
        return json.dumps({"ok": False, "errors": found})

    # rnasplice needs a non-blank 'condition' per row (it defines the comparison).
    # Nothing derives it yet, so fail closed early rather than emit a samplesheet
    # nf-schema rejects late. (Deriving condition from the cohort grouping is a follow-up.)
    if pipeline_key == "rnasplice":
        missing_cond = [r.get("sample") or r.get("Sample") or "?"
                        for r in merged_rows
                        if not str(r.get("condition") or "").strip()]
        if missing_cond:
            return json.dumps({"ok": False, "errors": [
                "rnasplice needs a non-blank 'condition' on every row (it defines the two "
                f"groups to compare); missing on: {', '.join(map(str, missing_cond))}. "
                "Set a condition per sample, or group the cohort so each sample gets one."]})
        # 2.0.0's contrastsheet takes only R names as treatment and control, and both must be
        # conditions here, so a condition that is not one could never be compared.
        bad_cond = list(dict.fromkeys(str(r.get("condition")).strip() for r in merged_rows
                                      if not R_NAME_RE.match(str(r.get("condition")).strip())))
        if bad_cond:
            return json.dumps({"ok": False, "errors": [
                f"rnasplice conditions must each be {R_NAME_RULE} (its contrasts file compares "
                f"conditions by name); not one: {', '.join(bad_cond)}. Rename them, for example "
                "0h -> h0 or wild-type -> wild_type."]})

    # A single-file input kind (one combined FASTA) takes exactly one sample.
    kind_errors = check_input_rows(pipeline_key, merged_rows)
    if kind_errors:
        return json.dumps({"ok": False, "errors": kind_errors})

    # Cells the pipeline itself refuses only mid-run (eager's TSV cells, raredisease's pedigree).
    from chat_nextseek.seqera.pipeline_checks import row_errors
    sheet_errors = row_errors(pipeline_key, merged_rows, state.get("data_driven_evidence") or {})
    if sheet_errors:
        return json.dumps({"ok": False, "errors": sheet_errors})

    # ENA route retired: Luria resolves fastqs from a local /net/bmc-* path (filled here)
    # or fetches SRR accessions on-cluster (run.sh fetchngs pre-stage). No ENA URL synthesis.
    # resolve_accessions is left imported but unused for a future ENA re-enable.
    resolutions: list = []

    slug = _slugify_label(cohorts[0].get("label", "") if not grouped else pipeline_key, pipeline_key)
    base = Path(log_dir or getattr(config, "LOG_DIR", ".")) / f"nfcore_{slug}"
    base.mkdir(parents=True, exist_ok=True)

    result = emit_nfcore_artifacts(
        base,
        pipeline=pipeline_key,
        samplesheet_rows=merged_rows,
        resolutions=resolutions,
        accession_metadata=state.get("accession_file_paths") or {},
        launch_plan=None,  # configure_run now owns params.yml + launch.yml
        tower_env=tower_env,
        selector_rationale="full-agentic pipeline_agent build",
        samplesheet_relative_dir=".",
        write_launch_yml=True,
    )

    missing_files = list(getattr(result, "missing_input_files", None) or [])
    if missing_files:
        # A FASTA or matrix has no archive fallback: a row without its file cannot run.
        kind = input_kind(pipeline_key)
        return json.dumps({"ok": False, "errors": [
            f"row {uid!r}: its metadata holds no path to a {kind.summary} file "
            f"({', '.join(NFCORE_PIPELINE_CATALOG[pipeline_key].get('input_extensions') or kind.extensions)}). "
            "Leave it out, or ask the user where that sample's file is on the cluster."
            for uid in missing_files]})

    state.setdefault("artifacts", {})
    state["artifacts"]["cohorts"] = [result.saved_files]
    state["artifacts"]["samplesheet"] = result.saved_files.get("samplesheet")
    state["artifacts"]["base_dir"] = str(base)
    state["artifacts"]["excluded_accessions"] = list(getattr(result, "excluded_accessions", []) or [])
    _note_user_confirmed(state, base)
    # A (re)built samplesheet invalidates any prior configure_run output, so the agent
    # must call configure_run again before submit — never submit a stale params/launch.
    state["artifacts"].pop("params", None)
    state["artifacts"].pop("launch", None)
    state["artifacts"].pop("contrasts", None)
    state["artifacts"].pop("databases", None)
    state.pop("launch_plan", None)
    # A rebuilt sheet is asked about afresh: the old pairing confirmation was for the old rows.
    state.pop("pairing_asked_at_user_msgs", None)
    state.pop("pairing_confirmed_for", None)
    # The parameters were chosen for the old rows too.
    state.pop("param_choice", None)

    return json.dumps({
        "ok": True,
        "pipeline_key": pipeline_key,
        **({"next": "choose_params"} if has_menu(pipeline_key) else {}),
        "samplesheet": result.saved_files.get("samplesheet"),
        "total_rows": result.samplesheet_row_count,
        "grouped_by_cohort": grouped,
        "cohorts": cohort_summaries,
        "excluded_accessions": list(getattr(result, "excluded_accessions", []) or []),
        **({"user_confirmed": confirmed_rows} if (confirmed_rows := _user_confirmed(
            state, pipeline_key, "row_column", merged_rows)) else {}),
    })


#: sarek tools whose reference files (ascat's allele/loci/GC files, controlfreec's mappability
#: files) are not staged on Luria.
_SAREK_UNSTAGED_TOOLS = frozenset({"ascat", "controlfreec"})

#: nf-core/funcscan 4.0.0's screen switches (nextflow_schema.json "screening_type_activation").
_FUNCSCAN_SCREENS = ("run_amp_screening", "run_arg_screening", "run_bgc_screening",
                     "run_cazyme_screening")


def tool_configure_run(config: "ChatConfig", state: dict, tool_input: dict, log_dir: str) -> str:
    """Assemble params.yml + launch.yml from curated params + species references + user steering."""
    # Forget the last launch first: every refusal below returns before a new one is written, and
    # a stale launch would otherwise stay submittable on the user's next reply.
    _clear_launch(state)
    pipeline_key = tool_input.get("pipeline_key") or state.get("pipeline_key") or ""
    if pipeline_key not in NFCORE_PIPELINE_CATALOG:
        return json.dumps({"ok": False, "error": f"Unknown pipeline {pipeline_key!r}."})
    artifacts = state.get("artifacts") or {}
    samplesheet = artifacts.get("samplesheet")
    if not samplesheet:
        return json.dumps({"ok": False, "error": "Build the samplesheet first with write_samplesheet."})

    # A genome override in params can re-select the bundle; else use the detected-species bundle.
    agent_params = dict(tool_input.get("params") or {})

    # Params only the user can supply (a CRISPR guide, a Hi-C digestion protocol, a
    # miRTrace species). Enforced here rather than in the prompt: an instruction can
    # be forgotten mid-conversation, this cannot. Fail-closed because a wrong value
    # of this kind does not error — it silently produces a wrong result.
    bad = validate_user_params(pipeline_key, agent_params)
    if bad:
        return json.dumps({"ok": False, "invalid_user_params": bad,
                           "message": "Ask the user to correct these; do not guess."})
    # taxprofiler's databases: the curated list (databases staged on Luria and named in
    # reference_bundles.json) stands in for the user's answer when they gave none.
    declares_databases = any(s["name"] == tax_db.DATABASES_PARAM
                             for s in required_user_params(pipeline_key))
    if declares_databases and agent_params.get(tax_db.DATABASES_PARAM) in (None, ""):
        curated_dbs = tax_db.curated_databases()
        if curated_dbs:
            agent_params[tax_db.DATABASES_PARAM] = curated_dbs
    missing = missing_user_params(pipeline_key, agent_params)
    if missing:
        ask = render_elicitation(missing)
        conditions = samplesheet_conditions(samplesheet)
        if conditions and any(s["name"] == CONTRASTS_PARAM for s in missing):
            ask += f"\n\nThe conditions in the samplesheet are: {', '.join(conditions)}."
        return json.dumps({"ok": False,
                           "needs_user_input": [s["name"] for s in missing],
                           "ask_the_user": ask,
                           "message": ("Relay `ask_the_user` to the user in plain text and STOP. "
                                       "Do not call conclude, and do not invent values.")})

    # A pipeline with a parameter menu runs with the parameters choose_params chose from the
    # cohort's evidence, unless the agent sent a value of its own (the user steering).
    chosen_params, overridden_params, refusal = _apply_param_choice(state, pipeline_key, samplesheet, agent_params)
    if refusal:
        return refusal

    # The comparison the user stated becomes a contrasts CSV in the run folder, which
    # submit_to_luria stages beside the samplesheet; an absolute path is the user's
    # own file on Luria and is passed through.
    contrasts_rows = None
    # A launch written beside an earlier contrasts file names that file, so dropping
    # the file drops that launch too: whatever this call does next, it may not leave a
    # submittable launch whose contrasts file is no longer staged (PR 135 SF-10).
    if state.setdefault("artifacts", {}).pop("contrasts", None):
        state["artifacts"].pop("params", None)
        state["artifacts"].pop("launch", None)
    contrasts_value = agent_params.get(CONTRASTS_PARAM)
    declares_contrasts = any(s["name"] == CONTRASTS_PARAM for s in required_user_params(pipeline_key))
    if declares_contrasts and contrasts_value is not None and not is_user_path(contrasts_value):
        contrasts_rows, bad = parse_contrasts(contrasts_value)
        if not bad:
            bad = condition_problems(contrasts_rows, samplesheet_conditions(samplesheet))
        if bad:
            # The user's comparison was refused, so no earlier launch stands for it.
            state["artifacts"].pop("params", None)
            state["artifacts"].pop("launch", None)
            return json.dumps({"ok": False, "invalid_user_params": bad,
                               "message": "Ask the user to correct these; do not guess."})
        base_dir = artifacts.get("base_dir") or str(Path(samplesheet).parent)
        state["artifacts"]["contrasts"] = str(write_contrasts_csv(contrasts_rows, base_dir))
        agent_params[CONTRASTS_PARAM] = CONTRASTS_FILENAME
        # The file on disk changed under any earlier launch, so that launch is stale
        # until this call succeeds and writes a new one.
        state["artifacts"].pop("params", None)
        state["artifacts"].pop("launch", None)

    # taxprofiler's --databases sheet, written into the run folder like the contrasts CSV
    # (seqera/taxprofiler_databases.py); the classifiers that run follow from it.
    databases_rows = None
    if state["artifacts"].pop("databases", None):
        state["artifacts"].pop("params", None)
        state["artifacts"].pop("launch", None)
    if declares_databases and agent_params.get(tax_db.DATABASES_PARAM) not in (None, ""):
        db_value = agent_params[tax_db.DATABASES_PARAM]
        if tax_db.is_user_path(db_value):
            flags, bad = tax_db.classifier_flags(None, agent_params)
        else:
            databases_rows, bad = tax_db.parse_databases(db_value)
            flags, more = tax_db.classifier_flags(databases_rows, agent_params) if not bad else ({}, [])
            bad = bad + more
        if bad:
            return json.dumps({"ok": False, "invalid_user_params": bad,
                               "message": "Ask the user to correct these; do not guess."})
        if databases_rows is not None:
            base_dir = artifacts.get("base_dir") or str(Path(samplesheet).parent)
            state["artifacts"]["databases"] = str(tax_db.write_databases_csv(databases_rows, base_dir))
            agent_params[tax_db.DATABASES_PARAM] = tax_db.DATABASES_FILENAME
        for flag, value in flags.items():
            agent_params.setdefault(flag, value)
        # A sample that can arrive as several runs is merged into one profile.
        if tax_db.needs_run_merging(_samplesheet_rows(state)):
            agent_params.setdefault("perform_runmerging", True)

    # Data-driven run_param inference: fill each param whose leaves UNANIMOUSLY derived a
    # value (FILL_VERDICTS: decisive, or the spec's safe default) the agent didn't set, so the
    # inferred value (e.g. scrnaseq protocol, smrnaseq three_prime_adapter) is actually written
    # to params.yml rather than lost to the curated menu default. conflict/absent are left to
    # check_run_params to ask about; an agent-supplied value that disagrees is left for
    # check_run_params to correct (setdefault does not overwrite it), which it does only when
    # some leaf's metadata decided the value, never for a default alone.
    _evidence = state.get("data_driven_evidence") or {}
    for _name, _spec in data_driven_params(pipeline_key).items():
        if _spec.get("target") != "run_param":
            continue
        _vals = {canonical_value(_spec, (pv.get(_name) or {}).get("value"))
                 for pv in _evidence.values()
                 if (pv.get(_name) or {}).get("verdict") in FILL_VERDICTS}
        _vals.discard(None)
        if len(_vals) == 1:
            # Written as its value_type (a boolean or integer spec's "true"/"150" would fail
            # nf-schema as a string).
            agent_params.setdefault(_name, typed_value(_spec, next(iter(_vals))))

    # Run-scope data-driven params (scrnaseq protocol). The user's answer to an ask
    # arrives as the value the model sends in params; one this tool filled in itself
    # above is never an answer.
    ddp = check_run_params(pipeline_key, agent_params, state.get("data_driven_evidence") or {})
    rejected: dict[str, str] = {}
    if ddp["ask_uids"]:
        sent = tool_input.get("params") or {}
        rejected = _take_user_answers(state, ddp, {
            name: {uid: sent[name] for uid in uids}
            for name, uids in ddp["ask_by_param"].items() if name in sent})
        ddp = check_run_params(pipeline_key, agent_params, state.get("data_driven_evidence") or {})
    if ddp["ask_uids"]:
        return _param_ask(state, ddp, rejected, "Relay `ask_the_user` to the user in plain text and STOP.")
    if ddp["corrections"]:
        return json.dumps({"ok": False, "errors": [
            f"{param} should be {val!r} from the cohort's metadata" for _, param, val in ddp["corrections"]]})

    override = agent_params.get("genome")
    bundle_key = state.get("bundle_key")
    if override:
        known_bundles = load_reference_bundles().get("bundles") or {}
        if override in known_bundles:
            bundle_key = override
            agent_params.pop("genome", None)
        elif resolve_bundle_for_species(override):
            bundle_key = resolve_bundle_for_species(override)
            agent_params.pop("genome", None)
        # else: a raw iGenomes key (e.g. "GRCh38") the agent wants verbatim -> leave in agent_params
    # Persist the (possibly steered) bundle so a follow-up configure_run that doesn't
    # re-supply genome keeps the user's chosen reference instead of reverting to the
    # auto-detected one.
    state["bundle_key"] = bundle_key

    merged, errors, reference_status = build_run_params(pipeline_key, agent_params, bundle_key)
    if errors:
        return json.dumps({"ok": False, "errors": errors})

    # sarek runs only on a genome whose GATK resources (dbSNP, known indels, gnomAD, PoN,
    # calling regions) are staged on Luria: LURIA_GENOME_RESOURCES holds the GRCh38 bundle only.
    if pipeline_key == "sarek":
        sarek_genome = luria_run_genome(pipeline_key, merged["genome"]) if merged.get("genome") else None
        if sarek_genome not in LURIA_GENOME_RESOURCES:
            return json.dumps({"ok": False, "error": (
                "sarek on Luria needs the GATK GRCh38 bundle; this cohort's genome "
                f"{sarek_genome or '(none resolved)'} has no staged DNA resources — "
                "human samples only for now.")})
        # The menu marks these unavailable, but a model can still send them: refuse here.
        unstaged = sorted(tool_names(merged.get("tools")) & _SAREK_UNSTAGED_TOOLS)
        if unstaged:
            return json.dumps({"ok": False, "error": (
                f"sarek's {', '.join(unstaged)} cannot run here: the allele, loci, GC and "
                "mappability files they need are not staged on Luria. Remove them from tools.")})
        if merged.get("save_output_as_bam") is True or \
                str(merged.get("save_output_as_bam")).strip().lower() == "true":
            return json.dumps({"ok": False, "error": (
                "sarek's save_output_as_bam stays off: reingest registers sarek's alignments as "
                "CRAMs only, until the reingest map has a BAM rule. Leave it unset.")})

    if pipeline_key == "rnaseq":
        umi_errors = _rnaseq_paired_umi_errors(merged.get("with_umi"), _samplesheet_rows(state))
        if umi_errors:
            return json.dumps({"ok": False, "errors": umi_errors})
    if pipeline_key == "atacseq":
        control_errors = _atacseq_control_errors(merged.get("with_control"), _samplesheet_rows(state))
        if control_errors:
            return json.dumps({"ok": False, "errors": control_errors})
    if pipeline_key == "cutandrun":
        sheet_errors = _cutandrun_sheet_errors(merged.get("use_control"), _samplesheet_rows(state))
        if sheet_errors:
            return json.dumps({"ok": False, "errors": sheet_errors})
    if pipeline_key == "nanoseq":
        written = _samplesheet_rows(state)
        genome = merged.get("genome")
        if any(not str(r.get("fasta") or "").strip() for r in written):
            if not genome:
                return _ask_for_genome(pipeline_key, ["fasta"], reference_status, bundle_key)
            if not local_luria_ref_files(genome, pipeline=pipeline_key):
                return json.dumps({"ok": False, "errors": [
                    f"nanoseq takes its reference per samplesheet row, and genome {genome!r} has no "
                    f"files staged on Luria (staged: {', '.join(LURIA_GENOMES)}). Ask the user for a "
                    "staged genome, or rebuild the samplesheet with a FASTA path on Luria in each "
                    "row's fasta column."]})
        sheet_errors = _nanoseq_run_errors(merged, written)
        if sheet_errors:
            return json.dumps({"ok": False, "errors": sheet_errors})
    if pipeline_key == "fastquorum":
        sheet_errors = _fastquorum_read_structure_errors(_samplesheet_rows(state), count_fastqs=True)
        if sheet_errors:
            return json.dumps({"ok": False, "errors": sheet_errors})
    if pipeline_key in ("variantbenchmarking", "oncoanalyser", "createpanelrefs", "rnadnavar"):
        written = _samplesheet_rows(state)
        sheet_errors = {
            "variantbenchmarking": lambda: _variantbenchmarking_sheet_errors(written, check_paths=True),
            "oncoanalyser": lambda: _oncoanalyser_sheet_errors(written) + _oncoanalyser_reference_errors(),
            "createpanelrefs": lambda: _createpanelrefs_run_errors(merged, written),
            "rnadnavar": lambda: _rnadnavar_status_errors(written) + _rnadnavar_file_errors(written),
        }[pipeline_key]()
        if sheet_errors:
            return json.dumps({"ok": False, "errors": list(dict.fromkeys(sheet_errors))})
    if pipeline_key == "taxprofiler":
        host_errors = tax_db.host_removal_problems(merged)
        if host_errors:
            return json.dumps({"ok": False, "errors": host_errors})
    # funcscan screens only what its run_*_screening flags name (all off upstream), so a run
    # with none set would screen nothing: the screens come from the question.
    if pipeline_key == "funcscan" and not any(
            merged.get(f) is True or str(merged.get(f)).strip().lower() == "true"
            for f in _FUNCSCAN_SCREENS):
        return json.dumps({"ok": False, "errors": [
            "funcscan screens nothing unless the question names a screen: set one or more of "
            f"{', '.join(_FUNCSCAN_SCREENS)} (antimicrobial peptides, resistance genes, "
            "biosynthetic gene clusters, CAZymes), or ask the user which they want."]})

    if pipeline_key == "scdownstream":
        refusal = _scdownstream_refusal(merged, agent_params, bundle_key, _samplesheet_rows(state))
        if refusal:
            return json.dumps(refusal)

    # sarek: tumour-pair tools only with a tumour and a matched normal per patient, and a
    # status the metadata did not decide is confirmed by the user first (seqera.pairing).
    # The tools are the run's own (curated defaults included), not only what the model sent.
    # The confirmation is enforced here, not trusted from the model: it counts only when
    # the user has sent a message since the question was asked, and then holds for this
    # samplesheet (so changing e.g. the aligner does not ask again).
    if pipeline_key == "sarek":
        asked_at = state.get("pairing_asked_at_user_msgs")
        replied = (tool_input.get("pairing_confirmed") is True and asked_at is not None
                   and _user_msg_count(state) > asked_at)
        confirmed = replied or state.get("pairing_confirmed_for") == samplesheet
        kind, question = pairing_question(
            merged.get("tools"), _samplesheet_rows(state),
            state.get("data_driven_evidence") or {}, confirmed=confirmed)
        if not question and replied:
            state["pairing_confirmed_for"] = samplesheet
        if question:
            # Only the confirmation table is answered with "yes"; a refusal (unpaired patient,
            # no samples) asks the user to change the run, so it must not start the clock on
            # a confirmation the user has not been shown a table for.
            if kind == TABLE:
                state["pairing_asked_at_user_msgs"] = _user_msg_count(state)
            return json.dumps({
                "ok": False, "needs_user_input": ["status"], "ask_the_user": question,
                "message": ("Relay `ask_the_user` to the user in plain text and STOP. Call "
                            "configure_run again with pairing_confirmed=true only after they "
                            "confirm the table, or rebuild the samplesheet with their corrections."),
            })

    # Cross-check the assembled params against the pipeline's OWN pinned schema.
    # The curated menu above is hand-maintained; four of the six defects found on
    # 2026-08-05 were curation errors at this step, and nf-schema rejects or warns on
    # an unrecognised param, depending on the pipeline's validation settings — so drift
    # surfaces on the cluster rather than here unless we look. Same revision the emitter
    # will use (emitter.py:669/741), or the check would validate a version nobody runs.
    #
    # Split by WHO supplied the param, because only one of the two is fixable by
    # the agent. A param it can correct and re-send is a hard error. Everything
    # else it either never asked for or has no way to change, so it becomes a
    # warning instead — hard-failing on it would spin the agent to MAX_ITER.
    #
    # "In agent_params" is NOT the same as "the model sent it": :675 setdefaults
    # data-driven run_params into agent_params before this point, and :697/700
    # pop a resolved `genome` override back OUT of agent_params after injecting
    # the matching bundle default into `merged`. So the split is the
    # intersection of "in agent_params" and "in what the model actually sent"
    # (`tool_input["params"]`, never mutated above):
    #   - a setdefault-filled run_param: in agent_params, not sent -> curated/warns.
    #     (the agent cannot drop it either way: re-sending a different value is
    #     rejected by check_run_params as a correction, and re-sending the
    #     derived value changes nothing — hard-failing here would alternate
    #     between those two errors forever.)
    #   - a popped, resolved `genome`: sent, no longer in agent_params -> curated/warns
    #     (the bundle default came from the curated reference file, not the agent).
    #   - an ordinary agent param: both -> supplied/hard error.
    #   - an unresolvable `genome` override: stays in agent_params AND was sent
    #     -> supplied/hard error, correctly, since the agent chose that literal value.
    revision = (tool_input.get("revision")
                or (NFCORE_PIPELINE_CATALOG.get(pipeline_key) or {}).get("default_revision"))
    # choose_params' changes count as sent: the agent can correct one by sending another value.
    sent_by_model = set(tool_input.get("params") or {}) | set(chosen_params)
    supplied = {k: v for k, v in merged.items() if k in agent_params and k in sent_by_model}
    curated = {k: v for k, v in merged.items() if k not in supplied}

    schema_errors, schema_skip = check_params(pipeline_key, revision, supplied, source="supplied",
                                              required=False)
    # A schema-required param is checked on the whole run, after the bundle's genome and the
    # agent's params are merged (the launcher's input/outdir and a genome's reference files
    # count as set). One the agent can send is a hard error, so it sends the genome chipseq's
    # fasta needs rather than leaving the Luria submitter to default it to GRCh38 unseen; one
    # it cannot (one on no menu) warns, for the same MAX_ITER reason as a drifted curated
    # default.
    # A param only a genome fills is asked of the user: no genome resolved for this cohort, and
    # telling the agent to send one loops when the cohort's bundle has none (a PDX cohort's
    # hg38_mm39 reselects itself).
    required_warnings: list[str] = []
    if not schema_errors and not schema_skip:
        unset, _ = missing_required(pipeline_key, revision, merged)
        by_genome = [n for n in unset if n in genome_fills(pipeline_key, revision)]
        if by_genome:
            return _ask_for_genome(pipeline_key, by_genome, reference_status, bundle_key)
        # A required file path only the user can give (an ask_only menu entry with no schema
        # default): ask for it, since a run built without it fails on the cluster. One whose
        # default is a remote copy (rnafusion 4.2.0's genomes_base on S3) is a must_choose
        # instead, asked in _apply_param_choice.
        user_paths = [n for n in unset if (menu_params(pipeline_key).get(n) or {}).get("ask_only")]
        if user_paths:
            return json.dumps({
                "ok": False,
                "needs_user_input": user_paths,
                "ask_the_user": "\n".join(
                    f"- {n}: {menu_params(pipeline_key)[n]['does']} Where is it on Luria?" for n in user_paths),
                "message": ("Relay `ask_the_user` in plain words and STOP. Pass the path the user gives in "
                            "configure_run's params; never invent one."),
            })
        sendable = agent_param_names(pipeline_key)
        schema_errors = [required_message(pipeline_key, revision, n) for n in unset if n in sendable]
        required_warnings = [required_message(pipeline_key, revision, n) for n in unset
                             if n not in sendable]
    if schema_errors:
        return json.dumps({"ok": False, "errors": schema_errors})
    if schema_skip:
        schema_check = {"status": "skipped", "reason": schema_skip}
    else:
        schema_check = {"status": "ok"}
        # The schema is cached by (pipeline, revision) after the call above, so
        # this second call costs a dict lookup, not a fetch.
        curated_warnings, _ = check_params(pipeline_key, revision, curated, required=False)
        if curated_warnings:
            schema_check["curated_warnings"] = curated_warnings
        if required_warnings:
            schema_check["required_warnings"] = required_warnings
        reference_warnings = check_reference_flags(pipeline_key, revision)
        if reference_warnings:
            schema_check["reference_warnings"] = reference_warnings

    base = artifacts.get("base_dir") or str(Path(log_dir or getattr(config, "LOG_DIR", ".")))
    plan = SeqeraLaunchPlan(
        run_name=(Path(base).name or pipeline_key),
        params=merged,
        pipeline_revision=tool_input.get("revision"),
        profile=tool_input.get("profile"),
    )
    result = emit_luria_launch_artifacts(
        base, pipeline=pipeline_key, samplesheet_path=samplesheet,
        launch_plan=plan.model_dump())

    state.setdefault("artifacts", {})
    state["artifacts"]["params"] = result.saved_files.get("params")
    state["artifacts"]["launch"] = result.saved_files.get("launch")
    state["launch_plan"] = plan.model_dump()
    state["pipeline_key"] = pipeline_key
    state["launch_built_at_user_msgs"] = _user_msg_count(state)
    # A new launch: it may be submitted, and conclude may close the build again.
    state["artifacts"].pop("luria_runs", None)
    state.pop("submit_failed", None)
    _note_user_confirmed(state, base)

    # The files the run is given: a pipeline may run on its own key for the species-resolved
    # genome (sarek: GRCh38 -> GATK.GRCh38), and the confirmation quotes these.
    run_genome = merged.get("genome")
    if run_genome:
        run_genome = luria_run_genome(pipeline_key, run_genome)
    ref_files = (local_luria_ref_files(run_genome, pipeline=pipeline_key)
                 if reference_status == "local_luria" else None)
    n_samples, fetch_accessions = _samplesheet_counts(samplesheet, pipeline_key)
    # ENA's FASTQ sizes for the runs the fetchngs pre-stage will download: the estimate names
    # the download's size and, for a large run, leaves it out of the range and says why.
    fetch_sizes = lookup_run_sizes(fetch_accessions) if fetch_accessions else {}
    return json.dumps({
        "ok": True,
        "pipeline_key": pipeline_key,
        "resolved_params": merged,
        "reference_status": reference_status,
        "reference_files": ref_files,
        "bundle_key": bundle_key,
        "schema_check": schema_check,
        "params_yml": result.saved_files.get("params"),
        "launch_yml": result.saved_files.get("launch"),
        # Echo it back to the user before submit: which way round is their call.
        **({"contrasts_written": contrasts_rows} if contrasts_rows else {}),
        # Show the user each before they confirm: what changed from the default, and why.
        **({"param_changes": [{"param": name, "value": ch.get("value"), "reason": ch.get("reason"),
                               "evidence": ch.get("evidence")} for name, ch in chosen_params.items()]}
           if chosen_params else {}),
        **({"param_changes_overridden": overridden_params} if overridden_params else {}),
        # Echoed so the user sees which databases (and so which classifiers) the run uses.
        **({"databases_written": databases_rows} if databases_rows else {}),
        **({"user_confirmed": confirmed} if (confirmed := {
            name: next(iter(by_uid.values()))
            for name, by_uid in _user_confirmed(state, pipeline_key, "run_param").items()}) else {}),
        "runtime_estimate": runtime_estimate(pipeline_key, n_samples, len(fetch_accessions),
                                             fetch_sizes=fetch_sizes),
    })


#: The species nf-core/scdownstream's `species` takes for a cohort's reference bundle. Its
#: bundled cell-cycle gene lists (assets/cell_cycle_genes/<species>_*.txt) exist for these two
#: only, and main.nf opens them with checkIfExists while cell_cycle_scoring is on.
_SCDOWNSTREAM_SPECIES = {"GRCh38": "human", "GRCm39": "mouse"}


def _scdownstream_refusal(merged: dict, agent_params: dict, bundle_key: str | None,
                          rows: list[dict]) -> dict | None:
    """Why nf-core/scdownstream cannot run as configured (a reply for the agent), or None. Sets
    merged["species"] from the cohort's species when the agent sent none."""
    derived = _SCDOWNSTREAM_SPECIES.get(str(bundle_key or ""))
    sent = agent_params.get("species")
    if sent in (None, ""):
        if derived is None and bundle_key:
            return {"ok": False, "errors": [
                f"these samples are {bundle_key}, and scdownstream bundles cell-cycle gene lists "
                "for human and mouse only: send species naming the organism and "
                "cell_cycle_scoring false, or ask the user for S- and G2M-phase gene files."]}
        if derived is None:
            return {"ok": False, "needs_user_input": ["species"], "ask_the_user": (
                "Which species are these cells from? scdownstream picks its cell-cycle genes and "
                "gene-symbol lookups by species, and nothing in these samples' metadata says it."),
                "message": "Relay `ask_the_user` to the user in plain text and STOP."}
        merged["species"] = derived
    elif derived and str(sent).strip().lower() != derived:
        return {"ok": False, "errors": [
            f"species {sent!r} contradicts the cohort, whose samples are {derived}: leave "
            "species unset, or ask the user which is right."]}
    species = str(merged.get("species") or "").strip().lower()
    if species not in ("human", "mouse") and \
            str(merged.get("cell_cycle_scoring")).strip().lower() != "false":
        return {"ok": False, "errors": [
            f"scdownstream bundles cell-cycle gene lists for human and mouse only, so with species "
            f"{species or '(none)'} the run aborts unless cell_cycle_scoring is false; set it to "
            "false, or ask the user for S- and G2M-phase gene files."]}
    if str(merged.get("ambient_correction") or "soupx") == "soupx":
        filtered_only = [str(r.get("sample") or "?") for r in rows
                         if not str(r.get("unfiltered") or "").strip()]
        if filtered_only:
            return {"ok": False, "errors": [
                "ambient_correction soupx needs each sample's unfiltered (raw) matrix, and these "
                f"samples have none: {', '.join(filtered_only)}. Use decontx, which works from the "
                "filtered matrix; or none when the matrices were already corrected (an nf-core/"
                "scrnaseq CellBender matrix, *cellbender_filter_matrix.h5ad)."]}
    return None


def _atacseq_control_errors(with_control: Any, rows: list[dict]) -> list[str]:
    """Why an atacseq sheet and its with_control disagree ([] when they agree).

    nf-core/atacseq 2.1.2 reads control/control_replicate only with --with_control, yet
    without it a control value is still carried into meta.control, which its replicate merging
    reads (workflows/atacseq.nf), so the two must agree both ways. With it, its samplesheet
    check exits on a control that is not a sample and replicate of the same sheet.
    """
    on = with_control is True or str(with_control).strip().lower() == "true"
    named = [r for r in rows if str(r.get("control") or "").strip()]
    if named and not on:
        return ["rows name an input control, so set with_control=true; or rebuild the "
                "samplesheet without control and control_replicate if the controls should not be used."]
    if on and not named:
        return ["with_control=true but no row names a control: fill control and control_replicate "
                "on each ATAC row whose input control is in the cohort, or leave with_control unset."]
    present = {(str(r.get("sample") or "").strip(), str(r.get("replicate") or "").strip()) for r in rows}
    errors = []
    for row in named:
        control = str(row["control"]).strip()
        replicate = str(row.get("control_replicate") or "").strip()
        if (control, replicate) not in present:
            errors.append(
                f"row {row.get('sample')!r}: control {control!r} replicate {replicate or '(empty)'} "
                "is not a sample and replicate of this samplesheet; name the control's own sample "
                "and replicate values, and include the control as a row.")
    return errors


#: One fgbio read-structure segment: fixed-length parts (<n><op>), optionally ending in one
#: "+<op>" for the rest of the read. Operators: T template, B sample barcode, M molecular
#: barcode (UMI), S skip, C cellular barcode (fgbio's Read-Structures wiki).
_READ_SEGMENT = re.compile(r"^(?:[1-9]\d*[TBMSC])*(?:[1-9]\d*[TBMSC]|\+[TBMSC])$")
_FASTQ_COLUMNS = ("fastq_1", "fastq_2", "fastq_3", "fastq_4")


def _fastquorum_read_structure_errors(rows: list[dict], *, count_fastqs: bool = False) -> list[str]:
    """Why fastquorum 2.0.0 would refuse or misread these rows' read structures ([] if none).

    Every row needs one (assets/schema_input.json requires it), each segment must parse as
    fgbio's grammar and hold a UMI somewhere in the structure (M), and the rows of one sample
    must agree, since they are merged into one library (docs/usage.md). With `count_fastqs`
    (the written samplesheet, whose FASTQ paths are filled), the segment count must equal the
    FASTQs on the row; a row with no FASTQ yet (an accession to fetch) is not counted.
    """
    errors: list[str] = []
    by_sample: dict[str, set[str]] = {}
    for row in rows:
        sample = str(row.get("sample") or row.get("Sample") or "?")
        structure = " ".join(str(row.get("read_structure") or "").split())
        if not structure:
            errors.append(f"row {sample!r}: no read_structure. fastquorum needs the library's fgbio "
                          "read structure (where the UMI sits in each read, e.g. \"8M1S+T 8M1S+T\"); "
                          "nothing in NExtSEEK's metadata records it, so take it from the protocol "
                          "text or ask the user. Do not guess.")
            continue
        segments = structure.split(" ")
        bad = [seg for seg in segments if not _READ_SEGMENT.match(seg)]
        if bad:
            errors.append(f"row {sample!r}: read_structure {structure!r} is not an fgbio read "
                          f"structure (bad segment {bad[0]!r}); see "
                          "https://github.com/fulcrumgenomics/fgbio/wiki/Read-Structures.")
            continue
        if "M" not in structure:
            errors.append(f"row {sample!r}: read_structure {structure!r} names no UMI (M); "
                          "fastquorum groups reads by their UMI, so a library without one "
                          "cannot run it.")
        by_sample.setdefault(sample, set()).add(structure)
        fastqs = [c for c in _FASTQ_COLUMNS if str(row.get(c) or "").strip()]
        if count_fastqs and fastqs and len(fastqs) != len(segments):
            errors.append(f"row {sample!r}: read_structure {structure!r} has {len(segments)} "
                          f"segment(s) but the row has {len(fastqs)} FASTQ(s); give one segment "
                          "per FASTQ (paired-end: two).")
    for sample, structures in by_sample.items():
        if len(structures) > 1:
            errors.append(f"sample {sample!r}: its rows give different read structures "
                          f"({', '.join(sorted(structures))}); rows of one sample are one library, "
                          "merged before grouping, so they must share one.")
    return list(dict.fromkeys(errors))


#: assets/schema_input.json at 1.6.1: test_vcf matches \S+\.(vcf|bcf)(\.gz)?$.
_VB_VCF_EXTS = (".vcf", ".vcf.gz", ".bcf", ".bcf.gz")
_VB_GVCF_EXTS = (".g.vcf", ".g.vcf.gz", ".gvcf", ".gvcf.gz")


def _variantbenchmarking_sheet_errors(rows: list[dict], *, check_paths: bool = False) -> list[str]:
    """Why nf-core/variantbenchmarking 1.6.1 would refuse or misread these rows ([] if none).

    assets/schema_input.json: id (the row's sample, renamed on the CSV) has no spaces and is unique
    across rows (uniqueEntries), so one sample with two callers' VCFs needs two ids, the A.VCF UIDs;
    caller has no spaces, and is lowercase because prepare_vcfs_test and sv_vcf_conversion compare
    it with strelka, manta, delly and the other caller names. With `check_paths` (the written
    samplesheet), test_vcf must be a VCF or BCF and never a gVCF, whose reference blocks are not calls.
    """
    errors: list[str] = []
    seen: set[str] = set()
    for row in rows:
        rid = str(row.get("id") or row.get("sample") or row.get("Sample") or "")
        if not rid or any(ch.isspace() for ch in rid):
            errors.append(f"row {rid!r}: id must be the A.VCF UID, with no spaces.")
        elif rid in seen:
            errors.append(f"id {rid!r} appears twice; each test VCF needs its own id (its A.VCF UID).")
        seen.add(rid)
        caller = str(row.get("caller") or "")
        if not caller or any(ch.isspace() for ch in caller) or caller != caller.lower():
            errors.append(f"row {rid!r}: caller {caller!r} must be the lowercase caller name with no "
                          "spaces (haplotypecaller, deepvariant, strelka, manta ...), or unknown.")
        if check_paths:
            vcf = str(row.get("test_vcf") or "").strip()
            low = vcf.lower()
            if not vcf:
                errors.append(f"row {rid!r}: no VCF path; the A.VCF record names no file on the cluster.")
            elif low.endswith(_VB_GVCF_EXTS):
                errors.append(f"row {rid!r}: {vcf} is a gVCF; give the A.VCF's called VCF, not its gVCF.")
            elif not low.endswith(_VB_VCF_EXTS):
                errors.append(f"row {rid!r}: {vcf} is not a VCF or BCF (.vcf, .vcf.gz, .bcf).")
    return list(dict.fromkeys(errors))


_ONCO_FASTQ = re.compile(r"\.(fastq|fq)\.gz$", re.I)


def _oncoanalyser_sheet_errors(rows: list[dict]) -> list[str]:
    """Why nf-core/oncoanalyser 3.0.1 would refuse these FASTQ rows, or why this launch (WGS
    tumour/normal pairs from FASTQ; owner's ruling 2026-11-18) does not take them ([] if none).

    lib/Utils.groovy parseInput: subject_id is one value per group_id; one sample_id per
    sample_type and sequence_type in a group; a FASTQ row needs info keys library_id and lane and
    exactly two ';'-separated paths; library_id + lane (+ flowcell) is unique within a sample.
    validateInput refuses a group with a normal and no tumour. assets/schema_input.json: no cell
    holds a space. usage.md "FASTQ": gzipped, non-interleaved paired-end only.
    """
    errors: list[str] = []
    groups: dict[str, dict] = {}
    seen: set[tuple] = set()
    for row in rows:
        sample = str(row.get("sample_id") or row.get("sample") or "?")
        for column, value in row.items():
            if value is not None and " " in str(value).strip():
                errors.append(f"row {sample!r}: {column} holds a space; oncoanalyser refuses any cell with one.")
        group = str(row.get("group_id") or "").strip()
        if not group:
            errors.append(f"row {sample!r}: no group_id (the patient: the PAT UID in the lineage).")
            continue
        entry = groups.setdefault(group, {"subjects": set(), "types": {}})
        entry["subjects"].add(str(row.get("subject_id") or "").strip())
        sample_type = str(row.get("sample_type") or "").strip().lower()
        if sample_type not in ("tumor", "normal"):
            errors.append(f"row {sample!r}: sample_type {row.get('sample_type')!r} must be tumor or normal.")
        else:
            entry["types"].setdefault(sample_type, set()).add(sample)
        if str(row.get("sequence_type") or "").strip().lower() != "dna":
            errors.append(f"row {sample!r}: sequence_type must be dna; this launch takes DNA libraries only.")
        if str(row.get("filetype") or "").strip().lower() != "fastq":
            errors.append(f"row {sample!r}: filetype must be fastq; this launch takes FASTQ only.")
        paths = [p.strip() for p in str(row.get("filepath") or "").split(";") if p.strip()]
        if len(paths) != 2 or not all(_ONCO_FASTQ.search(p) for p in paths):
            errors.append(f"row {sample!r}: filepath must be read 1 and read 2, gzipped FASTQ, joined by "
                          "one ';'; oncoanalyser takes paired-end FASTQ only (a FASTQ still to be "
                          "fetched cannot be written this way).")
        info = {}
        for part in str(row.get("info") or "").split(";"):
            key, _, value = part.partition(":")
            if key.strip():
                info[key.strip().lower()] = value.strip()
        if not info.get("library_id") or not info.get("lane"):
            errors.append(f"row {sample!r}: info needs library_id:<id>;lane:<lane> on every FASTQ row.")
        else:
            key = (sample, info["library_id"], info["lane"], info.get("flowcell", ""))
            if key in seen:
                errors.append(f"row {sample!r}: library_id {info['library_id']!r} with lane {info['lane']!r} "
                              "repeats within the sample; each FASTQ pair needs its own lane.")
            seen.add(key)
    for group, entry in groups.items():
        if len(entry["subjects"]) > 1:
            errors.append(f"group {group!r}: rows give different subject_ids "
                          f"({', '.join(sorted(entry['subjects']))}); it must be one value per group.")
        tumours = entry["types"].get("tumor", set())
        normals = entry["types"].get("normal", set())
        for label, ids in (("tumor", tumours), ("normal", normals)):
            if len(ids) > 1:
                errors.append(f"group {group!r}: {len(ids)} {label} samples ({', '.join(sorted(ids))}); "
                              "oncoanalyser takes one per group, so give each tumour its own group.")
            if not ids:
                errors.append(f"group {group!r}: no {label} sample; this launch runs whole-genome "
                              "tumour/normal pairs only.")
        both = tumours & normals
        if both:
            errors.append(f"group {group!r}: {', '.join(sorted(both))} is both tumor and normal.")
    return list(dict.fromkeys(errors))


def _oncoanalyser_reference_errors() -> list[str]:
    """oncoanalyser 3.0.0 reads its genome and the Hartwig WiGiTS data from ref_data_* params that
    default to data.oncoanalyser.com (conf/hmf_genomes.config, nextflow.config ref_data_base), so a
    launch with no staged GRCh38_hmf bundle downloads it into the work folder unasked. Refused until
    one is registered in luria.run_script.LURIA_GENOME_RESOURCES."""
    from ..luria.run_script import LURIA_GENOME_RESOURCES
    if "GRCh38_hmf" in LURIA_GENOME_RESOURCES:
        return []
    return ["oncoanalyser cannot launch yet: its GRCh38_hmf reference bundle (the Hartwig genome, "
            "BWA-MEM2 and GRIDSS indexes and the WiGiTS resource data) is not staged on the cluster, "
            "and without it every run downloads the bundle from oncoanalyser's servers. Tell the user "
            "the references need staging first; the samplesheet is built and can be kept."]


_CPR_OFFERED = ("mutect2", "cnvkit")
_CPR_NOT_OFFERED = {
    "germlinecnvcaller": "it needs gcnv_ploidy_priors, a contig-ploidy priors table that is not staged",
    "gens": "it builds a reference for the GENS viewer, which NExtSEEK does not use",
}


def _createpanelrefs_run_errors(params: dict, rows: list[dict]) -> list[str]:
    """Why a createpanelrefs 1.1.0 run would fail ([] if none). tools is required
    (nextflow_schema.json) and limited here to mutect2 and cnvkit; cnvkit with --cnvkit_method hybrid
    or amplicon needs --cnvkit_targets (docs/usage.md "cnvkit"); every row needs a BAM or a CRAM
    (assets/schema_input.json oneOf bam | cram)."""
    errors: list[str] = []
    tools = [t.strip().lower() for t in str(params.get("tools") or "").split(",") if t.strip()]
    if not tools:
        errors.append("tools is required: mutect2 (a Mutect2 panel of normals), cnvkit, or both.")
    for tool in tools:
        if tool in _CPR_NOT_OFFERED:
            errors.append(f"{tool} is not offered: {_CPR_NOT_OFFERED[tool]}.")
        elif tool not in _CPR_OFFERED:
            errors.append(f"{tool!r} is not a createpanelrefs tool (mutect2, cnvkit).")
    if ("cnvkit" in tools and str(params.get("cnvkit_method") or "wgs") in ("hybrid", "amplicon")
            and not str(params.get("cnvkit_targets") or "").strip()):
        errors.append(f"cnvkit_method {params.get('cnvkit_method')} needs cnvkit_targets: the kit's "
                      "target BED as a path on the cluster.")
    for row in rows:
        if not (str(row.get("bam") or "").strip() or str(row.get("cram") or "").strip()):
            errors.append(f"row {row.get('sample')!r}: no BAM or CRAM on the cluster for this normal; "
                          "createpanelrefs takes alignments only.")
    return list(dict.fromkeys(errors))


#: rnadnavar 1.0.0 docs/usage.md: status 0 normal DNA, 1 tumour DNA, 2 tumour RNA.
_RNADNAVAR_STATUS = {"0": "normal DNA", "1": "tumour DNA", "2": "tumour RNA"}


def _rnadnavar_status_errors(rows: list[dict]) -> list[str]:
    """Why rnadnavar 1.0.0 would refuse or misread these rows' patient and status ([] if none).

    status is written on every row: assets/schema_input.json defaults it to 1 and docs/usage.md
    says 0, so a blank is read differently by the two. No one rule of the param atlas reads it yet
    (it is tissue times molecule), so the agent sets it from the metadata and the user's word, and
    this check refuses what the pipeline would: a status outside 0/1/2, no patient, and a patient
    with a tumour (1 or 2) but no normal DNA (validateSamplesheetComposition: "The current release
    requires a matched normal sample for each tumor patient")."""
    errors: list[str] = []
    by_patient: dict[str, set[str]] = {}
    for row in rows:
        sample = str(row.get("sample") or row.get("Sample") or "?")
        patient = str(row.get("patient") or "").strip()
        status = str(row.get("status") if row.get("status") is not None else "").strip()
        if not patient:
            errors.append(f"row {sample!r}: no patient. Use the PAT UID in the lineage, so one "
                          "person's RNA, tumour DNA and normal DNA share it.")
        if status not in _RNADNAVAR_STATUS:
            errors.append(f"row {sample!r}: status {status!r} must be 0 (normal DNA), 1 (tumour DNA) "
                          "or 2 (tumour RNA); an RNA library from normal tissue has no status and "
                          "cannot be used. Ask the user when the metadata does not say.")
            continue
        if patient:
            by_patient.setdefault(patient, set()).add(status)
    for patient, statuses in sorted(by_patient.items()):
        if statuses & {"1", "2"} and "0" not in statuses:
            errors.append(f"patient {patient!r}: a tumour ({', '.join(_RNADNAVAR_STATUS[s] for s in sorted(statuses))}) "
                          "but no normal DNA (status 0); rnadnavar calls every tumour against its "
                          "patient's normal DNA.")
    if by_patient and not any(s & {"1", "2"} for s in by_patient.values()):
        errors.append("no tumour row (status 1 or 2): rnadnavar finds somatic mutations of tumours.")
    return list(dict.fromkeys(errors))


def _rnadnavar_file_errors(rows: list[dict]) -> list[str]:
    """Rows of the written sheet rnadnavar 1.0.0 would drop or stop on: samplesheet_to_channel takes
    a FASTQ row only with lane and fastq_2 (paired-end only) and a BAM row only with lane."""
    errors: list[str] = []
    for row in rows:
        sample = str(row.get("sample") or "?")
        if str(row.get("fastq_1") or "").strip():
            if not str(row.get("fastq_2") or "").strip():
                errors.append(f"row {sample!r}: no fastq_2. rnadnavar runs paired-end reads only.")
        elif not str(row.get("bam") or "").strip():
            errors.append(f"row {sample!r}: neither FASTQ nor BAM on the cluster for this library.")
    return list(dict.fromkeys(errors))



def _is_on(value: Any) -> bool:
    """A boolean param as nf-core reads it: True or a "true"-like string. None and blanks are off."""
    return value is True or str(value).strip().lower() in ("true", "1", "yes")


#: nanoseq 3.1.0 bin/check_samplesheet.py: the input extensions it takes, and the fasta ones.
_NANOSEQ_FASTQ_EXTS = (".fastq.gz", ".fq.gz")
_NANOSEQ_FASTA_EXTS = (".fasta", ".fa", ".fasta.gz", ".fa.gz")
#: run_deseq2.r reads the counts table with R's check.names, cuts each column at its first '.',
#: and takes a sample's condition as its name before the last '_' ("<group>_R<n>").
_NANOSEQ_DESEQ2_GROUP = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


def _nanoseq_run_errors(params: dict, rows: list[dict]) -> list[str]:
    """Why a nanoseq 3.1.0 launch would stop or run on nothing ([] when it would run).

    Each is a check of the release itself: the run exits at start (workflows/nanoseq.nf) on
    demultiplexing without --input_path, on DNA with quantification on, and on variant calling
    for RNA; with skip_demultiplexing its reads reach QC only through alignment, so skipping
    alignment runs nothing. bin/check_samplesheet.py refuses a row without a FASTQ extension, a
    mix of .fastq.gz and .fq.gz, a group whose replicates are not 1..N, and a fasta without a
    FASTA extension. bambu and StringTie2 need a GTF on every row; xPore and m6anet need FAST5
    folders, which a FASTQ row has none of; JAFFAL's downloaded reference is human hg38 only; and
    run_deseq2.r needs two conditions, a replicate, and names it can read back."""
    errors: list[str] = []
    protocol = str(params.get("protocol") or "")
    rna = protocol in ("cDNA", "directRNA")
    genome = str(params.get("genome") or "")
    if not _is_on(params.get("skip_demultiplexing")):
        errors.append("skip_demultiplexing must be true: each row is already one sample's FASTQ, "
                      "and demultiplexing needs one pooled FASTQ (--input_path) and a barcode kit, "
                      "which no NExtSEEK record holds; 3.1.0 exits without them.")
    if _is_on(params.get("skip_alignment")):
        errors.append("skip_alignment must stay false: with skip_demultiplexing, 3.1.0 sends FASTQ "
                      "rows into QC and every later step only through alignment, so the run would "
                      "process nothing.")
    if protocol == "DNA" and not _is_on(params.get("skip_quantification")):
        errors.append("protocol DNA needs skip_quantification=true: transcript quantification is "
                      "for cDNA and directRNA, and 3.1.0 exits at start otherwise.")
    if _is_on(params.get("call_variants")) and protocol != "DNA":
        errors.append("call_variants runs only with protocol DNA; 3.1.0 exits at start otherwise.")
    if protocol == "directRNA" and not _is_on(params.get("skip_modification_analysis")):
        errors.append("directRNA needs skip_modification_analysis=true here: xPore and m6anet read "
                      "each sample's FAST5 signal folder, and these rows give FASTQ only.")
    if rna and not _is_on(params.get("skip_fusion_analysis")) and genome != "GRCh38":
        errors.append(f"fusion analysis (JAFFAL) uses a human hg38 reference it downloads, so it "
                      f"cannot run on genome {genome or '(none)'}: set skip_fusion_analysis=true.")

    extensions = set()
    groups: dict[str, list[int]] = {}
    gtf_less = []
    for row in rows:
        group = str(row.get("group") or "")
        name = f"{group}_R{row.get('replicate') or '?'}"
        reads = str(row.get("input_file") or "").strip()
        if not reads:
            errors.append(f"row {name}: no FASTQ on Luria. nanoseq runs here only on reads already "
                          "on Luria; it cannot fetch them from an archive.")
        elif " " in reads or not reads.endswith(_NANOSEQ_FASTQ_EXTS):
            errors.append(f"row {name}: input_file must be a .fastq.gz or .fq.gz path without "
                          "spaces.")
        else:
            extensions.add(next(e for e in _NANOSEQ_FASTQ_EXTS if reads.endswith(e)))
        replicate = str(row.get("replicate") or "")
        groups.setdefault(group, []).append(int(replicate) if replicate.isdecimal() else 0)
        fasta = str(row.get("fasta") or "").strip()
        if fasta and fasta not in LURIA_GENOMES:
            if "/" not in fasta:
                errors.append(f"row {name}: fasta {fasta!r} is neither a path nor a genome staged "
                              f"on Luria ({', '.join(LURIA_GENOMES)}).")
            elif not fasta.endswith(_NANOSEQ_FASTA_EXTS):
                errors.append(f"row {name}: fasta must end in .fasta, .fa, .fasta.gz or .fa.gz.")
        ref = local_luria_ref_files(fasta or genome, pipeline="nanoseq") if (
            not fasta or fasta in LURIA_GENOMES) else None
        if not str(row.get("gtf") or "").strip() and not (ref or {}).get("gtf"):
            gtf_less.append(name)
    if len(extensions) > 1:
        errors.append("every input_file must have the same extension (.fastq.gz or .fq.gz); "
                      "3.1.0 refuses a mix.")
    for group, replicates in groups.items():
        if sorted(replicates) != list(range(1, len(replicates) + 1)):
            errors.append(f"group {group}: replicates must be 1 to {len(replicates)}, each once.")
    quantify = rna and not _is_on(params.get("skip_quantification"))
    if quantify and gtf_less:
        errors.append(f"transcript quantification needs a GTF on every row, and {', '.join(gtf_less)} "
                      "has none: give each row a gtf path, or set skip_quantification=true.")
    if quantify and not _is_on(params.get("skip_differential_analysis")):
        unreadable = [g for g in groups if not _NANOSEQ_DESEQ2_GROUP.match(g)]
        if len(groups) < 2 or len(rows) <= len(groups) or unreadable:
            errors.append(
                "differential analysis (DESeq2, DEXSeq) needs at least two groups, at least one "
                "with two replicates, and group names of letters, digits and '_' starting with a "
                f"letter (it reads conditions back from the sample names); this sheet has "
                f"{len(groups)} group(s) over {len(rows)} row(s)"
                + (f", and unreadable names {', '.join(unreadable)}" if unreadable else "")
                + ". Set each row's group to its condition, or set skip_differential_analysis=true.")
    return errors


def _cutandrun_sheet_errors(use_control: Any, rows: list[dict]) -> list[str]:
    """Why a cutandrun sheet would stop at its samplesheet check ([] when it would pass).

    nf-core/cutandrun 3.2.2's bin/check_samplesheet.py exits on a single-end row, a control
    that is no group of the sheet or is the row's own group, a control row that names a
    control, and --use_control true with no control at all (its default is true). A row
    with no FASTQ yet (an accession the fetchngs pre-stage downloads) is not checked for
    pairing: its reads are not known here.
    """
    on = not (use_control is False or str(use_control).strip().lower() == "false")
    groups = {str(r.get("group") or "").strip() for r in rows}
    named = {str(r.get("control") or "").strip() for r in rows} - {""}
    errors = []
    if on and rows and not named:
        errors.append("use_control is true but no row names a control: put the IgG control "
                      "group's name in the control column of each target row, or set "
                      "use_control=false if the cohort has no control libraries.")
    for row in rows:
        group = str(row.get("group") or "").strip()
        control = str(row.get("control") or "").strip()
        if str(row.get("fastq_1") or "").strip() and not str(row.get("fastq_2") or "").strip():
            errors.append(f"row {group!r}: no fastq_2. cutandrun runs paired-end reads only; "
                          "a single-end library cannot be run with it.")
        if control and control not in groups:
            errors.append(f"row {group!r}: control {control!r} is no group of this samplesheet; "
                          "include the control libraries as rows of their own group.")
        if control and control == group:
            errors.append(f"row {group!r}: a group cannot be its own control.")
        elif control and group in named:
            errors.append(f"row {group!r}: it is another group's control, so its own control "
                          "must be empty.")
    return list(dict.fromkeys(errors))


def _ask_for_genome(pipeline_key: str, names: list[str], reference_status: str,
                    bundle_key: str | None) -> str:
    """Stop and ask the user which genome to run, offering the bundles that name one."""
    choices = [k for k, b in (load_reference_bundles().get("bundles") or {}).items()
               if b.get("igenomes_key")]
    if reference_status == "unconfigured_no_fallback" and bundle_key:
        why = f"this cohort's reference {bundle_key} has no single genome to run against"
    else:
        why = "no reference genome was resolved from the samples' species"
    return json.dumps({
        "ok": False, "needs_user_input": ["genome"],
        "ask_the_user": (f"nf-core/{pipeline_key} needs a reference genome for its "
                         f"{' and '.join(names)}, and {why}. Which genome should it use: "
                         f"{', '.join(choices)}?"),
        "message": ("Relay `ask_the_user` to the user in plain text and STOP. Call configure_run "
                    "again with params.genome set to the genome they choose."),
    })


def _clear_launch(state: dict) -> None:
    """Drop configure_run's output, so submit finds no launch until configure_run succeeds again."""
    (state.get("artifacts") or {}).pop("params", None)
    (state.get("artifacts") or {}).pop("launch", None)
    state.pop("launch_plan", None)
    state.pop("launch_built_at_user_msgs", None)


def _rnaseq_paired_umi_errors(with_umi: Any, rows: list[dict]) -> list[str]:
    """with_umi refused for a samplesheet with a paired-end row. The lab's rnaseq setup handles
    UMIs for single-end libraries only (param_menus/rnaseq.json, with_umi). A row still to be
    fetched from SRA has no fastq_2 yet, so its layout is not known here and it is not refused."""
    on = with_umi if isinstance(with_umi, bool) else str(with_umi or "").strip().lower() in {"true", "1", "yes"}
    if not on:
        return []
    paired = [str(r.get("sample") or "?") for r in rows if str(r.get("fastq_2") or "").strip()]
    if not paired:
        return []
    return [f"with_umi is for single-end libraries only, and {len(paired)} row(s) are paired-end "
            f"({', '.join(paired[:3])}{', ...' if len(paired) > 3 else ''}). Leave with_umi off."]


def _samplesheet_rows(state: dict) -> list[dict]:
    """The rows of the samplesheet write_samplesheet last wrote ([] when there is none)."""
    path = (state.get("artifacts") or {}).get("samplesheet")
    if not path or not Path(path).is_file():
        return []
    return read_samplesheet(path)


def _samplesheet_counts(samplesheet: str | None, pipeline_key: str = "") -> tuple[int, list[str]]:
    """(rows, accessions still to fetch from SRA) in the built samplesheet; (0, []) when
    unreadable. Only a FASTQ pipeline's rows are ever fetched (input_kinds.fetchable)."""
    from ..luria.fetchngs_helpers import needs_fetch_accessions
    try:
        rows = read_samplesheet(samplesheet or "")
    except OSError:
        return 0, []
    if pipeline_key and not input_kind(pipeline_key).fetchable:
        return len(rows), []
    return len(rows), needs_fetch_accessions(rows)


def _take_user_answers(state: dict, ddp: dict, answers: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Record the user's answers to earlier asks as user_confirmed verdicts.

    `answers` is {param: {uid: value the agent now sends}}. A value is taken as the
    user's answer only when this tool asked about that param and a user message has
    arrived since (state["asked_params"], written by _param_ask): otherwise it is the
    agent's guess, and the ask stands. A taken value outside the spec's allowed list
    is refused, and the reasons are returned by param.
    """
    asked = state.get("asked_params") or {}
    evidence = state.setdefault("data_driven_evidence", {})
    rejected: dict[str, str] = {}
    for name, by_uid in answers.items():
        mark = asked.get(name)
        if mark is None or _user_msg_count(state) <= mark:
            continue
        spec = ddp["ask_specs"][name]
        for uid, value in by_uid.items():
            problem = confirm_user_answer(evidence, name, [uid], value, spec)
            if problem:
                rejected[name] = problem
        if name not in rejected:
            asked.pop(name, None)
    return rejected


def _param_ask(state: dict, ddp: dict, rejected: dict[str, str], message: str) -> str:
    """The needs_user_input reply for data-driven params, marking each as asked now."""
    asked = state.setdefault("asked_params", {})
    for name in ddp["ask_specs"]:
        asked[name] = _user_msg_count(state)
    evidence = state.get("data_driven_evidence") or {}
    return json.dumps({
        "ok": False,
        "needs_user_input": list(ddp["ask_specs"]),
        "ask_the_user": render_param_elicitation(ddp["ask_specs"], ddp["ask_uids"], evidence),
        **({"rejected_answers": rejected} if rejected else {}),
        "message": message,
    })


def _user_confirmed(state: dict, pipeline_key: str, target: str,
                    rows: list[dict] | None = None) -> dict[str, dict[str, Any]]:
    """{param: {uid: value}} for every user_confirmed verdict of this target (rows: only theirs)."""
    keep = None if rows is None else {str(r.get("sample") or r.get("Sample") or "") for r in rows}
    out: dict[str, dict[str, Any]] = {}
    for name, spec in data_driven_params(pipeline_key).items():
        if spec.get("target") != target:
            continue
        for uid, pv in (state.get("data_driven_evidence") or {}).items():
            verdict = (pv or {}).get(name) or {}
            if verdict.get("verdict") == "user_confirmed" and (keep is None or uid in keep):
                out.setdefault(name, {})[uid] = verdict.get("value")
    return out


_CONFIRMED_HEADING = "## Values the user confirmed"


def _note_user_confirmed(state: dict, base_dir: str | Path) -> None:
    """Rewrite the run notes' user-confirmed section from the evidence (no-op without notes.md)."""
    notes = Path(base_dir) / "notes.md"
    if not notes.is_file():
        return
    text = notes.read_text(encoding="utf-8")
    text = text.split(f"\n{_CONFIRMED_HEADING}\n", 1)[0].rstrip("\n") + "\n"
    groups: dict[tuple[str, str, str], list[str]] = {}
    for uid, pv in (state.get("data_driven_evidence") or {}).items():
        for name, verdict in (pv or {}).items():
            if (verdict or {}).get("verdict") == "user_confirmed":
                key = (name, repr(verdict.get("value")), str(verdict.get("evidence") or ""))
                groups.setdefault(key, []).append(uid)
    if groups:
        lines = ["", _CONFIRMED_HEADING, ""]
        lines += [f"- {name} = {value} for {', '.join(sorted(uids))}: {why}"
                  for (name, value, why), uids in sorted(groups.items())]
        text += "\n".join(lines) + "\n"
    notes.write_text(text, encoding="utf-8")


def _user_msg_count(state: dict) -> int:
    """Number of user text turns so far (tool results are role user with list content: not counted)."""
    return sum(1 for m in state.get("messages") or []
               if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str))


def _launch_unconfirmed(state: dict) -> str | None:
    """A refusal message unless the user has replied since the launch artifact was built.

    A missing mark (a state saved before the gate existed) counts as unconfirmed.
    """
    if _user_msg_count(state) > state.get("launch_built_at_user_msgs", _user_msg_count(state)):
        return None
    return json.dumps({"ok": False, "message": "Not submitted: the user has not confirmed this run since it was built. "
                                               "Show them what will run, ask them to confirm, and submit only after their reply."})


def tool_submit_to_tower(config: "ChatConfig", state: dict) -> str:
    artifacts = state.get("artifacts") or {}
    launch = artifacts.get("launch")
    if not launch:
        return json.dumps({"ok": False, "message": "No launch artifact to submit — build the samplesheet, then call configure_run until it succeeds."})
    if (refusal := _launch_unconfirmed(state)):
        return refusal
    tower_env = dict(getattr(config, "TOWER_ENV", {}) or {})
    if not (tower_env.get("access_token") and tower_env.get("workspace")):
        return json.dumps({"ok": False, "message": f"Tower not configured. Samplesheet/launch is at {launch}. "
                                                   "Configure TOWER_* env vars or run seqerakit manually."})
    try:
        run_urls = submit_launch(launch, tower_env=tower_env)
    except Exception as exc:
        return json.dumps({"ok": False, "message": f"Submit failed: {exc!r}"})
    if not run_urls:
        return json.dumps({"ok": False, "message": "Tower returned no run URLs — check seqera logs."})
    return json.dumps({"ok": True, "run_urls": run_urls})



def format_luria_followup(runs: list[dict] | None, ssh_target: str | None = None) -> str:
    """Render the 'how to watch this run' block appended to a successful submit reply.

    Built here in Python rather than left to the model on purpose: a monitoring
    command carrying a paraphrased job id or a half-remembered path is worse than
    no command at all. Nothing polls SLURM, so this block is the only thing that
    tells the user where their run went.
    """
    runs = [r for r in (runs or []) if isinstance(r, dict)]
    if not runs:
        return ""
    target = ssh_target or "<user>@luria.mit.edu"
    user = target.split("@", 1)[0]
    multi = len(runs) > 1

    out: list[str] = ["", "**Watching this run**" if not multi else "**Watching these runs**", ""]
    out.append("Copy these into a terminal on your own computer — Terminal on a Mac, or any "
               "shell that has `ssh`. They will not do anything typed into this chat. Each one "
               "opens a connection to Luria, prints what it finds, and changes nothing about "
               "the run.")
    for run in runs:
        job_id = run.get("job_id")
        log = run.get("log")
        remote_dir = run.get("remote_dir")
        out.append("")
        if multi:
            label = run.get("run_name") or "run"
            out.append(f"*{label}*" + (f" — job `{job_id}`" if job_id else ""))
            out.append("")
        if job_id:
            out.append("- **Has it finished yet?**")
            out.append(f'  `ssh {target} "sacct -j {job_id} '
                       '--format=JobID,JobName%30,State,Elapsed,ExitCode"`')
            out.append("  Prints the job's state — PENDING (queued), RUNNING, COMPLETED, or "
                       "FAILED/CANCELLED — with how long it has been going and an exit code "
                       "(`0:0` means it ended cleanly).")
        else:
            # sbatch printed something we couldn't parse a job id out of — fall back
            # to the queue view rather than emitting a command with a blank id in it.
            out.append("- **Is it still running?** (the job id didn't come back from sbatch, "
                       "so this lists everything you have queued)")
            out.append(f'  `ssh {target} "squeue -u {user}"`')
            out.append("  Prints one row per job of yours that is still pending or running. "
                       "An empty list means nothing of yours is left in the queue.")
        if log:
            out.append("- **What is it doing right now?**")
            out.append(f'  `ssh {target} "tail -f {log}"`')
            out.append("  Streams the pipeline's progress log live, one line per step as it "
                       "completes. Press Ctrl-C to stop watching — that stops the watching, "
                       "not the run.")
        if remote_dir:
            out.append("- **Where are my results?**")
            out.append(f"  `{remote_dir}/` on Luria")
            out.append("  The pipeline writes its output into this directory as it goes, so you "
                       "can look before it finishes." + (
                           f" If something goes wrong, `{Path(log).name[:-4]}.err` in that same "
                           "directory holds the error." if log and log.endswith(".out") else ""))
    out.append("")
    out.append("Nothing reports back to this chat — the run keeps going after the "
               "conversation ends, so the commands above are the way to check on it.")
    # The hand-off to reingest. The router sends this phrase to Container-CC, whose
    # run-harvest finds the user's launched run without being given its folder.
    out.append("")
    out.append(f"When {'a' if multi else 'the'} run finishes, just say \"my run is done\" "
               "and Nessie will register its outputs in NExtSEEK.")
    return "\n".join(out)


def _staged_extra_files(artifacts: dict) -> dict[str, str]:
    """Files configure_run wrote that the run reads by bare name from its folder:
    {remote name: local path}: rnasplice's contrasts CSV and taxprofiler's database sheet."""
    staged = {}
    if artifacts.get("contrasts"):
        staged[CONTRASTS_FILENAME] = artifacts["contrasts"]
    if artifacts.get("databases"):
        staged[tax_db.DATABASES_FILENAME] = artifacts["databases"]
    return staged


#: What a failed submit means to the user: (words in the technical reason, the plain reason). First match wins.
_LURIA_FAILURES = (
    (r"Luria key", "NExtSEEK can't read its Luria key on this server. An admin needs to fix this, so trying again won't "
                   "help until they do."),
    (r"Permission denied \(|publickey|Host key verification",
     "Luria refused NExtSEEK's login. An admin needs to fix this, so trying again won't help until they do."),
    (r"(?i)timed out|could not resolve|connection (to \S+ |refused|reset|closed|timed)|lost connection|"
     r"no route to host|network is unreachable",
     "NExtSEEK couldn't reach Luria. That is usually short, so try again in a few minutes."),
    (r"(?i)disk quota|no space left", "Luria's storage refused the run (a quota or a full disk). An admin needs to free "
                                      "space before it can go."),
    (r"(?i)sbatch|QOS|invalid (account|partition)", "Luria's scheduler refused the job. Its limits may have been reached; "
                                                    "try again later, or change the partition, time or memory."),
)
_LURIA_RETRY = ("Tell the user that in plain words, without the technical detail. Say the run is still built and that "
                "replying \"submit\" tries again. Do not call conclude.")
_LURIA_UNKNOWN = ("The connection to Luria dropped while the job was being sent, so it may have started. An admin should "
                  "check Luria's queue before anyone submits this run again.")
_LURIA_FILES_GONE = "The built run's files are gone from the server, so the run has to be built again."
_LURIA_ALREADY_SENT = ('Not submitted again: this run was already sent to Luria. '
                       'Call conclude(outcome="submitted") so the user gets its job details.')


def _luria_failure(state: dict, detail: str) -> str:
    """The tool result of a failed submit: the plain reason for the user, also kept as ``submit_failed``, which holds the
    build open (``agent._conclude``). ``detail`` stays in the stored messages for whoever debugs it."""
    if "sbatch outcome unknown" in detail:
        state["submit_failed"] = _LURIA_UNKNOWN
        tail = "Tell the user that in plain words. Do not offer another submit. Do not call conclude."
    elif re.search(r"(?:launch\.yml|samplesheet) not found|no launch entries", detail):  # submit_luria's own reasons
        state["submit_failed"] = _LURIA_FILES_GONE
        tail = "Tell the user that in plain words and offer to build it again. Do not call conclude."
    else:
        state["submit_failed"] = next((text for pattern, text in _LURIA_FAILURES if re.search(pattern, detail)),
                                      "The submit failed for an unexpected reason, so an admin needs to look at it.")
        tail = _LURIA_RETRY
    return json.dumps({"ok": False, "detail": detail, "message": f"Not submitted. {state['submit_failed']} {tail}"})


def tool_submit_to_luria(config: "ChatConfig", state: dict, tool_input: dict | None = None) -> str:
    artifacts = state.get("artifacts") or {}
    launch = artifacts.get("launch")
    if not launch:
        return json.dumps({"ok": False, "message": "No launch artifact to submit — build the samplesheet, then call configure_run until it succeeds."})
    # One build, one job. An instruction to the model does not stop a user's "submit": only configure_run opens this again.
    if artifacts.get("luria_runs"):
        return json.dumps({"ok": False, "message": _LURIA_ALREADY_SENT})
    if state.get("submit_failed") == _LURIA_UNKNOWN:
        return _luria_failure(state, "sbatch outcome unknown on an earlier submit")
    if (refusal := _launch_unconfirmed(state)):
        return refusal
    if not getattr(config, "LURIA_ENV_COMPLETE", False):
        return json.dumps({"ok": False, "message": f"Luria not configured. Samplesheet/launch is at {launch}. "
                                                   "Set LURIA_USER / LURIAKEY / LURIA_WORKING_PATH."})
    luria_env = dict(getattr(config, "LURIA_ENV", {}) or {})
    samplesheet = artifacts.get("samplesheet")
    # Thread the species-resolved iGenomes key (mouse->GRCm39, human->GRCh38) that configure_run
    # computed, so run.sh aligns to the right genome instead of a hardcoded GRCh38. The full
    # merged param set feeds params.yml (per-pipeline curated params); the submitter strips the
    # CLI-owned keys (input/outdir/genome) from it.
    launch_params = dict((state.get("launch_plan") or {}).get("params") or {})
    genome = launch_params.get("genome")
    # Luria runs on local luria.config refs, which are GENCODE for human/mouse (Ensembl for the
    # macaques). Set --gencode from the genome when the pipeline curates a gencode param — the
    # shared build_run_params leaves it at the curated default because that value is Tower-correct
    # (iGenomes, non-GENCODE) but wrong for our local GENCODE refs.
    if "gencode" in launch_params and gencode_for_genome_key(genome):
        launch_params["gencode"] = True
    # Per-protocol process ext.args the curated pipeline JSON declares ('protocol_process_args',
    # {PROCESS: ext_args} per protocol); the submitter renders these into the run's -c config.
    process_args = process_args_for(state.get("pipeline_key") or "", launch_params.get("protocol"))
    tool_input = tool_input or {}
    reasons: list = []
    try:
        runs = submit_luria(launch, luria_env=luria_env, reasons=reasons,
                            resources=tool_input.get("resources"),
                            job_name=tool_input.get("job_name"),
                            samplesheet_local=samplesheet,
                            extra_files=_staged_extra_files(artifacts),
                            genome=genome,
                            launch_params=launch_params,
                            process_args=process_args,
                            user_id=state.get("launched_by_user_id"))
    except Exception as exc:
        return _luria_failure(state, repr(exc).replace(str(luria_env.get("key")), "<key>"))
    if not runs:
        return _luria_failure(state, "; ".join(reasons))
    state.pop("submit_failed", None)
    state.setdefault("artifacts", {})["luria_runs"] = runs
    # Stash the ssh target now, while we still have config in hand — _conclude builds the
    # follow-up block from state alone and has no ChatConfig to ask.
    if luria_env.get("user") and luria_env.get("host"):
        state["artifacts"]["luria_ssh_target"] = f'{luria_env["user"]}@{luria_env["host"]}'
    return json.dumps({"ok": True, "luria_runs": runs})


#: A sanity guard against a pathological request, NOT a cost control.
#:
#: Measured 2026-09-14 over seven real cohorts (1-176 UIDs, from
#: evals/groundtruth_cohorts.json): digest cost tracks PROTOCOL-DOCUMENT
#: FETCHES, not cohort size. The slowest cohort had ONE UID and took 27.4s;
#: the largest, 176 UIDs, took 1.5s because it references no protocols. A UID
#: cap therefore does not bound what it was introduced to bound, and at 75 it
#: was inverted: it refused the 1.5s cohort and waved the 27.4s one through.
#: DIGEST_TIMEOUT_SECONDS is the real bound. This only stops an absurd request
#: before any work begins — the team-questions run supplied 663 UIDs, which is
#: why some ceiling exists at all.
#:
#: Not comparable to MAX_RESOLVE_LEAVES (75), which counts the EXPANDED leaf
#: set after lineage walking. The same measurement put expansion at 3.2-23.0
#: records per queried UID, so the two differ by up to an order of magnitude
#: and share a number only by coincidence.
MAX_SELECTION_UIDS = 500

#: Wall-clock ceiling on the digest build, and — per the measurement above —
#: the only bound here doing real work. The digest downloads and text-extracts
#: every SOP attached to the cohort with token_limit=None, which is unbounded
#: on paper; worst observed was 27.4s, leaving roughly 3x headroom. On timeout
#: the build continues without selection.
DIGEST_TIMEOUT_SECONDS = 90.0

#: Wall-clock ceiling on the selection model call. The payload is ~84k tokens and
#: botocore's own read_timeout (600s) times its retries is the only other bound,
#: on a daemon thread gunicorn will not reap. Like DIGEST_TIMEOUT_SECONDS this is
#: an unmeasured starting value, chosen to be generous enough not to cut off a
#: legitimate call.
SELECTION_MODEL_TIMEOUT_SECONDS = 240.0


_SELECTION_NEXT_STEP = {
    "chosen": ("Call resolve_samples with this pipeline_key and carry on. "
               "Tell the user which pipeline you are using and why, in one line."),
    "fork": ("Two or three pipelines fit. Ask the user which they want, in plain text, "
             "giving the reason. STOP — do not call resolve_samples or conclude yet."),
    "refused": ("These samples cannot answer that question. Call "
                "conclude(outcome='rejected') and give the reason as your message."),
    "out_of_scope": ("Selection could not judge this one. Decide the pipeline yourself "
                     "from the catalog above, exactly as you would if this tool did not "
                     "exist. Do not mention the selection tool to the user."),
}

# Added to the message when the verdict names a pipeline the build path cannot launch
# (differentialabundance today). A run you can build may answer only part of the
# question, and the user must hear which part before they confirm it.
_DROPPED_NEXT_STEP = (
    " Also: {names} would answer part of this question but cannot be launched from here "
    "(see dropped: what each answers and the input it needs). When you show the user the "
    "run, say plainly what it will give them and that this other step is not something "
    "NExtSEEK can run yet.")

# Replaces the out_of_scope message when the only answer was unlaunchable: picking
# another catalog pipeline "as if this tool did not exist" would be a forced pick.
_ONLY_DROPPED_NEXT_STEP = (
    "The pipeline that answers this question, {names}, cannot be launched from here "
    "(see dropped: what it answers and the input it needs). Tell the user so plainly and "
    "build nothing: call conclude(outcome='rejected') with that explanation. Do not build "
    "or offer to build another pipeline in its place, even one that would make its input "
    "from these samples (owner's ruling, 2026-12-11). You may say in one clause that such "
    "a pipeline is a separate analysis the user can ask for. Do not mention the selection "
    "tool to the user.")

# Replaces the chosen/fork message when selection judged each FASTQ a pool of samples barcoded at
# reverse transcription (prime-seq, BRB-seq) and named scrnaseq to split them. Nothing can be built
# before the user gives the barcode layout and the barcode list (owner's ruling, 2026-10-27).
_SAMPLE_POOL_NEXT_STEP = (
    "Each FASTQ here is a pool of samples, each tagged with its own barcode at reverse "
    "transcription. Do NOT call resolve_samples, write_samplesheet or configure_run yet. Write the "
    "offer in plain text, then STOP: (1) these files are pools of barcoded samples, so "
    "nf-core/rnaseq would count each pool as one sample and mix every condition in it; "
    "(2) nf-core/scrnaseq, with barcode-aware counting (kallisto/bustools), can split the pools "
    "into one count table per sample; (3) before building it you need the barcode layout (which "
    "read carries the sample barcode and the UMI, and their lengths) and the list of sample "
    "barcodes with the sample each one belongs to: ask the user for both; (4) if the user asked "
    "to compare groups, say that the comparison itself is nf-core/differentialabundance, run on "
    "those per-sample counts, and that NExtSEEK cannot launch it yet. Do not mention the "
    "selection tool to the user.")

# Appended to the configure/resolve result when the pipeline actually built is not in the curated atlas
# (operator-approved wording, 11-09), so the user hears the choice came from the full catalog.
_ATLAS_MISS_NEXT_STEP = (
    " The request is not covered by Nessie's curated pipeline atlas. When you tell the user which pipeline "
    "you are using, say in one plain sentence that it is not in the curated atlas and that you chose it from "
    "the full nf-core catalog, so it has had less review. Do not name the selection tool.")


# Pipelines that fetch data rather than analyse it: the atlas curates analyses, so these are never a miss.
# ponytail: one-name list; move to a catalog field if a second download-only pipeline appears.
_NOT_AN_ANALYSIS = frozenset({"fetchngs"})


def _flag_atlas_miss(out: str, state: dict, pipeline_key: str) -> str:
    """Flag a built pipeline that is outside the curated atlas, once per key. Judged on what is built, not on
    what the selection model guessed, so a stand-in chosen from the atlas after a decline carries no flag."""
    if (not pipeline_key or pipeline_key in _NOT_AN_ANALYSIS or pipeline_key in load_atlas()["pipelines"]
            or state.get("atlas_miss_flagged") == pipeline_key):
        return out
    try:
        result = json.loads(out)
    except ValueError:
        return out
    if not isinstance(result, dict) or not result.get("ok"):
        return out
    state["atlas_miss_flagged"] = pipeline_key
    result["atlas_miss"] = {"pipelines": [pipeline_key]}
    result["message"] = (result.get("message") or "") + _ATLAS_MISS_NEXT_STEP
    return json.dumps(result)


# Added to the message when any of the cohort's protocols could not be read: the verdict
# then rests on the metadata alone, and the user must hear that before they confirm a run.
_PROTOCOL_UNREAD_NEXT_STEP = (
    " Also: {n_failed} of these samples' {n_protocols} protocols could not be read, so this "
    "rests on the sample metadata alone. Tell the user so in one line, and that the choice "
    "may change once the protocol can be read.")


def tool_select_pipeline(config: "ChatConfig", session, state: dict, tool_input: dict,
                         *, send_event=None) -> str:
    """Choose a pipeline from the cohort's evidence and the scientist's question.

    This is the one tool that makes its own model call. The evidence payload is
    ~84k tokens; returning it into the agent's conversation would carry that
    cost on every later turn, so the payload lives and dies inside this call and
    only a four-way verdict comes back.

    Never raises, and never returns ok=false for a *selection* failure — every
    one of those becomes the out_of_scope verdict, which puts the agent back on
    the behaviour it had before this tool existed. ok=false is reserved for a
    malformed tool call.
    """
    def _emit(name: str, payload: dict) -> None:
        if send_event:
            try:
                send_event(name, payload)
            except Exception as exc:  # noqa: BLE001 - progress events are advisory, never fatal
                print(f"[DEBUG][PIPELINE_AGENT] send_event({name!r}) failed: {exc!r}")

    def _verdict_json(verdict, n_uids: int, atlas: dict | None = None,
                      protocol_status: dict | None = None) -> str:
        state["selection"] = {"verdict": verdict.kind, "pipelines": verdict.pipelines,
                              "reason": verdict.reason}
        message = _SELECTION_NEXT_STEP[verdict.kind]
        result = {
            "ok": True,
            "verdict": verdict.kind,
            "pipelines": verdict.pipelines,
            "reason": verdict.reason,
            "n_uids": n_uids,
        }
        if verdict.dropped:
            state["selection"]["dropped"] = verdict.dropped
            entries = (atlas or {}).get("pipelines") or {}
            result["dropped"] = [{"pipeline": key,
                                  "answers": (entries.get(key) or {}).get("answers", ""),
                                  "input": (entries.get(key) or {}).get("assumes_prep", "")}
                                 for key in verdict.dropped]
            names = ", ".join(verdict.dropped)
            if verdict.pipelines:
                message += _DROPPED_NEXT_STEP.format(names=names)
            else:
                message = _ONLY_DROPPED_NEXT_STEP.format(names=names)
        if getattr(verdict, "sample_pools", False) and "scrnaseq" in verdict.pipelines:
            # Replaces the chosen/fork and dropped messages: it names differentialabundance itself.
            state["selection"]["sample_pools"] = True
            result["sample_pools"] = True
            message = _SAMPLE_POOL_NEXT_STEP
        if verdict.atlas_miss:
            # data only: the user sentence is added where the built pipeline is known (_flag_atlas_miss)
            state["selection"]["atlas_miss"] = {"pipelines": verdict.asked}
        if protocol_status and protocol_status.get("n_failed"):
            unread = {"n_failed": protocol_status["n_failed"],
                      "n_protocols": protocol_status.get("n_protocols", protocol_status["n_failed"])}
            result["protocol_text_unavailable"] = unread
            message += _PROTOCOL_UNREAD_NEXT_STEP.format(**unread)
        result["message"] = message
        _emit("selection_done", {"verdict": verdict.kind, "pipelines": verdict.pipelines,
                                 **({"atlas_miss": True} if verdict.atlas_miss else {})})
        return json.dumps(result)

    question = (tool_input.get("question") or "").strip()
    if not question:
        return json.dumps({"ok": False, "error": (
            "select_pipeline requires 'question' — the user's own words, verbatim. "
            "Do not paraphrase it.")})

    kind = tool_input.get("kind")
    if kind == "explicit_uids":
        uids = [u for u in (tool_input.get("uids") or []) if u]
        if not uids:
            # Malformed call, not a selection failure — no verdict, so no
            # selection_started/selection_done pair should fire for it.
            return json.dumps({"ok": False,
                               "error": "kind='explicit_uids' requires a non-empty uids list."})
    elif kind == "last_search":
        uids = uids_from_last_search(session, state.get("source_bundle_id"))
    elif kind == "accessions":
        uids = []
    else:
        # Also a malformed call — same reasoning as above.
        return json.dumps({"ok": False, "error": f"Unknown ref kind {kind!r}."})

    # Every remaining path below produces a verdict, so every one of them gets
    # a selection_started to pair with the selection_done that _verdict_json
    # always emits. Emitting it any later would let a UI open a progress row
    # on selection_started and then see an orphan selection_done for the
    # accessions/no-pinned-search/over-cap paths, which all return before the
    # digest is ever built.
    _emit("selection_started", {"n_uids": len(uids)})

    if kind == "accessions":
        # Archive accessions carry no NExtSEEK metadata and no protocols, so there
        # is nothing to profile. This is a real limit, not a refusal — say so.
        return _verdict_json(selection.out_of_scope(
            "these are archive accessions, which carry no NExtSEEK metadata or protocol "
            "text to judge from — choose the pipeline from the request itself"), 0)
    if kind == "last_search" and not uids:
        return _verdict_json(selection.out_of_scope(
            "there is no pinned search to profile"), 0)

    if len(uids) > MAX_SELECTION_UIDS:
        return _verdict_json(selection.out_of_scope(
            f"{len(uids)} samples is past the {MAX_SELECTION_UIDS}-sample limit for "
            "profiling a cohort interactively"), len(uids))

    # build_sample_digest is synchronous and downloads SOP blobs with no
    # internal deadline. Run it on a worker so a stalled download cannot hold
    # the turn open. Deliberately NOT `with ThreadPoolExecutor(...) as pool:` —
    # the context manager's __exit__ calls shutdown(wait=True), which blocks
    # until the submitted call finishes regardless of the future.result()
    # timeout below, silently turning the timeout into a no-op. shutdown(wait=
    # False) in the finally block below lets this call return immediately; the
    # abandoned future keeps running to its own request timeouts, which is
    # accepted, since it holds no locks and writes only to a TemporaryDirectory
    # it owns.
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(build_sample_digest, config, uids)
        try:
            digest = future.result(timeout=DIGEST_TIMEOUT_SECONDS)
        except concurrent.futures.TimeoutError:
            # No future.cancel() here: with max_workers=1 the future is already
            # running by the time the timeout fires, so cancel() would always
            # return False and do nothing. The future is deliberately left to
            # run to its own request timeouts — see the comment above.
            return _verdict_json(selection.out_of_scope(
                f"profiling these samples timed out after "
                f"{DIGEST_TIMEOUT_SECONDS:.0f}s"), len(uids))
    except DigestError as exc:
        return _verdict_json(selection.out_of_scope(f"these samples could not be profiled: {exc}"),
                             len(uids))
    except Exception as exc:  # noqa: BLE001 - the governing rule: degrade, never block
        return _verdict_json(selection.out_of_scope(
            f"profiling these samples failed: {type(exc).__name__}: {exc}"), len(uids))
    finally:
        pool.shutdown(wait=False)

    try:
        atlas = load_atlas()
        ctx = build_selection_context(
            config=config, uids=uids, digest=digest, atlas=atlas,
            sections=selection.SELECTION_SECTIONS,
        )
        payload = ctx.to_prompt_text(selection.SELECTION_SECTIONS)
    except PayloadTooLargeError as exc:
        return _verdict_json(selection.out_of_scope(
            f"the evidence for these samples is too large to judge: {exc}"), len(uids))
    except Exception as exc:  # noqa: BLE001
        return _verdict_json(selection.out_of_scope(
            f"assembling the evidence failed: {type(exc).__name__}: {exc}"), len(uids))

    try:
        size_info = ctx.size_report(selection.SELECTION_SECTIONS)
    except Exception:  # noqa: BLE001 - progress events are advisory, never fatal
        size_info = {}
    _emit("selection_evidence_ready", size_info)

    try:
        # get_agent_model can raise (a profile missing "model"/"thinking_budget",
        # or a RuntimeError from config's catalog normalizers) on a misconfigured
        # AGENT_MODEL_CATALOG. selection.decide itself never raises, but it costs
        # nothing to keep it inside this guard too.
        client, model_name, budget = config.get_agent_model("pipeline_agent")
        # Only atlas keys that are also in the build-path catalog may be chosen:
        # every downstream tool (resolve_samples, write_samplesheet, configure_run)
        # validates against NFCORE_PIPELINE_CATALOG, not the atlas, and the two
        # sets are not nested — differentialabundance is atlas-only. Choosing it
        # would pass selection's own invented-key check and then fail every tool
        # after it. differentialabundance stays in the atlas payload itself
        # (its versus.rnaseq entry is load-bearing for disambiguation), and a
        # verdict naming it alongside a launchable pipeline keeps that pipeline:
        # decide() drops the unlaunchable key rather than the whole answer.
        atlas_keys = set(atlas.get("pipelines") or {})
        launchable_keys = atlas_keys & set(NFCORE_PIPELINE_CATALOG)
        # decide() itself never raises, but its Bedrock call has no ceiling of
        # its own — botocore's read_timeout (600s) times its retries is the only
        # other bound, on a daemon thread gunicorn will not reap. Bound it the
        # same way build_sample_digest is bounded above: deliberately NOT
        # `with ThreadPoolExecutor(...) as pool:`, for the same reason as above
        # — __exit__ would call shutdown(wait=True) and turn the timeout below
        # into a no-op.
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(selection.decide, client=client, model=model_name,
                                 budget=budget, payload=payload, question=question,
                                 atlas_keys=atlas_keys, launchable_keys=launchable_keys)
            try:
                verdict = future.result(timeout=SELECTION_MODEL_TIMEOUT_SECONDS)
            except concurrent.futures.TimeoutError:
                # No future.cancel() here, for the same reason as the digest
                # timeout above: with max_workers=1 the future is already
                # running, so cancel() would always return False.
                return _verdict_json(selection.out_of_scope(
                    f"choosing a pipeline for these samples timed out after "
                    f"{SELECTION_MODEL_TIMEOUT_SECONDS:.0f}s"), len(uids))
        finally:
            pool.shutdown(wait=False)
    except Exception as exc:  # noqa: BLE001 - the governing rule: degrade, never block
        return _verdict_json(selection.out_of_scope(
            f"the selection model could not be run: {type(exc).__name__}: {exc}"), len(uids))
    return _verdict_json(verdict, len(uids), atlas,
                         digest.get("protocol_text_status") if isinstance(digest, dict) else None)


def _bounded(fn, timeout: float, **kwargs):
    """``fn(**kwargs)`` on a worker thread, or raise TimeoutError after ``timeout`` seconds.

    Not ``with ThreadPoolExecutor(...)``: its __exit__ waits for the call to finish, which
    would turn the timeout into a no-op (see tool_select_pipeline). The abandoned call runs
    on to its own request timeouts and holds no locks.
    """
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(fn, **kwargs).result(timeout=timeout)
    finally:
        pool.shutdown(wait=False)


_PARAM_CHOICE_UNAVAILABLE = (
    "No parameters were chosen from the evidence ({reason}). Call configure_run with the "
    "defaults, setting a param only where the user asked for it or the resolve_samples evidence "
    "plainly calls for it, and tell the user the parameters were not checked against the "
    "samples' protocols."
)
_PARAM_CHOICE_ASK = (
    "Ask the user these questions in plain text, together with the changes above and their "
    "reasons, and STOP. Do not call configure_run until they reply. Pass the values they give "
    "in configure_run's params; when they decline, call configure_run without them."
)
_PARAM_CHOICE_NEXT = (
    "Call configure_run next: it applies these changes itself. When you show the user the run "
    "before they confirm it, list each change with its reason in one short line."
)


def _record_param_choice(state: dict, pipeline_key: str, samplesheet: str,
                         choice: "param_choice.ParamChoice", n_uids: int) -> str:
    state["param_choice"] = {
        "pipeline_key": pipeline_key,
        "samplesheet": samplesheet,
        "ok": choice.ok,
        "changes": choice.changes,
        "asks": choice.asks,
        "asked_at_user_msgs": _user_msg_count(state) if choice.asks else None,
    }
    if not choice.ok:
        print(f"[DEBUG][PIPELINE_AGENT] choose_params unavailable: {choice.error}")
        return json.dumps({"ok": True, "status": "unavailable", "reason": choice.error, "n_uids": n_uids,
                           "message": _PARAM_CHOICE_UNAVAILABLE.format(reason=choice.error)})
    defaults = {name: spec.get("default") for name, spec in param_choice.load_menu(pipeline_key)["params"].items()}
    return json.dumps({
        "ok": True,
        "status": "chosen",
        "n_uids": n_uids,
        "summary": choice.summary,
        "changes": [{"param": name, "value": ch["value"], "default": defaults.get(name),
                     "reason": ch["reason"], "evidence": ch["evidence"]}
                    for name, ch in choice.changes.items()],
        "asks": choice.asks,
        **({"dropped": choice.dropped} if choice.dropped else {}),
        "message": _PARAM_CHOICE_ASK if choice.asks else _PARAM_CHOICE_NEXT,
    })


def tool_choose_params(config: "ChatConfig", state: dict, tool_input: dict) -> str:
    """Choose the run's parameters from the cohort's evidence and the user's question.

    Like select_pipeline, it makes its own model call: the evidence (metadata summary and full
    protocol text) lives and dies inside the call, and only the chosen changes come back. Never
    returns ok=false for a failure to choose: that becomes status 'unavailable', which puts the
    agent back on the defaults. ok=false is for a call made out of order.
    """
    question = (tool_input.get("question") or "").strip()
    if not question:
        return json.dumps({"ok": False, "error": (
            "choose_params requires 'question': the user's request, verbatim.")})
    pipeline_key = state.get("pipeline_key") or ""
    if not has_menu(pipeline_key):
        return json.dumps({"ok": False, "error": (
            f"{pipeline_key or 'this pipeline'} has no parameter menu yet: set its params from the "
            "param_menu resolve_samples returned, and call configure_run.")})
    samplesheet = (state.get("artifacts") or {}).get("samplesheet")
    if not samplesheet:
        return json.dumps({"ok": False, "error": "Build the samplesheet first with write_samplesheet."})

    rows = _samplesheet_rows(state)
    uids = list(dict.fromkeys(str(r.get("sample") or "").strip() for r in rows if str(r.get("sample") or "").strip()))
    if not uids:
        return _record_param_choice(state, pipeline_key, samplesheet, param_choice.failed(
            "the samplesheet names no NExtSEEK samples to profile"), 0)
    if len(uids) > MAX_SELECTION_UIDS:
        return _record_param_choice(state, pipeline_key, samplesheet, param_choice.failed(
            f"{len(uids)} samples is past the {MAX_SELECTION_UIDS}-sample limit for profiling a cohort"), len(uids))

    try:
        digest = _bounded(build_sample_digest, DIGEST_TIMEOUT_SECONDS, config=config, uids=uids)
    except concurrent.futures.TimeoutError:
        return _record_param_choice(state, pipeline_key, samplesheet, param_choice.failed(
            f"profiling these samples timed out after {DIGEST_TIMEOUT_SECONDS:.0f}s"), len(uids))
    except Exception as exc:  # noqa: BLE001 - degrade, never block
        return _record_param_choice(state, pipeline_key, samplesheet, param_choice.failed(
            f"these samples could not be profiled: {type(exc).__name__}: {exc}"), len(uids))

    try:
        payload = param_choice.build_payload(pipeline_key, digest, param_choice.run_facts(rows))
        client, model_name, budget = config.get_agent_model("pipeline_agent")
        choice = _bounded(param_choice.decide, SELECTION_MODEL_TIMEOUT_SECONDS, client=client,
                          model=model_name, budget=budget, pipeline_key=pipeline_key, payload=payload,
                          question=question)
    except concurrent.futures.TimeoutError:
        choice = param_choice.failed(
            f"choosing parameters timed out after {SELECTION_MODEL_TIMEOUT_SECONDS:.0f}s")
    except Exception as exc:  # noqa: BLE001
        choice = param_choice.failed(f"the parameter model could not be run: {type(exc).__name__}: {exc}")
    return _record_param_choice(state, pipeline_key, samplesheet, choice, len(uids))


def _apply_param_choice(state: dict, pipeline_key: str, samplesheet: str,
                        agent_params: dict) -> tuple[dict[str, dict], list[dict], str | None]:
    """Fold choose_params' changes into ``agent_params`` (a value the agent sent wins: that is the
    user steering). Returns (applied, overridden, refusal): a refusal when the pipeline has a menu
    and choose_params has not run for this samplesheet, or its questions are unanswered."""
    if not has_menu(pipeline_key):
        return {}, [], None
    choice = state.get("param_choice") or {}
    if choice.get("pipeline_key") != pipeline_key or choice.get("samplesheet") != samplesheet:
        return {}, [], json.dumps({"ok": False, "error": (
            f"Call choose_params first: {pipeline_key}'s parameters are chosen from the samples' "
            "metadata and protocols before the run is configured.")})
    asked_at = choice.get("asked_at_user_msgs")
    if choice.get("asks") and asked_at is not None and _user_msg_count(state) <= asked_at:
        return {}, [], json.dumps({
            "ok": False,
            "needs_user_input": [a.get("param") for a in choice["asks"] if a.get("param")],
            "ask_the_user": "\n".join(f"- {a['question']}" for a in choice["asks"]),
            "message": ("choose_params left questions for the user. Relay `ask_the_user` in plain text "
                        "and STOP; call configure_run after they reply."),
        })
    # What the agent sent for a menu parameter is the user steering: keep it for later calls, so
    # changing one setting does not drop an answer given earlier (a re-sent value replaces it).
    menu = menu_params(pipeline_key)
    kept = choice.setdefault("sent", {})
    kept.update({k: v for k, v in agent_params.items() if k in menu})
    for name, value in kept.items():
        agent_params.setdefault(name, value)
    applied: dict[str, dict] = {}
    overridden: list[dict] = []
    for name, change in (choice.get("changes") or {}).items():
        if name in agent_params:
            if agent_params[name] != change.get("value"):
                overridden.append({"param": name, "chosen": change.get("value"), "sent": agent_params[name]})
            continue
        agent_params[name] = change.get("value")
        applied[name] = change
    # A must_choose parameter nobody set would stop the run or silently change its result: ask,
    # whatever choose_params managed (it may have been unavailable).
    missing = unchosen(pipeline_key, agent_params)
    if missing:
        return {}, [], json.dumps({
            "ok": False,
            "needs_user_input": [name for name, _ in missing],
            # An ask_only path (rnafusion's genomes_base) has no options to offer: ask where it is.
            "ask_the_user": "\n".join(
                f"- {name}: {why} "
                + ("Where is it on Luria?" if (menu.get(name) or {}).get("ask_only")
                   else "Which value should this run use?")
                for name, why in missing),
            "message": ("These settings must be chosen and the samples' evidence did not settle them. Relay "
                        "`ask_the_user` in plain words, with the options the menu allows, and STOP; pass the "
                        "user's answer in configure_run's params."),
        })
    return applied, overridden, None


def dispatch_pipeline_tool_call(*, config, session, state: dict, name: str, tool_input: dict,
                                log_dir: str, send_event=None) -> str:
    """Route a non-control tool to its implementation. 'conclude' is intercepted by the loop."""
    if name == "select_pipeline":
        return tool_select_pipeline(config, session, state, tool_input, send_event=send_event)
    if name == "resolve_samples":
        pipeline_key = state.get("pipeline_key") or tool_input.get("pipeline_key") or ""
        out = tool_resolve_samples(config, session, state, tool_input, pipeline_key)
        return _flag_atlas_miss(out, state, pipeline_key) if tool_input.get("kind") == "accessions" else out
    if name == "write_samplesheet":
        state["pipeline_key"] = tool_input.get("pipeline_key") or state.get("pipeline_key")
        return tool_write_samplesheet(config, state, tool_input, log_dir)
    if name == "choose_params":
        return tool_choose_params(config, state, tool_input)
    if name == "configure_run":
        state["pipeline_key"] = tool_input.get("pipeline_key") or state.get("pipeline_key")
        out = tool_configure_run(config, state, tool_input, log_dir)
        return _flag_atlas_miss(out, state, state.get("pipeline_key") or "")
    if name == "submit_to_tower":
        return tool_submit_to_tower(config, state)
    if name == "submit_to_luria":
        return tool_submit_to_luria(config, state, tool_input)
    if name in ("conclude", "handoff"):
        raise ValueError(f"dispatch_pipeline_tool_call must not be called for {name!r}; the loop intercepts it.")
    raise ValueError(f"Unknown pipeline tool: {name!r}")
