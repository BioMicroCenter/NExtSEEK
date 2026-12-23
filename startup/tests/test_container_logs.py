"""A rebuild keeps each container's `docker logs` before it replaces or removes it (startup/lib/container_logs.py).

A fake `docker` script stands on PATH, so the real subprocess, timeout and file handling run.
"""
from __future__ import annotations

import gzip
import os
import re
import stat
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from startup import cli
from startup.lib import container_logs, ownership, web_swap
from startup.tests import test_cli_commands as cc
from startup.tests.test_web_swap import NEW, OLD, FakeDocker, run_swap

FAKE = """#!/bin/sh
case "$1 $2" in
  "compose ps") printf 'aaa\\nbbb\\n' ;;
  "inspect -f") echo "/nextseek-$4" ;;
  "logs -t")
    for id; do :; done   # the container is the last argument
    case "$FAKE_LOGS$id" in
      failbbb) echo partial; exit 1 ;;
      hangbbb) echo partial; exec sleep 30 ;;
      longbbb) [ "$3" = --since ] || { echo partial; exec sleep 30; }; echo "since $4 of $id" ;;
      *) echo "2026-01-01T00:00:00Z out of $id"; echo "2026-01-01T00:00:01Z err of $id" >&2 ;;
    esac ;;
esac
"""


@pytest.fixture
def docker(tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "docker"
    fake.parent.mkdir()
    fake.write_text(FAKE)
    fake.chmod(0o755)
    monkeypatch.setattr(container_logs, "DOCKER", str(fake))
    monkeypatch.setenv("FAKE_LOGS", "")
    return tmp_path


def saved(repo: Path) -> dict[str, Path]:
    folder = repo / "container-logs"
    return {p.name.split("-", 1)[1]: p for p in folder.iterdir()} if folder.is_dir() else {}


def test_each_container_is_saved_with_stdout_and_stderr_private(docker):
    container_logs.save_services(docker, {}, ["web", "nextseek"], warn=pytest.fail)
    files = saved(docker)
    assert sorted(files) == ["nextseek-aaa.log.gz", "nextseek-bbb.log.gz"]
    text = gzip.decompress(files["nextseek-aaa.log.gz"].read_bytes()).decode()
    assert "out of aaa" in text and "err of aaa" in text
    assert all(re.match(r"^\d{8}T\d{6}Z-", p.name) for p in files.values())
    assert stat.S_IMODE((docker / "container-logs").stat().st_mode) & 0o777 == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files.values())


@pytest.mark.parametrize("how", ["fail", "hang"])
def test_a_failing_or_slow_save_warns_leaves_nothing_half_written_and_goes_on(docker, monkeypatch, how):
    monkeypatch.setenv("FAKE_LOGS", how)
    monkeypatch.setattr(container_logs, "TIMEOUT_S", 0.5)
    monkeypatch.setattr(container_logs, "RECENT_TIMEOUT_S", 0.5)
    warned = []
    t0 = time.monotonic()
    container_logs.save_containers(docker, ["bbb", "aaa"], warn=warned.append)
    assert time.monotonic() - t0 < 10
    assert list(saved(docker)) == ["nextseek-aaa.log.gz"]
    assert not list((docker / "container-logs").glob("*.part"))
    assert len(warned) == 1 and "bbb" in warned[0]


def test_a_missing_docker_or_a_low_disk_only_warns(docker, monkeypatch):
    warned = []
    monkeypatch.setattr(container_logs, "MIN_FREE_BYTES", 1 << 62)
    container_logs.save_containers(docker, ["aaa"], warn=warned.append)
    monkeypatch.setattr(container_logs, "DOCKER", str(docker / "no-such-docker"))
    container_logs.save_services(docker, {}, ["web"], warn=warned.append)
    assert saved(docker) == {} and len(warned) == 2


def test_a_log_too_long_to_save_in_time_keeps_its_last_7_days_under_a_partial_name(docker, monkeypatch):
    monkeypatch.setenv("FAKE_LOGS", "long")
    monkeypatch.setattr(container_logs, "TIMEOUT_S", 0.5)
    warned = []
    container_logs.save_containers(docker, ["bbb"], warn=warned.append)
    (name, path), = saved(docker).items()
    assert name == "nextseek-bbb.last-7-days.log.gz"
    assert gzip.decompress(path.read_bytes()).decode() == "since 168h of bbb\n"
    assert len(warned) == 1 and "last 7 days" in warned[0]
    assert not list(path.parent.glob("*.part"))


def test_only_our_own_old_logs_and_stale_part_files_are_deleted(docker):
    folder = docker / "container-logs"
    folder.mkdir()
    old, stale = "20200101T000000Z-web-1.log.gz", "20200101T000000Z-web-2.log.gz.part"
    keep = ["20200101T000001Z-web-1.log.gz", "20200101T000001Z-web-2.log.gz.part",   # recent
            "notes.txt", "web.log.gz", "other.part"]                                  # not our names
    for name in [old, stale, *keep]:
        (folder / name).write_text("x")
    (folder / "20200101T000002Z-web-1.log.gz").mkdir()
    (docker / old).write_text("outside the folder")
    now = time.time()
    for path, age in [(folder / old, 91 * 86400), (folder / stale, 2 * 3600), (folder / "notes.txt", 91 * 86400),
                      (folder / "web.log.gz", 91 * 86400), (folder / "other.part", 91 * 86400),
                      (folder / "20200101T000002Z-web-1.log.gz", 91 * 86400), (docker / old, 91 * 86400)]:
        os.utime(path, (now - age, now - age))
    container_logs.save_containers(docker, ["aaa"], warn=pytest.fail)
    assert not (folder / old).exists() and not (folder / stale).exists()
    assert all((folder / n).exists() for n in [*keep, "20200101T000002Z-web-1.log.gz"])
    assert (docker / old).exists()


def test_a_symlinked_folder_is_not_followed(docker):
    (docker / "elsewhere").mkdir()
    (docker / "container-logs").symlink_to(docker / "elsewhere")
    warned = []
    container_logs.save_containers(docker, ["aaa"], warn=warned.append)
    assert not list((docker / "elsewhere").iterdir()) and warned


def test_the_folder_is_out_of_git_and_of_the_image_build_and_no_container_mounts_it():
    root = Path(__file__).resolve().parents[2]
    assert "/container-logs/" in (root / ".gitignore").read_text().splitlines()
    assert "container-logs/" in (root / ".dockerignore").read_text().splitlines()
    for compose in root.glob("docker-compose*.yml"):
        assert "container-logs" not in compose.read_text()


# ---- where a rebuild calls it ----

def test_the_swap_saves_the_old_container_after_it_stops_and_before_it_goes(tmp_path, monkeypatch):
    (tmp_path / "docker" / "nginx-upstream").mkdir(parents=True)
    fake = FakeDocker(tmp_path)
    monkeypatch.setattr(container_logs, "save_containers",
                        lambda root, ids, **kw: fake.calls.append(["save-log", *ids]))
    run_swap(fake, tmp_path)
    order = [" ".join(c) for c in fake.calls]
    assert order.index(f"docker stop {OLD}") < order.index(f"save-log {OLD}") < order.index(f"docker rm {OLD}")


@pytest.mark.parametrize("kw, saved_id, removal", [
    ({"warm_rc": 1}, NEW, f"docker rm -f {NEW}"),   # why did the new one not come up
    ({"nginx_running": False}, OLD, "docker compose up -d --no-deps --force-recreate web"),
])
def test_the_swaps_other_removals_save_first(tmp_path, monkeypatch, kw, saved_id, removal):
    (tmp_path / "docker" / "nginx-upstream").mkdir(parents=True)
    fake = FakeDocker(tmp_path, **kw)
    monkeypatch.setattr(container_logs, "save_containers",
                        lambda root, ids, **kw: fake.calls.append(["save-log", *ids]))
    try:
        run_swap(fake, tmp_path)
    except web_swap.SwapError:
        pass
    order = [" ".join(c) for c in fake.calls]
    assert order.index(f"save-log {saved_id}") < order.index(removal)


repo = cc.repo


def _record(monkeypatch) -> list:
    from startup.lib import docker_ops

    seen: list = []
    monkeypatch.setattr(docker_ops, "compose_up", lambda **kw: seen.append(("up", tuple(kw["services"]),
                                                                            bool(kw.get("force_recreate")))))
    monkeypatch.setattr(container_logs, "save_services",
                        lambda root, env, services, **kw: seen.append(("save", tuple(services))))
    return seen


@pytest.mark.parametrize("args", [[], ["--stop-first"], ["--recreate-nginx"], ["--component", "bedrock-proxy"]],
                         ids=["app", "stop-first", "nginx", "proxy"])
def test_every_forced_recreate_of_a_rebuild_is_saved_first(repo, monkeypatch, args):
    cc._saved_state(repo, ci_profile="dev")
    cc._mock_rebuild(monkeypatch)
    cc._stub_nessie_prerequisites(monkeypatch)
    monkeypatch.setattr(cli.validate, "check_after_nginx_recreate", lambda *a: ())
    monkeypatch.setattr(cli.validate, "seek_started_at", lambda *a: "t")
    seen = _record(monkeypatch)
    result = CliRunner().invoke(cli.app, ["rebuild", "--no-ci", *args])
    assert result.exit_code == 0, result.output
    before: set = set()
    forced = 0
    for step in seen:
        if step[0] == "save":
            before.update(step[1])
        elif step[2]:
            forced += 1
            assert set(step[1]) <= before, seen
    assert forced


@pytest.mark.parametrize("switchover", [False, True], ids=["stop-first", "switchover"])
def test_no_log_is_saved_while_web_is_down(repo, monkeypatch, switchover):
    """A save can take minutes a container. Stop-first web waits for the worker's migrate, so a save between the two
    recreates, or after the switchover's stop, would keep the restart page up that much longer."""
    from startup.steps import volumes

    cc._saved_state(repo, ci_profile="dev")
    cc._mock_rebuild(monkeypatch)
    cc._stub_nessie_prerequisites(monkeypatch)
    cc._stub_ownership(monkeypatch, user_changed=switchover)
    seen = _record(monkeypatch)
    monkeypatch.setattr(volumes, "stop_app_services", lambda root, env: seen.append(("stop", ("web",), True)))
    result = CliRunner().invoke(cli.app, ["rebuild", "--no-ci", *([] if switchover else ["--stop-first"])])
    assert result.exit_code == 0, result.output
    down = next(i for i, step in enumerate(seen) if step[0] != "save" and "web" in step[1] and step[2])
    saves = [s for step in seen if step[0] == "save" for s in step[1]]
    assert not [step for step in seen[down:] if step[0] == "save" and step[1]], seen
    assert {"web", "nextseek"} <= set(saves) and len(saves) == len(set(saves)), seen   # all of them, none twice
    assert not switchover or set(ownership.STOP_SERVICES) <= set(saves)


def test_a_web_that_had_exited_is_saved_before_the_plain_up_replaces_it(tmp_path, monkeypatch):
    class Exited(FakeDocker):
        def __call__(self, cmd):
            r = super().__call__(cmd)
            if list(cmd) == ["docker", "compose", "ps", "-a", "-q", "web"]:
                r.stdout = OLD
            return r

    (tmp_path / "docker" / "nginx-upstream").mkdir(parents=True)
    fake = Exited(tmp_path, web_ids=())
    monkeypatch.setattr(container_logs, "save_containers",
                        lambda root, ids, **kw: fake.calls.append(["save-log", *ids]))
    assert run_swap(fake, tmp_path) == "started"
    order = [" ".join(c) for c in fake.calls]
    assert order.index(f"save-log {OLD}") < order.index("docker compose up -d --no-deps web")


def test_a_rebuild_whose_every_save_fails_still_succeeds_and_says_so(repo, monkeypatch):
    real = container_logs.save_services
    cc._saved_state(repo, ci_profile="dev")
    cc._mock_rebuild(monkeypatch)                        # stubs the save,
    monkeypatch.setattr(container_logs, "save_services", real)   # so put the real one back: DOCKER is /bin/false
    result = CliRunner().invoke(cli.app, ["rebuild", "--no-ci"])
    assert result.exit_code == 0, result.output
    assert "not saved" in result.output


def test_an_old_file_that_cannot_be_deleted_does_not_stop_the_save(docker, monkeypatch):
    def refuse(folder):
        raise PermissionError("not yours")
    monkeypatch.setattr(container_logs, "_delete_old", refuse)
    warned = []
    container_logs.save_containers(docker, ["aaa"], warn=warned.append)
    assert list(saved(docker)) == ["nextseek-aaa.log.gz"] and len(warned) == 1
