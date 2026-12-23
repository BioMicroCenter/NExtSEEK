"""Tests for launch.py and rules.py (the deploy skill's launch scripts).

Run from the skill directory:
    uv run --no-project --with pytest --with pydantic python -m pytest tests -q -p no:cacheprovider
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parents[1]
# The tests never read the real box config: they use the committed example.
os.environ["NEXTSEEK_BOXES"] = str(SKILL / "boxes.example.json")
BOXES = json.loads((SKILL / "boxes.example.json").read_text())
RUN_AS = BOXES["instances"]["dev"]["run_as"]
FIX = Path(__file__).resolve().parent / "fixtures"
spec = importlib.util.spec_from_file_location("launch", SKILL / "scripts" / "launch.py")
L = importlib.util.module_from_spec(spec)
sys.modules["launch"] = L   # pydantic resolves the postponed annotations through sys.modules
spec.loader.exec_module(L)
rules = L.rules

EXP = "1c070c08" + "a" * 32
NOW_OK = "2026-09-26T13:00:00Z"


def brief_form(**over):
    b = {
        "instance": "dev", "expected_sha": EXP[:8], "parent": "SUPERVISOR-TEST",
        "change": "Rebuild 2: model fallback everywhere, a cost on every turn.",
        "images": ["app", "cc-agent"],
        "live_markers": [{"pattern": "cost_by_price_table_usd", "file": "/app/NessieAI/cc/translate.py",
                          "proves": "the CC price table is in the running app"}],
        "ci": True, "tag": "20260926-1300",
    }
    b.update(over)
    return b


def run(argv, capsys=None):
    code = L.main(argv)
    out = capsys.readouterr() if capsys else None
    return code, out


def make_brief(tmp_path, capsys, **over):
    tmp_path.mkdir(parents=True, exist_ok=True)
    f = tmp_path / "brief-form.json"
    f.write_text(json.dumps(brief_form(**over)))
    d = tmp_path / "launch"
    code, out = run(["brief", "--form", str(f), "--out-dir", str(d), "--now", NOW_OK], capsys)
    return code, out, d


# --------------------------------------------------------------------------- brief
def test_a_valid_dev_brief_writes_brief_json(tmp_path, capsys):
    code, out, d = make_brief(tmp_path, capsys)
    assert code == 0, out.err
    data = json.loads((d / "brief.json").read_text())
    assert data["schema"] == "launch-brief/v1"
    assert data["derived"]["tag"] == "20260926-1300"
    assert data["derived"]["images"] == ["app", "cc-agent"]
    assert data["derived"]["report_to"] == "SUPERVISOR-TEST"
    assert "REPORT_TO: SUPERVISOR-TEST" in out.out


def test_parent_must_be_stated_even_as_null(tmp_path, capsys):
    f = tmp_path / "b.json"
    b = brief_form()
    del b["parent"]
    f.write_text(json.dumps(b))
    code, out = run(["brief", "--form", str(f), "--out-dir", str(tmp_path / "d"), "--now", NOW_OK], capsys)
    assert code == 2 and "'parent' is required" in out.err


def test_parent_null_means_the_report_stays_with_the_launcher(tmp_path, capsys):
    code, out, d = make_brief(tmp_path, capsys, parent=None)
    assert code == 0
    assert json.loads((d / "brief.json").read_text())["derived"]["report_to"] == "self"


@pytest.mark.parametrize("over,needle", [
    ({"expected_sha": "zzz"}, "expected_sha"),
    ({"images": ["app", "nginx"]}, "images"),
    ({"allowed_extras": ["reboot the box"]}, "unknown extras"),
    ({"tag": "tonight"}, "tag must look like"),
])
def test_schema_errors_exit_2_and_name_the_field(tmp_path, capsys, over, needle):
    code, out, _ = make_brief(tmp_path, capsys, **over)
    assert code == 2 and needle in out.err


def _cases_file(tmp_path, family="sample_search", vid="ss.q1"):
    p = tmp_path / "cases.json"
    p.write_text(json.dumps({"families": {family: {"description": "x", "variants": [
        {"id": vid, "family": family, "name": "q", "turns": [{"label": "main", "query": "How many?",
         "pass_criteria": [{"field": "last_reply", "op": "nonempty", "value": None}]}]}]}}}))
    return str(p)


@pytest.mark.parametrize("over_fn,needle", [
    (lambda t: {"instance": "prod", "nessie": {"cases": [{"file": _cases_file(t), "cc_turns_estimate": 1}]},
                "paid": {"approved": True, "budget_usd": 5, "approved_by": "operator"}},
     "prod_nessie: true"),
    (lambda t: {"nessie": {"cases": [{"file": _cases_file(t), "cc_turns_estimate": 1}]}}, "is paid"),
    (lambda t: {"nessie": {"cases": [{"file": _cases_file(t), "cc_turns_estimate": 30}]},
                "paid": {"approved": True, "budget_usd": 5, "approved_by": "operator"}}, "over the budget"),
    (lambda t: {"images": ["bedrock-proxy", "app"]}, "bedrock-proxy rebuild ok"),
    (lambda t: {"instance": "local"}, "off on this workstation"),
    (lambda t: {"prod_nessie": True}, "contradictory"),
    (lambda t: {"allowed_extras": ["seek restart ok"], "ruled_out": ["seek restart ok"]},
     "both allowed and ruled out"),
    (lambda t: {"instance": "prod", "prod_nessie": True,
                "nessie": {"cases": [{"file": _cases_file(t, "entity_write", "ew.q1"), "cc_turns_estimate": 0}]},
                "paid": {"approved": True, "budget_usd": 5, "approved_by": "operator"}}, "never on prod"),
    (lambda t: {"waivers": [{"check": "origin_match", "reason": "operator said fine"}]}, "cannot be waived"),
    (lambda t: {"instance": "prod", "migrations_expected": True}, "db backup ok"),
])
def test_stop_rules_exit_5_with_the_exact_problem(tmp_path, capsys, over_fn, needle):
    code, out, d = make_brief(tmp_path, capsys, **over_fn(tmp_path))
    assert code == 5, out
    assert needle in out.err
    # written for the report only; every later step refuses it
    assert json.loads((d / "brief.json").read_text())["verdict"] == "stop"
    code, out = run(["preflight-script", "--brief", str(d / "brief.json")], capsys)
    assert code == 5 and "was refused" in out.err


@pytest.mark.parametrize("now,ok", [
    ("2026-09-26T06:30:00Z", False),   # inside the graph sync window
    ("2026-09-26T05:40:00Z", False),   # would run into it
    ("2026-09-26T05:00:00Z", True),    # the 04:00Z-12:00Z dump window is gone (timeout 1h + --single-transaction, 2026-10-12)
    ("2026-09-26T10:00:00Z", True),
    ("2026-09-26T12:05:00Z", True),
    ("2026-09-26T22:00:00Z", True),
])
def test_the_dev_time_windows(tmp_path, capsys, now, ok):
    f = tmp_path / "b.json"
    f.write_text(json.dumps(brief_form()))
    code, out = run(["brief", "--form", str(f), "--out-dir", str(tmp_path / "d"), "--now", now], capsys)
    assert (code == 0) is ok, out
    if not ok:
        assert code == 6 and "WINDOW" in out.err


def test_the_graph_sync_window_covers_01_45_to_02_45_eastern_in_summer_and_winter():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    (w,) = [w for w in rules.INSTANCES["dev"].windows if "graph sync" in w.why]
    for month in (1, 7):
        for hm in ((1, 45), (2, 45)):
            utc = datetime(2026, month, 15, *hm, tzinfo=ZoneInfo("America/New_York")).astimezone(ZoneInfo("UTC"))
            assert w.start_utc <= (utc.hour, utc.minute) <= w.end_utc


def test_prod_has_no_dev_windows(tmp_path, capsys):
    code, out, _ = make_brief(tmp_path, capsys, instance="prod")
    f = tmp_path / "b.json"
    f.write_text(json.dumps(brief_form(instance="prod")))
    code, out = run(["brief", "--form", str(f), "--out-dir", str(tmp_path / "p"),
                     "--now", "2026-09-26T05:00:00Z"], capsys)
    assert code == 0, out.err


def test_an_existing_brief_is_not_overwritten(tmp_path, capsys):
    make_brief(tmp_path, capsys)
    code, out, _ = make_brief(tmp_path, capsys)
    assert code == 3


# --------------------------------------------------------------------------- preflight
def good_preflight(**kv):
    base = {
        "utc": "2026-09-26T13:01:00Z", "disk_free_gb": "112", "mem_available_gib": "20",
        "swap_total_gib": "3", "swap_used_gib": "0", "busy": "none", "branch": "dev",
        "head": "926be1e3" + "b" * 32, "head_subject": "fix: a thing", "fetch": "ok",
        "expected": EXP, "origin": EXP, "origin_match": "yes", "ff": "yes", "range_count": "12",
        "nextseek_env": "ok", "ci_env_keys": "CI_SMOKE_PASS,CI_SMOKE_USER,CI_WRITE_PASS,CI_WRITE_USER,",
        "http": "200", "labs_source": "present", "box_lock": "free", "done": "yes",
    }
    base.update(kv)
    lines = [f"KV {k}={v}" for k, v in base.items()]
    lines += ["DIRTY ?? logs/",
              "DIRTY  M NessieAI/chat_nextseek/src/chat_nextseek/context/projects_db.json",
              "CONTAINER nextseek status=running oom=false restarts=0 started=2026-09-25T12:39:20Z",
              "CONTAINER seek status=running oom=false restarts=0 started=2026-09-14T19:41:23Z",
              "TMUX 0: 3 windows (created Mon Sep 14 15:01:48 2026)",
              "MEM seek 7.7GiB / 16GiB"]
    return "\n".join(lines) + "\n"


def preflight(tmp_path, capsys, text, **brief_over):
    code, out, d = make_brief(tmp_path, capsys, **brief_over)
    assert code == 0, out.err
    (d / "preflight.out").write_text(text)
    code, out = run(["preflight", "--brief", str(d / "brief.json")], capsys)
    return code, out, d


def test_preflight_script_renders_clean_for_both_boxes(tmp_path, capsys):
    for inst, needle in (("dev", "labs_source"), ("dev2", "labs_source"), ("prod", "compose_config")):
        code, out, d = make_brief(tmp_path / inst, capsys, instance=inst)
        assert code == 0
        code, out = run(["preflight-script", "--brief", str(d / "brief.json")], capsys)
        assert code == 0 and "@@" not in out.out and needle in out.out and EXP[:8] in out.out
        p = tmp_path / inst / "pre.sh"
        p.write_text(out.out)
        assert subprocess.run(["bash", "-n", str(p)]).returncode == 0


def test_a_healthy_preflight_is_ok(tmp_path, capsys):
    code, out, d = preflight(tmp_path, capsys, good_preflight())
    assert code == 0, out.err
    pf = json.loads((d / "preflight.json").read_text())
    assert pf["verdict"] == "ok" and pf["box_head"].startswith("926be1e3") and pf["range_count"] == 12


@pytest.mark.parametrize("text_fn,check", [
    (lambda: good_preflight(disk_free_gb="12"), "disk"),
    (lambda: good_preflight(origin_match="no"), "origin_match"),
    (lambda: good_preflight(ff="no"), "ff"),
    (lambda: good_preflight(busy="1234 python manage.py graph_sync --full;"), "busy"),
    (lambda: good_preflight(http="502"), "http"),
    (lambda: good_preflight(branch="main"), "branch"),
    (lambda: good_preflight(expected="NOT_FOUND"), "expected"),
    (lambda: good_preflight() + "DIRTY  M nextseek_api/views.py\n", "dirty"),
    (lambda: good_preflight() + "DIRTY_TOUCHED nextseek_api/views.py\n", "dirty_touched"),
    (lambda: good_preflight().replace("oom=false restarts=0 started=2026-09-14", "oom=true restarts=0 started=2026-09-14"), "oom"),
    (lambda: good_preflight() + "TMUX launch-20260926-0900: 1 windows\n", "tmux"),
    (lambda: good_preflight().replace("KV done=yes\n", ""), "complete"),
])
def test_each_stop_row(tmp_path, capsys, text_fn, check):
    code, out, d = preflight(tmp_path, capsys, text_fn())
    assert code == 5, out
    assert f"- {check}:" in out.err


def test_a_seek_worker_kill_with_seek_answering_only_warns(tmp_path, capsys):
    # 2026-09-29: SEEK's cap kills a runaway Puma worker by design; the container stays up and answers
    text = good_preflight().replace("oom=false restarts=0 started=2026-09-14", "oom=true restarts=0 started=2026-09-14")
    text = text.replace("KV done=yes\n", "KV seek_http=200\nKV done=yes\n")
    code, out, d = preflight(tmp_path, capsys, text)
    assert code == 0, out.err
    rows = {r["id"]: r for r in json.loads((d / "preflight.json").read_text())["checks"]}
    assert rows["oom"]["verdict"] == "ok" and rows["seek_worker_oom"]["verdict"] == "warn"


def test_a_seek_kill_still_stops_when_seek_does_not_answer_or_another_container_ooms(tmp_path, capsys):
    base = good_preflight().replace("KV done=yes\n", "KV seek_http=502\nKV done=yes\n")
    text = base.replace("oom=false restarts=0 started=2026-09-14", "oom=true restarts=0 started=2026-09-14")
    code, out, d = preflight(tmp_path / "a", capsys, text)
    assert code == 5 and "- oom:" in out.err
    text = good_preflight().replace("KV done=yes\n", "KV seek_http=200\nKV done=yes\n").replace(
        "CONTAINER nextseek status=running oom=false", "CONTAINER nextseek status=running oom=true")
    code, out, d = preflight(tmp_path / "b", capsys, text)
    assert code == 5 and "- oom:" in out.err


def test_a_waiver_turns_a_stop_into_waived(tmp_path, capsys):
    text = good_preflight().replace("oom=false restarts=0 started=2026-09-14", "oom=true restarts=0 started=2026-09-14")
    code, out, d = preflight(tmp_path, capsys, text,
                             waivers=[{"check": "oom", "reason": "operator: seek OOM on 09-14 is old news"}])
    assert code == 0, out.err
    rows = {r["id"]: r for r in json.loads((d / "preflight.json").read_text())["checks"]}
    assert rows["oom"]["verdict"] == "waived" and "old news" in rows["oom"]["rule"]


def test_missing_labs_source_only_warns_without_an_app_rebuild(tmp_path, capsys):
    code, out, d = preflight(tmp_path, capsys, good_preflight(labs_source="missing"), images=["cc-agent"],
                             live_markers=[])
    assert code == 0, out.err
    code, out, d = preflight(tmp_path / "x", capsys, good_preflight(labs_source="missing"))
    assert code == 5 and "labs_source" in out.err


# --------------------------------------------------------------------------- commits + review
def git_repo(tmp_path, n_commits=3, touch=("nextseek_api/views.py",)):
    r = tmp_path / "repo"
    r.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org"}
    g = lambda *a: subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True, text=True, env=env).stdout
    g("init", "-q", "-b", "dev")
    (r / "README.md").write_text("x\n")
    g("add", "."); g("commit", "-qm", "base")
    base = g("rev-parse", "HEAD").strip()
    for i in range(n_commits):
        path = touch[i % len(touch)]
        (r / path).parent.mkdir(parents=True, exist_ok=True)
        (r / path).write_text(f"{i}\n")
        g("add", "."); g("commit", "-qm", f"change {i} to {path}")
    head = g("rev-parse", "HEAD").strip()
    return r, base, head


def commits_setup(tmp_path, capsys, n=3, touch=("nextseek_api/views.py",), **brief_over):
    repo, base, head = git_repo(tmp_path, n, touch)
    code, out, d = make_brief(tmp_path, capsys, expected_sha=head[:8], **brief_over)
    assert code == 0, out.err
    code, out = run(["commits", "--brief", str(d / "brief.json"), "--repo", str(repo), "--base", base], capsys)
    return code, out, d


def test_commits_lists_the_range_and_derives_images(tmp_path, capsys):
    code, out, d = commits_setup(tmp_path, capsys, images=["app"])
    assert code == 0, out.err
    form = json.loads((d / "commit-review-form.json").read_text())
    assert form["range"]["total"] == 3 and form["range"]["skipped"] == 0
    assert form["derived"]["images_needed"] == ["app"]
    assert form["behaviour_changes"] == [] and form["summary"] is None


def test_more_than_fifty_commits_lists_the_latest_fifty(tmp_path, capsys):
    code, out, d = commits_setup(tmp_path, capsys, n=53, images=["app"])
    assert code == 0, out.err
    form = json.loads((d / "commit-review-form.json").read_text())
    assert form["range"] == {**form["range"], "total": 53, "listed": 50, "skipped": 3}
    assert form["commits"][0]["subject"] == "change 52 to nextseek_api/views.py"
    assert "3 skipped" in out.out


@pytest.mark.parametrize("touch,images,needle", [
    (("NessieAI/docker/cc-runtime/Dockerfile",), ["app"], "needs cc-agent"),
    (("docker/nginx.conf",), ["app"], "(nginx)"),
    (("nextseek_api/migrations/0042_x.py",), ["app"], "(migration)"),
    (("NessieAI/chat_nextseek/src/chat_nextseek/context/projects_db.json",), ["app"], "needs cc-agent"),
    # an ontology file added later is baked like the listed ones (harmo_onto review S7)
    (("NessieAI/chat_nextseek/src/chat_nextseek/context/ontology_new_thing.json",), ["app"], "needs cc-agent"),
])
def test_the_range_and_the_brief_must_agree(tmp_path, capsys, touch, images, needle):
    code, out, d = commits_setup(tmp_path, capsys, touch=touch, images=images)
    assert code == 5 and needle in out.err


def test_the_assay_catalog_file_needs_only_the_app(tmp_path, capsys):
    """min_assays_db.json is no longer baked into the cc-agent image: that agent reads the box's assays live."""
    touch = ("NessieAI/chat_nextseek/src/chat_nextseek/context/min_assays_db.json",)
    code, out, d = commits_setup(tmp_path, capsys, touch=touch, images=["app"])
    assert code == 0, out.err


SEED = "startup/seed/sql/projects_context.curated.sql"


def test_an_acknowledged_flagged_path_does_not_stop_the_launch(tmp_path, capsys):
    for x in "abc":
        (tmp_path / x).mkdir()
    code, out, d = commits_setup(tmp_path / "a", capsys, touch=(SEED,), images=[])
    assert code == 5 and "(seed)" in out.err
    ack = [{"path": SEED, "reason": "operator: curated context seed is wanted"}]
    code, out, d = commits_setup(tmp_path / "b", capsys, touch=(SEED,), images=[], acknowledged_flags=ack)
    assert code == 0, out.err
    assert "acknowledged by the operator" in json.dumps(json.loads((d / "commit-review-form.json").read_text())["derived"]["warnings"])
    # an acknowledgement is per path: another seed file still stops
    code, out, d = commits_setup(tmp_path / "c", capsys, touch=(SEED, "startup/seed/sql/other.sql"), images=[],
                                 acknowledged_flags=ack)
    assert code == 5 and "other.sql" in out.err


def test_a_tracked_nginx_drop_in_warns_to_reload_but_does_not_stop(tmp_path, capsys):
    code, out, d = commits_setup(tmp_path, capsys, touch=("docker/nginx-optional/error-pages.conf",), images=[])
    assert code == 0, out.err
    warnings = json.dumps(json.loads((d / "commit-review-form.json").read_text())["derived"]["warnings"])
    assert "nginx -s reload" in warnings


def test_the_host_copy_of_the_page_warns_to_reinstall_but_does_not_stop(tmp_path, capsys):
    code, out, d = commits_setup(tmp_path, capsys, touch=("docker/host-nginx-restart-page.conf",), images=[])
    assert code == 0, out.err
    warnings = json.dumps(json.loads((d / "commit-review-form.json").read_text())["derived"]["warnings"])
    assert "reinstalls it as root" in warnings


@pytest.mark.parametrize("path, images, flag", [
    ("docker/nginx-optional/error-pages.conf", (), "nginx_reload"),
    ("docker/host-nginx-restart-page.conf", (), "host_nginx"),
    ("docker/scripts/entrypoint.sh", ("app",), None),
    ("docker/scripts/attribute_runtime_healthcheck.py", ("app",), None),
    ("docker/scripts/db/01-ensure-nextseek-db.sh", (), None),
    ("docker/models/all-MiniLM-L6-v2.manifest.json", ("app",), None),
    ("docker/models/fetch_models.py", ("app",), None),
])
def test_docker_folder_paths(path, images, flag):
    rule = rules.rule_for(path)
    assert (rule.images, rule.flag) == (images, flag)
    assert rules.rule_for("docker/nginx-optional/neo4j.conf.example") is None


def test_acknowledged_flags_are_validated(tmp_path, capsys):
    code, out, d = make_brief(tmp_path, capsys, acknowledged_flags=[{"path": SEED, "reason": "x"}])
    assert code == 2 and "reason" in out.err


def test_images_null_derives_from_the_range(tmp_path, capsys):
    code, out, d = commits_setup(tmp_path, capsys, touch=("NessieAI/docker/ns-sidecar/app/x.py", "seek/views.py"),
                                 images=None)
    assert code == 0, out.err
    assert "IMAGES_NEEDED: app, nextseek-sidecar" in out.out


def filled_review(d, drop_one=False):
    form = json.loads((d / "commit-review-form.json").read_text())
    shas = [c["sha"] for c in form["commits"]]
    form["summary"] = "Three edits to the views; one behaviour change, proved live by a smoke test."
    form["behaviour_changes"] = [{
        "id": "BC1", "summary": "views answer faster", "commits": shas[:2] if drop_one else shas[:2],
        "unit_tests": [{"path": "nextseek_api/tests/test_views.py", "lane": "blocking"}],
        "live_check": None, "status": "unit_only", "proposals": ["P1"]}]
    form["no_behaviour_change"] = [] if drop_one else [{"commits": shas[2:], "reason": "docs"}]
    form["proposed_checks"] = [{"id": "P1", "kind": "smoke", "where": "ci/smoke/test_views_live.py",
                                "proves": "the fast path is served", "fails_when": "p95 over 2 s",
                                "cost": "free", "priority": "soon", "covers": ["BC1"]}]
    p = d / "filled.json"
    p.write_text(json.dumps(form))
    return p


def test_review_writes_the_section_and_says_where_it_goes(tmp_path, capsys):
    code, out, d = commits_setup(tmp_path, capsys, images=["app"])
    code, out = run(["review", "--brief", str(d / "brief.json"), "--form", str(filled_review(d))], capsys)
    assert code == 0, out.err
    assert "DELIVER: SendMessage to 'SUPERVISOR-TEST'" in out.out
    md = (d / "commit-review.md").read_text()
    assert "| P1 | smoke |" in md and "## Behaviour changes" in md
    # deterministic: a second render of the same input is byte-identical
    first = md
    code, out = run(["review", "--brief", str(d / "brief.json"), "--form", str(filled_review(d)), "--force"], capsys)
    assert (d / "commit-review.md").read_text() == first


def test_review_refuses_an_unaccounted_commit(tmp_path, capsys):
    code, out, d = commits_setup(tmp_path, capsys, images=["app"])
    code, out = run(["review", "--brief", str(d / "brief.json"), "--form", str(filled_review(d, drop_one=True))], capsys)
    assert code == 2 and "not accounted for" in out.err


@pytest.mark.parametrize("mutate,needle", [
    (lambda f: f["behaviour_changes"][0].update(status="live"), "needs a live_check"),
    (lambda f: f["behaviour_changes"][0].update(proposals=[]), "needs a proposal or an accepted_gap"),
    (lambda f: f["proposed_checks"][0].update(covers=["BC9"]), "unknown behaviour changes"),
    (lambda f: f["behaviour_changes"][0].update(proposals=["P7"]), "does not exist"),
    (lambda f: f["proposed_checks"][0].update(cost="cheap"), "cost"),
])
def test_review_rules(tmp_path, capsys, mutate, needle):
    code, out, d = commits_setup(tmp_path, capsys, images=["app"])
    p = filled_review(d)
    f = json.loads(p.read_text())
    mutate(f)
    p.write_text(json.dumps(f))
    code, out = run(["review", "--brief", str(d / "brief.json"), "--form", str(p)], capsys)
    assert code == 2 and needle in out.err, out.err


# --------------------------------------------------------------------------- runner
def rendered_runner(tmp_path, capsys, **brief_over):
    text = prod_preflight() if brief_over.get("instance") == "prod" else good_preflight()
    code, out, d = preflight(tmp_path, capsys, text, **brief_over)
    assert code == 0, out.err
    code, out = run(["runner", "--brief", str(d / "brief.json")], capsys)
    assert code == 0, out.err
    tag = json.loads((d / "brief.json").read_text())["derived"]["tag"]
    return d, (d / "runner" / f"launch-{tag}-run.sh").read_text()


def test_the_runner_renders_and_parses(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, images=["cc-agent", "app"],
                              allowed_extras=["bedrock-proxy rebuild ok"])
    assert "@@" not in text
    assert f"EXP={EXP}" in text
    assert 'COMPONENTS="app cc-agent"' in text          # rules order, not the brief's
    assert "--no-nessie" in text and "DO_NESSIE=0" in text and "DO_LABS=1" in text
    assert "test_route_is_reachable" in text            # the known dev CI reds
    assert "0545-0745" in text and "0400-1200" not in text  # the stop window (the dump window went 2026-10-12)
    assert "marker nextseek /app/NessieAI/cc/translate.py 'cost_by_price_table_usd'" in text


def test_the_runner_reads_the_web_process_from_the_web_service(tmp_path, capsys):
    """The app image runs as a worker (`nextseek`) and `web` (SPEC-PLAN section 1). What means the
    web process (collectstatic, the CC runner, the boot markers, the labs line) is read from `web`;
    the worker keeps its name, so every other `docker exec nextseek` stays."""
    d, text = rendered_runner(tmp_path, capsys, images=["cc-agent", "app"],
                              allowed_extras=["bedrock-proxy rebuild ok"])
    assert "compose exec -T web uv run manage.py collectstatic" in text
    assert "exec -T nextseek uv run manage.py collectstatic" not in text
    assert "logs --no-log-prefix web" in text and "docker logs nextseek 2>&1 | grep -F '[CONFIG][LABS]'" not in text
    boot = next(ln for ln in text.splitlines() if "CHECK boot_markers" in ln)
    assert "logs --no-log-prefix web" in boot and "docker logs nextseek" in boot   # the worker migrates
    assert "compose exec -T web uv run --no-sync python -c 'from NessieAI.cc import cc_engine" in text
    assert "for s in web cc-spawner;" in text and "CHECK container $s " in text and "compose ps -q $s" in text


def test_the_runner_pins_a_measure_file_on_the_box_before_its_nessie_start(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, images=["cc-agent", "app"],
                              allowed_extras=["bedrock-proxy rebuild ok"])
    i_pin, i_cp, i_start = (text.index(k) for k in ("--emit-cypher", "docker cp -a \"$L/$f\"", "NESSIE_START"))
    assert i_pin < i_cp < i_start                     # pinned file is the one copied and run
    assert "grep -q '\"_measure\"' \"$L/$f\"" in text
    assert "! grep -q '\"_measure\": *{}' \"$L/$f\"" in text   # an empty block has nothing to pin: the file runs
    assert 'NEO4J_PASSWORD="${NEO4J_AUTH#neo4j/}" cypher-shell --access-mode read' in text
    assert ' -p "${NEO4J_AUTH' not in text                     # the password is never on cypher-shell's argv
    assert "--parse-output" in text and "--measured-out" in text and "--pin " in text
    assert 'say "PINNED $f' in text and 'say "FINDING PIN_FAILED $f' in text
    assert "continue" in text[text.index("PIN_FAILED"):i_start]   # a failed pin skips the file
    assert "CI_WRITE_PASS\"" not in text[i_pin:i_cp]            # the pin step never touches the login


def test_a_failed_pin_is_a_finding_so_the_launch_cannot_say_shipped(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, images=["cc-agent", "app"],
                              allowed_extras=["bedrock-proxy rebuild ok"])
    line = re.search(r'say "(FINDING PIN_FAILED [^"]*)"', text).group(1).replace("$f", "x.json")
    assert L.parse_status(line + " 19:10:00\n")["findings"] == [line[len("FINDING "):]]


@pytest.mark.parametrize("measure,warned", [({"c": {"cypher": "RETURN 1"}}, True), ({}, False)])
def test_the_brief_says_a_measure_file_is_re_pinned_and_a_failed_pin_is_a_finding(tmp_path, capsys, measure,
                                                                                    warned):
    p = Path(_cases_file(tmp_path))
    p.write_text(json.dumps({**json.loads(p.read_text()), "_measure": measure}))
    code, out, d = make_brief(tmp_path, capsys, nessie={"cases": [{"file": str(p), "cc_turns_estimate": 1}]},
                              paid={"approved": True, "budget_usd": 5, "approved_by": "operator"})
    assert code == 0, out.err
    warns = " ".join(json.loads((d / "brief.json").read_text())["warnings"])
    assert ("re-pins it" in warns and "FINDING PIN_FAILED" in warns) is warned


def test_the_labs_copy_writes_once_to_the_shared_path_and_restarts_nothing(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, images=["cc-agent", "app"],
                              allowed_extras=["bedrock-proxy rebuild ok"])
    assert "docker compose cp -a /tmp/labs_db.json nextseek:/media/context/labs_db.json" in text
    assert "mkdir -p /media/context" in text
    after = text.split("LABS copied", 1)[1].split("else", 1)[0]
    assert "restart" not in after and "sleep 60" not in after
    assert "stat -c %y /media/context/labs_db.json" in text


def test_every_copy_into_an_app_container_is_archive_mode(tmp_path, capsys):
    """Phase 4: the app containers run as 10001. `cp -a` is what gives a copied-in file the container
    user (checked with docker 2026-10-26: plain cp keeps the host uid, -a gives the container user)."""
    d, text = rendered_runner(tmp_path, capsys, images=["cc-agent", "app"],
                              allowed_extras=["bedrock-proxy rebuild ok"])
    assert "docker compose cp -a /tmp/labs_db.json nextseek:/media/context/labs_db.json" in text
    into = [ln for ln in text.splitlines() if re.search(r"docker( compose)? cp ", ln) and re.search(r" nextseek:/\S+( |$)", ln.split(" cp ", 1)[1]) and not re.search(r" cp \S*nextseek:", ln)]
    assert len(into) == 2 and all(" cp -a " in ln for ln in into), into


def test_a_switchover_rebuilds_agent_sidecar_proxy_then_app_and_checks_ownership(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, images=["cc-agent", "app", "bedrock-proxy", "nextseek-sidecar"],
                              allowed_extras=["bedrock-proxy rebuild ok"])
    fn = _functions(text)
    # the order is a pure function of the rendered component list, sourced from the functions block
    r = subprocess.run(["bash", "-c", f'{fn}\nswitch_order "app cc-agent bedrock-proxy nextseek-sidecar"'],
                       capture_output=True, text=True)
    # the app image is built (and preflighted) first with no restart; the restart is last and its build cached
    assert r.stdout.split() == ["app-build", "cc-agent", "nextseek-sidecar", "bedrock-proxy", "app"], r.stderr
    r = subprocess.run(["bash", "-c", f'{fn}\nswitch_order "app cc-agent"'], capture_output=True, text=True)
    assert r.stdout.split() == ["app-build", "cc-agent", "app"]
    # detection: the running app has no USER while the checked-out Dockerfile names one
    assert "SWITCH=1" in text and ".Config.User" in text and "git show HEAD:Dockerfile" in text
    assert "COMPONENTS=$(echo $(switch_order" in text   # space-joined, one status line
    # after the rebuilds: the ownership CHECK, and the launch stops when it is not clean
    block = text.split("fix-ownership --check", 1)[1].split("fi\n", 1)[0]
    assert "|| stop" in block
    assert text.index("fix-ownership --check") > text.index('for c in $COMPONENTS; do')


def test_the_host_gid_reaches_env_before_the_pull(tmp_path, capsys):
    """Phase 4 compose interpolates ${NEXTSEEK_HOST_GID:?...}: every compose verb after the pull fails without it.
    The old compose ignores the key, so writing it before the fast-forward leaves no window."""
    d, text = rendered_runner(tmp_path, capsys, images=["app"], allowed_extras=[])
    body = text.split("# <<< functions", 1)[1]
    assert body.index("\nhost_gid_env") < body.index("git merge --ff-only")
    box = tmp_path / "box"; box.mkdir()
    (box / ".env").write_text("COMPOSE_PROJECT_NAME=nextseek")          # no final newline
    r = subprocess.run(["bash", "-c", f'ST={box}/st\n{_functions(text)}\ncd {box} && host_gid_env && host_gid_env'],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lines = (box / ".env").read_text().splitlines()
    assert "COMPOSE_PROJECT_NAME=nextseek" in lines and lines.count(f"NEXTSEEK_HOST_GID={os.getgid()}") == 1
    assert "NEXTSEEK_HOST_GID" in (box / "st").read_text()   # said once, in the status file


def test_a_switchover_without_the_agent_and_sidecar_images_stops_before_any_rebuild(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, images=["app"], allowed_extras=[])
    fn = _functions(text)
    for comps, missing in (("app", ["cc-agent", "nextseek-sidecar"]), ("app cc-agent", ["nextseek-sidecar"]),
                           ("app cc-agent nextseek-sidecar", [])):
        r = subprocess.run(["bash", "-c", f'{fn}\nswitch_missing "{comps}"'], capture_output=True, text=True)
        assert r.stdout.split() == missing, (comps, r.stderr)
    block = text.split("if [ $SWITCH = 1 ]; then", 1)[1].split("\nfi\n", 1)[0]
    assert "switch_missing" in block and "stop" in block
    assert block.index("switch_missing") < block.index("COMPONENTS=$(echo $(switch_order")


def test_the_switchover_app_build_step_builds_without_restart_and_keeps_the_first_rollback_line(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, images=["cc-agent", "app"], allowed_extras=["bedrock-proxy rebuild ok"])
    box = tmp_path / "box"; box.mkdir()
    (box / "startup.sh").write_text(
        '#!/bin/bash\necho "$*" >> calls\nn=$(wc -l < calls)\n'
        'echo "  ✓ rollback tag verified: nextseek-nextseek:pre-2026102${n}-1c070c08 (sha256:x)"\n'
        'case "$*" in *--no-restart*) echo "  ✓ app image rebuilt; runtime restart deferred by request";;\n'
        '  *) echo "  ✓ app rebuilt and restarted";; esac\n')
    (box / "startup.sh").chmod(0o755)
    script = (f'ST={box}/st L={box}/l RECREATE_NGINX_ON=app PENDING="app-build app"\n{_functions(text)}\n'
              f'mkdir -p {box}/l && cd {box} && rebuild app-build && rebuild app')
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    calls = (box / "calls").read_text().splitlines()
    assert calls == ["rebuild --component app --no-ci --no-restart", "rebuild --component app --no-ci --recreate-nginx"]
    st = (box / "st").read_text()
    assert [ln.split()[:3] for ln in st.splitlines() if ln.startswith("ROLLBACK")] == [
        ["ROLLBACK", "app", "nextseek-nextseek:pre-20261021-1c070c08"]]   # the old image, from the build-only step
    assert (box / "l" / "app-build.log").is_file() and (box / "l" / f"{rules.LOG_NAME['app']}.log").is_file()


def test_the_post_deploy_checks_prove_web_is_non_root_and_the_spawner_refuses_without_a_token(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, images=["app"], allowed_extras=[])
    assert "CHECK web_uid $(docker compose exec -T web id -u" in text
    assert "CHECK web_no_docker_sock" in text and "/var/run/docker.sock" in text
    sp = text.split("CHECK spawner_untokened", 1)[1].split("fi\n", 1)[0].split("for s in", 1)[0]
    assert "NEXTSEEK_SPAWNER_URL" in sp and "/turns" in sp and "X-Spawner-Token" not in sp
    ins = next(ln for ln in text.splitlines() if "CHECK app_inspect" in ln)
    assert "{{.Config.User}}" in ins and "{{.HostConfig.CapDrop}}" in ins and "{{.HostConfig.SecurityOpt}}" in ins
    assert "for s in web nextseek; do" in text
    # judged: a wrong answer is a finding in the status file
    assert "FINDING non-root check" in text


def test_the_labs_file_is_on_the_volume_before_the_app_rebuild_starts_web(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, images=["cc-agent", "app"],
                              allowed_extras=["bedrock-proxy rebuild ok"])
    loop = text.split('for c in $COMPONENTS; do', 1)[1]
    assert loop.index('[ "$c" = app ] && pre_app') < loop.index('if rebuild "$c"')
    pre = text.split("pre_app(){", 1)[1].split("\n}\n", 1)[0]
    # piped in, not bind-mounted: a bind source is resolved by the daemon and needs :z on an SELinux host
    assert "docker compose run --rm -T --no-deps --entrypoint sh nextseek" in pre
    assert "cat > /media/context/.labs.tmp && mv -f /media/context/.labs.tmp /media/context/labs_db.json" in pre
    assert "< /tmp/labs_db.json" in pre and " -v " not in pre and "-u 0" not in pre


def test_the_paid_step_needs_every_model_id_proven(tmp_path, capsys):
    # 2026-09-28: a refused id silently moves to the fallback (F1), so a paid run needs the green line itself
    from rules import HEALTH_NEEDS
    assert ("model ids reachable", "app") in HEALTH_NEEDS
    d, text = rendered_runner(tmp_path, capsys, images=["app"], allowed_extras=[])
    nessie = text.split("if [ $DO_NESSIE = 1 ]; then", 1)[1]
    assert "grep -qE '✓ model ids reachable'" in nessie.split("docker compose exec", 1)[0]


def _member_brief(tmp_path):
    admin = tmp_path / "cases-admin.json"
    member = tmp_path / "cases-member.json"
    admin.write_text(Path(_cases_file(tmp_path)).read_text())
    member.write_text(Path(_cases_file(tmp_path)).read_text())
    return {"nessie": {"cases": [{"file": str(admin), "cc_turns_estimate": 1},
                                 {"file": str(member), "cc_turns_estimate": 1}]},
            "paid": {"approved": True, "budget_usd": 5, "approved_by": "operator"}}


def test_a_member_cases_file_runs_as_the_non_admin_login(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, **_member_brief(tmp_path))
    names = sorted(p.name for p in (d / "runner").glob("launch-*-cases-*"))
    assert names == ["launch-20260926-1300-cases-1.json", "launch-20260926-1300-cases-2-member.json"]
    block = "case \"$f\" in" + text.split("case \"$f\" in", 1)[1].split("esac", 1)[0] + "esac"
    s = tmp_path / "login.sh"
    s.write_text("CI_SMOKE_USER=smoke CI_WRITE_USER=writer\nfor f in a-cases-1.json a-cases-2-member.json; do\n"
                 f"{block}\necho \"$f $LOGIN $U $PW\"\ndone\n")
    r = subprocess.run(["bash", str(s)], capture_output=True, text=True)
    assert r.stdout.splitlines() == ["a-cases-1.json admin writer CI_WRITE_PASS",
                                     "a-cases-2-member.json member smoke CI_SMOKE_PASS"]
    assert '--user "$U" --password-env "$PW"' in text and '-e "$PW"' in text
    st = L.parse_status("NESSIE_START run=dev-x-cases-2-member utc=2026-10-04T01:19:01Z login=member 01:19:01\n"
                        "NESSIE_START run=dev-x-cases-1 utc=2026-10-04T01:00:01Z 01:00:01\n")
    assert [n["login"] for n in st["nessie"]] == ["member", "admin"]


def test_a_member_cases_file_needs_the_non_admin_login_on_the_box(tmp_path, capsys):
    text = good_preflight(ci_env_keys="CI_WRITE_PASS,CI_WRITE_USER,")
    code, out, d = preflight(tmp_path, capsys, text, **_member_brief(tmp_path))
    assert code == 5 and "- member_login:" in out.err and "CI_SMOKE_USER" in out.err
    code, out, d = preflight(tmp_path / "ok", capsys, good_preflight(), **_member_brief(tmp_path))
    assert code == 0, out.err
    rows = {r["id"]: r for r in json.loads((d / "preflight.json").read_text())["checks"]}
    assert rows["member_login"]["verdict"] == "ok"


def _functions(text):
    return text.split("# >>> functions", 1)[1].split("# <<< functions", 1)[0]


def _header(text):
    return "\n".join(ln for ln in text.split("# >>> functions", 1)[0].splitlines()
                     if re.match(r"^(KNOWN_HEALTH_REDS|KNOWN_CI_REDS|SUMMARY_RED|SUMMARY_DOWN|WINDOWS)=", ln))


def bash_judge(tmp_path, text, log, pending, first_split=0):
    script = tmp_path / "j.sh"
    script.write_text(f"{_header(text)}\nST={tmp_path}/st FIRST_SPLIT={first_split}\n{_functions(text)}\nPENDING='{pending}'\n"
                      f'health_reds "{log}" | while IFS= read -r l; do echo "$(classify "$l")|$l"; done\n')
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return [tuple(x.split("|", 1)) for x in r.stdout.splitlines()]


def test_bash_and_python_judges_agree_on_a_real_app_log(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys)
    log = FIX / "real-app-p3.log"
    b = bash_judge(tmp_path, text, log, "cc-agent")
    known = json.loads((d / "brief.json").read_text())["derived"]["known_health_reds"]
    p = [(L.classify_red(r, {"cc-agent"}, known), r) for r in L.health_reds(log.read_text())]
    assert b == p
    assert ("known", "graph drift: DRIFT: 1 of 43 checks failed: catalog.assistant_investigations") in p
    assert any(c == "known" and r.startswith("no usable GHCR credential") for c, r in p)


def test_a_red_for_a_pending_component_is_expected_and_after_it_is_stale(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys)
    log = tmp_path / "x.log"
    log.write_text("       ✗ cc-agent runtime: STALE: dmac-assistant:poc: node v20 where the checkout \n"
                   "builds FROM node:22\n"
                   "       ✗ app image code: STALE: of 2150 tracked app files, 3 differ\n"
                   "       ✗ something new: broke\n"
                   "       ✗ CI failed: 2 failed, 304 passed\n")
    got = bash_judge(tmp_path, text, log, "cc-agent")
    assert got[0][0] == "pending cc-agent" and got[0][1].endswith("builds FROM node:22")
    assert got[1][0] == "stale app"
    assert got[2][0] == "unexplained"
    assert got[3][0] == "skip"


def judges_bad(tmp_path, text, log, pending, known, first_split=0):
    """The reds that stop, from the runner's bash judge() and from launch.py, with the instance's known reds."""
    funcs = _functions(text)
    script = tmp_path / "jb.sh"
    script.write_text(f"KNOWN_HEALTH_REDS='{L.ere_alternation(known)}'\nSUMMARY_RED='{rules.SUMMARY_RED}'\n"
                      f"SUMMARY_DOWN='{rules.SUMMARY_DOWN}'\nFIRST_SPLIT={first_split}\n"
                      f"ST={tmp_path}/st\n{funcs}\nPENDING='{pending}'\njudge \"{log}\" app\n")
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    reds = [{"text": t, "class": L.classify_red(t, set(pending.split()), known, bool(first_split))}
            for t in L.health_reds(Path(log).read_text())]
    reds = [x for x in reds if x["class"] != "skip"]
    return r.stdout.splitlines(), L.bad_reds(reds), reds


def _known(instance):
    return [k.match for k in rules.INSTANCES[instance].known_reds if k.kind == "health"]


def test_the_rebuild_summary_does_not_stop_when_every_other_red_is_pending(tmp_path, capsys):
    # prod-launch-20261003-2359: the only red was cc-agent context with cc-agent still to rebuild
    d, text = rendered_runner(tmp_path, capsys)
    log = FIX / "real-app-prod-20261003-2359.log"
    b, p, reds = judges_bad(tmp_path, text, log, "cc-agent", _known("prod"))
    assert b == p == []
    assert [x["class"] for x in reds] == ["pending cc-agent", "summary"]


def test_the_rebuild_summary_still_stops_beside_a_stale_or_unexplained_red(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys)
    log = tmp_path / "mixed.log"
    log.write_text((FIX / "real-app-prod-20261003-2359.log").read_text().replace(
        "       ✗ Rebuild finished",
        "       ✗ app image code: STALE: of 2212 tracked app files, 3 differ\n       ✗ Rebuild finished"))
    b, p, _ = judges_bad(tmp_path, text, log, "cc-agent", _known("prod"))
    assert b == p and len(p) == 2
    assert p[0].startswith("app image code: STALE") and p[1].startswith("Rebuild finished but is red")
    # the summary of a rebuild whose app or front door is not up is never excused
    log.write_text("       ✗ Rebuild finished but is red: stack health. The app or front door is not up; see "
                   "DEPLOYMENT.md section 5 (Rollback).\n")
    b, p, _ = judges_bad(tmp_path, text, log, "", _known("prod"))
    assert b == p and len(p) == 1
    # a summary with no other red is not explained by anything, so it still stops
    log.write_text("       ✗ Rebuild finished but is red: stack health. No rollback is needed: the build and "
                   "restart succeeded, only the health judgement is red.\n")
    b, p, _ = judges_bad(tmp_path, text, log, "cc-agent", _known("prod"))
    assert b == p and len(p) == 1 and p[0].startswith("Rebuild finished but is red")


DEV_2010 = FIX / "real-app-dev-20261003-2010.log"


def test_op14_drift_alone_is_known_on_dev_and_stops_on_prod(tmp_path, capsys):
    # dev-launch-20261003-2010: graph sync health red only from the drift OP14 leaves red on dev
    d, text = rendered_runner(tmp_path, capsys)
    b, p, reds = judges_bad(tmp_path, text, DEV_2010, "cc-agent", _known("dev"))
    assert b == p == []
    assert any(x["class"] == "known" and x["text"].startswith("graph sync health") for x in reds)
    b, p, _ = judges_bad(tmp_path, text, DEV_2010, "cc-agent", _known("prod"))
    assert b == p and any(x.startswith("graph sync health") for x in p) and p[-1].startswith("Rebuild finished")


@pytest.mark.parametrize("old,new", [
    # another drift check failed too
    ("in: catalog.assistant_investigations. It", "in: catalog.assistant_investigations, 1.lineage.duplicate_edges. It"),
    # a stale job: its problem line comes before the drift line
    ("           drift run 101 (finished", "           outbox is stale: 2.0 h old against 1.0 h\n           drift run 101 (finished"),
    # an overdue failed run
    ("failed runs: 0 \n(0 overdue)", "failed runs: 1 \n(1 overdue)"),
    # an overdue failing outbox row
    ("failing outbox rows: 0 (0 overdue)", "failing outbox rows: 2 (1 overdue)"),
])
def test_graph_sync_health_still_stops_on_dev_for_anything_but_the_op14_drift(tmp_path, capsys, old, new):
    d, text = rendered_runner(tmp_path, capsys)
    src = DEV_2010.read_text()
    assert old in src
    log = tmp_path / "x.log"
    log.write_text(src.replace(old, new))
    b, p, _ = judges_bad(tmp_path, text, log, "cc-agent", _known("dev"))
    assert b == p and p[0].startswith("graph sync health") and p[-1].startswith("Rebuild finished")


def test_the_off_prod_drift_set_is_the_ci_smoke_one():
    import ast
    src = (SKILL.parents[2] / "ci" / "smoke" / "test_graph_sync_status.py").read_text()
    m = re.search(r"^OFF_PROD_ALLOWED_DRIFT = frozenset\((\{[^}]*\})\)", src, re.M)
    assert m and ast.literal_eval(m.group(1)) == set(rules.OFF_PROD_ALLOWED_DRIFT)


def test_in_window(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys)
    fn = _functions(text)
    for hhmm, expect in (("0500", "0400-1200"), ("1300", ""), ("0200", "0145-0245")):
        s = tmp_path / "w.sh"
        s.write_text(f'WINDOWS="0400-1200 0145-0245"\n{fn}\ndate(){{ echo {hhmm}; }}\nin_window\n')
        r = subprocess.run(["bash", str(s)], capture_output=True, text=True)
        assert r.stdout.strip() == expect


# --------------------------------------------------------------------------- ssh door
def test_ssh_dry_run_builds_one_quoted_remote_command(tmp_path, capsys):
    code, out, d = preflight(tmp_path, capsys, good_preflight())
    (tmp_path / "pre.sh").write_text("echo hi\n")
    code, out = run(["ssh", "--brief", str(d / "brief.json"), "--purpose", "preflight",
                     "--script", str(tmp_path / "pre.sh"), "--dry-run"], capsys)
    assert code == 0
    assert f"sudo -n -u {RUN_AS} bash -l" in out.out
    assert "'echo " in out.out  # the whole remote command is one quoted argument


def test_after_a_failed_connection_the_door_stays_shut(tmp_path, capsys):
    code, out, d = preflight(tmp_path, capsys, good_preflight())
    (d / ".ssh-failed").write_text("preflight: exit 255")
    (tmp_path / "pre.sh").write_text("echo hi\n")
    code, out = run(["ssh", "--brief", str(d / "brief.json"), "--purpose", "read",
                     "--script", str(tmp_path / "pre.sh"), "--dry-run"], capsys)
    assert code == 7 and "One try, then report" in out.err


def test_start_inside_the_window_is_refused(tmp_path, capsys):
    code, out, d = preflight(tmp_path, capsys, good_preflight())
    code, out = run(["ssh", "--brief", str(d / "brief.json"), "--purpose", "start", "--dry-run",
                     "--now", "2026-09-27T06:00:00Z"], capsys)
    assert code == 6


def test_a_second_connection_while_one_is_open_is_refused(tmp_path, capsys):
    import fcntl
    code, out, d = preflight(tmp_path, capsys, good_preflight())
    (d / ".box.lock").touch()
    fd = os.open(d / ".box.lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        (tmp_path / "pre.sh").write_text("echo hi\n")
        code, out = run(["ssh", "--brief", str(d / "brief.json"), "--purpose", "read",
                         "--script", str(tmp_path / "pre.sh"), "--dry-run"], capsys)
        assert code == 7 and "one at a time" in out.err
    finally:
        os.close(fd)


# --------------------------------------------------------------------------- judge + report
STATUS = """START tag=20260926-1300 instance=dev components=app cc-agent 13:00:01
HEAD 1c070c08 Merge fix/cc-leftovers-fallback-pricing 13:00:04
REBUILD app exit=1 13:12:00
ROLLBACK app nextseek-nextseek:pre-20260926T090004-1c070c08 13:12:00
REBUILT app 13:12:00
STATIC exit=0 804 post-processed. 13:12:15
LABS copied 13:12:15
RED app [pending cc-agent] cc-agent runtime: STALE: node v20 13:13:20
RED app [known] graph drift: DRIFT: 1 of 43 checks failed: catalog.assistant_investigations 13:13:20
REBUILD cc-agent exit=0 13:18:00
ROLLBACK cc-agent dmac-assistant:pre-20260926T091320-1c070c08 13:18:00
REBUILT cc-agent 13:18:00
CHECKS CHECK http 200 13:19:30
CI exit=1 13:32:00
CI_RESULT CI failed: 2 failed, 309 passed, 59 skipped, 13 xfailed in 11:02 13:32:00
ALL_DONE 13:32:01
"""
CHECKS = """CHECK http 200
CHECK container nextseek status=running restarts=0 oom=false started=2026-09-26T13:12:30Z
CHECK boot_markers 0
CHECK cc_runner (True, 'ok')
CHECK labs_line [CONFIG][LABS] 40 labs 'source': 'previous_file'
CHECK refresh_marker 2026-09-26 13:14:00.000000000 +0000
CHECK sidecar_ops match
IMAGE nextseek-nextseek:latest 2026-09-26T09:11:00-04:00
MARKER count=2 container=nextseek file=/app/NessieAI/cc/translate.py pattern=cost_by_price_table_usd
CHECK memory available_gib=21
"""
CI_LOG = """       ✓ app + front door: nextseek + nextseek_nginx running
       ✓ cc-agent runtime: node v22.11.0, Claude Code 2.1.282, matplotlib 3.9
       ✗ graph drift: DRIFT: 1 of 43 checks failed:
catalog.assistant_investigations
FAILED ci/smoke/test_reachability.py::test_route_is_reachable[/seek/sample_types/id={sample_type_id}/]
FAILED ci/smoke/test_reachability.py::test_route_is_reachable[/nextseek_api/sample_types/{sample_type_id}/]
====== 2 failed, 309 passed, 59 skipped, 13 xfailed in 662.00s (0:11:02) =======
       ✗ CI failed: 2 failed, 309 passed, 59 skipped, 13 xfailed in 11:02
(readiness 5:22). See DEPLOYMENT.md for the rollback procedure.
"""


def judged(tmp_path, capsys, ci_log=CI_LOG, status=STATUS):
    d, _ = rendered_runner(tmp_path, capsys)
    ev = d / "launch-20260926-1300"
    ev.mkdir()
    (d / "launch-20260926-1300.status").write_text(status)
    (ev / "app.log").write_text((FIX / "real-app-p3.log").read_text())
    (ev / "cc.log").write_text("       ✓ cc-agent image rebuilt; no persistent container to restart\n"
                               "       ✓ cc-agent runtime: node v22.11.0, Claude Code 2.1.282\n")
    (ev / "checks.log").write_text(CHECKS)
    (ev / "static.log").write_text("804 static files post-processed.\n")
    (ev / "ci.log").write_text(ci_log)
    code, out = run(["judge", "--brief", str(d / "brief.json")], capsys)
    assert code == 0, out.err
    return d


def test_judge_writes_facts_and_a_prefilled_form(tmp_path, capsys):
    d = judged(tmp_path, capsys)
    facts = json.loads((d / "facts.json").read_text())
    v = facts["verdict"]
    assert v["on_expected_sha"] and v["every_image_rebuilt"] and v["unexplained_rebuild_reds"] == 0
    assert v["ci_green_apart_from_known"] is True and v["ci_health_reds"] == []
    assert facts["rebuilds"]["app"]["built_from"] == "1c070c08"
    assert facts["ci"]["counts"] == {"failed": 2, "passed": 309, "skipped": 59, "xfailed": 13}
    form = json.loads((d / "report-form.json").read_text())
    assert form["headline"]["verdict"] is None
    assert [f["known"] for f in form["ci"]["failures"]] == [True, True]


def test_a_labs_pre_copy_alone_counts_as_copied(tmp_path, capsys):
    d = judged(tmp_path, capsys, status=STATUS.replace("LABS copied 13:12:15", "LABS pre-copied 13:01:00"))
    labs = next(s for s in json.loads((d / "report-form.json").read_text())["steps"] if s["step"] == "labs")
    assert labs["status"] == "ok"


def fill(d, **over):
    form = json.loads((d / "report-form.json").read_text())
    form["headline"] = {"verdict": "shipped", "line": "on 1c070c08, app and cc-agent rebuilt, CI green apart from the 2 known SEEK reds"}
    form["summary"] = ("The dev box is on 1c070c08 with app and cc-agent rebuilt; CI is green apart from the "
                       "two known SEEK reds; no Nessie in the brief.")
    for k, v in over.items():
        form[k] = v
    p = d / "filled-report.json"
    p.write_text(json.dumps(form))
    return p


def review_done(d):
    # a minimal valid commit review for the report step
    cr = {"schema": "launch-commit-review/v1", "range": {"base": "a" * 40, "head": EXP, "total": 1, "listed": 1, "skipped": 0},
          "derived": {}, "commits": [{"sha": "1c070c08", "full": EXP, "subject": "merge", "date": "2026-09-25",
                                      "merge": True, "files": [], "images": [], "flags": []}],
          "summary": "One merge commit, reviewed.", "behaviour_changes": [],
          "no_behaviour_change": [{"commits": ["1c070c08"], "reason": "merge_commit"}], "proposed_checks": [],
          "validated_at": "x", "deliver_to": "SUPERVISOR-TEST"}
    (d / "commit-review.json").write_text(json.dumps(cr))
    (d / "commit-review.md").write_text("# Commit review\n")


def test_report_renders_deterministically(tmp_path, capsys):
    d = judged(tmp_path, capsys)
    review_done(d)
    code, out = run(["report", "--brief", str(d / "brief.json"), "--form", str(fill(d))], capsys)
    assert code == 0, out.err
    md = (d / "LAUNCH-REPORT.md").read_text()
    assert md.startswith("# Launch dev at 1c070c08: on 1c070c08")
    for section in ("## State", "## Steps", "## Live markers", "## CI", "## Nessie questions",
                    "## Findings", "## Proposals", "## Commit review and proposed CI checks"):
        assert section in md
    code, out = run(["report", "--brief", str(d / "brief.json"), "--form", str(fill(d)), "--force"], capsys)
    assert (d / "LAUNCH-REPORT.md").read_text() == md


def test_report_refuses_an_unfilled_form(tmp_path, capsys):
    d = judged(tmp_path, capsys)
    review_done(d)
    code, out = run(["report", "--brief", str(d / "brief.json")], capsys)
    assert code == 2 and "headline.verdict" in out.err


def test_report_refuses_to_hide_a_red(tmp_path, capsys):
    d = judged(tmp_path, capsys)
    review_done(d)
    p = fill(d)
    f = json.loads(p.read_text())
    f["ci"]["failures"] = f["ci"]["failures"][:1]
    p.write_text(json.dumps(f))
    code, out = run(["report", "--brief", str(d / "brief.json"), "--form", str(p)], capsys)
    assert code == 2 and "exactly the failed test ids" in out.err


def test_shipped_is_refused_when_ci_has_a_new_red(tmp_path, capsys):
    d = judged(tmp_path, capsys, ci_log=CI_LOG.replace(
        "FAILED ci/smoke/test_reachability.py::test_route_is_reachable[/nextseek_api/sample_types/{sample_type_id}/]",
        "FAILED ci/smoke/test_deploy_live.py::test_the_served_chat_bundle_is_the_committed_one"))
    review_done(d)
    p = fill(d)
    f = json.loads(p.read_text())
    for x in f["ci"]["failures"]:
        if not x["known"]:
            x.update(first_error="E  404 on the manifest's JS", caused_by_change="yes")
    p.write_text(json.dumps(f))
    code, out = run(["report", "--brief", str(d / "brief.json"), "--form", str(p)], capsys)
    assert code == 2 and "'shipped' is not allowed" in out.err
    f["headline"]["verdict"] = "shipped_with_findings"
    f["findings"] = [{"severity": "high", "text": "collectstatic did not serve the new bundle",
                      "evidence": ["ci.log"]}]
    p.write_text(json.dumps(f))
    code, out = run(["report", "--brief", str(d / "brief.json"), "--form", str(p)], capsys)
    assert code == 0, out.err


def test_parse_nessie_log_derives_per_case_cost_from_the_running_total():
    got = L.parse_nessie_log((FIX / "real-nessie-tail.log").read_text())
    costs = [c["cost_usd"] for c in got["cases"]]
    assert all(c >= 0 for c in costs)
    assert got["gate"].startswith("GATE:")


def test_left_behind_is_prefilled_and_cannot_be_dropped(tmp_path, capsys):
    d = judged(tmp_path, capsys)
    review_done(d)
    p = fill(d)
    f = json.loads(p.read_text())
    kinds = {x["kind"] for x in f["left_behind"]}
    assert {"tmux_session", "box_folder", "box_file", "image_tag", "local_folder"} <= kinds
    assert any(x["name"].startswith("nextseek-nextseek:pre-") for x in f["left_behind"])
    f["left_behind"] = [x for x in f["left_behind"] if x["kind"] != "image_tag"]
    p.write_text(json.dumps(f))
    code, out = run(["report", "--brief", str(d / "brief.json"), "--form", str(p)], capsys)
    assert code == 2 and "was dropped" in out.err


def test_an_evidence_file_that_does_not_exist_is_refused(tmp_path, capsys):
    d = judged(tmp_path, capsys)
    review_done(d)
    p = fill(d, anomalies=[{"severity": "low", "text": "neo4j near its cap",
                            "evidence": ["checks.log", "neo4j-memory.log", "task 1241"]}])
    f = json.loads(p.read_text())
    f["headline"]["verdict"] = "shipped_with_findings"
    p.write_text(json.dumps(f))
    code, out = run(["report", "--brief", str(d / "brief.json"), "--form", str(p)], capsys)
    assert code == 2 and "neo4j-memory.log" in out.err and "checks.log" not in out.err.split("neo4j")[0]


def test_a_step_the_runner_never_reached_points_at_no_evidence(tmp_path, capsys):
    d, _ = rendered_runner(tmp_path, capsys)
    ev = d / "launch-20260926-1300"
    ev.mkdir()
    (d / "launch-20260926-1300.status").write_text(
        "START tag=20260926-1300 instance=dev components=app cc-agent 13:00:01\n"
        "HEAD 1c070c08 Merge 13:00:04\nREBUILD app exit=2 13:05:00\n"
        "STOPPED: app: no 'app rebuilt and restarted' line 13:05:00\nALL_DONE 13:05:00\n")
    (ev / "app.log").write_text("       ✗ stopped before building: disk under the floor\n")
    code, out = run(["judge", "--brief", str(d / "brief.json")], capsys)
    assert code == 0, out.err
    form = json.loads((d / "report-form.json").read_text())
    steps = {s["step"]: s for s in form["steps"]}
    assert steps["app"]["status"] == "failed" and steps["app"]["evidence"] == ["app.log"]
    assert steps["cc-agent"]["status"] == "stopped" and steps["cc-agent"]["evidence"] == []
    assert steps["ci"]["status"] == "stopped" and steps["ci"]["evidence"] == []


def test_the_brief_prints_every_class_of_problem_at_once(tmp_path, capsys):
    f = tmp_path / "b.json"
    f.write_text(json.dumps(brief_form(images=["bedrock-proxy", "app"])))
    code, out = run(["brief", "--form", str(f), "--out-dir", str(tmp_path / "d"),
                     "--now", "2026-09-26T05:10:00Z"], capsys)
    assert code == 5 and "STOP" in out.err and "WINDOW" in out.err
    assert json.loads((tmp_path / "d" / "brief.json").read_text())["problems"]["window"]


def test_a_refused_brief_can_still_be_reported(tmp_path, capsys):
    code, out, d = make_brief(tmp_path, capsys, images=["bedrock-proxy", "app"])
    assert code == 5
    form = json.loads((SKILL / "examples" / "report-stopped.json").read_text())
    form["steps"] = [{"step": "preflight", "status": "skipped", "evidence": [], "note": "the brief was refused"}]
    form["findings"][0]["evidence"] = ["brief.json"]
    p = tmp_path / "rf.json"
    p.write_text(json.dumps(form))
    code, out = run(["report", "--brief", str(d / "brief.json"), "--form", str(p), "--no-facts"], capsys)
    assert code == 0, out.err
    md = (d / "LAUNCH-REPORT.md").read_text()
    assert "## Why the brief was refused" in md and "bedrock-proxy rebuild ok" in md
    assert "the launch stopped before the runner started" in md


def test_a_stale_preflight_blocks_the_start(tmp_path, capsys):
    code, out, d = preflight(tmp_path, capsys, good_preflight(utc="2026-09-26T09:00:00Z"))
    assert code == 0
    code, out = run(["ssh", "--brief", str(d / "brief.json"), "--purpose", "start", "--dry-run",
                     "--now", "2026-09-26T13:00:00Z"], capsys)
    assert code == 5 and "run it again" in out.err


def test_the_stopped_report_shows_the_checkout_from_the_preflight(tmp_path, capsys):
    text = good_preflight().replace("oom=false restarts=0 started=2026-09-14", "oom=true restarts=0 started=2026-09-14")
    code, out, d = preflight(tmp_path, capsys, text)
    assert code == 5
    p = tmp_path / "rf.json"
    form = json.loads((SKILL / "examples" / "report-stopped.json").read_text())
    form["steps"][0]["evidence"] = ["preflight.json", "preflight.out"]
    p.write_text(json.dumps(form))
    code, out = run(["report", "--brief", str(d / "brief.json"), "--form", str(p), "--no-facts"], capsys)
    assert code == 0, out.err
    md = (d / "LAUNCH-REPORT.md").read_text()
    assert "| Checkout | 926be1e3 fix: a thing (not moved; from the preflight) |" in md
    assert "| oom | seek | stop |" in md


def test_the_filled_example_is_valid():
    ex = json.loads((SKILL / "examples" / "commit-review-filled.json").read_text())
    rv = L.CommitReview.model_validate(ex)
    assert rv.range["total"] == 106 and rv.range["listed"] == 50
    assert len(rv.behaviour_changes) >= 10 and rv.proposed_checks


@pytest.mark.parametrize("mutate,ok,needle", [
    (lambda f, shas: f["behaviour_changes"][0].update(covers_skipped=["abcdef12"]), True, ""),
    (lambda f, shas: f["behaviour_changes"][0].update(covers_skipped=[shas[2]]), False, "put them in commits"),
    (lambda f, shas: f["behaviour_changes"][0].update(covers_skipped=["not-a-sha"]), False, "non-sha"),
    (lambda f, shas: f["behaviour_changes"][0].update(status="needs_fault_injection"), True, ""),
])
def test_skipped_commits_and_fault_injection(tmp_path, capsys, mutate, ok, needle):
    code, out, d = commits_setup(tmp_path, capsys, images=["app"])
    p = filled_review(d)
    f = json.loads(p.read_text())
    mutate(f, [c["sha"] for c in f["commits"]])
    p.write_text(json.dumps(f))
    code, out = run(["review", "--brief", str(d / "brief.json"), "--form", str(p)], capsys)
    assert (code == 0) is ok, out.err
    if not ok:
        assert needle in out.err


# --------------------------------------------------------------------------- box config
def test_missing_box_config_names_the_file(tmp_path, monkeypatch, capsys):
    code, out, d = make_brief(tmp_path, capsys)
    assert code == 0, out.err
    missing = tmp_path / "nope.json"
    monkeypatch.setenv("NEXTSEEK_BOXES", str(missing))
    rules.INSTANCES.clear()
    code, out = run(["preflight-script", "--brief", str(d / "brief.json")], capsys)
    assert code == L.EXIT_INVALID and str(missing) in out.err, out.err


def test_absent_instance_key_is_named(tmp_path, monkeypatch):
    bad = json.loads((SKILL / "boxes.example.json").read_text())
    del bad["instances"]["dev"]["run_as"]
    f = tmp_path / "boxes.json"
    f.write_text(json.dumps(bad))
    monkeypatch.setenv("NEXTSEEK_BOXES", str(f))
    rules.INSTANCES.clear()
    with pytest.raises(rules.BoxesConfigError, match="dev.*run_as"):
        rules.INSTANCES["dev"]


@pytest.mark.parametrize("path, images", [
    ("NessieAI/docker/bedrock-proxy/app/main.py", ("bedrock-proxy",)),
    ("NessieAI/docker/bedrock-proxy/Dockerfile", ("bedrock-proxy",)),
    ("NessieAI/docker/ns-sidecar/__init__.py", ("nextseek-sidecar",)),
    ("NessieAI/docker/ns-sidecar/app/contract.py", ("nextseek-sidecar",)),
    ("docker/cc-spawner/Dockerfile", ("cc-spawner",)),
    ("docker/cc-spawner/spawner.py", ("cc-spawner",)),
    ("docker/cc-spawner/seek_scripts/create.rb", ("cc-spawner",)),
    ("docker/cc-spawner/README.md", ()),
    ("docker/cc-spawner/tests/test_spawner.py", ()),
    ("NessieAI/docker/bedrock-proxy/README.md", ()),
    ("NessieAI/docker/ns-sidecar/README.md", ()),
    ("NessieAI/docker/cc-runtime/docs/nextseek/01-overview.md", ("cc-agent",)),
])
def test_proxy_and_sidecar_rebuild_only_for_their_build_inputs(path, images):
    assert rules.rule_for(path).images == images


# --------------------------------------------------------------------------- the short form
class FakeBox:
    """Stands in for `launch.py ssh`: records every call and plays the box's side."""

    def __init__(self, preflight_text="", fail=None):
        self.calls, self.preflight_text, self.fail = [], preflight_text, fail

    def __call__(self, a):
        self.calls.append(a.purpose)
        if a.purpose == self.fail:
            raise L.Stop(L.EXIT_SSH, [f"the {a.purpose} connection failed"])
        d = Path(a.brief).parent
        if a.purpose == "preflight":
            Path(a.out).write_text(self.preflight_text)
        elif a.purpose == "watch":
            Path(a.out).write_text("ALL_DONE\n")
        elif a.purpose == "pull":
            ev = d / "launch-20260926-1300"
            ev.mkdir(exist_ok=True)
            (d / "launch-20260926-1300.status").write_text(STATUS)
            (ev / "app.log").write_text((FIX / "real-app-p3.log").read_text())
            (ev / "cc.log").write_text("       ✓ cc-agent image rebuilt; no persistent container to restart\n")
            (ev / "checks.log").write_text(CHECKS)
            (ev / "ci.log").write_text(CI_LOG)
        return 0


def _prepare(tmp_path, capsys, monkeypatch, box=None, **brief_over):
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo, base, head = git_repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(repo)], check=True)
    box = box or FakeBox()
    if not box.preflight_text:
        box.preflight_text = good_preflight(expected=head, origin=head, head=base)
    monkeypatch.setattr(L, "cmd_ssh", box)
    f = tmp_path / "brief-form.json"
    f.write_text(json.dumps(brief_form(expected_sha=head[:8], **brief_over)))
    d = tmp_path / "launch"
    code, out = run(["prepare", "--form", str(f), "--out-dir", str(d), "--repo", str(repo), "--now", NOW_OK], capsys)
    return code, out, d, box


def test_prepare_runs_brief_to_commits_and_prints_what_comes_next(tmp_path, capsys, monkeypatch):
    code, out, d, box = _prepare(tmp_path, capsys, monkeypatch)
    assert code == 0, out.err
    assert box.calls == ["preflight"]
    assert "READ-ONLY" in (d / "preflight.sh").read_text() and (d / "commit-review-form.json").is_file()
    assert "OK     disk" in out.out and "COMMIT " in out.out and "change 2 to nextseek_api/views.py" in out.out
    assert "ANNOUNCE (say it before you run start): launch 20260926-1300" in out.out and "free" in out.out
    assert "NEXT: fill" in out.out


def test_prepare_stops_at_the_first_refusal_with_its_code(tmp_path, capsys, monkeypatch):
    # a refused brief: exit 5, and no connection at all
    code, out, d, box = _prepare(tmp_path / "a", capsys, monkeypatch, prod_nessie=True)
    assert code == 5 and "contradictory" in out.err and "STOPPED at brief" in out.out
    assert box.calls == []
    # a refused preflight: exit 5, one connection, no commits step
    box = FakeBox(good_preflight(disk_free_gb="3"))
    code, out, d, box = _prepare(tmp_path / "b", capsys, monkeypatch, box=box)
    assert code == 5 and "- disk:" in out.err and box.calls == ["preflight"]
    assert not (d / "commit-review-form.json").exists()
    # a failed connection: exit 7 and nothing after it
    code, out, d, box = _prepare(tmp_path / "c", capsys, monkeypatch, box=FakeBox(fail="preflight"))
    assert code == 7 and not (d / "preflight.json").exists()


def test_start_reviews_renders_and_starts_and_stops_before_the_box_on_a_bad_form(tmp_path, capsys, monkeypatch):
    code, out, d, box = _prepare(tmp_path, capsys, monkeypatch)
    assert code == 0, out.err
    bad = filled_review(d, drop_one=True)
    code, out = run(["start", "--brief", str(d / "brief.json"), "--form", str(bad)], capsys)
    assert code == 2 and "not accounted for" in out.err and box.calls == ["preflight"]
    assert not (d / "runner").exists()
    code, out = run(["start", "--brief", str(d / "brief.json"), "--form", str(filled_review(d))], capsys)
    assert code == 0, out.err
    assert box.calls == ["preflight", "start"]
    assert "DELIVER: SendMessage to 'SUPERVISOR-TEST'" in out.out and "## Behaviour changes" in out.out
    assert "bash -n clean" in out.out


def test_finish_watches_pulls_and_judges_and_stops_after_a_failed_watch(tmp_path, capsys, monkeypatch):
    code, out, d, box = _prepare(tmp_path, capsys, monkeypatch)
    code, out = run(["start", "--brief", str(d / "brief.json"), "--form", str(filled_review(d))], capsys)
    assert code == 0, out.err
    box.fail = "watch"
    code, out = run(["finish", "--brief", str(d / "brief.json")], capsys)
    assert code == 7 and box.calls[-1] == "watch" and not (d / "facts.json").exists()
    box.fail = None
    code, out = run(["finish", "--brief", str(d / "brief.json")], capsys)
    assert code == 0, out.err
    assert box.calls[-2:] == ["watch", "pull"]
    assert "HEAD on expected sha" in out.out and f"FACTS: {d / 'facts.json'}" in out.out


def test_the_watch_exits_0_once_the_runner_is_done_and_1_before(tmp_path, capsys):
    # `finish` stops at the first non-zero exit, so the watch's exit must say whether the runner finished,
    # not whether a Nessie log happens to exist (a stopped or CI-only launch has none)
    d, _ = rendered_runner(tmp_path, capsys)
    home = tmp_path / "home"
    (home / "launch-20260926-1300").mkdir(parents=True)
    st = home / "launch-20260926-1300.status"
    script = tmp_path / "w.sh"
    script.write_text("sleep(){ :; }\n" + re.sub(r"(?m)^H=\S+;", f"H={home};",
                                                 (d / "runner" / "watch.sh").read_text()))
    st.write_text("START x 00:00:01\nSTOPPED: unexplained red after app: x 00:00:02\nALL_DONE 00:00:02\n")
    assert subprocess.run(["bash", str(script)], capture_output=True).returncode == 0
    st.write_text("START x 00:00:01\n")
    lock = home / "launch.lock"     # a live runner holds the box lock under its own tag
    lock.write_text("tag=20260926-1300 who=x\n")
    holder = subprocess.Popen(["flock", str(lock), "sleep", "30"])
    try:
        import time; time.sleep(0.3)
        assert subprocess.run(["bash", str(script)], capture_output=True).returncode == 1
    finally:
        holder.kill(); holder.wait()


def test_the_sidecar_op_check_applies_only_on_the_sidecar_road(tmp_path, capsys):
    """Approach 1, piece 2: with NEXTSEEK_CC_OPS_ROAD=direct the op tools never touch the sidecar, so a stale sidecar
    is not a finding; a build without the switch always used the sidecar."""
    _, text = rendered_runner(tmp_path, capsys)
    assert 'echo "CHECK ops_road $road"' in text
    assert "test -f /app/NessieAI/cc/ops_road.py" in text
    assert 'echo "CHECK sidecar_ops skipped"' in text
    assert text.index('if [ "$road" = sidecar ]') < text.index('echo "CHECK sidecar_ops match"')


def test_the_checks_parser_reads_the_road():
    ck = L.parse_checks("CHECK ops_road direct\nCHECK sidecar_ops skipped\n")
    assert (ck["ops_road"], ck["sidecar_ops"]) == ("direct", "skipped")


# --------------------------------------------------------------------------- laya_mode (JevLevROUTING)
@pytest.mark.parametrize("inst", ["dev", "dev2", "prod"])
def test_the_laya_mode_kv_is_in_the_preflight_script_on_every_instance(tmp_path, capsys, inst):
    code, out, d = make_brief(tmp_path / inst, capsys, instance=inst)
    assert code == 0
    code, out = run(["preflight-script", "--brief", str(d / "brief.json")], capsys)
    assert "NESSIE_LAYA_SHADOW" in out.out and "NESSIE_LAYA_LIVE" in out.out and "KV laya_mode=" in out.out
    p = tmp_path / inst / "pre.sh"
    p.write_text(out.out)
    assert subprocess.run(["bash", "-n", str(p)]).returncode == 0


@pytest.mark.parametrize("mode", ["shadow=0 live=", "shadow=1 live=", "shadow=unset live=", "unknown"])
def test_laya_mode_passes_for_off_shadow_or_absent(tmp_path, capsys, mode):
    code, out, d = preflight(tmp_path, capsys, good_preflight(laya_mode=mode))
    assert code == 0, out.err
    rows = {r["id"]: r for r in json.loads((d / "preflight.json").read_text())["checks"]}
    assert rows["laya_mode"]["verdict"] == "ok"


@pytest.mark.parametrize("mode", ["shadow=0 live=1", "shadow=1 live=true", "shadow=1 live=20261003-abcdef012345"])
def test_laya_live_stops_unless_the_brief_names_that_revision(tmp_path, capsys, mode):
    code, out, d = preflight(tmp_path, capsys, good_preflight(laya_mode=mode))
    assert code == 5 and "- laya_mode:" in out.err


def test_laya_live_passes_when_the_brief_names_the_revision(tmp_path, capsys):
    mode = "shadow=1 live=20261003-abcdef012345"
    code, out, d = preflight(tmp_path, capsys, good_preflight(laya_mode=mode),
                             laya_live_revision="20261003-abcdef012345")
    assert code == 0, out.err
    code, out, d = preflight(tmp_path / "other", capsys, good_preflight(laya_mode=mode),
                             laya_live_revision="20261004-000000000000")
    assert code == 5 and "- laya_mode:" in out.err


@pytest.mark.parametrize("live_line", ['NESSIE_LAYA_LIVE="20261003-abcdef012345" # go',
                                       "NESSIE_LAYA_LIVE= 20261003-abcdef012345 "])
def test_the_laya_kv_drops_an_inline_comment_and_spaces_as_compose_does(tmp_path, capsys, live_line):
    box = tmp_path / "box"
    (box / "docker").mkdir(parents=True)
    (box / "docker" / "nextseek.env").write_text('NESSIE_LAYA_SHADOW="1"\n' + live_line + "\n")
    kv = subprocess.run(["bash", "-c", L.LAYA_KV], cwd=box, capture_output=True, text=True).stdout.strip()
    assert kv == "KV laya_mode=shadow=1 live=20261003-abcdef012345"
    code, out, d = preflight(tmp_path / "brief", capsys, good_preflight(laya_mode=kv[len("KV laya_mode="):]))
    assert code == 5 and "- laya_mode:" in out.err


def test_a_laya_mode_value_the_rule_cannot_read_is_a_stop(tmp_path, capsys):
    code, out, d = preflight(tmp_path, capsys, good_preflight(laya_mode="shadow=1 live=x # go"))
    assert code == 5 and "- laya_mode:" in out.err


@pytest.mark.parametrize("value,verdict", [('"0"', "ok"), ("0", "ok"), ('"1"', "stop"), ("1", "stop")])
def test_the_prod_posterior_row_reads_a_quoted_value_and_a_real_1_still_stops(tmp_path, capsys, value, verdict):
    box = tmp_path / "box"
    (box / "docker").mkdir(parents=True)
    (box / "docker" / "nextseek.env").write_text(f"NEXTSEEK_POSTERIOR_ROUTING_ENABLED={value}\n")
    line = next(x for x in L.PREFLIGHT_EXTRA["prod"].splitlines() if "posterior_routing" in x)
    kv = subprocess.run(["bash", "-c", line], cwd=box, capture_output=True, text=True).stdout.strip()
    assert kv == "KV posterior_routing=" + value.strip('"')
    code, out, d = preflight(tmp_path / "brief", capsys, good_preflight(posterior_routing=kv.split("=", 1)[1]),
                             instance="prod")
    rows = {r["id"]: r for r in json.loads((d / "preflight.json").read_text())["checks"]}
    assert rows["posterior_routing"]["verdict"] == verdict


# --------------------------------------------------------------------------- prod, tonight's range (deploy_prod, 2026-10-07)
SEED_DUMPS = ("startup/seed/neo4j.cypher.gz", "startup/seed/seek_production.sql.gz")


def test_seed_tooling_and_docs_do_not_flag_but_seed_data_does():
    for p in ("startup/seed/regenerate/run.sh", "startup/seed/regenerate/refresh/box/graph_export.py",
              "startup/seed/README.md"):
        assert rules.rule_for(p).flag is None, p
    for p in (*SEED_DUMPS, "startup/seed/dmac.sql.gz", "startup/seed/sql/assay_context.sql"):
        assert rules.rule_for(p).flag == "seed", p


def prod_preflight(dirty_touched=SEED_DUMPS, seed_touched=SEED_DUMPS, **kv):
    base = good_preflight(compose_config="ok", posterior_routing="unset", **kv)
    lines = ["FILE present NessieAI/docker/bedrock-proxy/proxy-secret.env", "FILE present docker/seek-nginx.conf"]
    lines += [f"DIRTY  M {p}" for p in SEED_DUMPS] + [f"DIRTY_TOUCHED {p}" for p in dirty_touched]
    lines += [f"SEED_TOUCHED {p}" for p in seed_touched]
    return base + "\n".join(lines) + "\n"


def test_prod_preflight_passes_when_the_range_touches_only_the_two_dirty_dumps(tmp_path, capsys):
    code, out, d = preflight(tmp_path, capsys, prod_preflight(), instance="prod")
    assert code == 0, out.err
    rows = {r["id"]: r for r in json.loads((d / "preflight.json").read_text())["checks"]}
    assert rows["seed_touched"]["verdict"] == "ok" and rows["dirty_touched"]["verdict"] == "ok"


def test_prod_preflight_still_stops_on_any_other_dirty_file_the_range_touches(tmp_path, capsys):
    text = prod_preflight(dirty_touched=(*SEED_DUMPS, "dmac/local_settings.py"))
    code, out, d = preflight(tmp_path, capsys, text, instance="prod")
    assert code == 5 and "- dirty_touched:" in out.err
    code, out, d = preflight(tmp_path / "b", capsys, prod_preflight(seed_touched=("startup/seed/dmac.sql.gz",)),
                             instance="prod")
    assert code == 5 and "- seed_touched:" in out.err


def test_the_runner_sets_the_prod_dumps_aside_and_dev_has_nothing_to_set_aside(tmp_path, capsys):
    d, text = rendered_runner(tmp_path / "p", capsys, instance="prod")
    assert f'SET_ASIDE="{" ".join(SEED_DUMPS)}"' in text and "set_aside || stop" in text
    d, text = rendered_runner(tmp_path / "d", capsys)
    assert 'SET_ASIDE=""' in text


def _set_aside_run(tmp_path, dirty, range_touches):
    """Run the runner's set_aside() on a real clone: `dirty` files carry a local edit, `range_touches` change upstream."""
    up = tmp_path / "up"
    up.mkdir()
    g = lambda *a, cwd=up: subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True,
                                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
                                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}).stdout
    g("init", "-q", "-b", "dev")
    for p in SEED_DUMPS:
        (up / p).parent.mkdir(parents=True, exist_ok=True)
        (up / p).write_text("seed v1\n")
    g("add", "."); g("commit", "-qm", "base")
    box = tmp_path / "box"
    subprocess.run(["git", "clone", "-q", str(up), str(box)], check=True)
    for p in range_touches:
        (up / p).write_text("seed v2\n")
    g("commit", "-qam", "refresh"); exp = g("rev-parse", "HEAD").strip()
    g("fetch", "-q", cwd=box)
    for p in dirty:
        (box / p).write_text("live prod dump\n")
    d, text = rendered_runner(tmp_path / "r", None, instance="prod")
    home = tmp_path / "home"
    home.mkdir()
    script = tmp_path / "sa.sh"
    script.write_text(f'cd {box}; H={home}; TAG=t1; EXP={exp}; SET_ASIDE="{" ".join(SEED_DUMPS)}"; ST={home}/st\n'
                      f"{_functions(text)}\nset_aside; echo rc=$?\n")
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True)
    return box, home, r, g


def test_set_aside_copies_the_dirty_dump_resets_it_and_lets_the_pull_through(tmp_path):
    box, home, r, g = _set_aside_run(tmp_path, dirty=SEED_DUMPS, range_touches=SEED_DUMPS)
    assert r.stdout.strip() == "rc=0", r.stderr
    dest = home / "backups" / "seed-dirty-t1"
    for p in SEED_DUMPS:
        assert (dest / Path(p).name).read_text() == "live prod dump\n"
        assert oct((dest / Path(p).name).stat().st_mode & 0o777) == "0o600"
    assert oct(dest.stat().st_mode & 0o777) == "0o700"
    assert (home / "st").read_text().count("SET_ASIDE") == 2
    assert subprocess.run(["git", "-C", str(box), "merge", "--ff-only", "origin/dev"], capture_output=True).returncode == 0


def test_set_aside_leaves_a_dump_the_range_does_not_change_and_a_clean_one_alone(tmp_path):
    box, home, r, g = _set_aside_run(tmp_path, dirty=[SEED_DUMPS[0]], range_touches=[SEED_DUMPS[1]])
    assert r.stdout.strip() == "rc=0", r.stderr
    assert (box / SEED_DUMPS[0]).read_text() == "live prod dump\n"    # dirty, range leaves it: kept
    assert not (home / "backups").exists()                           # the clean one needed nothing


def _recording_box(monkeypatch, preflight_text, log):
    """Replace subprocess.run for ssh/scp/tar only: record every argv, play the box's output; git runs for real."""
    import base64
    real = subprocess.run

    def fake(cmd, **kw):
        if cmd[0] in ("ssh", "scp", "tar"):
            script = ""
            if cmd[0] == "ssh":
                m = re.search(r"echo ([A-Za-z0-9+/=]+) \| base64 -d", cmd[-1])
                script = base64.b64decode(m.group(1)).decode() if m else ""
            log.append({"argv": cmd[:-1] + [cmd[-1][:60] + ("..." if len(cmd[-1]) > 60 else "")] if cmd[0] == "ssh" else cmd,
                        "script": script})
            out = kw.get("stdout")
            if out is not None and hasattr(out, "write"):
                out.write(preflight_text.encode() if "KV done=yes" in script else
                          b"ALL_DONE\n" if "ALL_DONE" in script else b"")
            return subprocess.CompletedProcess(cmd, 0, stderr=b"")
        return real(cmd, **kw)
    monkeypatch.setattr(L.subprocess, "run", fake)


def test_prod_short_form_dry_run_names_every_remote_command_and_touches_no_host(tmp_path, capsys, monkeypatch):
    touch = (*SEED_DUMPS, "startup/seed/regenerate/run.sh", "nextseek_api/migrations/0099_x.py",
             "docker-compose.yml", "nextseek_api/views.py")
    repo, base, head = git_repo(tmp_path, n_commits=6, touch=touch)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(repo)], check=True)
    log: list = []
    _recording_box(monkeypatch, prod_preflight(expected=head, origin=head, head=base), log)
    over = dict(instance="prod", expected_sha=head[:8], images=["app"], migrations_expected=True,
                compose_change_expected=True, allowed_extras=["db backup ok"],
                acknowledged_flags=[{"path": "startup/seed/neo4j.cypher.gz", "reason": "operator: runner sets the dump aside"},
                                    {"path": "startup/seed/seek_production.sql.gz", "reason": "operator: runner sets the dump aside"}])
    f = tmp_path / "brief-form.json"
    f.write_text(json.dumps(brief_form(**over)))
    d = tmp_path / "launch"
    code, out = run(["prepare", "--form", str(f), "--out-dir", str(d), "--repo", str(repo), "--now", NOW_OK], capsys)
    assert code == 0, out.err
    assert "seed_touched" in out.out and "OK     seed_touched" in out.out
    code, out = run(["start", "--brief", str(d / "brief.json"), "--form", str(filled_review(d)),
                     "--now", NOW_OK], capsys)
    assert code == 0, out.err
    code, out = run(["finish", "--brief", str(d / "brief.json")], capsys)
    purposes = [("scp" if e["argv"][0] == "scp" else "tar" if e["argv"][0] == "tar" else "ssh") for e in log]
    assert purposes[:4] == ["ssh", "scp", "ssh", "ssh"], purposes   # preflight, scp runner, start, watch (pull next)
    assert {e["argv"][-2] for e in log if e["argv"][0] == "ssh"} == {BOXES["instances"]["prod"]["ssh_host"]}
    assert not any("sudo" in " ".join(e["argv"]) for e in log)        # prod is a direct login
    runner = next(p for p in (d / "runner").glob("launch-*-run.sh"))
    assert 'INSTANCE=prod' in runner.read_text() and "set_aside || stop" in runner.read_text()
    transcript = tmp_path / "transcript.txt"
    transcript.write_text("\n".join(f"{' '.join(e['argv'])}\n--- remote script ---\n{e['script']}" for e in log))
    if os.environ.get("DEPLOY_DRYRUN_OUT"):
        Path(os.environ["DEPLOY_DRYRUN_OUT"]).write_text(transcript.read_text() + "\n=== runner ===\n" + runner.read_text())


def test_prompt_txt_needs_the_app_image():
    prompt = "NessieAI/chat_nextseek/src/chat_nextseek/prompts/graph_agent.txt"
    assert rules.rule_for(prompt).images == ("app",)
    assert rules.rule_for("ci/pytest-baseline.txt").images == ()


def test_parse_nessie_log_reads_the_case_and_run_cost_columns():
    got = L.parse_nessie_log((FIX / "real-nessie-case-run.log").read_text())
    cases = got["cases"]
    assert len(cases) == 6
    assert cases[0]["id"] == "report.geo_for_those_mice" and cases[0]["cost_usd"] == 0.4725
    assert cases[1]["cost_usd"] == 0.3329 and cases[1]["cost_running_usd"] == 0.8054
    assert cases[0]["elapsed"] == "4m05s" and cases[0]["turn_s"] == 244.3
    # '~$' marks a floor for the case, '>=$' one for the run
    floor = next(c for c in cases if c["id"] == "unsup.method_refusal_not_sticky")
    assert floor["cost_usd"] == 0.0367 and floor["cost_floor"] is True
    assert floor["cost_running_usd"] == 1.3304
    failed = cases[-1]
    assert failed["status"] == "FAIL" and failed["failed"] == "main:last_reply"


def test_parse_nessie_log_reads_unpriced_cells_and_a_fallback_note():
    line = ("[  3/9] SKIP   a.b                                  -                  0.0s  case -         "
            "run $1.0000     1m00s")
    line2 = ("[  4/9] PASS   a.c                                  container_cc       9.0s  case $?        "
             "run >=$1.0000   1m10s  fallback 2")
    got = L.parse_nessie_log(line + "\n" + line2 + "\n")
    assert [c["cost_usd"] for c in got["cases"]] == [None, None]
    assert got["cases"][1]["fallback"] == 2


def test_the_runner_reads_a_rollback_tag_the_rebuild_log_wrapped(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys)
    script = tmp_path / "rb.sh"
    log = FIX / "real-rebuild-wrapped-rollback.log"
    script.write_text(f'{_functions(text)}\nrollback_tag "{log}"\n')
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "rollback tag verified: nextseek-bedrock-proxy:pre-20261015T122302-befd5eb4"


def test_an_nginx_flagged_launch_that_allows_the_recreate_renders_the_flag(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, images=["cc-agent", "app"], nginx_change_expected=True,
                              allowed_extras=["nginx recreate ok"])
    on = re.search(r'^RECREATE_NGINX_ON="(\S+)"$', text, re.M)
    assert on and on.group(1) in ("app", "cc-agent")
    assert "--recreate-nginx" in text and "NGINX_RECREATE" in text


def test_the_nginx_recreate_rides_the_app_rebuild_when_app_is_rebuilt(tmp_path, capsys):
    # nginx.conf proxies to the `web` service, which only the app rebuild creates or replaces: recreating
    # nginx with an earlier component (cc-spawner) points it at nothing until the app rebuild ends.
    d, text = rendered_runner(tmp_path, capsys, images=["cc-spawner", "app", "cc-agent"],
                              nginx_change_expected=True, allowed_extras=["nginx recreate ok"])
    assert re.search(r'^RECREATE_NGINX_ON="app"$', text, re.M)


def test_without_the_extra_the_runner_recreates_nothing(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, images=["cc-agent", "app"], nginx_change_expected=True)
    assert 'RECREATE_NGINX_ON=""' in text


def test_cc_spawner_is_a_component_rebuilt_before_the_app(tmp_path, capsys):
    """Parity with the CLI's `--component cc-spawner`. It goes before app so a new web never
    meets an old spawner API. Rebuilding it cuts a CC turn streaming through it."""
    assert rules.COMPONENTS.index("cc-spawner") < rules.COMPONENTS.index("app")
    assert rules.LOG_NAME["cc-spawner"] == "spawner"
    assert rules.SUCCESS_LINE["cc-spawner"] == "cc-spawner rebuilt and restarted"
    assert "cc-spawner" in rules.STEP_MINUTES
    d, text = rendered_runner(tmp_path, capsys, images=["cc-spawner", "app"],
                              allowed_extras=["bedrock-proxy rebuild ok"])
    assert 'COMPONENTS="cc-spawner app"' in text
    assert "docker inspect -f 'status=" in text and "for k in nextseek nextseek-sidecar dmac-bedrock-proxy;" in text and "for s in web cc-spawner;" in text
    assert "nextseek-cc-spawner:latest" in text
    note = (Path(__file__).resolve().parents[1] / "references" / "dev.md").read_text()
    assert "cuts a CC turn" in note


# ---- the migration rehearsal (before the app restart) ----
def _app_runner(tmp_path, capsys, **over):
    return rendered_runner(tmp_path, capsys, images=["app"], **over)


def test_the_rehearsal_is_rendered_only_when_the_range_has_a_migration(tmp_path, capsys):
    _, off = _app_runner(tmp_path / "a", capsys)
    assert "REHEARSE=0" in off
    _, on = _app_runner(tmp_path / "b", capsys, migrations_expected=True)
    assert "REHEARSE=1" in on


def test_the_commits_step_migration_flag_is_the_second_signal(tmp_path, capsys):
    code, out, d = preflight(tmp_path, capsys, good_preflight(), images=["app"])
    assert code == 0
    (d / "commit-review-form.json").write_text(json.dumps({"derived": {"flags": {"migration": ["x/migrations/0001_a.py"]}}}))
    code, _ = run(["runner", "--brief", str(d / "brief.json")], capsys)
    assert code == 0
    tag = json.loads((d / "brief.json").read_text())["derived"]["tag"]
    assert "REHEARSE=1" in (d / "runner" / f"launch-{tag}-run.sh").read_text()


def test_no_rehearsal_without_an_app_rebuild(tmp_path, capsys):
    _, t = rendered_runner(tmp_path, capsys, images=["cc-agent"], migrations_expected=True)
    assert "REHEARSE=0" in t


def test_the_rehearsal_reads_only_and_keeps_secrets_off_argv(tmp_path, capsys):
    _, t = _app_runner(tmp_path, capsys, migrations_expected=True)
    fn = t.split("rehearse(){", 1)[1].split("# <<< functions", 1)[0]
    assert "--single-transaction --no-data" in fn and "--no-create-info" in fn
    assert "django_migrations django_content_type" in fn
    assert "trap cleanup EXIT" in fn and "rm -f \"$dump\"" in fn and "network rm" in fn
    assert "timeout -k" in fn and "--memory 2g" in fn and "--internal" in fn
    assert "MYSQL_PWD" in fn and "-p\"" not in fn and "-p$" not in fn and "--password" not in fn
    assert "set -x" not in fn.replace("set +x", "")
    # a read of the live db: no write verb is ever sent to it
    live = fn.split("docker compose exec", 1)[1].split("gzip", 1)[0]
    sql = " ".join(re.findall(r'-e "([^"]*)"', live))
    assert sql.lower().startswith("select") and not re.search(r"\b(insert|update|delete|drop|alter|truncate|create)\b", sql, re.I)
    # sh -e: a failed first mysqldump stops the dump instead of loading a cut schema
    assert " db sh -ec '" in live
    # the image comes from the running db container, never from `compose config` (it renders the root password)
    assert "compose config" not in fn


_DOCKER_STUB = r'''#!/bin/bash
echo "$*" >> @T@/calls
case "$1 $2" in "run -d"|"run -i") printf '<%s>' "$@" >> @T@/argv; echo >> @T@/argv;; esac
case "$*" in
  "compose ps -q db") @DBPS@;;
  "inspect -f {{.Image}} dbc1") echo sha256:dbimg;;
  "inspect -f {{range .Config.Cmd}}{{println .}}{{end}} dbc1")   # what docker prints: one per line, then its own newline
    printf -- '--character-set-server=utf8mb4\n--collation-server=utf8mb4_unicode_ci\n--log-error-verbosity=1\n\n';;
  "ps -a --format {{.Names}} --filter name=rehearse-") @LEFT_C@;;
  "network ls --format {{.Name}} --filter name=rehearse-net-") @LEFT_N@;;
  "compose exec"*) printf 'utf8mb4 utf8mb4_unicode_ci\n---\nCREATE TABLE t (a int);\n';;
  "logs --tail 20 rehearse-db-t1") echo "mysqld: the throwaway db said this";;
  "run -i --rm --name rehearse-mig-t1"*) cat > @T@/settings_stdin; @MIGRATE@;;
  "exec nextseek printenv"*) echo dmac;;
  "exec -e MYSQL_PWD"*mysqladmin*) exit 0;;
  "exec -i -e MYSQL_PWD"*) cat > /dev/null;;
esac
exit 0
'''


def _stub_docker(tmp_path, fail_migrate, db_running=True, leftovers=False):
    b = tmp_path / "bin"
    b.mkdir()
    migrate = ("echo 'django.db.utils.OperationalError: (3780, bad fk)'; exit 1" if fail_migrate
               # what migrate prints under the test settings: the schema editor's DEBUG line follows on the same line
               else "echo '  Applying nextseek_api.0032_x...DEBUG:django.db.backends.schema:ALTER TABLE t'; echo ' OK';"
                    " echo '  Applying seek.0004_y... OK'")
    (b / "docker").write_text(
        _DOCKER_STUB.replace("@T@", str(tmp_path)).replace("@MIGRATE@", migrate)
        .replace("@DBPS@", "echo dbc1" if db_running else "true")
        .replace("@LEFT_C@", "printf 'rehearse-db-old\\nrehearse-mig-old\\nmy-rehearse-db-x\\n'" if leftovers else "true")
        .replace("@LEFT_N@", "printf 'rehearse-net-old\\n'" if leftovers else "true"))
    (b / "docker").chmod(0o755)
    return b


def _run_rehearse(tmp_path, capsys, fail=False, **stub):
    _, text = _app_runner(tmp_path, capsys, migrations_expected=True)
    b = _stub_docker(tmp_path, fail, **stub)
    L = tmp_path / "L"; L.mkdir(); H = tmp_path / "H"; (H / "backups").mkdir(parents=True)
    (H / "backups" / "rehearse-old.sql.gz").write_text("a leftover dump")
    script = tmp_path / "r.sh"
    script.write_text(f'TAG=t1; L={L}; H={H}\n{_functions(text)}\nrehearse; echo "rc=$?"\n')
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True, env={**os.environ, "PATH": f"{b}:{os.environ['PATH']}"})
    argv = (tmp_path / "argv").read_text().splitlines() if (tmp_path / "argv").exists() else []
    return r, L, H, (tmp_path / "calls").read_text(), argv


def test_a_green_rehearsal_names_the_applied_migrations_and_cleans_up(tmp_path, capsys):
    r, L, H, calls, _ = _run_rehearse(tmp_path, capsys)
    assert "rc=0" in r.stdout, r.stderr
    log = (L / "rehearsal.log").read_text()
    assert "REHEARSAL-OK applied=nextseek_api.0032_x seek.0004_y" in log and "--- the throwaway db" not in log
    assert "rm -f rehearse-db-t1 rehearse-mig-t1" in calls and "network rm rehearse-net-t1" in calls
    assert not list((H / "backups").iterdir())          # the dump is gone, and the leftover one


def test_the_throwaway_db_runs_the_live_db_image_and_flags_under_a_real_time_limit(tmp_path, capsys):
    r, L, H, calls, argv = _run_rehearse(tmp_path, capsys)
    assert "rc=0" in r.stdout, r.stderr
    db = next(a for a in argv if a.startswith("<run><-d>"))
    assert "<>" not in db                                # no empty argument: mysqld 'Too many arguments'
    # timeout is the container's own entrypoint, so the limit holds with no runner left to enforce it
    assert db.endswith("<--entrypoint><timeout><sha256:dbimg><-k><10><900><docker-entrypoint.sh>"
                       "<--character-set-server=utf8mb4><--collation-server=utf8mb4_unicode_ci><--log-error-verbosity=1>"), db
    assert "<--rm>" not in db                            # the cleanup removes it, after reading its log on a failure
    assert "compose config" not in calls


def test_no_running_live_db_means_no_throwaway_db(tmp_path, capsys):
    r, L, H, calls, argv = _run_rehearse(tmp_path, capsys, db_running=False)
    assert "rc=1" in r.stdout
    assert "no running db container" in (L / "rehearsal.log").read_text()
    assert not argv and "network create" not in calls


def test_a_failed_migrate_fails_the_step_keeps_the_error_and_the_db_log_and_cleans_up(tmp_path, capsys):
    r, L, H, calls, _ = _run_rehearse(tmp_path, capsys, fail=True)
    assert "rc=1" in r.stdout
    log = (L / "rehearsal.log").read_text()
    assert "3780" in log
    assert log.index("3780") < log.index("--- the throwaway db") < log.index("mysqld: the throwaway db said this")
    assert "network rm rehearse-net-t1" in calls and not list((H / "backups").iterdir())
    assert "stop " not in calls and "restart" not in calls   # nothing the live stack runs


def test_the_leftovers_of_a_killed_runner_are_removed_first(tmp_path, capsys):
    r, L, H, calls, _ = _run_rehearse(tmp_path, capsys, leftovers=True)
    assert "rc=0" in r.stdout, r.stderr
    first = calls.index("network create")
    assert calls.index("rm -f rehearse-db-old") < first and calls.index("rm -f rehearse-mig-old") < first
    assert calls.index("network rm rehearse-net-old") < first
    assert "my-rehearse-db-x" not in calls


def test_the_settings_go_in_on_stdin_with_no_host_mount(tmp_path, capsys):
    r, L, H, calls, argv = _run_rehearse(tmp_path, capsys)
    assert "rc=0" in r.stdout, r.stderr
    settings = (tmp_path / "settings_stdin").read_text()
    assert 'DATABASES["default"]' in settings and 'os.environ["REHEARSE_PW"]' in settings
    mig = next(a for a in argv if a.startswith("<run><-i>"))
    assert "<-v>" not in mig and "<--volume>" not in mig and "<nextseek-nextseek:latest>" in mig
    assert "<PYTHONPATH=/tmp/rehearsal>" in mig and "/app/.venv/bin/python manage.py migrate --noinput" in mig
    assert not (L / "rehearsal").exists()


def _run_loop(tmp_path, capsys, *, comps, switch, rehearse_flag, build_ok=True, rehearsal_ok=True, cont=" ",
              first_split=None):
    """The runner's body from the switchover block to the end of the rebuild loop, with the rebuilds, the rehearsal
    and docker stubbed: the order the steps run in, and where a failure stops. first_split 0 or 1 runs the REAL
    judge, each rebuild leaving the log a pre-split box gave (prod-launch-20261026-2116): the proxy's log as it
    was, the spawner's without its two spawner reds, then green logs."""
    _, text = rendered_runner(tmp_path / "r", capsys, images=["app"], migrations_expected=True)
    body = text.split("# <<< functions", 1)[1]
    seg = "if [ $SWITCH = 1 ]; then" + body.split("\nif [ $SWITCH = 1 ]; then", 1)[1]
    seg = seg.split("for c in $COMPONENTS; do", 1)
    seg = seg[0] + "for c in $COMPONENTS; do" + seg[1].split("\ndone\n", 1)[0] + "\ndone\n"
    box = tmp_path / "box"; (box / "l").mkdir(parents=True)
    fake = ('echo "REHEARSAL-OK applied=a.0001_x seconds=3" > "$L/rehearsal.log"' if rehearsal_ok else
            'printf "OperationalError: (3780, bad fk)\\n--- the throwaway db, last 20 lines\\nmysqld noise\\n"'
            ' > "$L/rehearsal.log"; return 1')
    script = (f'ST={box}/st L={box}/l TAG=t1 H={box} CONTINUE_ON_FAILURE="{cont}" DO_LABS=0 DO_STATIC=0 '
              f'REHEARSE={rehearse_flag} SWITCH={switch} COMPONENTS="{comps}"\n{_functions(text)}\n'
              f'docker(){{ :; }}\nlogfor(){{ :; }}\n'
              + ('judge(){ :; }\n' if first_split is None else
                 f'{_header(text)}\nFIRST_SPLIT={first_split}\nlogfor(){{ case "$1" in bedrock-proxy) cat {INCIDENT};; '
                 f'cc-spawner) grep -v cc-spawner {INCIDENT};; esac; }}\n')
              + f'rebuild(){{ echo "rebuild $1" >> {box}/order; logfor "$1" > "$L/$(logname "$1").log"; '
              f'PENDING=$(echo " $PENDING " | sed "s/ $1 / /; s/^ *//; s/ *\\$//"); '
              f'[ "$1" != app-build ] || {"true" if build_ok else "false"}; }}\n'
              f'rehearse(){{ echo rehearse >> {box}/order; {fake}; }}\n'
              f'{seg}echo end >> {box}/order\n')
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    order = (box / "order").read_text().splitlines() if (box / "order").exists() else []
    return r, order, (box / "st").read_text() if (box / "st").exists() else ""


def test_a_switchover_with_a_migration_rehearses_after_the_app_build_and_before_any_restart(tmp_path, capsys):
    r, order, st = _run_loop(tmp_path, capsys, comps="bedrock-proxy app cc-agent nextseek-sidecar", switch=1,
                             rehearse_flag=1)
    assert order == ["rebuild app-build", "rehearse", "rebuild cc-agent", "rebuild nextseek-sidecar",
                     "rebuild bedrock-proxy", "rebuild app", "end"], (order, r.stderr)
    assert "REHEARSAL-OK applied=a.0001_x" in st
    # one status line per step: switch_order prints one name per line, and a newline-joined COMPONENTS also hid
    # " app " and " cc-agent " from the later case tests (CI's --wait-ready, the cc-agent versions check)
    assert all(re.search(r" \d\d:\d\d:\d\d$", ln) for ln in st.splitlines()), st
    assert "order: app-build cc-agent nextseek-sidecar bedrock-proxy app " in st


def test_a_plain_migration_launch_builds_the_app_first_and_rehearses_before_any_restart(tmp_path, capsys):
    r, order, st = _run_loop(tmp_path, capsys, comps="bedrock-proxy cc-spawner app cc-agent", switch=0, rehearse_flag=1)
    assert order == ["rebuild app-build", "rehearse", "rebuild bedrock-proxy", "rebuild cc-spawner", "rebuild app",
                     "rebuild cc-agent", "end"], (order, r.stderr)


def test_no_migration_means_no_build_only_step_and_no_rehearsal(tmp_path, capsys):
    r, order, _ = _run_loop(tmp_path, capsys, comps="bedrock-proxy app cc-agent", switch=0, rehearse_flag=0)
    assert order == ["rebuild bedrock-proxy", "rebuild app", "rebuild cc-agent", "end"], (order, r.stderr)
    r, order, _ = _run_loop(tmp_path / "s", capsys, comps="app cc-agent nextseek-sidecar", switch=1, rehearse_flag=0)
    assert order == ["rebuild app-build", "rebuild cc-agent", "rebuild nextseek-sidecar", "rebuild app", "end"], order


def test_a_failed_rehearsal_stops_before_any_component_restarts(tmp_path, capsys):
    r, order, st = _run_loop(tmp_path, capsys, comps="bedrock-proxy app cc-agent nextseek-sidecar", switch=1,
                             rehearse_flag=1, rehearsal_ok=False)
    assert order == ["rebuild app-build", "rehearse"], order
    failed = next(ln for ln in st.splitlines() if ln.startswith("REHEARSAL FAILED"))
    assert "3780" in failed and "mysqld noise" not in failed      # the error, not the throwaway db's log
    assert "STOPPED: the migration rehearsal failed on this box's schema; the old containers are still serving, " \
           "nothing was restarted" in st


def test_a_failed_app_build_stops_even_with_the_app_in_continue_on_failure(tmp_path, capsys):
    """A failed build must never fall through to the app's restart, which runs migrate on the live database unrehearsed."""
    r, order, st = _run_loop(tmp_path, capsys, comps="bedrock-proxy app cc-agent", switch=0, rehearse_flag=1,
                             build_ok=False, cont=" app ")
    assert order == ["rebuild app-build"], order
    assert "STOPPED: app-build: no 'app image rebuilt; runtime restart deferred by request' line" in st


def test_the_merged_runner_builds_the_app_only_through_rebuild(tmp_path, capsys):
    _, t = _app_runner(tmp_path, capsys, migrations_expected=True)
    assert "build_and_rehearse" not in t and t.count("./startup.sh rebuild --component") == 1
    assert "APP_BUILD" not in t                        # the build-only step is REBUILD app-build, its ROLLBACK is rebuild()'s


def test_the_app_build_is_judged_by_its_success_line_not_its_exit_code(tmp_path, capsys):
    """A --no-restart rebuild still runs stack health and exits 1 on any red, and `app image code` is always
    STALE before the restart (dev-launch-20260928-1708): the exit code would stop every migration launch."""
    _, text = _app_runner(tmp_path, capsys, migrations_expected=True)
    box = tmp_path / "box"; (box / "l").mkdir(parents=True)
    (box / "startup.sh").write_text(
        '#!/bin/bash\necho "$*" >> calls\n'
        'echo "  ✓ rollback tag verified: nextseek-nextseek:pre-20261026T190000-1c070c08 (sha256:old)"\n'
        'echo "  ✓ app image rebuilt; runtime restart deferred by request"\n'
        'echo "       ✗ app image code: STALE: of 2153 tracked app files, 109 differ in the running nextseek"\n'
        'exit 1\n')
    (box / "startup.sh").chmod(0o755)
    r = subprocess.run(["bash", "-c", f'ST={box}/st L={box}/l RECREATE_NGINX_ON="" PENDING="app-build app"\n'
                                      f'{_functions(text)}\ncd {box} && rebuild app-build; echo "rc=$?"'],
                       capture_output=True, text=True)
    assert "rc=0" in r.stdout, r.stderr
    assert (box / "calls").read_text().strip() == "rebuild --component app --no-ci --no-restart"
    st = (box / "st").read_text()
    assert "REBUILD app-build exit=1" in st and "ROLLBACK app nextseek-nextseek:pre-20261026T190000-1c070c08" in st


def test_the_first_rollback_line_of_a_component_is_its_rollback_point(tmp_path):
    """After the build-only step, the restart's own rebuild tags the image that step made: the new one."""
    st = L.parse_status("ROLLBACK app nextseek-nextseek:pre-20261026T190000-1c070c08 (the old image) 19:10:00\n"
                        "ROLLBACK app nextseek-nextseek:pre-20261026T191500-1c070c08 19:16:00\n")
    assert st["rollback"]["app"] == "nextseek-nextseek:pre-20261026T190000-1c070c08"


def test_the_runner_drops_unmeasured_cases_and_names_them_in_the_pinned_line(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, images=["cc-agent", "app"],
                              allowed_extras=["bedrock-proxy rebuild ok"])
    assert "--drop-unmeasured" in text
    assert 'say "PINNED $f measured=' in text and 'dropped=$(sed -n' in text
    assert "DROPPED:" in text


# --------------------------------------------------------------------------- ship behind origin/dev
SHIP_BEHIND = "The operator, 10-26: 'Skill exception for an older sha' (prod takes the dev-green sha)"


def test_behind_origin_stops_without_the_operators_words(tmp_path, capsys):
    text = good_preflight(origin="c" * 40, origin_match="no", origin_ancestor="yes")
    code, out, d = preflight(tmp_path, capsys, text)
    assert code == 5 and "origin_match" in out.out


def test_behind_origin_passes_with_the_operators_words_when_an_ancestor(tmp_path, capsys):
    text = good_preflight(origin="c" * 40, origin_match="no", origin_ancestor="yes")
    code, out, d = preflight(tmp_path, capsys, text, ship_behind_origin=SHIP_BEHIND)
    assert code == 0, out.out + out.err
    assert "behind origin/dev" in out.out


def test_behind_origin_still_stops_when_not_an_ancestor(tmp_path, capsys):
    text = good_preflight(origin="c" * 40, origin_match="no", origin_ancestor="no")
    code, out, d = preflight(tmp_path, capsys, text, ship_behind_origin=SHIP_BEHIND)
    assert code == 5 and "origin_match" in out.out


def test_ship_behind_origin_must_hold_words(tmp_path, capsys):
    code, out, d = make_brief(tmp_path, capsys, ship_behind_origin="  ")
    assert code == 2


def test_preflight_script_reports_whether_expected_is_an_ancestor(tmp_path, capsys):
    code, out, d = make_brief(tmp_path, capsys)
    code, out = run(["preflight-script", "--brief", str(d / "brief.json")], capsys)
    assert "origin_ancestor" in out.out


def test_runner_allows_behind_only_with_the_words(tmp_path, capsys):
    for words, flag in ((None, "BEHIND_OK=0"), (SHIP_BEHIND, "BEHIND_OK=1")):
        sub = tmp_path / ("w" if words else "n")
        over = {"ship_behind_origin": words} if words else {}
        code, out, d = make_brief(sub, capsys, **over)
        assert code == 0, out.err
        d2, runner_text = rendered_runner(sub / "r", capsys, **over)
        assert flag in runner_text and "merge-base --is-ancestor \"$EXP\" origin/dev" in runner_text


# ---- the first split (prod-launch-20261026-2116): a box that has never had a `web` container ----
PRE = "bedrock-proxy cc-spawner app cc-agent nextseek-sidecar"
INCIDENT = FIX / "real-proxy-prod-20261026-2116.log"   # the proxy step's log on prod, copied as it was
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org"}
COMPOSE = "services:\n  nextseek:\n    image: x\n"
WEB = "  web:\n    image: x\n"


def _commit(repo, msg):
    for a in (["add", "."], ["commit", "-qm", msg]):
        subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, env=GIT_ENV)
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True,
                          text=True).stdout.strip()


def _cli_py(marker):
    return "compose_up(services=('nextseek_nginx',), no_deps=True" + (", no_recreate=True" if marker else "") + ")\n"


def test_first_split_the_incident_reds_are_all_pending_and_the_rules_order_runs_to_the_end(tmp_path, capsys):
    """The REAL judge on prod's own proxy log: every red, the rebuild's 'front door is not up' summary included,
    is pending until the step that fixes it, so the launch goes on in the rules order (the proxy stays first)."""
    r, order, st = _run_loop(tmp_path, capsys, comps=PRE, switch=0, rehearse_flag=0, first_split=1)
    assert order == ["rebuild bedrock-proxy", "rebuild cc-spawner", "rebuild app", "rebuild cc-agent",
                     "rebuild nextseek-sidecar", "end"], (order, r.stderr, st)
    assert "STOPPED" not in st
    proxy = [ln for ln in st.splitlines() if ln.startswith("RED bedrock-proxy ")]
    assert len(proxy) == 7 and all(re.match(r"RED bedrock-proxy \[pending (app|cc-spawner|cc-agent)\] ", ln)
                                   for ln in proxy), proxy
    assert any(ln.startswith("RED bedrock-proxy [pending app] Rebuild finished but is red") for ln in proxy)
    assert any(ln.startswith("RED cc-spawner [pending app] Rebuild finished but is red") for ln in st.splitlines())


def test_on_a_split_box_the_same_log_stops_after_the_proxy_on_the_down_front_door(tmp_path, capsys):
    r, order, st = _run_loop(tmp_path, capsys, comps=PRE, switch=0, rehearse_flag=0, first_split=0)
    assert order == ["rebuild bedrock-proxy"], (order, r.stderr)
    assert "RED bedrock-proxy [unexplained] Rebuild finished but is red" in st
    assert "STOPPED: unexplained red after bedrock-proxy: Rebuild finished but is red" in st


def test_bash_and_python_judges_agree_on_the_incident_log(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys)
    after_proxy = "cc-spawner app cc-agent nextseek-sidecar"
    b, p, reds = judges_bad(tmp_path, text, INCIDENT, after_proxy, _known("prod"), first_split=1)
    assert b == p == []
    assert [x["class"] for x in reds] == ["pending app", "pending cc-spawner", "pending cc-spawner",
                                          "pending cc-agent", "pending app", "pending cc-agent", "pending app"]
    b, p, _ = judges_bad(tmp_path, text, INCIDENT, after_proxy, _known("prod"), first_split=0)
    assert b == p and len(p) == 1 and p[0].startswith("Rebuild finished but is red: stack health. The app or front")
    # after the app step a down front door is real on a first split too
    b, p, _ = judges_bad(tmp_path, text, INCIDENT, "cc-agent nextseek-sidecar", _known("prod"), first_split=1)
    assert b == p and p[0].startswith("app + front door") and p[-1].startswith("Rebuild finished")


def test_the_python_judge_excuses_the_down_front_door_only_on_a_first_split(tmp_path, capsys):
    assert L.parse_status("FIRST_SPLIT=1 21:18:16\n")["first_split"] is True
    assert L.parse_status("FIRST_SPLIT=0 21:18:16\n")["first_split"] is False
    for fs, bad in ((1, 0), (0, 1)):
        d, _ = rendered_runner(tmp_path / str(fs), capsys, images=PRE.split(),
                               allowed_extras=["bedrock-proxy rebuild ok"])
        tag = json.loads((d / "brief.json").read_text())["derived"]["tag"]
        ev = d / f"launch-{tag}"
        ev.mkdir()
        (ev / "proxy.log").write_text(INCIDENT.read_text())
        (d / f"launch-{tag}.status").write_text(f"START tag={tag} 21:18:15\nFIRST_SPLIT={fs} 21:18:16\n"
                                                "REBUILT bedrock-proxy 21:19:09\nALL_DONE 21:19:09\n")
        code, out = run(["judge", "--brief", str(d / "brief.json")], capsys)
        assert code == 0, out.err
        un = json.loads((d / "facts.json").read_text())["rebuilds"]["bedrock-proxy"]["unexplained"]
        assert len(un) == bad and all(u.startswith("Rebuild finished") for u in un), un


def test_a_down_nginx_or_worker_beside_web_is_never_pending(tmp_path, capsys):
    """The pending prefix is web alone: another service in the list (nginx, or the old app that still serves a
    pre-split box) is an outage, first split or not."""
    d, text = rendered_runner(tmp_path, capsys)
    log = tmp_path / "x.log"
    for missing in ("web, nextseek_nginx", "nextseek, web"):
        log.write_text(f"       ✗ app + front door: not running: {missing} -- start it with: docker compose \n"
                       f"up -d --no-deps {missing.replace(',', '')}\n")
        assert bash_judge(tmp_path, text, log, "app", first_split=1)[0][0] == "unexplained"
        assert L.classify_red(L.health_reds(log.read_text())[0], {"app"}, [], True) == "unexplained"


def _first_split_box(tmp_path, capsys, *, web=True, marker=True, ps_a="", ps_rc=0, want="h1", have="h1",
                     recreate="", ok=0, comps=PRE):
    """The runner's block after the fast-forward on a stub box: a git checkout of the shipped sha (its compose file
    with or without `web`, its startup/cli.py with or without the no-recreate fix) and docker answering as told."""
    _, text = rendered_runner(tmp_path / "r", capsys, images=["app"])
    body = text.split("# <<< functions", 1)[1]
    seg = "# First split" + body.split("\n# First split", 1)[1].split("\n# Phase 4", 1)[0]
    box = tmp_path / "box"
    (box / "startup").mkdir(parents=True)
    (box / "docker-compose.yml").write_text(COMPOSE + (WEB if web else ""))
    (box / "startup" / "cli.py").write_text(_cli_py(marker))
    subprocess.run(["git", "-C", str(box), "init", "-q"], check=True, capture_output=True)
    _commit(box, "shipped")
    stub = ('docker(){ echo "$*" >> calls; case "$*" in\n'
            f'  "compose ps -a -q web") [ {ps_rc} = 0 ] || return {ps_rc}; printf "%s" "{ps_a}";;\n'
            f'  "compose config --hash nextseek_nginx") echo "nextseek_nginx {want}";;\n'
            '  "compose ps -q nextseek_nginx") echo nginxcid;;\n'
            f'  inspect*nginxcid) echo "{have}";;\n'
            '  *) echo "unexpected docker $*" >&2; return 9;; esac; }\n')
    script = (f'ST={box}/st EXP=x RECREATE_NGINX_ON="{recreate}" NGINX_RECREATE_OK={ok} COMPONENTS="{comps}"\n'
              f'{_functions(text)}\n{stub}cd {box}\n{seg}\necho "RECREATE_NGINX_ON=$RECREATE_NGINX_ON" >> {box}/st\n')
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    st = (box / "st").read_text() if (box / "st").exists() else ""
    calls = (box / "calls").read_text() if (box / "calls").exists() else ""
    return r, st, calls


def test_first_split_is_a_box_that_has_never_had_a_web_container(tmp_path, capsys):
    r, st, calls = _first_split_box(tmp_path / "a", capsys, recreate="app")
    assert re.search(r"^FIRST_SPLIT=1 ", st, re.M) and "STOPPED" not in st, (st, r.stderr)
    assert "compose ps -a -q web" in calls
    # a stopped or restarting web on a split box is still listed by ps -a: no first split
    r, st, _ = _first_split_box(tmp_path / "b", capsys, ps_a="3f2a9c0d")
    assert re.search(r"^FIRST_SPLIT=0 ", st, re.M) and "STOPPED" not in st, (st, r.stderr)
    # a checkout without `web` (compose would list nothing for it and exit 0): nothing to split
    r, st, calls = _first_split_box(tmp_path / "c", capsys, web=False)
    assert re.search(r"^FIRST_SPLIT=0 ", st, re.M) and "ps -a" not in calls, (st, calls)


def test_first_split_fails_closed_when_compose_cannot_list_the_web_containers(tmp_path, capsys):
    r, st, _ = _first_split_box(tmp_path, capsys, ps_rc=1, recreate="app")
    assert r.returncode == 1 and "STOPPED: docker compose could not list" in st and "FIRST_SPLIT=" not in st, st


def test_a_first_split_stops_unless_the_app_step_recreates_nginx(tmp_path, capsys):
    """With the no-recreate front-door start nginx keeps the old conf, which proxies to `nextseek`: after the app
    step that is the worker, which serves nothing (docker-compose.yml)."""
    for sub, recreate in (("a", ""), ("b", "cc-spawner")):
        r, st, _ = _first_split_box(tmp_path / sub, capsys, recreate=recreate)
        assert r.returncode == 1 and "STOPPED: first split" in st and "nginx recreate ok" in st, st
    # the brief allows the recreate and the nginx definition changed (the new upstream mount): it rides the app step
    r, st, _ = _first_split_box(tmp_path / "c", capsys, ok=1, want="new", have="old")
    assert "STOPPED" not in st and re.search(r"^RECREATE_NGINX_ON=app$", st, re.M), (st, r.stderr)


def test_a_first_split_stops_when_the_shipped_sha_lacks_the_no_recreate_fix(tmp_path, capsys):
    r, st, _ = _first_split_box(tmp_path / "a", capsys, recreate="app", marker=False)
    assert r.returncode == 1 and "STOPPED: first split" in st and "607031e7" in st, st
    # a split box needs no such fix from the sha
    r, st, _ = _first_split_box(tmp_path / "b", capsys, ps_a="3f2a9c0d", marker=False)
    assert "STOPPED" not in st, st


def test_a_changed_nginx_service_definition_rides_the_app_step_when_the_brief_allows_it(tmp_path, capsys):
    """The rebuild's front-door start never recreates a running nginx, so an nginx service change (an image tag, a
    new mount) needs the recreate: compose's config hash against the running container's label says so."""
    r, st, _ = _first_split_box(tmp_path / "a", capsys, ps_a="w1", ok=1, want="new", have="old")
    assert re.search(r"^RECREATE_NGINX_ON=app$", st, re.M) and "NGINX_DEFINITION changed" in st, st
    r, st, _ = _first_split_box(tmp_path / "b", capsys, ps_a="w1", ok=1, want="new", have="old",
                                comps="bedrock-proxy cc-agent")
    assert re.search(r"^RECREATE_NGINX_ON=bedrock-proxy$", st, re.M), st
    # not allowed: a finding, nothing recreated
    r, st, _ = _first_split_box(tmp_path / "c", capsys, ps_a="w1", ok=0, want="new", have="old")
    assert re.search(r"^RECREATE_NGINX_ON=$", st, re.M) and "FINDING the nextseek_nginx service definition" in st
    # the same definition, or a label that cannot be read: nothing
    for sub, have in (("d", "h1"), ("e", "")):
        r, st, _ = _first_split_box(tmp_path / sub, capsys, ps_a="w1", ok=1, want="h1", have=have)
        assert re.search(r"^RECREATE_NGINX_ON=$", st, re.M) and "NGINX_DEFINITION" not in st, st
    _, text = rendered_runner(tmp_path / "f", capsys, images=["app"], allowed_extras=["nginx recreate ok"])
    assert "NGINX_RECREATE_OK=1" in text


def _split_commits(tmp_path, capsys, extras, *, base_web=False, marker=True):
    """The commits step over a range whose base (the box's HEAD) has no `web` service and whose head has it."""
    repo = tmp_path / "repo"
    (repo / "startup").mkdir(parents=True)
    (repo / "nextseek_api").mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "dev"], check=True, capture_output=True)
    (repo / "docker-compose.yml").write_text(COMPOSE + (WEB if base_web else ""))
    (repo / "startup" / "cli.py").write_text(_cli_py(False))
    base = _commit(repo, "base")
    (repo / "docker-compose.yml").write_text(COMPOSE + WEB + "  # the split\n")
    (repo / "startup" / "cli.py").write_text(_cli_py(marker))
    (repo / "nextseek_api" / "views.py").write_text("x\n")
    head = _commit(repo, "the split")
    code, out, d = make_brief(tmp_path, capsys, expected_sha=head[:8], images=["app"], compose_change_expected=True,
                              allowed_extras=extras)
    assert code == 0, out.err
    return run(["commits", "--brief", str(d / "brief.json"), "--repo", str(repo), "--base", base], capsys)


def test_the_commits_step_stops_a_first_split_whose_app_step_would_not_recreate_nginx(tmp_path, capsys):
    code, out = _split_commits(tmp_path / "a", capsys, [])
    assert code == 5 and "creates the `web` service" in out.err and "nginx recreate ok" in out.err, out.err
    code, out = _split_commits(tmp_path / "b", capsys, ["nginx recreate ok"])
    assert code == 0, out.err
    # the box's compose already has web: no first split in the range
    code, out = _split_commits(tmp_path / "c", capsys, [], base_web=True)
    assert code == 0, out.err


def test_the_commits_step_stops_a_first_split_to_a_sha_without_the_no_recreate_fix(tmp_path, capsys):
    code, out = _split_commits(tmp_path, capsys, ["nginx recreate ok"], marker=False)
    assert code == 5 and "607031e7" in out.err, out.err


def test_nothing_in_the_runner_runs_a_compose_verb_on_nginx_itself(tmp_path, capsys):
    _, text = rendered_runner(tmp_path, capsys, images=["bedrock-proxy", "cc-spawner", "app"],
                              nginx_change_expected=True, allowed_extras=["nginx recreate ok", "bedrock-proxy rebuild ok"])
    assert re.search(r'^RECREATE_NGINX_ON="app"$', text, re.M)
    assert 'COMPONENTS="bedrock-proxy cc-spawner app"' in text and "split_order" not in text and "has_web" not in text
    body = text.split("# >>> functions", 1)[1]
    # the only compose verb naming nginx is the rebuild() flag; the runner never runs `up`/`restart` on it itself
    assert not re.search(r"compose (up|restart|stop|rm)[^\n]*nginx", body)


def test_new_layout_reds_are_pending_until_the_step_that_creates_them_then_real(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys)
    log = tmp_path / "x.log"
    log.write_text("       ✗ app + front door: not running: web -- start it with: docker compose up \n"
                   "-d --no-deps web\n"
                   "       ✗ first-party images: ABSENT: nextseek-cc-spawner:latest -- build with: \n"
                   "./startup.sh rebuild --component cc-spawner\n"
                   "       ✗ cc services: not running: cc-spawner\n")
    got = bash_judge(tmp_path, text, log, "app cc-spawner")
    assert [c for c, _ in got] == ["pending app", "pending cc-spawner", "pending cc-spawner"]
    known = json.loads((d / "brief.json").read_text())["derived"]["known_health_reds"]
    assert [L.classify_red(r, {"app", "cc-spawner"}, known) for r in L.health_reds(log.read_text())] == [
        "pending app", "pending cc-spawner", "pending cc-spawner"]
    after = bash_judge(tmp_path, text, log, "")
    assert [c for c, _ in after] == ["stale app", "stale cc-spawner", "stale cc-spawner"]


def test_judge_ranks_a_switchover_by_the_order_the_runner_ran(tmp_path):
    # dev-launch-20261026-2235: the app is rebuilt LAST on a switchover, so 'app image code: STALE' after the agent,
    # sidecar, proxy and spawner steps is pending, not unexplained (the judge used the rules order, app third)
    st = L.parse_status((FIX / "real-switchover-dev-20261026-2235.status").read_text())
    assert st["order"] == ["app-build", "cc-agent", "nextseek-sidecar", "bedrock-proxy", "cc-spawner", "app"]
    comps = L.judge_order(["bedrock-proxy", "cc-spawner", "app", "cc-agent", "nextseek-sidecar"], st)
    assert comps == ["cc-agent", "nextseek-sidecar", "bedrock-proxy", "cc-spawner", "app"]
    pending, known = set(comps), _known("dev")
    for c in comps[:-1]:
        pending.discard(c)
        log = FIX / f"real-switchover-dev-20261026-2235-{rules.LOG_NAME[c]}.log"
        reds = [{"text": t, "class": L.classify_red(t, pending, known)} for t in L.health_reds(log.read_text())]
        assert L.bad_reds([r for r in reds if r["class"] != "skip"]) == [], c


def test_judge_order_is_unchanged_without_a_switchover_line():
    comps = ["bedrock-proxy", "app", "cc-agent"]
    assert L.judge_order(comps, L.parse_status("START tag=x instance=dev components=app\n")) == comps


def _recipe_archive_paths():
    text = (SKILL / "references" / "nessie-questions.md").read_text()
    m = re.search(r"git -C <workstation_repo> archive origin/dev \\\n\s*(.+?) \| tar", text)
    assert m, "the loader recipe's git archive line moved"
    return m.group(1).split()


def test_the_loader_recipe_archives_every_nessie_package_the_loader_imports():
    # The offline check dies on ModuleNotFoundError when the archive lacks a package the loader's modules import.
    repo = SKILL.parents[2]
    archived = _recipe_archive_paths()
    nessie = repo / "NessieAI"
    wanted = set()
    for name in ("tests/nessie_tests/corpus.py", "tests/nessie_tests/case_file_check.py", "tests/nessie_tests/evaluate.py",
                 "nessie_harness/corpus.py", "nessie_harness/catalog.py"):
        wanted |= set(re.findall(r"^\s*(?:from|import) (NessieAI(?:\.\w+)+)", (nessie / name).read_text(), re.M))
    def _covered(module):
        path = module.replace(".", "/")
        return any(a == path or a == f"{path}.py" or path.startswith(f"{a}/") for a in archived)
    missing = sorted(m for m in wanted if not _covered(m))
    assert not missing, f"the recipe's archive lacks {missing}"


def test_the_runner_names_its_instance_to_the_harness_for_requires_env(tmp_path, capsys):
    """r5 F8 (2026-11-03): a case that needs production records carries
    requires_env ["NESSIE_ON_PROD"], so the runner exports NESSIE_ON_<INSTANCE>=1 into
    the harness's exec; on dev such a case is recorded skipped, not red."""
    import subprocess
    d, text = rendered_runner(tmp_path, capsys, images=["app"])
    i_start, i_exec = text.index("NESSIE_START"), text.index("manage.py nessie --tier full")
    assert '-e "$NESSIE_ON=1"' in text[i_start:i_exec + 40]
    lines = [ln for ln in text.splitlines() if ln.startswith(("INSTANCE=", "NESSIE_ON="))]
    assert len(lines) == 2
    for inst, want in (("dev", "NESSIE_ON_DEV"), ("prod", "NESSIE_ON_PROD")):
        script = f"INSTANCE={inst}\n{lines[1]}\nprintf %s \"$NESSIE_ON\""
        assert subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout == want


# --------------------------------------------------------------------------- deploy note (email from the box)
def _boxes(tmp_path, monkeypatch, cfg):
    data = json.loads((SKILL / "boxes.example.json").read_text())
    data.pop("slack_note", None)
    if cfg is not None:
        data["slack_note"] = cfg
    tmp_path.mkdir(parents=True, exist_ok=True)
    f = tmp_path / "boxes-note.json"
    f.write_text(json.dumps(data))
    monkeypatch.setenv("NEXTSEEK_BOXES", str(f))


ON = {"enabled": True, "instances": ["prod", "dev"], "who": "Alex"}


@pytest.mark.parametrize("cfg,inst,why", [
    (None, "prod", "no slack_note"), ({**ON, "enabled": False}, "prod", "off"),
    ({"enabled": True}, "dev", "not on for dev"), (ON, "local", "not on for local"),
])
def test_note_config_is_off_unless_asked_and_never_raises(tmp_path, monkeypatch, cfg, inst, why):
    _boxes(tmp_path, monkeypatch, cfg)
    n = rules.note_config(inst)
    assert n["on"] is False and why in n["why"]


def test_note_config_needs_no_channel_url_and_names_who(tmp_path, monkeypatch):
    _boxes(tmp_path, monkeypatch, {**ON, "email_to": "team@example.org"})
    n = rules.note_config("dev")
    assert n == {"on": True, "to": "team@example.org", "who": "Alex", "why": ""}
    _boxes(tmp_path, monkeypatch, {"enabled": True})
    assert rules.note_config("prod")["to"] == ""     # the box's NESSIE_DIGEST_TO then


def test_slack_note_command_says_the_box_sends_and_always_exits_0(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NEXTSEEK_BOXES", str(tmp_path / "missing.json"))
    code, out = run(["slack-note", "--instance", "prod", "--event", "rollback", "--sha", "ad46e87"], capsys)
    assert code == 0 and out.out.startswith("NOTE_OFF:") and "(send by hand): Prod was rolled back to `ad46e87`" in out.out
    _boxes(tmp_path, monkeypatch, ON)
    code, out = run(["slack-note", "--instance", "dev", "--event", "start", "--sha", "ad46e87"], capsys)
    assert code == 0 and out.out.startswith("NOTE_BY_BOX:") and "Alex" in out.out


def _note_runner(tmp_path, capsys, monkeypatch, cfg=ON, **over):
    _boxes(tmp_path, monkeypatch, cfg)
    return rendered_runner(tmp_path / "r", capsys, **over)


def test_the_runner_carries_who_what_and_the_note_switch(tmp_path, capsys, monkeypatch):
    d, text = _note_runner(tmp_path, capsys, monkeypatch)
    assert "NOTE_ON=1" in text and "WHO=Alex" in text and "FROM_HOST=" in text
    assert "WHAT='app, cc-agent, then CI'" in text and re.search(r" EST_MIN=\d+\n", text)
    d, text = _note_runner(tmp_path / "off", capsys, monkeypatch, cfg=None)
    assert "NOTE_ON=0" in text
    d, text = _note_runner(tmp_path / "ruled", capsys, monkeypatch, ruled_out=["the deploy note"])
    assert "NOTE_ON=0" in text
    # a launch that rebuilds nothing (CI only, a Nessie test set) causes no downtime: no note
    d, text = _note_runner(tmp_path / "ci-only", capsys, monkeypatch, images=[])
    assert "NOTE_ON=0" in text


def _box(tmp_path, env_lines=None):
    """A fake box home and repo for the runner's bash functions."""
    h = tmp_path / "home"
    (h / "repo" / "docker").mkdir(parents=True)
    (h / "launch-T").mkdir()
    if env_lines is not None:
        (h / "repo" / "docker" / "nextseek.env").write_text("\n".join(env_lines) + "\n")
    return h


def _bash(tmp_path, text, h, body, extra=""):
    stub = tmp_path / "nodocker"      # no container on a test machine: the note reads the file
    stub.mkdir(exist_ok=True)
    (stub / "docker").write_text("#!/bin/sh\nexit 1\n")
    (stub / "docker").chmod(0o755)
    script = tmp_path / "f.sh"
    script.write_text(f"PATH={stub}:$PATH\nH={h}; ST=$H/launch-T.status; L=$H/launch-T; LOCK=$H/launch.lock; REPO=$H/repo\n"
                      f"TAG=T; EXP={EXP}; INSTANCE=dev; WHO=Alex; FROM_HOST=laptop; WHAT='app, then CI'; EST_MIN=35\n"
                      f"{extra}\n{_functions(text)}\n{body}\n")
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=60)


def test_note_dry_run_names_who_where_what_and_the_end_time(tmp_path, capsys, monkeypatch):
    d, text = _note_runner(tmp_path, capsys, monkeypatch)
    h = _box(tmp_path, ["NEXTSEEK_SMTP_HOST=smtp.example.org", "NESSIE_DIGEST_TO=team@example.org"])
    r = _bash(tmp_path, text, h, 'note start; note stopped "Stopped: CI died"; note up "Dev runs 1c070c08."',
              "NOTE_ON=1; NOTE_TO=''; export NOTE_DRY=1")
    assert r.returncode == 0, r.stderr
    log = (h / "launch-T" / "note.log").read_text()
    assert "To: team@example.org" in log and "Subject: Rebuilding Dev (NExtSEEK) to 1c070c08" in log
    assert re.search(r"Alex is rebuilding dev from laptop: app, then CI, about 35 min \(until about \d+:\d\d [AP]M ET\)", log)
    assert "Subject: Dev rebuild to 1c070c08 stopped" in log and "Stopped: CI died." in log
    assert "Subject: Dev is back up on 1c070c08" in log
    st = (h / "launch-T.status").read_text()
    assert [ln.rsplit(" ", 1)[0] for ln in st.splitlines()] == ["NOTE sent start", "NOTE sent stopped", "NOTE sent up"]
    assert "PASSWORD" not in log


def test_the_note_reads_the_env_as_compose_does_over_its_own_file_read(tmp_path, capsys, monkeypatch):
    # 11-17 prod and dev: the note's own read of nextseek.env gave a password the server refused (535); compose's
    # reading of the same file logs in. The note takes `docker compose config`, the file only when compose fails
    d, text = _note_runner(tmp_path, capsys, monkeypatch)
    h = _box(tmp_path, ["NEXTSEEK_SMTP_HOST=smtp.example.org", "NEXTSEEK_SMTP_FROM=file@example.org",
                        "NESSIE_DIGEST_TO=team@example.org"])
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "docker").write_text('#!/bin/sh\n[ "$1 $2" = "compose config" ] || exit 1\n'
                                 'echo \'{"services": {"nextseek": {"environment": {"NEXTSEEK_SMTP_HOST": "smtp.example.org",'
                                 ' "NEXTSEEK_SMTP_FROM": "container@example.org", "NESSIE_DIGEST_TO": "team@example.org"}}}}\'\n')
    (bin_ / "docker").chmod(0o755)
    r = _bash(tmp_path, text, h, "note start", f"NOTE_ON=1; NOTE_TO=''; export NOTE_DRY=1; PATH={bin_}:$PATH")
    assert r.returncode == 0, r.stderr
    assert "From: container@example.org" in (h / "launch-T" / "note.log").read_text()


def test_no_stopped_or_up_note_before_a_start_note_and_none_when_off(tmp_path, capsys, monkeypatch):
    d, text = _note_runner(tmp_path, capsys, monkeypatch)
    h = _box(tmp_path, ["NEXTSEEK_SMTP_HOST=smtp.example.org", "NESSIE_DIGEST_TO=team@example.org"])
    r = _bash(tmp_path, text, h, 'note stopped "inside the window"; note up x', "NOTE_ON=1; NOTE_TO=''; export NOTE_DRY=1")
    assert r.returncode == 0 and not (h / "launch-T.status").exists()
    r = _bash(tmp_path, text, h, "note start", "NOTE_ON=0")
    assert r.returncode == 0 and not (h / "launch-T.status").exists()


def test_a_box_without_smtp_keys_skips_the_note_and_a_dead_server_fails_it(tmp_path, capsys, monkeypatch):
    d, text = _note_runner(tmp_path, capsys, monkeypatch)
    h = _box(tmp_path, ["NESSIE_DIGEST_TO=team@example.org"])
    r = _bash(tmp_path, text, h, "note start", "NOTE_ON=1; NOTE_TO=''")
    assert r.returncode == 0 and "NOTE skipped start" in (h / "launch-T.status").read_text()
    h2 = _box(tmp_path / "b", ["NEXTSEEK_SMTP_HOST=127.0.0.1", "NEXTSEEK_SMTP_PORT=9", "NESSIE_DIGEST_TO=t@example.org"])
    r = _bash(tmp_path, text, h2, "note start; echo after", "NOTE_ON=1; NOTE_TO=''")
    assert r.returncode == 0 and r.stdout.strip() == "after"
    assert "NOTE failed start" in (h2 / "launch-T.status").read_text()


def test_a_box_can_name_the_note_recipient_without_turning_on_the_digest(tmp_path, capsys, monkeypatch):
    """NEXTSEEK_NOTE_TO: the team address for the note only. The Monday digest needs NESSIE_DIGEST_TO, so a box
    with SMTP keys and NEXTSEEK_NOTE_TO sends deploy notes and no digest (dev2, 2026-12-21)."""
    d, text = _note_runner(tmp_path, capsys, monkeypatch)
    h = _box(tmp_path, ["NEXTSEEK_SMTP_HOST=127.0.0.1", "NEXTSEEK_NOTE_TO=notes@example.org"])
    r = _bash(tmp_path, text, h, "note start", "NOTE_ON=1; NOTE_TO=''; export NOTE_DRY=1")
    assert r.returncode == 0, r.stderr
    assert "To: notes@example.org" in (h / "launch-T" / "note.log").read_text()


# --------------------------------------------------------------------------- box lock, signal trap, watcher
def test_a_second_launch_is_refused_with_the_holder_named(tmp_path, capsys, monkeypatch):
    d, text = _note_runner(tmp_path, capsys, monkeypatch)
    h = _box(tmp_path)
    (h / "launch-T").rmdir()
    lock = h / "launch.lock"
    lock.write_text("tag=20261112-1940 who=Alex from=laptop instance=dev sha=8def0718 what='app, then CI'\n")
    holder = subprocess.Popen(["flock", str(lock), "sleep", "20"])
    try:
        import time; time.sleep(0.3)
        r = _bash(tmp_path, text, h, 'locked_run echo ran; echo "rc=$?"', "NOTE_ON=0")
    finally:
        holder.kill(); holder.wait()
    assert "ran" not in r.stdout.split() and "rc=75" in r.stdout
    st = (h / "launch-T.status").read_text()
    assert "STOPPED: box busy: another launch holds it: tag=20261112-1940 who=Alex" in st
    assert st.splitlines()[-1].startswith("ALL_DONE")
    assert (h / "launch-T").is_dir()     # the pull tars it: a refused launch still has its folder


def test_the_lock_is_held_while_the_runner_runs_and_freed_when_it_dies(tmp_path, capsys, monkeypatch):
    d, text = _note_runner(tmp_path, capsys, monkeypatch)
    h = _box(tmp_path)
    child = 'flock -n "$LOCK" true && echo free || echo held'
    r = _bash(tmp_path, text, h, f"locked_run bash -c '{child}'; {child}", f"export LOCK={h}/launch.lock; NOTE_ON=0")
    assert r.stdout.split() == ["held", "free"], r.stderr


def test_a_killed_runner_writes_stopped_and_all_done(tmp_path, capsys, monkeypatch):
    d, text = _note_runner(tmp_path, capsys, monkeypatch)
    h = _box(tmp_path)
    (h / "launch-T.status").write_text("CHECKS CHECK http 200 20:02:23\n")
    body = "trap 'on_signal HUP' HUP\n(sleep 0.5; kill -HUP $$) &\nsleep 20 & wait $!\necho not-reached"
    r = _bash(tmp_path, text, h, body, "NOTE_ON=0")
    assert "not-reached" not in r.stdout
    st = (h / "launch-T.status").read_text().splitlines()
    assert st[-2].startswith("STOPPED: runner killed by SIGHUP after: CHECKS CHECK http 200 20:02:23")
    assert st[-1].startswith("ALL_DONE")


def _watch(tmp_path, h, loops="2"):
    text = L.render("watch.sh.tmpl", {"TAG": "T", "LOOPS": loops, "HOME": str(h), "REPO": str(h / "repo"),
                                      "EXP": EXP, **L.note_values(rules.note_config("dev"), "dev", "app, then CI", 35)})
    p = tmp_path / "watch.sh"
    p.write_text(text)
    assert subprocess.run(["bash", "-n", str(p)]).returncode == 0
    return p


def test_the_watcher_says_runner_gone_when_the_lock_is_free_and_no_all_done(tmp_path, capsys, monkeypatch):
    _boxes(tmp_path, monkeypatch, None)
    h = _box(tmp_path)
    (h / "launch-T.status").write_text("START tag=T 19:42:11\nCHECKS CHECK http 200 20:02:23\n")
    r = subprocess.run(["bash", str(_watch(tmp_path, h))], capture_output=True, text=True, timeout=120,
                       env={**os.environ, "GONE_RECHECK_S": "0"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "RUNNER_GONE" in r.stdout
    st = (h / "launch-T.status").read_text().splitlines()
    assert st[-2].startswith("STOPPED: runner gone without finishing (its tmux or process died) after: CHECKS CHECK http 200")
    assert st[-1].startswith("ALL_DONE")


def test_the_watcher_leaves_a_finished_run_alone(tmp_path, capsys, monkeypatch):
    _boxes(tmp_path, monkeypatch, None)
    h = _box(tmp_path)
    (h / "launch-T.status").write_text("START tag=T 19:42:11\nALL_DONE 20:30:00\n")
    r = subprocess.run(["bash", str(_watch(tmp_path, h))], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "RUNNER_GONE" not in r.stdout
    assert (h / "launch-T.status").read_text().count("ALL_DONE") == 1


def test_preflight_stops_on_a_held_box_lock_and_names_the_holder(tmp_path, capsys):
    text = good_preflight(box_lock="held") + "LOCK tag=20261112-1940 who=Alex from=laptop sha=8def0718\n"
    code, out, d = preflight(tmp_path, capsys, text)
    assert code == 5 and "- box_lock:" in out.err and "who=Alex" in out.err


def test_preflight_warns_on_a_launch_that_died_without_finishing(tmp_path, capsys):
    text = good_preflight() + "UNFINISHED launch-20261112-1940 CHECKS CHECK http 200 20:02:23\n"
    code, out, d = preflight(tmp_path, capsys, text)
    assert code == 0, out.err
    rows = {r["id"]: r for r in json.loads((d / "preflight.json").read_text())["checks"]}
    assert rows["unfinished"]["verdict"] == "warn" and "launch-20261112-1940" in rows["unfinished"]["value"]
    # the launch holding the lock is running, not dead
    text = (good_preflight(box_lock="held") + "LOCK tag=20261112-1940 who=Alex\n"
            + "UNFINISHED launch-20261112-1940 CHECKS CHECK http 200 20:02:23\n")
    code, out, d = preflight(tmp_path / "held", capsys, text)
    rows = {r["id"]: r for r in json.loads((d / "preflight.json").read_text())["checks"]}
    assert rows["unfinished"]["verdict"] == "ok" and rows["box_lock"]["verdict"] == "stop"


# --------------------------------------------------------------------------- dev2 and the tunnel (2026-12-21)
def test_dev2_is_a_second_dev_box_with_dev_reds_and_only_the_graph_sync_window():
    """dev2 holds a copy of dev's data, so dev's known reds hold there; the 04:00-12:00Z window is dev's own
    nightly dump to an NFS mount, the 02:00Z one the app's graph sync, which runs on every box."""
    d2, d = rules.INSTANCES["dev2"], rules.INSTANCES["dev"]
    assert d2.name == "dev2" and d2.ssh_host == BOXES["instances"]["dev2"]["ssh_host"] and d2.transport == "direct"
    assert d2.known_reds == d.known_reds and d2.seek_restart_default and d2.labs_copy == d.labs_copy
    assert [w.why for w in d2.windows] == [w.why for w in d.windows if "graph sync" in w.why]


def test_a_dev2_brief_warns_like_dev_when_ci_is_off(tmp_path, capsys):
    code, out, d = make_brief(tmp_path, capsys, instance="dev2", ci=False)
    assert code == 0, out.err
    assert "WARN: ci is false" in out.out and (tmp_path / "launch" / "brief.json").is_file()


def test_tunnel_forwards_each_port_to_the_same_port_on_the_box(capsys):
    code, out = run(["tunnel", "--instance", "dev2", "--print"], capsys)
    assert code == 0, out.err
    cmd = [ln for ln in out.out.splitlines() if ln.startswith("CMD: ")][0]
    assert cmd == ("CMD: ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 "
                   "-L 8000:localhost:8000 -L 3000:localhost:3000 dev2-box-alias")
    assert "http://localhost:8000" in out.out


def test_tunnel_runs_ssh_in_the_foreground_and_returns_its_exit(monkeypatch):
    seen = []
    monkeypatch.setattr(L.subprocess, "call", lambda argv: seen.append(argv) or 255)
    assert L.main(["tunnel", "--instance", "dev2"]) == 255
    assert seen and seen[0][:2] == ["ssh", "-N"] and seen[0][-1] == "dev2-box-alias"


@pytest.mark.parametrize("inst,why", [("dev", "no tunnel ports for dev"), ("local", "local needs no tunnel")])
def test_tunnel_needs_ports_in_the_box_config(capsys, inst, why):
    code, out = run(["tunnel", "--instance", inst, "--print"], capsys)
    assert code == 2 and why in out.err


# ---- the spending stop (--max-usd): the runner caps the launch and reports a stop ----
def paid_nessie(tmp_path):
    return {"nessie": {"cases": [{"file": _cases_file(tmp_path), "cc_turns_estimate": 1}]},
            "paid": {"approved": True, "budget_usd": 7.5, "approved_by": "operator"}}


def test_the_runner_caps_nessie_at_the_briefs_budget(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, **paid_nessie(tmp_path))
    assert "--max-usd 7.5 --spend-file /app/runs/spend-20260926-1300.json" in text


def test_a_budget_stop_is_a_finding_and_the_run_is_still_pulled(tmp_path, capsys):
    d, text = rendered_runner(tmp_path, capsys, **paid_nessie(tmp_path))
    block = text[text.index("  # the launch's spend"):]
    block = block[:block.index("\n  done\n") + len("\n  done\n")]
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "c.json").write_text("{}")
    stub = ('docker(){ echo "$*" >> calls; case "$*" in *"manage.py nessie"*) return 3;; esac; return 0; }\n'
            'say(){ echo "$*" >> status; }\n'
            'IN=in L=. H=. TAG=T INSTANCE=dev CASES=c.json NESSIE_FLAGS= CI_WRITE_USER=u NESSIE_ON=X\n')
    r = subprocess.run(["bash", "-c", stub + block], cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    status, calls = (tmp_path / "status").read_text(), (tmp_path / "calls").read_text()
    assert "NESSIE_EXIT run=dev-c exit=3" in status and "FINDING BUDGET_STOP run=dev-c" in status
    assert "cp nextseek:/app/runs/dev-c" in calls
    assert "test -f /app/runs/spend-T.json || echo '{\"spent\": 0, \"largest\": 0}' > /app/runs/spend-T.json" in calls


@pytest.mark.parametrize("code", [255, 124])
def test_a_dropped_watch_says_the_run_goes_on_and_how_to_look_again(tmp_path, capsys, monkeypatch, code):
    rc, out, d = preflight(tmp_path, capsys, good_preflight())
    assert rc == 0, out.err
    (tmp_path / "watch.sh").write_text("true\n")
    calls = []

    def dropped(cmd, *a, **k):   # the ssh client gave up, or the call timed out
        calls.append(cmd)
        if code == 124:
            raise subprocess.TimeoutExpired(cmd, 1)
        return subprocess.CompletedProcess(cmd, 255, stderr=b"Timeout, server box not responding.")
    monkeypatch.setattr(L.subprocess, "run", dropped)
    rc, out = run(["ssh", "--brief", str(d / "brief.json"), "--purpose", "watch",
                   "--script", str(tmp_path / "watch.sh"), "--out", str(d / "watch.out")], capsys)
    text = out.out + out.err
    assert rc == 7 and len(calls) == 1 and (d / ".ssh-failed").exists()   # one connection, no retry
    assert "goes on on the box" in text and "tmux session launch-20260926-1300" in text
    assert text.index("HTTPS") < text.index("uv run")
    again = (f"uv run {Path(L.__file__).resolve()} ssh --brief {d / 'brief.json'} --purpose watch --script "
             f"{tmp_path / 'watch.sh'} --out {d / 'watch.out'} --after-failure \"<the operator's words>\"")
    assert again in text
