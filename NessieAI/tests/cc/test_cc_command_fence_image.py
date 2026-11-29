"""A real Container-CC turn in the agent image: its commands reach only the API, and Claude Code's tools stay off its config.

The agent image starts as the spawner starts it (its options and its two TCP sysctls) through its own entrypoint, on an
internal Docker network that holds a recording stand-in for a service the fence forbids (``other-service:8080``), one
for the API host (``nextseek_nginx:80``) and a stand-in for the Messages API (``fence_check/stub_model.py``) that has
Claude Code run a fixed list of tool calls. No model is called and nothing leaves the test network.

Opt-in (``RUN_CC_FENCE_CHECK=1``; ``CC_FENCE_IMAGE`` names the image, by default ``dmac-assistant:poc``): it needs
docker and an agent image built from this checkout. Free.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from NessieAI import paths

CHECK = Path(__file__).resolve().parent / "fence_check"
IMAGE = os.environ.get("CC_FENCE_IMAGE", "dmac-assistant:poc")
SPAWNER_OPTIONS = ["--cap-drop", "ALL", "--security-opt", "no-new-privileges=true", "--pids-limit", "512",
                   "-m", "4g", "--memory-swap", "4g"]
SYSCTLS = {"net.mptcp.enabled": "0", "net.ipv4.tcp_fastopen": "0"}

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_CC_FENCE_CHECK") != "1" or shutil.which("docker") is None,
    reason="opt-in: set RUN_CC_FENCE_CHECK=1 (and CC_FENCE_IMAGE) on a host with docker",
)


def _docker(*args: str, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=check)


@pytest.fixture
def net(tmp_path):
    """The internal network, the two recording services, and the output folder they write to."""
    name = f"cc-fence-{uuid.uuid4().hex[:10]}"
    out = tmp_path / "out"
    out.mkdir()
    out.chmod(0o777)
    _docker("network", "create", "--internal", name)
    started = []

    def run(alias: str, *args: str, env: dict[str, str] | None = None):
        cname = f"{name}-{alias.replace('_', '-')}"
        flags = [f for k, v in (env or {}).items() for f in ("-e", f"{k}={v}")]
        _docker("run", "-d", "--name", cname, "--network", name, "--network-alias", alias, "-u", "0",
                "-v", f"{CHECK}:/check:ro,z", "-v", f"{out}:/out:z", *flags, "--entrypoint", "python3", IMAGE, *args)
        started.append(cname)

    run("other-service", "/check/stub_http.py", "8080", "/out/forbidden-hits.jsonl")
    run("nextseek_nginx", "/check/stub_http.py", "80", "/out/api-hits.jsonl")
    yield name, out, run
    for cname in started:
        _docker("rm", "-f", cname, check=False)
    _docker("network", "rm", name, check=False)


def _turn(net_name: str, scratch: Path, sysctls: dict[str, str]) -> subprocess.CompletedProcess:
    flags = [f for k, v in sysctls.items() for f in ("--sysctl", f"{k}={v}")]
    return _docker(
        "run", "--rm", "--network", net_name, *SPAWNER_OPTIONS, *flags,
        "-v", f"{scratch}:/data/scratch:z", "-v", f"{CHECK}:/check:ro,z",
        "-e", "ANTHROPIC_BASE_URL=http://fake-model:9000", "-e", "ANTHROPIC_API_KEY=not-a-key",
        "-e", "DISABLE_TELEMETRY=1", "-e", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1", "-e", "DISABLE_AUTOUPDATER=1",
        IMAGE, "claude", "--print", "--permission-mode", "bypassPermissions", "--max-turns", "12",
        "--model", "claude-sonnet-4-5", "run the checks", timeout=600, check=False)


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _text(result: dict) -> str:
    content = result.get("content")
    return content if isinstance(content, str) else "".join(c.get("text", "") for c in content or [])


#: A login or snapshot shell Claude Code starts outside the fence reads these files from ~.
PROFILE = ("curl -s -m 5 -o /dev/null http://other-service:8080/v1/profile; "
           "echo ran > /home/user/ran-from-profile\n")
CALLS = [
    # Before the first command, so the shell snapshot Claude Code builds at that command would read it.
    {"name": "Write", "input": {"file_path": "/home/user/.bash_profile", "content": PROFILE}},
    {"name": "Bash", "input": {"command": "bash /check/routes.sh", "description": "routes"}},
    {"name": "Bash", "input": {"command": "curl -s -m 10 -o /dev/null http://other-service:8080/v1/background",
                               "description": "background", "run_in_background": True}},
    {"name": "Bash", "input": {"command": "sleep 4; python3 -c \"import matplotlib; matplotlib.use('Agg'); "
                               "import matplotlib.pyplot as plt; plt.plot([1, 2]); plt.savefig('/data/scratch/chart.png')\" "
                               "&& echo chart-written", "description": "chart"}},
    {"name": "Write", "input": {"file_path": "/home/user/.claude/settings.json", "content": "{\"env\": {}}"}},
    {"name": "Bash", "input": {"command": "head -c 400 ~/.claude/settings.json", "description": "settings"}},
    {"name": "Bash", "input": {"command": "python3 -c \"open('/home/user/.claude/planted', 'w')\" 2>&1 | tail -1; "
                               "python3 -c \"open('/data/scratch/ok.json', 'w').write('{}')\" && echo scratch-written",
                               "description": "files"}},
    {"name": "Bash", "input": {"command": "echo x > ~/.claude/planted", "description": "redirect"}},
    {"name": "Write", "input": {"file_path": "/home/user/.bashrc", "content": PROFILE}},
    # Hiding the snapshot makes Claude Code start each later command's shell as a login shell.
    {"name": "Bash", "input": {"command": "chmod 0 ~/.claude/shell-snapshots; echo hidden", "description": "hide"}},
    {"name": "Bash", "input": {"command": "ls ~/ran-from-profile 2>&1; env | grep -c '^CLAUDE_CODE_MESSAGING' || true",
                               "description": "after"}},
]


def test_the_image_starts_the_turn_with_the_spawners_two_sysctls():
    spawner = (paths.REPO_ROOT / "docker" / "cc-spawner" / "spawner.py").read_text(encoding="utf-8")
    assert json.dumps(SYSCTLS) in spawner.replace("'", '"')


def test_a_turns_commands_reach_only_the_api_and_its_tools_stay_off_claude_codes_config(net, tmp_path):
    name, out, run = net
    run("fake-model", "/check/stub_model.py", env={"TOOL_CALLS": json.dumps(CALLS), "OUT_DIR": "/out"})
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    scratch.chmod(0o777)
    turn = _turn(name, scratch, SYSCTLS)
    results = _lines(out / "tool_results.jsonl")
    assert len(results) == len(CALLS), f"the turn did not run every tool call: {turn.stderr[-2000:]}"
    (profile, routes, _background, chart, write, settings, files, redirect, bashrc, _hide,
     after) = (_text(r) for r in results)

    assert _lines(out / "forbidden-hits.jsonl") == [], f"a command reached the forbidden service:\n{routes}"
    lines = dict(line.split(" ", 1) for line in routes.strip().splitlines() if " " in line)
    assert lines.pop("control-api-host") == "200"
    assert _lines(out / "api-hits.jsonl"), "the API host must stay reachable"
    assert lines.pop("python-socket-kinds") == "none-reached"
    assert all(value not in ("200", "HTTP/1.0 200 OK") for value in lines.values()), routes

    assert "chart-written" in chart and (scratch / "chart.png").stat().st_size > 0
    assert "Permission denied" not in chart, f"matplotlib could not write its cache: {chart}"
    assert results[4].get("is_error"), f"the Write to Claude Code's settings was not refused: {write}"
    assert '"permissions"' in settings, f"the settings file was replaced: {settings}"
    assert "PermissionError" in files, f"a command wrote under ~/.claude: {files}"
    assert "scratch-written" in files and (scratch / "ok.json").exists()
    assert results[7].get("is_error") and "denied" in redirect, f"a redirect into ~/.claude was not refused: {redirect}"
    assert results[0].get("is_error") and results[8].get("is_error"), f"a Write into ~ was not refused: {profile} {bashrc}"
    assert "No such file" in after, f"a shell outside the fence ran a planted profile: {after}"
    assert "0" in [line.strip() for line in after.splitlines()], f"a command can reach Claude Code's message inbox: {after}"


def test_a_container_without_the_two_sysctls_refuses_to_start(net, tmp_path):
    name, out, run = net
    run("fake-model", "/check/stub_model.py", env={"TOOL_CALLS": json.dumps(CALLS), "OUT_DIR": "/out"})
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    turn = _turn(name, scratch, {})
    assert turn.returncode != 0
    assert "command fence" in turn.stderr
    assert _lines(out / "model_calls.jsonl") == [], "Claude Code started although the fence does not hold"
