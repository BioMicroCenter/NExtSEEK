"""One email to the team from this box, the way the deploy skill's team note sends it.

Settings come from the app's environment as compose resolves it (``docker compose config``, which
applies compose's own quoting rules), falling back to a plain read of ``docker/nextseek.env``:
``NEXTSEEK_SMTP_HOST``/``_PORT``/``_USER``/``_PASSWORD``/``_FROM`` and the recipients in
``NESSIE_DIGEST_TO``. One try, no retry; it never raises.
"""
from __future__ import annotations

import json
import smtplib
import ssl
import subprocess
from email.message import EmailMessage
from pathlib import Path
from typing import Callable

from startup.lib.env import read_env


def app_env(repo_root: Path, compose_env: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    try:
        out = subprocess.run(["docker", "compose", "config", "--format", "json"], cwd=repo_root,
                             env=compose_env, capture_output=True, text=True, timeout=60, check=True,
                             stdin=subprocess.DEVNULL).stdout
        env = {k: str(v) for k, v in json.loads(out)["services"]["nextseek"]["environment"].items()
               if v is not None}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        env = {}
    for k, v in read_env(repo_root / "docker" / "nextseek.env").items():
        env.setdefault(k, v)
    return env


def send(subject: str, body: str, env: dict[str, str], *, smtp: Callable = smtplib.SMTP) -> tuple[bool, str]:
    to = (env.get("NESSIE_DIGEST_TO") or "").split()
    host = env.get("NEXTSEEK_SMTP_HOST")
    if not host or not to:
        return False, "no NEXTSEEK_SMTP_HOST or no NESSIE_DIGEST_TO on this box"
    m = EmailMessage()
    m["Subject"], m["To"] = subject, ", ".join(to)
    m["From"] = env.get("NEXTSEEK_SMTP_FROM") or env.get("NEXTSEEK_SMTP_USER") or "nextseek-box"
    m.set_content(body + "\n", cte="8bit")
    try:
        with smtp(host, int(env.get("NEXTSEEK_SMTP_PORT") or 587), timeout=30) as s:
            s.starttls(context=ssl.create_default_context())
            if env.get("NEXTSEEK_SMTP_USER"):
                s.login(env["NEXTSEEK_SMTP_USER"], env.get("NEXTSEEK_SMTP_PASSWORD", ""))
            s.send_message(m)
    except (OSError, smtplib.SMTPException) as exc:
        return False, f"send failed: {type(exc).__name__}"
    return True, f"sent to {len(to)} recipient(s)"
