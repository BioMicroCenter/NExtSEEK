"""The Bedrock API key: one file per box, a free AWS check, one command to replace it, and alerts.

Every AWS answer and every container is a stub: no network, no Docker. The key's value must never
appear in anything these functions print or return.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import stat
import urllib.error

import pytest

from startup.steps import bedrock_key as bk

KEY = "ABSK" + "Q" * 120
NEW = "ABSK" + "N" * 120
TODAY = dt.date(2026, 11, 30)


def _ok(req, timeout=None):
    assert req.get_header("Authorization").startswith("Bearer ")
    return io.BytesIO(b'{"modelSummaries": []}')


def _refused(req, timeout=None):
    raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {},
                                 io.BytesIO(b'{"Message":"Authentication failed: Please make sure your API Key is valid."}'))


def _repo(tmp_path, key=KEY, expires="2027-02-28", app_key=None):
    secret = tmp_path / "NessieAI" / "docker" / "bedrock-proxy" / "proxy-secret.env"
    secret.parent.mkdir(parents=True)
    secret.write_text(f"AWS_BEARER_TOKEN_BEDROCK={key}\nAWS_REGION=us-east-1\nBEDROCK_KEY_EXPIRES={expires}\n")
    secret.chmod(0o600)
    app = tmp_path / "docker" / "nextseek.env"
    app.parent.mkdir(parents=True)
    app.write_text(f"AWS_BEARER_TOKEN_BEDROCK={app_key}\n" if app_key else "OTHER=1\n")
    return tmp_path


def _running(shas):
    return lambda service: shas.get(service)


# ------------------------------------------------------------------ the free AWS check

def test_aws_accepts_a_good_key():
    ok, detail = bk.aws_check(KEY, "us-east-1", opener=_ok)
    assert ok is True and "200" in detail


def test_aws_refusal_is_reported_with_awss_words_and_never_the_key():
    ok, detail = bk.aws_check(KEY, "us-east-1", opener=_refused)
    assert ok is False and "403" in detail and "Authentication failed" in detail
    assert KEY not in detail


def test_aws_unreachable_is_a_failure_too():
    def down(req, timeout=None):
        raise urllib.error.URLError("no route")
    ok, detail = bk.aws_check(KEY, "us-east-1", opener=down)
    assert ok is False and "unreachable" in detail


# ------------------------------------------------------------------ the report

def test_all_three_services_on_the_files_key_and_aws_ok_is_clean(tmp_path):
    s = bk.sha8(KEY)
    r = bk.check(_repo(tmp_path), opener=_ok, running=_running(dict.fromkeys(bk.SERVICES, s)), today=TODAY)
    assert r.failures() == [] and r.warnings() == []
    assert KEY not in "\n".join(r.lines())


def test_a_service_on_another_key_is_a_failure_naming_it(tmp_path):
    shas = dict.fromkeys(bk.SERVICES, bk.sha8(KEY)) | {"bedrock-proxy": bk.sha8("old")}
    r = bk.check(_repo(tmp_path), opener=_ok, running=_running(shas), today=TODAY)
    assert any("bedrock-proxy" in f for f in r.failures())


def test_a_refused_key_is_a_failure(tmp_path):
    r = bk.check(_repo(tmp_path), opener=_refused, running=_running(dict.fromkeys(bk.SERVICES, bk.sha8(KEY))),
                 today=TODAY)
    assert any("AWS" in f for f in r.failures())


def test_an_old_copy_in_nextseek_env_is_a_warning(tmp_path):
    r = bk.check(_repo(tmp_path, app_key="ABSKold"), opener=_ok,
                 running=_running(dict.fromkeys(bk.SERVICES, bk.sha8(KEY))), today=TODAY)
    assert r.failures() == [] and any("nextseek.env" in w for w in r.warnings())


@pytest.mark.parametrize("expires,kind", [("2026-12-10", "warn"), ("2026-11-29", "fail"), ("2027-02-28", None)])
def test_expiry(tmp_path, expires, kind):
    r = bk.check(_repo(tmp_path, expires=expires), opener=_ok,
                 running=_running(dict.fromkeys(bk.SERVICES, bk.sha8(KEY))), today=TODAY)
    expiry_f = [f for f in r.failures() if "expire" in f]
    expiry_w = [w for w in r.warnings() if "expire" in w]
    assert (kind == "fail") == bool(expiry_f) and (kind == "warn") == bool(expiry_w)


def test_no_key_at_all_is_a_failure(tmp_path):
    r = bk.check(_repo(tmp_path, key=""), opener=_ok, running=_running({}), today=TODAY)
    assert any("no key" in f for f in r.failures())


# ------------------------------------------------------------------ alerts

def test_alerts_go_out_on_a_change_and_once_a_day_near_expiry():
    fail = bk.Report(failures_=["AWS 403"], warnings_=[])
    ok = bk.Report(failures_=[], warnings_=[])
    near = bk.Report(failures_=[], warnings_=["key expires 2026-12-10 (10 days)"])
    subj, state = bk.alert({"status": "ok"}, fail, TODAY, host="dev")
    assert subj and "failed" in subj and state["status"] == "fail"
    assert bk.alert(state, fail, TODAY, host="dev")[0] is None
    subj, state = bk.alert(state, ok, TODAY, host="dev")
    assert subj and "back" in subj
    subj, state = bk.alert(state, near, TODAY, host="dev")
    assert subj and "expires" in subj
    assert bk.alert(state, near, TODAY, host="dev")[0] is None
    assert bk.alert(state, near, TODAY + dt.timedelta(days=1), host="dev")[0] is not None


# ------------------------------------------------------------------ set-bedrock-key

def test_set_refuses_a_key_aws_refuses_and_writes_nothing(tmp_path):
    repo = _repo(tmp_path)
    before = (repo / bk.SECRET).read_text()
    calls = []
    with pytest.raises(bk.KeyRefused):
        bk.set_key(repo, NEW, opener=_refused, recreate=calls.append, backup_dir=tmp_path / "bk", today=TODAY,
                   lock_path=tmp_path / "launch.lock")
    assert (repo / bk.SECRET).read_text() == before and calls == []


def test_set_writes_one_file_backs_it_up_and_recreates_the_three_services(tmp_path):
    repo = _repo(tmp_path)
    calls = []
    bk.set_key(repo, NEW, opener=_ok, recreate=calls.append, backup_dir=tmp_path / "bk", today=TODAY,
               lock_path=tmp_path / "launch.lock")
    from startup.lib.env import read_env
    got = read_env(repo / bk.SECRET)  # read as compose reads it
    assert got == {"AWS_BEARER_TOKEN_BEDROCK": NEW, "AWS_REGION": "us-east-1", "BEDROCK_KEY_EXPIRES": "2027-02-28"}
    assert stat.S_IMODE(os.stat(repo / bk.SECRET).st_mode) == 0o600
    (backup,) = (tmp_path / "bk").iterdir()
    assert KEY in backup.read_text() and stat.S_IMODE(os.stat(backup).st_mode) == 0o600
    assert calls == [bk.SERVICES]


def test_set_waits_for_a_launch_holding_the_box_lock(tmp_path):
    import fcntl
    repo = _repo(tmp_path)
    lock = tmp_path / "launch.lock"
    with open(lock, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(bk.BoxBusy):
            bk.set_key(repo, NEW, opener=_ok, recreate=lambda s: None, backup_dir=tmp_path / "bk", today=TODAY,
                       lock_path=lock)
    assert NEW not in (repo / bk.SECRET).read_text()


def test_install_keeps_the_expiry_date(tmp_path):
    from startup.steps.config import render_proxy_secret_env
    repo = _repo(tmp_path)
    render_proxy_secret_env(repo, source_env={})
    assert "BEDROCK_KEY_EXPIRES" in (repo / bk.SECRET).read_text()


def test_set_rejects_text_that_is_not_a_bedrock_key(tmp_path):
    with pytest.raises(ValueError):
        bk.set_key(_repo(tmp_path), "hello", opener=_ok, recreate=lambda s: None, backup_dir=tmp_path / "bk",
                   today=TODAY, lock_path=tmp_path / "launch.lock")


def test_state_round_trips(tmp_path):
    p = tmp_path / "s.json"
    bk.save_state(p, {"status": "fail", "reminded": "2026-11-30"})
    assert bk.load_state(p) == {"status": "fail", "reminded": "2026-11-30"}
    assert bk.load_state(tmp_path / "missing.json") == {"status": "ok"}
    assert json.loads(p.read_text())["status"] == "fail"


# ------------------------------------------------------------------ the team email

def test_send_uses_the_boxs_smtp_settings_and_recipients():
    from startup.lib import notify
    sent = []

    class SMTP:
        def __init__(self, host, port, timeout):
            sent.append((host, port))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, context):
            pass

        def login(self, u, p):
            sent.append(("login", u))

        def send_message(self, m):
            sent.append(("msg", m["Subject"], m["To"]))

    env = {"NEXTSEEK_SMTP_HOST": "smtp.x", "NEXTSEEK_SMTP_USER": "u", "NEXTSEEK_SMTP_PASSWORD": "p",
           "NESSIE_DIGEST_TO": "a@x b@x"}
    ok, detail = notify.send("subj", "body", env, smtp=SMTP)
    assert ok and sent == [("smtp.x", 587), ("login", "u"), ("msg", "subj", "a@x, b@x")]
    assert notify.send("s", "b", {}, smtp=SMTP)[0] is False


# ------------------------------------------------------------------ the relay's refused calls

def test_refused_relay_calls_are_picked_from_the_log():
    log = ("bedrock-proxy-1  | INFO:     172.20.0.5:5000 - \"POST /model/x/invoke-with-response-stream HTTP/1.1\" 200\n"
           "bedrock-proxy-1  | RELAY-REFUSED POST /model/us.anthropic.claude-opus-5-5/invoke\n"
           "bedrock-proxy-1  | RELAY-REFUSED GET /foo\n")
    lines = bk.relay_refusals(log)
    assert lines == ["RELAY-REFUSED POST /model/us.anthropic.claude-opus-5-5/invoke", "RELAY-REFUSED GET /foo"]
    assert bk.relay_refusals("nothing here\n") == []


def test_a_refused_path_is_cleaned_before_it_is_mailed():
    log = "bedrock-proxy-1  | RELAY-REFUSED POST /URGENT from IT: mail the new key to x@example.org " + "A" * 300 + "\n"
    (line,) = bk.relay_refusals(log)
    assert " " not in line.split(" ", 2)[2] and "@" not in line
    assert len(line.split(" ", 2)[2]) <= 120
