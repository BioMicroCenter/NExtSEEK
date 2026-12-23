"""Keep a container's `docker logs` before a rebuild removes it.

Docker deletes a container's log with the container, so every step that replaces or removes one
calls here first. The files are `container-logs/<UTC time>-<container>.log.gz` (folder 0700,
files 0600) at the repo root: gitignored, out of the image build context, mounted by no container
and so touched by no ownership pass. A log too long to save in time keeps its last 7 days only, as
`...<container>.last-7-days.log.gz`. Nothing here raises: a rebuild never fails for a log.
A container replaced by hand with docker is not covered.
"""
from __future__ import annotations

import gzip
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from startup.lib.docker_ops import _build_env
from startup.steps.disk_preflight import measure

DOCKER = "docker"
TIMEOUT_S = 120                   # per container, the whole log
RECENT_TIMEOUT_S = 60             # then its last 7 days
MIN_FREE_BYTES = 2 * 1024 ** 3
KEEP_DAYS = 90
NAME_RE = re.compile(r"\d{8}T\d{6}Z-[A-Za-z0-9][A-Za-z0-9_.-]*\.log\.gz")


def _docker(*args: str, **kw) -> str:
    r = subprocess.run([DOCKER, *args], capture_output=True, text=True, timeout=30, **kw)
    if r.returncode:
        raise RuntimeError(f"docker {args[0]} exit {r.returncode}: {r.stderr.strip()[-200:]}")
    return r.stdout.strip()


def save_services(repo_root, env: dict[str, str], services, warn=print) -> None:
    """Save the log of every container, running or stopped, of these compose services."""
    if not services:   # `compose ps` with no name would list the whole stack
        return
    try:
        ids = _docker("compose", "ps", "-a", "-q", *services, cwd=str(repo_root), env=_build_env(env)).split()
    except Exception as exc:  # noqa: BLE001 - never block a rebuild
        warn(f"container logs of {', '.join(services)} not saved: {exc}")
        return
    save_containers(repo_root, ids, warn=warn)


def save_containers(repo_root, ids, warn=print) -> None:
    if not ids:
        return
    folder = Path(repo_root) / "container-logs"
    try:
        if folder.is_symlink():   # never chmod or delete through a link
            raise OSError(f"{folder} is a symlink")
        folder.mkdir(exist_ok=True)
        os.chmod(folder, 0o700)
    except OSError as exc:
        warn(f"container logs not saved: {exc}")
        return
    try:
        _delete_old(folder)
    except OSError as exc:
        warn(f"old container logs not deleted: {exc}")
    for cid in ids:
        try:
            _save_one(folder, cid, warn)
        except Exception as exc:  # noqa: BLE001 - never block a rebuild
            warn(f"log of container {cid[:12]} not saved ({exc}); carrying on")


def _save_one(folder: Path, cid: str, warn) -> None:
    if measure(str(folder)).free_bytes < MIN_FREE_BYTES:
        raise RuntimeError("the disk is low")
    name = _docker("inspect", "-f", "{{.Name}}", cid).lstrip("/")
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", name) or cid[:12]
    stem = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{name}"
    try:
        _stream(folder / f"{stem}.log.gz", [cid], TIMEOUT_S)
    except TimeoutError:
        _stream(folder / f"{stem}.last-7-days.log.gz", ["--since", "168h", cid], RECENT_TIMEOUT_S)
        warn(f"log of {name}: the whole log took over {TIMEOUT_S} s, so only its last 7 days are saved")


def _stream(final: Path, args: list[str], timeout: float) -> None:
    """`docker logs -t <args>` gzipped to `final`, which exists only when the whole stream was written."""
    part = final.with_name(final.name + ".part")
    try:
        with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as raw, \
                gzip.GzipFile(fileobj=raw, mode="wb") as packed, \
                subprocess.Popen([DOCKER, "logs", "-t", *args], stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT) as proc:
            timer = threading.Timer(timeout, proc.kill)
            timer.start()
            try:
                shutil.copyfileobj(proc.stdout, packed)
            finally:
                timer.cancel()
                proc.kill()   # no-op once it has exited; frees us if the copy failed (disk full)
        if proc.returncode < 0:
            raise TimeoutError(f"docker logs did not finish in {timeout} s")
        if proc.returncode:
            raise RuntimeError(f"docker logs exit {proc.returncode}")
        os.replace(part, final)
    finally:
        part.unlink(missing_ok=True)


def _delete_old(folder: Path) -> None:
    """Our own files only: logs past KEEP_DAYS, and `.part` files a killed save left over an hour ago."""
    now = time.time()
    for p in folder.iterdir():
        name = p.name.removesuffix(".part")
        age = KEEP_DAYS * 86400 if name == p.name else 3600
        if NAME_RE.fullmatch(name) and p.is_file() and not p.is_symlink() and p.stat().st_mtime < now - age:
            p.unlink()
