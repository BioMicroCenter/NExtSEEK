"""Report output writers: ``persist_report_file`` and the
``generate_report_outputs`` orchestrator that wires together metadata,
protocol, samplesheet, and exporter steps.

Moved out of ``helpers.py`` during Phase 2 of the src/ restructure.
"""
from __future__ import annotations

import json
import logging
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

from .. import call_scope
from ..artifacts import ArtifactStore
from ..config import ChatConfig
from ..schemas import ReportWriterPlan, ReportWriterOutput, ReportWriterOutputGEO
from .metadata import (
    annotate_metadata_with_sampletypes,
    build_metadata_summary,
    fetch_reporter_metadata,
    filter_summary_for_deg,
)
from .nfcore import _handle_nfcore_artifacts
from .public_checks import do_not_publish_warning, scrub_public_report, strip_internal_attributes
from .protocols import (
    download_and_extract_protocol_blobs,
    extract_protocol_refs_from_metadata,
    fetch_protocols,
    sanitize_protocols_for_llm,
)

from .exporters.geo_xlsx import export_geo_report_to_seq_xlsx
from .exporters.sra_xlsx import (
    export_sra_biosample_report_to_xlsx,
    export_sra_report_to_xlsx,
)
from .templates_meta import (
    load_report_template,
    nfcore_pipeline_from_report_type,
    normalize_report_type,
)


# Report types that emit one row per sample of a target type, and the type whose
# count the code path's row-parity check uses. Above _REPORT_CODE_PATH_THRESHOLD samples
# in the metadata, the report_writer LLM truncates the list or overflows its input (prod
# 10-14: 1,641 mice), so the report_coder writes code that builds the rows from the metadata.
_TARGET_TYPE_FOR_REPORT = {"GEO": "D.SEQ", "SRA": "D.SEQ", "PRIDE": "D.MSP"}
_TARGET_TYPE_WORDS = {"D.SEQ": "sequencing data", "D.MSP": "mass spectrometry data"}
#: Operator 2026-10-14: more than 10 samples takes the code path (was 20).
_REPORT_CODE_PATH_THRESHOLD = 10
# Repository packages are public: internal notes are kept out of them and out of what the coder sees.
_PUBLIC_REPORT_TYPES = {"GEO", "SRA", "PRIDE"}
# Operator ruling 11-09: keep the rows the lab marked "do not publish" and warn (False); True would drop them.
DROP_DO_NOT_PUBLISH = False


class ReportCodePathError(RuntimeError):
    """The code path failed twice on a set too large for the report writer. ``reply`` is the plain text for the user."""

    def __init__(self, detail: str, reply: str, errors: list[str] | None = None):
        super().__init__(detail)
        self.reply = reply
        self.errors = errors or [detail]  # every attempt's error, first to last; ``detail`` is the last

    def reporter_result(self) -> dict:
        log = report_log()
        return {"ok": False, "error": str(self), "code_errors": list(self.errors),
                **({"report_log": log} if log else {})}

# The per-sample row list key in each report body (one entry per target-type sample).
# Used for the row-parity guard so the code path works for SRA/PRIDE, not just GEO.
_ROW_KEY_FOR_REPORT = {"GEO": "samples", "SRA": "libraries", "PRIDE": "sample_metadata"}


def _count_target_samples(metadata: dict | None, target_type: str) -> int:
    try:
        groups = ((metadata or {}).get("data") or {}).get("data") or []
        for group in groups:
            if group.get("sample_type") == target_type:
                return len(group.get("samples") or [])
    except Exception:
        pass
    return 0


def _count_all_samples(metadata: dict | None) -> int:
    """Every sample in the metadata, any type: what the report writer would be handed. A GEO package over mice whose
    metadata holds no D.SEQ group counts 0 by the target type, and used to send the whole set to the writer."""
    try:
        groups = ((metadata or {}).get("data") or {}).get("data") or []
        return sum(len(g.get("samples") or []) for g in groups if isinstance(g, dict))
    except Exception:
        return 0


def session_reporter_result(reporter_result):
    """What a report turn keeps in the chat session (last_debug and the results_history bundle).

    A generated report's result carries, per report, the fetched metadata of every sample and its relatives and every
    protocol's text. Prod 10-14: a GEO package over 1,641 mice held 26,064 samples' metadata, the session write
    (last_debug 112 MB, results_history 57 MB) was refused by MySQL, and the user got an empty reply. The turn's files
    keep all of it (persisted by generate_report_outputs); the session keeps each report's uid, how many samples its
    fetched metadata held (the lineage, not the set asked for: 26,064 for those 1,641 mice) and its protocol ids. The
    writer output stays at the top level (``merged_report``, and the caller's ``report_writer_output``), so the
    per-report copy goes too. A summary result (no ``reports``) is kept as it is.
    """
    if not isinstance(reporter_result, dict) or not isinstance(reporter_result.get("reports"), list):
        return reporter_result
    reports = []
    for entry in reporter_result["reports"]:
        if not isinstance(entry, dict):
            continue
        slim = {k: v for k, v in entry.items() if k not in ("metadata", "protocols", "report_writer_output")}
        slim["metadata_samples"] = _count_all_samples(entry.get("metadata"))
        protocols = entry.get("protocols")
        slim["protocol_ids"] = sorted(map(str, protocols)) if isinstance(protocols, dict) else []
        reports.append(slim)
    return {**reporter_result, "reports": reports}


_ACCESSION_RE = re.compile(r"\b(PRJNA|PRJEB|PRJDB|SRR|SRX|SRS|SAMN|GSE|GSM|PXD)\d+\b")


def _first(items: list[str], n: int = 5) -> str:
    return ", ".join(items[:n]) + (f" and {len(items) - n} more" if len(items) > n else "")


def _package_uids(metadatas, target_type: str) -> list[str]:
    """The target-type UIDs a package's metadata holds, as stored, first seen first. A UID is read the way
    reports/metadata.py reads it: the metadata's UID, else the sample's uuid, else its uid."""
    uids: list[str] = []
    for md in metadatas:
        data = md.get("data") if isinstance(md, dict) else None
        groups = data.get("data") if isinstance(data, dict) else None
        for group in groups if isinstance(groups, list) else []:
            if isinstance(group, dict) and group.get("sample_type") == target_type:
                for s in group.get("samples") or []:
                    meta = s.get("metadata")
                    uid = (isinstance(meta, dict) and meta.get("UID")) or s.get("uuid") or s.get("uid")
                    if uid and str(uid) not in uids:
                        uids.append(str(uid))
    return uids


def _names_uid(text: str, uid: str) -> bool:
    """True when ``text`` names ``uid``, with or without its -PUB/-PUB<n> suffix (prod stores some without)."""
    base = re.sub(r"-PUB\d*$", "", uid)
    return re.search(rf"(?<![\w.-]){re.escape(base)}(?:-PUB\d*)?(?![\w-])", text or "") is not None


def _code_path_lead(canonical: str, metadata: dict | None, target_type: str, result: dict) -> str:
    """The reply lead for a code-path report, built from the payload. The coder's own ``result_description``
    describes its code, not the package, so it is not the lead."""
    uids = _package_uids([metadata], target_type)
    found: dict[str, list[str]] = {}
    for m in _ACCESSION_RE.finditer(json.dumps(result or {}, default=str)):
        bucket = found.setdefault(m.group(1), [])
        if m.group(0) not in bucket:
            bucket.append(m.group(0))
    lead = f"{canonical} package built for {len(uids)} samples"
    if uids:
        lead += f": {_first(uids)}"
    lead += "."
    if found:
        lead += " Accessions in the package: " + "; ".join(_first(v) for v in found.values()) + "."
    return lead


def _is_empty(value) -> bool:
    """None, blank text, or a list or dict whose every item is empty (PRIDE seeds a term list of nulls)."""
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, list):
        return all(_is_empty(v) for v in value)
    if isinstance(value, dict):
        return all(_is_empty(v) for v in value.values())
    return value is None


def _field(record: dict, key: str):
    """A starred template key, or the same key written bare, as the exporters accept."""
    return record.get(key, record.get(key.lstrip("*")))


def _required_left_empty(report: dict, template: dict | None) -> list[str]:
    """The template's required fields (one leading ``*``; ``**`` is GEO's "at least one of") that the report left
    empty: a section field by name, a row field with how many rows miss it, a row section with no rows at all. Read
    off the template, so GEO, SRA and PRIDE all count."""
    missing: list[str] = []

    def required(keys) -> list[str]:
        return [k for k in keys if isinstance(k, str) and k.startswith("*") and not k.startswith("**")]

    for section, shape in (template or {}).items():
        got = (report or {}).get(section)
        if isinstance(shape, dict):
            record = got if isinstance(got, dict) else {}
            missing += [k.lstrip("*") for k in required(shape) if _is_empty(_field(record, k))]
        elif isinstance(shape, list) and shape and isinstance(shape[0], dict) and required(shape[0]):
            rows = [r for r in got if isinstance(r, dict)] if isinstance(got, list) else []
            if not rows:
                missing.append(f"{section} (no rows)")
                continue
            for k in required(shape[0]):
                empty = sum(_is_empty(_field(r, k)) for r in rows)
                if empty:
                    missing.append(f"{k.lstrip('*')} ({empty} of {len(rows)} samples)")
    return list(dict.fromkeys(missing))


def _flag_required_left_empty(out, template: dict | None, canonical: str | None):
    """Name every required field the package left empty, in its narrative (the reply's lead) and its notes (which
    the generate-submission op returns), so an empty required cell is never passed off in silence."""
    if not hasattr(out, "model_dump"):
        return out
    dumped = out.model_dump()
    missing = _required_left_empty(dumped.get("report") or {}, template)
    if not missing:
        return out
    flag = f"Required {canonical or 'report'} fields left empty, to fill before submitting: {', '.join(missing)}."
    narrative = f"{dumped.get('narrative')} {flag}" if dumped.get("narrative") else flag
    notes = f"{dumped.get('notes')}\n{flag}" if dumped.get("notes") else flag
    return out.model_copy(update={"narrative": narrative, "notes": notes})


def _wrap_report_result(report_type_value, result: dict, coder_output, lead: str | None = None):
    canonical = normalize_report_type(report_type_value)
    narrative = lead or coder_output.result_description or None
    notes = coder_output.notes or ""
    if canonical == "GEO":
        return ReportWriterOutputGEO(report_type=canonical, report=result or {}, narrative=narrative, notes=notes)
    return ReportWriterOutput(report_type=canonical, report=result or {}, narrative=narrative, notes=notes)


#: Under the 'dmac' tree, so the worker's log file keeps it beside the op_timing line.
logger = logging.getLogger("dmac.report_coder")


def _log_safe(exc: BaseException) -> str:
    """The error's message with no sample values: cut at the first quoted value, numbers and ids blanked."""
    message = re.sub(r"(?<![A-Za-z])['\"].*", "…", str(exc), flags=re.S)
    return re.sub(r"\S*\d\S*", "…", message)[:200]


def _note_failure(step: str, error: str, message: str) -> None:
    logger.warning("report step %s failed: %s: %s", step, error, message)
    scope = call_scope.current()
    if scope is not None:
        scope.report_failures = [*getattr(scope, "report_failures", []), {"step": step, "error": error,
                                                                         "message": message}]


@contextmanager
def _step(name: str):
    """One timed step of a report (``<name>_start`` / ``<name>_end`` marks); a failure names the step."""
    call_scope.mark(f"{name}_start")
    try:
        yield
    except BaseException as exc:  # an op's deadline is an LLMFatalError, which is not an Exception
        _note_failure(name, type(exc).__name__, _log_safe(exc))
        raise
    finally:
        call_scope.mark(f"{name}_end")


_STEP_MARK = re.compile(r"(prep|writer|coder\d|run\d|workbook|files)_(start|end)")


def report_log() -> dict | None:
    """Seconds per report step and each failed step on the running turn's or op's scope, to be saved with the chat
    turn; None when there is none. A step still open counts up to now and is named in ``unfinished``. Never holds
    generated code, rows or sample values."""
    scope = call_scope.current()
    if scope is None:
        return None
    steps: dict[str, float] = {}
    started: dict[str, float] = {}
    for mark, at in list(scope.marks):
        match = _STEP_MARK.fullmatch(mark)
        if not match:
            continue
        name, edge = match.groups()
        if edge == "start":
            started[name] = at
        else:
            steps[name] = steps.get(name, 0.0) + at - started.pop(name, at)
    for name, at in started.items():
        steps[name] = steps.get(name, 0.0) + time.monotonic() - at
    failures = list(getattr(scope, "report_failures", []))
    if not steps and not failures:
        return None
    return {"steps": {k: round(v, 2) for k, v in steps.items()}, "failures": failures,
            "unfinished": sorted(started)}


def _produce_report_output(
    *,
    config,
    user_query,
    report_type_value,
    reporter_context,
    template_for_llm,
    metadata,
    report_writer_fn,
    report_coder_fn=None,
    notes="",
    log_dir=None,
    internal_notes=None,
):
    """Gate between the deterministic code path (more than ``_REPORT_CODE_PATH_THRESHOLD`` samples) and the LLM
    report_writer (small submissions). Returns a report-writer output model; raises ``ReportCodePathError`` when
    the code path fails twice, rather than handing a large set to the writer."""
    canonical = normalize_report_type(report_type_value)
    target_type = _TARGET_TYPE_FOR_REPORT.get(canonical)
    count = _count_target_samples(metadata, target_type) if target_type else 0
    total = _count_all_samples(metadata)

    if report_coder_fn is not None and target_type and total > _REPORT_CODE_PATH_THRESHOLD:
        print(f"[DEBUG][REPORT_CODER] {canonical}: {total} samples ({count} {target_type}) > "
              f"{_REPORT_CODE_PATH_THRESHOLD}; using code path.")
        from ..helpers.tools import report_code

        if count == 0:
            # Nothing to package: an empty workbook passed off as a success (0 rows meet a 0-row parity check) is
            # worse than saying so, and the writer would overflow on the whole set.
            what = _TARGET_TYPE_WORDS.get(target_type, target_type)
            raise ReportCodePathError(
                f"no {target_type} samples in {total}",
                f"This set holds no {what} ({target_type}) samples, so there is nothing to put in a {canonical} "
                "package. Ask for the package on the data samples themselves, or on a study or project that has them.")

        row_key = _ROW_KEY_FOR_REPORT.get(canonical, "samples")
        previous_error = None
        attempt_errors: list[str] = []
        coder_output = None
        busy = False
        # One retry. Never the all-metadata report_writer above the threshold: its input overflows on a large set
        # (prod 10-14, task 39a967f9). A busy report slot is no fault of the code: the retry runs the same code.
        for _attempt in range(2):
            n = _attempt + 1  # names this attempt's steps on the op_timing line and in report_log
            try:
                if coder_output is None or not busy:
                    retry = {"previous_error": previous_error} if previous_error else {}
                    with _step(f"coder{n}"):
                        coder_output = report_coder_fn(
                            config, user_query=user_query, report_type=report_type_value,
                            template=template_for_llm, metadata=metadata, log_dir=log_dir,
                            protocols=(reporter_context or {}).get("protocols"),
                            protocol_files=(reporter_context or {}).get("protocol_files"), **retry,
                        )
                busy = False
                with _step(f"run{n}"):
                    result = report_code.execute_report_code(coder_output.extraction_code, metadata)
                rows = (result or {}).get(row_key)
                if isinstance(rows, list) and len(rows) == count:
                    print(f"[DEBUG][REPORT_CODER] Emitted {len(rows)} '{row_key}' rows (parity OK).")
                    if internal_notes is not None:
                        result, _ = scrub_public_report(result, internal_notes)
                    lead = _code_path_lead(canonical, metadata, target_type, result)
                    out = _wrap_report_result(report_type_value, result, coder_output, lead)
                    return _flag_required_left_empty(out, template_for_llm, canonical)
                got = len(rows) if isinstance(rows, list) else "n/a"
                previous_error = (f"row parity failed for '{row_key}': got {got}, want {count} "
                                  f"(one row per {target_type} sample)")
                _note_failure(f"run{n}", "RowParity", previous_error)  # our own words: counts only
            except report_code.ReportCodeBusyError as e:
                busy = True
                previous_error = f"{type(e).__name__}: {e}"
            except Exception as e:
                previous_error = f"{type(e).__name__}: {e}"
            attempt_errors.append(previous_error)
        if busy:
            reply = (f"Another report is being built right now, so I couldn't start the {canonical} package. "
                     "Ask me again in a minute.")
        else:
            reply = (f"I couldn't build the {canonical} package for this set: the step that writes it from the "
                     "samples' metadata failed twice. Try a smaller set (one study or project), or ask me again.")
        raise ReportCodePathError(previous_error or "code path failed", reply, attempt_errors or None)

    report_writer_plan = ReportWriterPlan(
        report_type=report_type_value,
        reporter_context=reporter_context,
        notes=notes,
    )
    with _step("writer"):
        out = report_writer_fn(config, user_query, report_writer_plan, template_for_llm)
    if internal_notes is not None and hasattr(out, "model_dump"):
        out = type(out).model_validate(scrub_public_report(out.model_dump(), internal_notes)[0])
    return _flag_required_left_empty(out, template_for_llm, canonical)


def persist_report_file(
    label: str,
    payload: dict | list | str | None,
    base_dir: str | Path,
    subdir: str | None = None,
    *,
    kind: str = "report",
    filename: str | None = None,
    mime: str | None = None,
) -> str | None:
    """
    Persist a payload under base_dir (optional subdir) with a .json extension.
    Returns the written path or None on failure.
    """
    if payload is None:
        return None
    try:
        store = ArtifactStore(base_dir)
        out_name = filename or f"{label}.json"
        if isinstance(payload, (dict, list)):
            entry = store.write_json(
                key=label,
                label=label,
                filename=out_name,
                payload=payload,
                kind=kind,
                subdir=subdir,
            )
        else:
            entry = store.write_text(
                key=label,
                label=label,
                filename=out_name,
                payload=str(payload),
                kind=kind,
                subdir=subdir,
                mime=mime,
            )
        return entry["path"] if entry else None
    except Exception as e:
        print(f"[DEBUG][REPORTER] Failed to persist {label}:", repr(e))
        return None


def generate_report_outputs(
    *,
    config: ChatConfig,
    user_query: str,
    parser_plan,
    reporter_plan,
    uids: list[str],
    log_dir: str | Path,
    report_writer_fn: Callable[[ChatConfig, str, ReportWriterPlan, dict | None], Any],
    report_coder_fn=None,
    per_sample_reports: bool = True,
    pre_supplied_cohorts: list[dict] | None = None,
) -> tuple[dict, dict | Any, dict[str, str], str]:
    """
    Full report-generation flow (metadata fetch, protocol fetch, report writer call, persistence).
    Returns (reporter_result, report_writer_output, saved_files, reply_text).
    """
    plan_dump = parser_plan.model_dump() if hasattr(parser_plan, "model_dump") else parser_plan or {}
    parser_report_type = getattr(parser_plan, "report_type", None) or (plan_dump.get("report_type") if isinstance(plan_dump, dict) else None)
    report_type_value = normalize_report_type(getattr(reporter_plan, "report_type", None) or parser_report_type)
    per_uid_reports: list[dict] = []
    saved_files: dict[str, Any] = {}

    # NFCORE-specific scratch state populated below if the flow is NFCORE_*
    nfcore_state: dict[str, Any] = {
        "active": False,
        "cohorts": [],            # list[dict]: {label, pipeline, rationale, enrichment_metadata_fields, cohort_criterion}
        "selector_rationale": "",
        "resolutions": [],
        "accession_rows": [],
        "reporter_summary": {},
        "metadata_summary": {},
    }

    # Fetch metadata (combined vs per-sample)
    call_scope.mark("prep_start")
    metadata_map: dict[str | None, dict] = {}
    if per_sample_reports:
        for uid in uids or [None]:
            current_uids = [uid] if uid else []
            metadata = (
                fetch_reporter_metadata(config, current_uids)
                if current_uids
                else {"ok": False, "error": "No UID provided"}
            )
            print("[DEBUG][REPORTER] Metadata fetch result ok:", metadata.get("ok"), "uid:", uid)
            metadata = annotate_metadata_with_sampletypes(config, metadata) if metadata else metadata
            metadata_map[uid] = metadata
    else:
        metadata = fetch_reporter_metadata(config, uids) if uids else {"ok": False, "error": "No UID provided"}
        print("[DEBUG][REPORTER] Combined metadata fetch ok:", metadata.get("ok"), "uids:", uids)
        metadata = annotate_metadata_with_sampletypes(config, metadata) if metadata else metadata
        metadata_map["__all__"] = metadata

    # Public repository packages: the lab's internal notes never reach the coder or the cells.
    public_notes: list[str] | None = None
    withheld: list[dict] = []
    full_metadata: dict[int, Any] = {}  # id(stripped copy) -> the full bundle, which the user's Metadata JSON keeps
    if report_type_value in _PUBLIC_REPORT_TYPES:
        public_notes = []
        for key, md in list(metadata_map.items()):
            if md:
                metadata_map[key], w, n = strip_internal_attributes(md, drop_do_not_publish=DROP_DO_NOT_PUBLISH)
                full_metadata[id(metadata_map[key])] = md
                withheld += w
                public_notes += n

    # Collect and fetch protocols
    all_protocol_refs: dict[tuple[str, str], dict[str, str]] = {}
    for md in metadata_map.values():
        refs = extract_protocol_refs_from_metadata(md) if md else []
        if refs:
            print("[DEBUG][REPORTER_PROTOCOL] Found protocol refs:", refs)
        for ref in refs:
            key = (ref.get("source", ""), ref.get("value", ""))
            if key[1]:
                all_protocol_refs[key] = ref
    # Inside an op the fetches and downloads stop at its deadline (approach 1, piece 2); an NS turn sets none.
    left = call_scope.time_left_for(float("inf"))
    deadline = None if left == float("inf") else time.monotonic() + (left or 0.0)
    protocol_payloads = fetch_protocols(config, list(all_protocol_refs.values()), deadline=deadline) if all_protocol_refs else {}
    if protocol_payloads:
        ok_ids = [pid for pid, resp in protocol_payloads.items() if isinstance(resp, dict) and resp.get("ok")]
        print("[DEBUG][REPORTER_PROTOCOL] Protocol fetch complete. ok:", ok_ids, "total:", len(protocol_payloads))
    else:
        print("[DEBUG][REPORTER_PROTOCOL] No protocols discovered.")
    protocol_files = download_and_extract_protocol_blobs(protocol_payloads, log_dir, config=config, deadline=deadline) if protocol_payloads else {}
    if protocol_files:
        print("[DEBUG][REPORTER_PROTOCOL] Downloaded/extracted protocol files for IDs:", list(protocol_files.keys()))

    protocols_for_llm = sanitize_protocols_for_llm(protocol_payloads)
    call_scope.mark("prep_end")

    # ── NFCORE: cohorts come from the wizard (pre_supplied_cohorts) — no LLM selector
    if report_type_value and report_type_value.startswith("NFCORE"):
        nfcore_state["active"] = True
        try:
            from ..seqera import (
                extract_accessions_from_metadata,
                resolve_accessions,
            )
        except Exception as e:  # pragma: no cover
            print("[DEBUG][REPORTER_NFCORE] Failed to import nfcore deps:", repr(e))
            extract_accessions_from_metadata = None  # type: ignore
            resolve_accessions = None  # type: ignore

        # 1) Build the metadata summary once — used by the report writer + emitter.
        try:
            full_summary = build_metadata_summary(metadata_map)
            deg_summary = filter_summary_for_deg(full_summary)
            nfcore_state["metadata_summary"] = full_summary
            nfcore_state["deg_summary"] = deg_summary
            print(
                "[DEBUG][REPORTER_NFCORE] metadata_summary sample types:",
                list((full_summary.get("by_sample_type") or {}).keys()),
            )
        except Exception as e:
            print("[DEBUG][REPORTER_NFCORE] build_metadata_summary failed:", repr(e))
            full_summary = {}
            deg_summary = {}

        # 2) Cohorts: must come from the wizard. If nothing was supplied, fall back
        # to a single-cohort run keyed off the report_type's pipeline suffix.
        pipeline_key = nfcore_pipeline_from_report_type(report_type_value)
        reporter_summary = {
            "uids": uids,
            "sample_types": sorted(list((full_summary.get("by_sample_type") or {}).keys())),
        }
        nfcore_state["reporter_summary"] = reporter_summary

        cohorts: list[dict[str, Any]] = []
        rationale = ""
        if pre_supplied_cohorts:
            cohorts = [dict(c) for c in pre_supplied_cohorts]
            rationale = (
                getattr(reporter_plan, "notes", "")
                or "Cohorts collected interactively via the nf-core wizard."
            )
            print(
                f"[DEBUG][REPORTER_NFCORE] Using pre-supplied wizard cohorts ({len(cohorts)}): "
                + ", ".join(
                    f"{c.get('label')}(pipeline={c.get('pipeline')}, criterion={c.get('cohort_criterion') or {}})"
                    for c in cohorts
                )
            )

        if not cohorts:
            fallback = pipeline_key or "rnaseq"
            cohorts = [{
                "label": fallback,
                "pipeline": fallback,
                "rationale": "Fallback single cohort (no wizard cohorts supplied).",
                "enrichment_metadata_fields": [],
                "cohort_criterion": {},
                "expected_sample_count": 0,
            }]
            rationale = rationale or cohorts[0]["rationale"]
            print(f"[DEBUG][REPORTER_NFCORE] No pre-supplied cohorts — falling back to single cohort '{fallback}'.")

        nfcore_state["cohorts"] = cohorts
        nfcore_state["selector_rationale"] = rationale
        nfcore_state["conflict_detected"] = False
        nfcore_state["pipeline_key"] = pipeline_key

        # 3) For schema/template loading, pick the first cohort's pipeline as the
        # canonical report_type_value (so report_writer loads SOME nf-core
        # template). Cohort-specific filtering happens in _handle_nfcore_artifacts.
        primary_pipeline = cohorts[0]["pipeline"]
        report_type_value = f"NFCORE_{primary_pipeline.upper()}"

        # 3) ENA accession resolution
        try:
            accessions: list[str] = []
            for md in metadata_map.values():
                accessions.extend(extract_accessions_from_metadata(md) if extract_accessions_from_metadata else [])
            seen: set[str] = set()
            ordered: list[str] = []
            for acc in accessions:
                if acc and acc not in seen:
                    seen.add(acc)
                    ordered.append(acc)
            resolutions = resolve_accessions(ordered) if (resolve_accessions and ordered) else []
            nfcore_state["resolutions"] = resolutions
            rows: list[dict[str, Any]] = []
            for r in resolutions:
                if r.missing:
                    continue
                for run in r.runs:
                    rows.append({
                        "accession": r.accession,
                        "run_accession": run.run_accession,
                        "fastq_1": run.fastq_1,
                        "fastq_2": run.fastq_2,
                        "library_layout": run.layout,
                    })
            nfcore_state["accession_rows"] = rows
            print(
                f"[DEBUG][REPORTER_NFCORE] Resolved {len(rows)} runs from "
                f"{sum(1 for r in resolutions if not r.missing)}/{len(resolutions)} accessions"
            )
        except Exception as e:
            print("[DEBUG][REPORTER_NFCORE] ENA resolver failed:", repr(e))

    # ── NFCORE bypass: skip the report_writer LLM entirely ─────────────────
    # Rationale: the seqera emitter (_handle_nfcore_artifacts) already synthesizes
    # samplesheet rows directly from accession_metadata via its fallback path. The
    # report_writer was producing a JSON shape that the emitter then re-parsed and
    # validated against templates — pure indirection that cost us a 5.1M-token
    # prompt on a 195-UID NDMA-mice flow. The wizard's explicit cohort_criteria +
    # enrichment_fields give us everything we need without an LLM call here.
    if nfcore_state["active"]:
        print("[DEBUG][REPORTER_NFCORE] Bypassing report_writer; emitter will synthesize rows from accession_metadata.")
        per_uid_reports = [{
            "uid": None,
            "metadata": metadata_map.get("__all__") if not per_sample_reports else None,
            "protocols": protocol_payloads,
            "report_writer_output": {
                "report_type": report_type_value,
                "report": {"samplesheet": []},
                "narrative": "Samplesheet synthesized from accession metadata (no LLM call).",
                "notes": "NFCORE bypass — emitter handles row construction.",
            },
        }]
        merged_report = {"all_samples": per_uid_reports[0]["report_writer_output"]}
    elif per_sample_reports:
        loop_uids = uids or [None]
        for idx, uid in enumerate(loop_uids):
            meta = metadata_map.get(uid)
            reporter_context = getattr(reporter_plan, "reporter_context", {}) or {}
            reporter_context = {
                **(reporter_context or {}),
                "uids": [uid] if uid else [],
                "metadata": meta,
                "protocols": protocols_for_llm,
                "protocol_files": protocol_files,
                "parser_plan": plan_dump,
                "reporter_plan": reporter_plan.model_dump() if hasattr(reporter_plan, "model_dump") else {},
            }
            if nfcore_state["active"]:
                reporter_context["nfcore_cohorts"] = nfcore_state["cohorts"]
                reporter_context["accession_rows"] = nfcore_state["accession_rows"]
                reporter_context["nfcore_selector_rationale"] = nfcore_state["selector_rationale"]
                reporter_context["nfcore_metadata_summary"] = nfcore_state.get("deg_summary") or nfcore_state.get("metadata_summary") or {}
            template = load_report_template(config, report_type_value)
            template_for_llm = {k: v for k, v in (template or {}).items() if k != "schema"}
            print("[DEBUG][REPORT_WRITER] Using template keys (schema stripped):", list(template_for_llm.keys()), "uid:", uid)
            report_writer_output = _produce_report_output(
                config=config,
                user_query=user_query,
                report_type_value=report_type_value,
                reporter_context=reporter_context,
                template_for_llm=template_for_llm,
                metadata=meta,
                report_writer_fn=report_writer_fn,
                report_coder_fn=report_coder_fn,
                notes=getattr(reporter_plan, "notes", ""),
                log_dir=log_dir,
                internal_notes=public_notes,
            )
            per_uid_reports.append(
                {
                    "uid": uid,
                    "metadata": meta,
                    "protocols": protocol_payloads,
                    "report_writer_output": report_writer_output.model_dump()
                    if hasattr(report_writer_output, "model_dump")
                    else report_writer_output,
                }
            )
        merged_report = {
            entry.get("uid") or f"item_{i}": entry.get("report_writer_output", {}) for i, entry in enumerate(per_uid_reports)
        }
    else:
        meta = metadata_map.get("__all__")
        reporter_context = getattr(reporter_plan, "reporter_context", {}) or {}
        reporter_context = {
            **(reporter_context or {}),
            "uids": uids,
            "metadata": meta,
            "protocols": protocols_for_llm,
            "protocol_files": protocol_files,
            "parser_plan": plan_dump,
            "reporter_plan": reporter_plan.model_dump() if hasattr(reporter_plan, "model_dump") else {},
        }
        template = load_report_template(config, report_type_value)
        template_for_llm = {k: v for k, v in (template or {}).items() if k != "schema"}
        print("[DEBUG][REPORT_WRITER] Using template keys (schema stripped):", list(template_for_llm.keys()), "uid: ALL")
        combined_output = _produce_report_output(
            config=config,
            user_query=user_query,
            report_type_value=report_type_value,
            reporter_context=reporter_context,
            template_for_llm=template_for_llm,
            metadata=meta,
            report_writer_fn=report_writer_fn,
            report_coder_fn=report_coder_fn,
            notes=getattr(reporter_plan, "notes", ""),
            log_dir=log_dir,
            internal_notes=public_notes,
        )
        per_uid_reports.append(
            {
                "uid": None,
                "metadata": meta,
                "protocols": protocol_payloads,
                "report_writer_output": combined_output.model_dump()
                if hasattr(combined_output, "model_dump")
                else combined_output,
            }
        )
        merged_report = {"all_samples": combined_output.model_dump() if hasattr(combined_output, "model_dump") else combined_output}

    reporter_result = {
        "reports": per_uid_reports,
        "merged_report": merged_report,
    }
    if withheld:
        # As data too, so the Container-CC op result carries it (the op drops the reply text).
        reporter_result["warnings"] = [do_not_publish_warning(withheld)]
    report_writer_output = merged_report

    # Persist report payloads and metadata
    call_scope.mark("files_start")
    extracted_protocols = {}
    for pid, files_list in (protocol_files or {}).items():
        texts = []
        for f in files_list or []:
            if f.get("text"):
                texts.append({"filename": f.get("filename"), "text": f.get("text")})
        if texts:
            extracted_protocols[pid] = texts

    meta_map = {}
    for idx, entry in enumerate(per_uid_reports):
        uid_key = entry.get("uid") or f"item_{idx}"
        combined_meta = entry.get("metadata") or {}
        combined_meta = dict(full_metadata.get(id(combined_meta), combined_meta))
        combined_meta["protocols"] = extracted_protocols
        meta_map[uid_key] = combined_meta
        saved = persist_report_file(
            f"report_writer_output_{uid_key}",
            entry.get("report_writer_output"),
            log_dir,
            kind="report",
        )
        if saved:
            saved_files[f"report_writer_output_{uid_key}"] = saved

    report_type_label = normalize_report_type(report_type_value) or "REPORT"
    merged_filename = f"merged_report_{report_type_label}"
    merged_path = persist_report_file(merged_filename, merged_report, log_dir, kind="report")
    if merged_path:
        saved_files["merged_report"] = merged_path

    call_scope.mark("workbook_start")
    if report_type_label == "GEO" and merged_path:
        try:
            geo_workbooks = export_geo_report_to_seq_xlsx(
                merged_path,
                str(config.SEQ_TEMPLATE_PATH),
                Path(merged_path).parent,
                one_workbook_per_uid=False,
            )
            if geo_workbooks:
                saved_files["geo_seq_workbooks"] = geo_workbooks
                print("[DEBUG][REPORTER_GEO] Exported GEO submission workbooks:", geo_workbooks)
        except Exception as e:
            print("[DEBUG][REPORTER_GEO] Failed to export GEO XLSX:", repr(e))
    elif report_type_label.startswith("NFCORE") and merged_path and nfcore_state["active"]:
        try:
            nfcore_artifacts = _handle_nfcore_artifacts(
                config=config,
                user_query=user_query,
                merged_path=merged_path,
                merged_report=merged_report,
                nfcore_state=nfcore_state,
                metadata_map=metadata_map,
            )
            for k, v in (nfcore_artifacts.get("saved_files") or {}).items():
                saved_files[k if k.startswith("nfcore_") else f"nfcore_{k}"] = v
            run_urls = nfcore_artifacts.get("run_urls") or []
            if run_urls:
                saved_files["nfcore_tower_run_urls"] = run_urls
                print("[DEBUG][REPORTER_NFCORE] Tower run URLs:", run_urls)
            print(
                "[DEBUG][REPORTER_NFCORE] Emitted nf-core artifacts at",
                nfcore_artifacts.get("out_dir"),
            )
        except Exception as e:
            print("[DEBUG][REPORTER_NFCORE] Failed to emit nf-core artifacts:", repr(e))
    elif report_type_label == "SRA" and merged_path:
        try:
            sra_workbooks = export_sra_report_to_xlsx(
                merged_path,
                str(Path(config.BASE_DIR) / "reports" / "templates" / "SRA_metadata.xlsx"),
                Path(merged_path).parent,
                one_workbook_per_uid=False,
            )
            if sra_workbooks:
                saved_files["sra_submission_workbooks"] = sra_workbooks
                print("[DEBUG][REPORTER_SRA] Exported SRA submission workbooks:", sra_workbooks)
        except Exception as e:
            print("[DEBUG][REPORTER_SRA] Failed to export SRA workbook:", repr(e))
        try:
            biosample_workbooks = export_sra_biosample_report_to_xlsx(
                merged_path,
                str(Path(config.BASE_DIR) / "reports" / "templates" / "SRA_biosample.xlsx"),
                Path(merged_path).parent,
                one_workbook_per_uid=False,
            )
            if biosample_workbooks:
                saved_files["sra_biosample_workbooks"] = biosample_workbooks
                print("[DEBUG][REPORTER_SRA] Exported SRA BioSample workbooks:", biosample_workbooks)
        except Exception as e:
            print("[DEBUG][REPORTER_SRA] Failed to export SRA BioSample workbook:", repr(e))
    elif report_type_label == "PRIDE" and merged_path:
        # PRIDE has no fillable spreadsheet template (unlike GEO/SRA); emit the
        # canonical ProteomeXchange submission.px manifest plus an optional
        # SDRF-Proteomics TSV, both served as files for download.
        try:
            from .exporters.pride_px import export_pride_report_to_px
            px_files = export_pride_report_to_px(merged_path, str(Path(merged_path).parent))
            if px_files:
                saved_files["pride_submission_px"] = px_files
                print("[DEBUG][REPORTER_PRIDE] Exported submission.px:", px_files)
        except Exception as e:
            print("[DEBUG][REPORTER_PRIDE] Failed to export submission.px:", repr(e))
        try:
            from .exporters.pride_sdrf import export_pride_report_to_sdrf
            sdrf_files = export_pride_report_to_sdrf(merged_path, str(Path(merged_path).parent))
            if sdrf_files:
                saved_files["pride_sdrf"] = sdrf_files
                print("[DEBUG][REPORTER_PRIDE] Exported SDRF:", sdrf_files)
        except Exception as e:
            print("[DEBUG][REPORTER_PRIDE] Failed to export SDRF:", repr(e))

    call_scope.mark("workbook_end")

    meta_path = persist_report_file("report_metadata", meta_map, log_dir, kind="report")
    if meta_path:
        saved_files["metadata"] = meta_path
    if protocol_payloads:
        proto_path = persist_report_file("protocols", protocol_payloads, log_dir, subdir="protocols", kind="protocol")
        if proto_path:
            saved_files["protocols"] = proto_path
    if protocol_files:
        proto_files_path = persist_report_file("protocol_files", protocol_files, log_dir, subdir="protocols", kind="protocol")
        if proto_files_path:
            saved_files["protocol_files"] = proto_files_path

    call_scope.mark("files_end")
    log = report_log()
    if log:
        reporter_result["report_log"] = log  # saved with the turn's bundle

    reply_lines = ["Generated report payload is available in the Reporter result panel."]
    narrative_text = None
    for entry in per_uid_reports:
        narrative = ((entry.get("report_writer_output") or {}).get("narrative")) if entry else None
        if narrative:
            narrative_text = narrative.strip()
            reply_lines.insert(0, narrative_text)
            break
    if report_type_value in _PUBLIC_REPORT_TYPES:
        # The writer's narrative may leave the samples out; name them in code (5a). "built for", not "contains":
        # nothing checks the writer kept every one.
        covered = _package_uids(metadata_map.values(), _TARGET_TYPE_FOR_REPORT[report_type_value])
        if covered and not all(_names_uid(narrative_text or "", u) for u in covered[:5]):
            reply_lines.insert(1 if narrative_text else 0, f"This draft was built for {_first(covered)}.")
    if withheld:
        reply_lines.append(reporter_result["warnings"][0])
    reply = "\n\n".join(reply_lines)

    return reporter_result, report_writer_output, saved_files, reply
