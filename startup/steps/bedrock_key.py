"""The Bedrock API key: one file per box, a free AWS check, one command to replace it, and alerts.

The key lives in ``NessieAI/docker/bedrock-proxy/proxy-secret.env``. Compose gives that file to
``bedrock-proxy`` and, after ``docker/nextseek.env``, to the app's two services (``nextseek``,
``web``), so it wins there too and one write updates all three. ``BEDROCK_KEY_EXPIRES`` beside it
dates the key (AWS Bedrock API keys carry no readable expiry; a long-term key is made with an age in
days, 90 on 2026-11-30).

* ``check``: the file has a key, AWS accepts it (ListFoundationModels, a free metadata call), each of
  the three services runs that same key (compared by a sha256 prefix, never the value), and it is not
  near its expiry. A different key left in ``docker/nextseek.env`` is reported: it is no longer read.
* ``set_key``: refuses a key AWS refuses, takes the box's launch lock, backs the file up (0600),
  writes the key and its expiry, and recreates the three services.
* ``alert``: what ``key-check --notify`` emails, once per change and once a day near expiry.

Nothing here prints, logs or returns the key.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from startup.lib.env import read_env, update_env
from startup.lib.layout import PROXY_SECRET_ENV

SECRET = PROXY_SECRET_ENV
APP_ENV = Path("docker") / "nextseek.env"
KEY = "AWS_BEARER_TOKEN_BEDROCK"
EXPIRES = "BEDROCK_KEY_EXPIRES"
SERVICES = ("nextseek", "web", "bedrock-proxy")
LIFETIME_DAYS = 90
WARN_DAYS = 14
_KEY_SHAPE = re.compile(r"^ABSK[A-Za-z0-9+/=]{40,}$")


class KeyRefused(RuntimeError):
    """AWS refused the new key: nothing was written."""


class BoxBusy(RuntimeError):
    """A launch holds the box lock: nothing was written."""


def sha8(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:8] if value else "-"


def aws_check(key: str, region: str, *, opener: Callable = urllib.request.urlopen) -> tuple[bool, str]:
    """Ask AWS, for free, whether it accepts ``key``: (ok, what AWS said, without the key)."""
    req = urllib.request.Request(
        f"https://bedrock.{region}.amazonaws.com/foundation-models?byProvider=anthropic",
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    try:
        opener(req, timeout=20).read()
        return True, "AWS 200 (ListFoundationModels)"
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read() or b"{}")
            said = body.get("Message") or body.get("message") or ""
        except (ValueError, AttributeError):
            said = ""
        return False, f"AWS {exc.code}: {said}".replace(key, "<key>").strip()[:200]
    except (urllib.error.URLError, OSError) as exc:
        return False, f"AWS unreachable: {getattr(exc, 'reason', exc)}"[:200]


@dataclass
class Report:
    failures_: list[str] = field(default_factory=list)
    warnings_: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)

    def failures(self) -> list[str]:
        return list(self.failures_)

    def warnings(self) -> list[str]:
        return list(self.warnings_)

    def lines(self) -> list[str]:
        return ([f"FAIL {f}" for f in self.failures_] + [f"WARN {w}" for w in self.warnings_]
                + [f"ok   {i}" for i in self.info])


def check(repo_root: Path, *, running: Callable[[str], str | None], opener: Callable = urllib.request.urlopen,
          today: dt.date | None = None) -> Report:
    """The key's state on this box. ``running(service)`` returns the sha8 of the key a service runs with,
    or None when it is not running."""
    today = today or dt.date.today()
    secret = read_env(repo_root / SECRET)
    key, region = secret.get(KEY, ""), secret.get("AWS_REGION") or "us-east-1"
    r = Report()
    if not key:
        r.failures_.append(f"no key in {SECRET}")
        return r
    want = sha8(key)
    r.info.append(f"key in {SECRET}: sha8 {want}")
    ok, said = aws_check(key, region, opener=opener)
    (r.info if ok else r.failures_).append(said if ok else f"AWS refuses or cannot be asked: {said}")
    for service in SERVICES:
        got = running(service)
        if got is None:
            r.warnings_.append(f"{service} is not running")
        elif got != want:
            r.failures_.append(f"{service} runs another key (sha8 {got}, file {want}): recreate it")
        else:
            r.info.append(f"{service} runs it")
    stale = read_env(repo_root / APP_ENV).get(KEY, "")
    if stale and stale != key and not stale.startswith("SET_IN"):
        r.warnings_.append(f"{APP_ENV} still holds another key (sha8 {sha8(stale)}), no longer read: blank it")
    raw = secret.get(EXPIRES, "")
    try:
        expires = dt.date.fromisoformat(raw)
    except ValueError:
        r.warnings_.append(f"no {EXPIRES} date in {SECRET}: set it with set-bedrock-key")
        return r
    left = (expires - today).days
    if left < 0:
        r.failures_.append(f"key expired {expires} ({-left} days ago)")
    elif left <= WARN_DAYS:
        r.warnings_.append(f"key expires {expires} ({left} days): make a new one and run set-bedrock-key")
    else:
        r.info.append(f"key expires {expires} ({left} days)")
    return r


def running_sha8(service: str, exec_fn: Callable[[str, list[str]], str]) -> str | None:
    """The sha8 of the key ``service`` runs with, computed inside it, or None when it is not running."""
    try:
        out = exec_fn(service, ["sh", "-c", f'printf %s "${KEY}" | sha256sum | cut -c1-8']).strip()
    except Exception:  # noqa: BLE001 - a stopped service or no compose: reported as not running
        return None
    if not out:
        return None
    return "-" if out == hashlib.sha256(b"").hexdigest()[:8] else out  # the service runs with no key


def alert(state: dict, report: Report, today: dt.date, *, host: str) -> tuple[str | None, dict]:
    """(email subject or None, the new state). Mails once when the check starts failing, once when it
    recovers, and once a day while the key is near or past its expiry."""
    new = dict(state)
    status = "fail" if report.failures() else "ok"
    new["status"] = status
    if status != state.get("status", "ok"):
        return (f"NExtSEEK {host}: Bedrock key check failed" if status == "fail"
                else f"NExtSEEK {host}: Bedrock key check is back to ok"), new
    near = [w for w in report.warnings() + report.failures() if "expire" in w]
    if near and state.get("reminded") != today.isoformat():
        new["reminded"] = today.isoformat()
        return f"NExtSEEK {host}: Bedrock key {near[0]}", new
    return None, new


def relay_refusals(log_text: str) -> list[str]:
    """The relay's marked refusals (``RELAY-REFUSED <method> <path>``, WARNING lines) in ``docker compose logs``
    output. The path is chosen by whoever made the call, so only path characters are kept, 120 at most, before
    it goes into a team email."""
    out = []
    for line in log_text.splitlines():
        i = line.find("RELAY-REFUSED ")
        if i >= 0:
            parts = line[i:].split(" ", 2) + ["", ""]
            method = re.sub(r"[^A-Z]", "", parts[1])[:10]
            path = re.sub(r"[^A-Za-z0-9._:/?=&%-]", "_", parts[2].strip())[:120]
            out.append(f"RELAY-REFUSED {method} {path}")
    return out


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"status": "ok"}


def save_state(path: Path, state: dict) -> None:
    path.write_text(json.dumps(state) + "\n")


def set_key(repo_root: Path, key: str, *, recreate: Callable, opener: Callable = urllib.request.urlopen,
            backup_dir: Path, lock_path: Path, today: dt.date | None = None,
            expires: dt.date | None = None) -> dt.date:
    """Install ``key`` as this box's Bedrock key. Returns its expiry date."""
    key = key.strip()
    if not _KEY_SHAPE.match(key):
        raise ValueError("that is not a Bedrock API key (it starts ABSK)")
    today = today or dt.date.today()
    expires = expires or today + dt.timedelta(days=LIFETIME_DAYS)
    path = repo_root / SECRET
    region = read_env(path).get("AWS_REGION") or "us-east-1"
    ok, said = aws_check(key, region, opener=opener)
    if not ok:
        raise KeyRefused(f"the new key was not installed: {said}")
    with open(lock_path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BoxBusy(f"a launch holds {lock_path}: try again when it ends") from exc
        if path.exists():
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = backup_dir / f"proxy-secret.env.bak-{stamp}"
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(path.read_text())
        update_env(path, {KEY: key, "AWS_REGION": region, EXPIRES: expires.isoformat()})
        path.chmod(0o600)
        recreate(SERVICES)
    return expires
