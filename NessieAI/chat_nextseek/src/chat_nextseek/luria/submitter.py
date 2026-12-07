"""Luria-direct submitter.

Reads chat_nextseek's emitted launch.yml (the same file the Tower path reads),
renders a run.sh per launch entry, and stages four files into a per-run remote
directory: run.sh, luria.config (local reference-genome map, passed via -c),
params.yml (curated per-pipeline params, passed via -params-file), and
the samplesheet (samplesheet.csv, or samplesheet.tsv for a catalog entry whose
samplesheet_format is tsv), plus any file configure_run wrote that the run reads by name
(rnasplice's contrasts.csv, taxprofiler's databases.csv). CLI flags in run.sh (--input/--outdir/--genome) override
params.yml. Then `sbatch`es it over SSH. Returns one ref dict per submitted run
(SLURM job id + remote dir + log path).
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

try:
    import yaml as _yaml
except Exception:  # pragma: no cover
    _yaml = None

from .run_script import (FETCHNGS_PRESTAGE_REVISION, fill_samplesheet_refs,
                         luria_params_overrides, luria_resource_params,
                         luria_run_genome, pipeline_catalog_key, render_run_script,
                         render_luria_config, render_process_config, sanitize_job_name,
                         validate_resources)
from .fetchngs_helpers import needs_fetch_accessions
from .ssh import prepare_key, ssh_run, scp_file
from .status_labels import STATUS_DIR, STATUS_README, launched_label
from ..seqera.catalog import NFCORE_PIPELINE_CATALOG
from ..seqera.input_kinds import input_kind, read_samplesheet, run_input, samplesheet_filename
from ..seqera.pipeline_params import refuse_shell_syntax

log = logging.getLogger(__name__)

_JOB_ID_RE = re.compile(r"Submitted batch job (\d+)")
_REQUIRED_ENV = ("user", "key", "working_path", "host")

# Params the CLI owns in run.sh (--input/--outdir/--genome); stripped from the
# per-pipeline params.yml so there is no conflicting duplicate.
_PARAMS_STRIP = ("input", "outdir", "genome")

# The weekly cleanup script, staged verbatim to <working>/bin/nessie_cleanup.py on every
# submit so the copy on Luria is always the current one (luria/README.md).
_CLEANUP_SCRIPT = Path(__file__).parent / "cleanup.py"


def _build_params_yml(launch_params: dict | None, overrides: dict | None = None) -> str:
    """YAML for `-params-file`: the curated per-pipeline params minus the keys the
    CLI supplies, plus the launcher's own overrides (luria_params_overrides). Always
    valid YAML (at least '{}')."""
    p = {k: v for k, v in (launch_params or {}).items()
         if k not in _PARAMS_STRIP and v is not None}
    p.update(overrides or {})
    refuse_shell_syntax(p)
    return _yaml.safe_dump(p, sort_keys=True, default_flow_style=False) if p else "{}\n"


def _write_temp(text: str, *, prefix: str, suffix: str) -> str:
    """Write text to a NamedTemporary-style temp file; caller removes it."""
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=suffix)
    os.close(fd)
    Path(path).write_text(text, encoding="utf-8")
    return path


def submit_luria(launch_yml_path, *, luria_env: dict, resources: dict | None = None,
                 job_name: str | None = None, samplesheet_local: str | None = None,
                 genome: str | None = None, launch_params: dict | None = None,
                 process_args: dict | None = None, cwd=None,
                 user_id: int | None = None,
                 extra_files: dict[str, str] | None = None,
                 reasons: list | None = None) -> list[dict]:
    """Submit each launch.yml entry to Luria via ssh+sbatch. Returns run refs (empty on any skip).

    ``user_id`` is the Django user the run is for (the chat's owner), recorded on the
    launch record so the finished run can be found for them; None when unknown.
    ``extra_files`` is {remote name: local path} of other inputs staged into the run
    folder beside the samplesheet (params.yml names them bare).
    ``reasons``, when given, collects one plain line per skip or failure (never a key, key path or password)."""
    reasons = [] if reasons is None else reasons
    launch_path = Path(launch_yml_path).resolve()
    if not launch_path.exists():
        print(f"[LURIA][SUBMIT] launch.yml not found: {launch_path}")
        reasons.append(f"launch.yml not found: {launch_path}")
        return []
    if not all(luria_env.get(k) for k in _REQUIRED_ENV):
        print("[LURIA][SUBMIT] LURIA env incomplete — skipping")
        reasons.append("Luria env incomplete, missing: "
                       + ", ".join(k for k in _REQUIRED_ENV if not luria_env.get(k)))
        return []
    if _yaml is None:
        raise RuntimeError("PyYAML is required to parse launch.yml for Luria submission.")

    doc = _yaml.safe_load(launch_path.read_text(encoding="utf-8")) or {}
    entries = doc.get("launch") if isinstance(doc, dict) else None
    if not entries:
        print(f"[LURIA][SUBMIT] no launch entries in {launch_path}")
        reasons.append("no launch entries in launch.yml")
        return []

    working = str(luria_env["working_path"]).rstrip("/")
    parent = launch_path.parent
    try:
        key_path = prepare_key(luria_env["key"])
    except OSError as exc:  # repr hides the file name; the reason names no path, because it reaches the model
        print(f"[LURIA][SUBMIT] cannot read the Luria key: {exc!r}")
        reasons.append("the Luria key file can't be read on this server")
        return []
    runs: list[dict] = []
    try:
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            try:
                ref = _submit_one(entry, idx, parent, working, luria_env, resources, job_name, key_path,
                                  samplesheet_local, genome, launch_params, process_args, reasons,
                                  user_id=user_id, extra_files=extra_files)
                if ref:
                    runs.append(ref)
            except Exception as exc:
                print(f"[LURIA][SUBMIT] entry {entry.get('name', idx)!r} failed: {exc!r}")
                msg = repr(exc)
                for secret in (key_path, luria_env.get("key")):
                    if secret:
                        msg = msg.replace(str(secret), "<key>")
                reasons.append(f"entry {entry.get('name', idx)!r} failed: {msg[:300]}")
    finally:
        try:
            os.remove(key_path)
        except OSError:
            pass
    return runs


def _sheet_fetch_accessions(sheet_path: str, entry: dict | None = None,
                            catalog_key: str = "") -> list[str]:
    """The SRA/ENA accessions the staged samplesheet asks to fetch (its blank-fastq rows).
    Only a FASTQ sheet is ever fetched for: a FASTA, matrix or BAM row has no fastq_1, and its
    accession names the archived record, not reads to download in its place. A read column the
    pipeline renames (eager's R1) is read under its generic name, fastq_1."""
    if entry is not None and not input_kind(entry).fetchable:
        return []
    try:
        rows = read_samplesheet(sheet_path)
    except OSError:
        return []
    from ..seqera.emitter import PIPELINE_COLUMN_ALIASES
    renamed = {actual: generic for generic, actual in
               (PIPELINE_COLUMN_ALIASES.get(catalog_key) or {}).items()
               if generic in ("fastq_1", "fastq_2")}
    if renamed:
        rows = [{renamed.get(k, k): v for k, v in row.items()} for row in rows]
    return needs_fetch_accessions(rows)


def _input_column(catalog_key: str, entry: dict) -> str | None:
    """The sheet column holding a single-file kind's path, after the pipeline's alias."""
    from ..seqera.emitter import PIPELINE_COLUMN_ALIASES
    generic = input_kind(entry).path_column
    return (PIPELINE_COLUMN_ALIASES.get(catalog_key) or {}).get(generic, generic) if generic else None


# The Luria calls made after sbatch are bookkeeping; a stalled shared filesystem must not hold
# the submit (and the chat turn) hostage for a run that is already queued.
_LABEL_SSH_TIMEOUT_S = 60


def _write_launch_labels(luria_env, key_path, *, working, run_dir, work_dir, pipeline,
                         revision, job_id, accessions) -> None:
    """After sbatch: the run's nessie_status/ labels, then the current cleanup script in
    <working>/bin/. Best-effort: a submitted run never fails here. Without launched.txt the
    run stays unlabelled, and the cleanup never deletes an unlabelled run's work folder. The
    label writes and the script staging are independent: a failure in one does not skip the
    other."""
    tmp_files: list[str] = []
    try:
        launched = launched_label(run_dir=run_dir, work_dir=work_dir, pipeline=pipeline,
                                  revision=revision, slurm_job_id=job_id, accessions=accessions)
        for name, text in (("launched.txt", launched), ("README.txt", STATUS_README)):
            tmp = _write_temp(text, prefix="status_", suffix=".txt")
            tmp_files.append(tmp)
            scp_file(luria_env, tmp, f"{run_dir}/{STATUS_DIR}/{name}", key_path=key_path,
                     timeout=_LABEL_SSH_TIMEOUT_S)
    except Exception:  # bookkeeping must never fail a submitted run
        log.exception("status labels failed for %s", run_dir)
    finally:
        for tmp in tmp_files:
            try:
                os.remove(tmp)
            except OSError:
                pass
    try:
        ssh_run(luria_env, f"mkdir -p {working}/bin", key_path=key_path,
                timeout=_LABEL_SSH_TIMEOUT_S)
        scp_file(luria_env, str(_CLEANUP_SCRIPT), f"{working}/bin/nessie_cleanup.py",
                 key_path=key_path, timeout=_LABEL_SSH_TIMEOUT_S)
    except Exception:  # the script is refreshed on the next submit, so log and carry on
        log.exception("cleanup script staging failed for %s", working)


def _submit_one(entry, idx, parent, working, luria_env, resources, job_name, key_path,
                samplesheet_local=None, genome=None, launch_params=None, process_args=None,
                reasons=None, user_id=None, extra_files=None):
    reasons = [] if reasons is None else reasons
    name = (entry.get("name") or f"run{idx}").strip() or f"run{idx}"
    pipeline = entry.get("pipeline")
    revision = entry.get("revision")
    if not pipeline or not revision:
        print(f"[LURIA][SUBMIT] entry {name!r} missing pipeline/revision — skipping")
        reasons.append(f"entry {name!r} missing pipeline/revision")
        return None

    # The catalog entry decides the sheet's name (samplesheet.csv or .tsv), what run.sh passes
    # as --input, whether blank rows may be downloaded, and the Nextflow release to run on.
    catalog_key = pipeline_catalog_key(pipeline)
    catalog_entry = NFCORE_PIPELINE_CATALOG.get(catalog_key) or {}
    sheet_name = samplesheet_filename(catalog_entry)

    # Local samplesheet: prefer the explicit path from state; the params.yml the Tower
    # emitter writes points input at a bucket path, so we never trust it here. Fall back
    # to the samplesheet co-located with the launch.yml.
    local_sheet = samplesheet_local
    if not local_sheet or not Path(local_sheet).exists():
        candidate = parent / sheet_name
        if candidate.exists():
            local_sheet = str(candidate)
    if not local_sheet or not Path(local_sheet).exists():
        print(f"[LURIA][SUBMIT] local samplesheet not found for entry {name!r}: {local_sheet!r}")
        reasons.append(f"entry {name!r}: local samplesheet not found")
        return None

    safe = sanitize_job_name(job_name or name)
    run_id = datetime.now().strftime("%y%m%d_%H%M%S") + f"_{idx}"
    remote_run_dir = f"{working}/runs/{safe}_{run_id}"
    work_dir = f"{working}/work/{safe}"
    cache_dir = f"{working}/singularity_cache"
    # Genome is the species-resolved iGenomes key (mouse->GRCm39, human->GRCh38) threaded from
    # configure_run; default to GRCh38 loudly rather than silently mis-aligning a non-human cohort.
    run_genome = genome or "GRCh38"
    if not genome:
        print(f"[LURIA][SUBMIT] entry {name!r}: no resolved genome — defaulting to GRCh38 "
              "(VERIFY the cohort is human before trusting results!)")
    run_genome = luria_run_genome(pipeline, run_genome)

    # run.sh drives the run with explicit --fasta/--gtf for the resolved genome (path > iGenomes;
    # the params.genomes map resolution is unreliable), -params-file params.yml (curated params),
    # and -c luria.config (genomes map for --genome identity + any per-protocol process ext.args
    # the pipeline JSON declares). Stage run.sh + luria.config + params.yml + sheet.
    refs_root = f"{working}/refs"
    accessions = _sheet_fetch_accessions(local_sheet, catalog_entry, catalog_key)
    needs_fetch = bool(accessions)
    if needs_fetch and sheet_name != "samplesheet.csv":
        # fetchngs_helpers.py fill rewrites samplesheet.csv on the cluster and nothing else.
        print(f"[LURIA][SUBMIT] entry {name!r}: {len(accessions)} row(s) need a download, "
              f"which only a samplesheet.csv supports")
        reasons.append(f"entry {name!r}: {len(accessions)} sample(s) have no local FASTQ and "
                       f"would need a download, which the run's {sheet_name} does not support yet")
        return None
    try:
        input_arg = run_input(catalog_entry, local_sheet, _input_column(catalog_key, catalog_entry))
    except (OSError, ValueError) as exc:
        print(f"[LURIA][SUBMIT] entry {name!r}: no usable input: {exc}")
        reasons.append(f"entry {name!r}: no usable input: {exc}")
        return None
    nextflow_version = catalog_entry.get("nextflow_version")
    fastq_cache = f"{working}/fastq_cache"
    # The pre-stage's own pin, not the catalog's fetchngs entry (see FETCHNGS_PRESTAGE_REVISION).
    fetchngs_rev = FETCHNGS_PRESTAGE_REVISION
    # One validated allocation fills both run.sh's #SBATCH -n/--mem and luria.config's
    # executor limits, so Nextflow never schedules more than SLURM gave the job.
    res = validate_resources(resources)
    tmp_files: list[str] = []
    # Which of --genome/--fasta/--gtf this pipeline's schema declares (catalog field);
    # nf-schema rejects or warns on an unrecognised param, depending on the pipeline's
    # validation settings, so they cannot all be passed to every run.
    ref_flags = catalog_entry.get("reference_cli_flags")
    try:
        run_sh = render_run_script(
            job_name=safe, pipeline=pipeline, revision=revision, run_dir=remote_run_dir,
            work_dir=work_dir, singularity_cache=cache_dir, genome=run_genome, resources=res,
            refs_root=refs_root, aligner=(launch_params or {}).get("aligner"), working=working,
            needs_fetch=needs_fetch, fastq_cache=fastq_cache, fetchngs_revision=fetchngs_rev,
            reference_cli_flags=ref_flags, input_arg=input_arg,
            nextflow_version=nextflow_version,
        )
        run_tmp = _write_temp(run_sh, prefix="run_", suffix=".sh"); tmp_files.append(run_tmp)
        # luria.config = genomes map + executor limits + any curated per-protocol process ext.args
        # (its 'protocol_process_args'); process_args comes from the pipeline JSON via
        # tool_submit_to_luria.
        luria_config = (render_luria_config(refs_root, resources=res,
                                            nextflow_version=nextflow_version)
                        + render_process_config(process_args))
        cfg_tmp = _write_temp(luria_config, prefix="luriacfg_", suffix=".config")
        tmp_files.append(cfg_tmp)
        overrides = {**luria_params_overrides(pipeline, run_genome),
                     **luria_resource_params(pipeline, run_genome, refs_root, launch_params)}
        params_yml = _build_params_yml(launch_params, overrides)
        params_tmp = _write_temp(params_yml, prefix="params_", suffix=".yml")
        tmp_files.append(params_tmp)
        # A pipeline that takes its reference per row (nanoseq) gets the run genome's files written
        # into the staged copy; the local sheet stays as built, and its cohort.json is read below.
        sheet_text = Path(local_sheet).read_text(encoding="utf-8")
        staged_text = fill_samplesheet_refs(sheet_text, pipeline, run_genome, refs_root)
        staged_sheet = local_sheet
        if staged_text != sheet_text:
            staged_sheet = _write_temp(staged_text, prefix="samplesheet_", suffix=".csv")
            tmp_files.append(staged_sheet)

        ssh_run(luria_env, f"mkdir -p {remote_run_dir}/{STATUS_DIR} {work_dir}", key_path=key_path)
        scp_file(luria_env, run_tmp, f"{remote_run_dir}/run.sh", key_path=key_path)
        scp_file(luria_env, cfg_tmp, f"{remote_run_dir}/luria.config", key_path=key_path)
        scp_file(luria_env, params_tmp, f"{remote_run_dir}/params.yml", key_path=key_path)
        scp_file(luria_env, staged_sheet, f"{remote_run_dir}/{sheet_name}", key_path=key_path)
        for remote_name, local_path in (extra_files or {}).items():
            scp_file(luria_env, local_path, f"{remote_run_dir}/{remote_name}", key_path=key_path)
        if needs_fetch:
            helper = str(Path(__file__).parent / "fetchngs_helpers.py")
            scp_file(luria_env, helper, f"{remote_run_dir}/fetchngs_helpers.py", key_path=key_path)
        try:
            out = ssh_run(luria_env, f"cd {remote_run_dir} && sbatch run.sh", key_path=key_path)
        except RuntimeError as exc:
            # ssh's own exit 255 is the connection, so Luria may have queued the job; any other exit is sbatch refusing.
            if "ssh failed (255)" in str(exc):
                raise RuntimeError(f"sbatch outcome unknown: {exc}") from exc
            raise
    finally:
        for _tmp in tmp_files:
            try:
                os.remove(_tmp)
            except OSError:
                pass

    m = _JOB_ID_RE.search(out or "")
    job_id = m.group(1) if m else None

    # Best-effort launch bookkeeping: record which D.SEQ samples this run consumed,
    # so reingest never has to guess it back from fastq paths, and who it is for
    # (user_id, the chat's owner; luria_env["user"] is the shared cluster account, not
    # a Django user), so "my run is done" can find it. Must never fail a run the user
    # already paid cluster time for.
    try:
        from NessieAI.ns.reingest.launch_record import read_cohort_sidecar, record_launch
        record_launch(
            run_dir=remote_run_dir, run_name=safe, pipeline=pipeline,
            revision=revision, slurm_job_id=str(job_id or ""), user_id=user_id,
            cohort_entries=read_cohort_sidecar(local_sheet),
        )
    except Exception:  # bookkeeping must never fail a submitted run
        log.exception("launch record failed for %s", remote_run_dir)

    _write_launch_labels(luria_env, key_path, working=working, run_dir=remote_run_dir,
                         work_dir=work_dir, pipeline=pipeline, revision=revision,
                         job_id=str(job_id or ""), accessions=accessions)
    return {
        "job_id": job_id,
        "remote_dir": remote_run_dir,
        "log": f"{remote_run_dir}/{safe}.out",
        "run_name": name,
    }
