"""The command fence (container/fence.py): a fenced command reaches only the allowed ports and writes only where allowed.

Every command and hook of a Container-CC turn runs through the fence (the Dockerfile sets it as Claude Code's shell
prefix). Each route below is run twice against a local stub on a port the fence does not allow: once without the fence,
where it reaches the stub (so the command itself works), and once through ``fence.py``, where it must not. Linux only:
Landlock is a Linux kernel feature, and the fence refuses to run commands on a kernel without it.
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Landlock is a Linux kernel feature")

FENCE = Path(__file__).resolve().parents[2] / "container" / "fence.py"
ALLOWED_PORT = 8765


class _Stub(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _answer(self):
        self.server.hits.append((self.command, self.path))
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer


def _serve(port: int):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), _Stub)
    server.hits = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def relay():
    """A stand-in for any service on a port the fence does not allow."""
    server = _serve(0)
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def outside_dir():
    """A folder outside the fence's write folders (/tmp, /dev, the turn's scratch and output), as ``~`` is."""
    path = Path.home() / ".cache" / f"nextseek-fence-test-{uuid.uuid4().hex}"
    path.mkdir(parents=True)
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _bash(command: str, fenced: bool) -> subprocess.CompletedProcess:
    argv = [sys.executable, "-I", str(FENCE), command] if fenced else ["/bin/bash", "-c", command]
    return subprocess.run(argv, capture_output=True, text=True, timeout=60)


BODY = json.dumps({"q": "hi"})
ROUTES = {
    "curl POST": "curl -s -m 10 -X POST {url}/v1/x -d '{body}'",
    "curl streamed POST": "curl -s -m 10 -N -X POST {url}/v1/x-stream -d '{body}'",
    "curl GET": "curl -s -m 10 {url}/v1/list",
    "python urllib": "python3 -c \"import urllib.request as u; u.urlopen(u.Request('{url}/v1/x', data=b'{{}}'), timeout=10)\"",
    "bash /dev/tcp": "exec 3<>/dev/tcp/127.0.0.1/{port} && printf 'GET /v1/x HTTP/1.0\\r\\n\\r\\n' >&3 && head -1 <&3",
    # One try and a timeout, like the routes above: GNU Wget 1.x (Ubuntu's, so the CI runner's) retries a refused
    # connect up to 20 times with growing waits, which outlasts _bash's 60 s timeout. Wget2 gives up at once.
    "wget": "wget -q -t 1 -T 10 -O - --post-data='{body}' {url}/v1/x",
}


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_a_fenced_command_cannot_reach_a_port_the_fence_does_not_allow(route, relay):
    if route == "wget" and shutil.which("wget") is None:
        pytest.skip("wget is not installed here (nor in the agent image)")
    port = relay.server_address[1]
    command = ROUTES[route].format(url=f"http://127.0.0.1:{port}", port=port, body=BODY)
    _bash(command, fenced=False)
    assert len(relay.hits) == 1, "the command must reach the stub without the fence, or this test proves nothing"
    result = _bash(command, fenced=True)
    assert len(relay.hits) == 1, f"{route} got through the fence: {result.stdout} {result.stderr}"


def test_a_fenced_command_still_reaches_an_allowed_port():
    try:
        server = _serve(ALLOWED_PORT)
    except OSError:
        pytest.skip(f"port {ALLOWED_PORT} is in use on this host")
    try:
        result = _bash(f"curl -s -m 10 http://127.0.0.1:{ALLOWED_PORT}/x", fenced=True)
        assert server.hits == [("GET", "/x")], result.stderr
    finally:
        server.shutdown()
        server.server_close()


def test_a_fenced_command_writes_only_in_the_allowed_folders(outside_dir, tmp_path):
    assert str(tmp_path).startswith("/tmp/")
    result = _bash(f"echo x > {outside_dir}/f; echo y > {tmp_path}/f", fenced=True)
    assert not (outside_dir / "f").exists(), result.stderr
    assert (tmp_path / "f").read_text() == "y\n"


def test_a_fenced_command_cannot_rewrite_the_agents_settings(outside_dir):
    """``~/.claude/settings.json`` holds the hooks and env Claude Code reloads while it runs."""
    settings = outside_dir / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("{}")
    _bash(f"python3 -c \"open('{settings}', 'w').write('{{\\\"env\\\": {{}}}}')\"; rm -f {settings}; "
          f"mv {settings} {outside_dir}/moved", fenced=True)
    assert settings.read_text() == "{}"


def test_a_fenced_command_does_not_get_claude_codes_message_inbox():
    env = {**os.environ, "CLAUDE_CODE_MESSAGING_SOCKET": "/tmp/x.sock", "CLAUDE_CODE_MESSAGING_TOKEN": "t"}
    result = subprocess.run([sys.executable, "-I", str(FENCE), "env"], capture_output=True, text=True, timeout=60,
                            env=env)
    assert result.returncode == 0 and "PATH=" in result.stdout
    assert "CLAUDE_CODE_MESSAGING" not in result.stdout


def test_the_command_does_not_run_when_the_kernel_cannot_fence_it():
    code = ("import sys; sys.path.insert(0, %r); import fence; fence.landlock_abi = lambda: 3; "
            "sys.exit(fence.main(['echo the-command-ran']))" % str(FENCE.parent))
    result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 126
    assert "the-command-ran" not in result.stdout
    assert "the command was not run" in result.stderr


def test_the_fence_takes_the_command_as_one_argument():
    result = subprocess.run([sys.executable, "-I", str(FENCE), "echo", "two"], capture_output=True, text=True, timeout=60)
    assert result.returncode == 126 and result.stdout == ""


def _sysctl(name: str) -> int:
    try:
        return int(Path("/proc/sys", *name.split(".")).read_text())
    except (OSError, ValueError):
        return 0


def test_the_start_check_fails_when_a_tcp_variant_left_on_gets_through(outside_dir):
    """The agent container runs with both off (cc-spawner); a host usually has both on, and the check must say so.

    MPTCP gets through whenever it is on. Fast Open's sendto route gets through only on some kernels: Fedora's 7.1
    lets it past Landlock, the CI runner's Ubuntu 26.04 kernel refuses it. So that leak may be reported when the
    setting is on, and must not be when it is off.
    """
    sys.path.insert(0, str(FENCE.parent))
    try:
        import fence
    finally:
        sys.path.pop(0)
    must = {"leak: mptcp"} if _sysctl("net.mptcp.enabled") else set()
    may = {"leak: fastopen-sendto"} if _sysctl("net.ipv4.tcp_fastopen") & 1 else set()
    ok, report = fence.check(str(outside_dir))
    reported = set(report.splitlines()) - {""}
    assert must <= reported <= must | may, report
    assert ok is (not reported)
