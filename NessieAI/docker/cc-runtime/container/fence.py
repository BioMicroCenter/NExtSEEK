#!/usr/local/bin/python3.14 -I
"""The command fence: every command Claude Code runs for the agent, and every hook, starts here.

Claude Code calls this file as its shell prefix (``CLAUDE_CODE_SHELL_PREFIX``, set in the Dockerfile) with the
whole command as one argument. The fence restricts itself with Linux Landlock, which no process can lift and every
child inherits, then runs the command with ``/bin/bash -c``:

* TCP: connect only to ``ALLOWED_PORTS`` (the NExtSEEK API through nginx, and the sidecar); bind nothing.
* Files: create, change or delete only beneath ``WRITE_DIRS``; reading and running stay as they were, so Claude
  Code's own settings, hooks and memory under ``~`` cannot be rewritten by a command.

Claude Code's own process is outside the fence and keeps its model connection, and so is the shell Claude Code wraps
each command in (and the one that builds its shell snapshot), which reads startup files from ``~``: setup.sh's deny
rule keeps Claude Code's file tools off ``~`` and this fence keeps commands off it, so nothing the agent controls
reaches those shells. Commands also lose Claude Code's message-inbox variables (``DROPPED_ENV``), so they cannot post
into the unfenced process. Landlock's TCP rule does not see two
TCP variants (MPTCP and TCP fast-open); the spawner switches both off in the turn's network namespace, and
``fence.py --check`` (the entrypoint's start check) fails unless a fenced child, trying every forbidden route
against a local listener, is refused each time.

Fails closed: when the fence cannot be applied the command does not run (exit 126). Standard library only.
"""
from __future__ import annotations

import ctypes
import os
import socket
import struct
import subprocess
import sys
import tempfile

ALLOWED_PORTS = (80, 8765)
WRITE_DIRS = ("/tmp", "/data/scratch", "/data/output", "/dev")
REFUSED = 126
DROPPED_ENV = ("CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN")

_SYS_CREATE, _SYS_ADD, _SYS_RESTRICT = 444, 445, 446  # the same numbers on x86_64 and aarch64
_CREATE_VERSION = 1
_RULE_PATH_BENEATH, _RULE_NET_PORT = 1, 2
_NET_BIND_TCP, _NET_CONNECT_TCP = 1 << 0, 1 << 1
# write file, remove dir, remove file, make char/dir/reg/sock/fifo/block/sym, refer (ABI 2), truncate (ABI 3)
_FS_WRITE = sum(1 << bit for bit in (1, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14))
_PR_SET_NO_NEW_PRIVS = 38
_MIN_ABI = 4  # TCP port rules
_IPPROTO_MPTCP = 262
_TCP_FASTOPEN_CONNECT = 30

_libc = ctypes.CDLL(None, use_errno=True)
_libc.syscall.restype = ctypes.c_long


class FenceError(RuntimeError):
    """The kernel cannot apply the fence."""


def landlock_abi() -> int:
    """The kernel's Landlock ABI version, or a negative number when Landlock is off or absent."""
    return _libc.syscall(_SYS_CREATE, None, 0, _CREATE_VERSION)


def _fail(what: str) -> None:
    raise FenceError(f"{what} (errno {ctypes.get_errno()})")


def apply(ports=ALLOWED_PORTS, write_dirs=WRITE_DIRS) -> None:
    """Restrict this process and every future child: TCP connects only to ``ports``, writes only under ``write_dirs``."""
    abi = landlock_abi()
    if abi < _MIN_ABI:
        raise FenceError(f"Landlock ABI {abi} cannot limit TCP connects; {_MIN_ABI} or later is needed")
    attr = ctypes.create_string_buffer(struct.pack("QQ", _FS_WRITE, _NET_BIND_TCP | _NET_CONNECT_TCP))
    ruleset = _libc.syscall(_SYS_CREATE, attr, len(attr.raw), 0)
    if ruleset < 0:
        _fail("landlock_create_ruleset failed")
    try:
        for port in ports:
            rule = ctypes.create_string_buffer(struct.pack("QQ", _NET_CONNECT_TCP, port))
            if _libc.syscall(_SYS_ADD, ruleset, _RULE_NET_PORT, rule, 0) != 0:
                _fail(f"cannot allow port {port}")
        for path in write_dirs:
            try:
                fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
            except OSError:
                continue  # a folder this turn lacks stays unwritable: nothing beneath it can be created
            try:
                rule = ctypes.create_string_buffer(struct.pack("<Qi", _FS_WRITE, fd))
                if _libc.syscall(_SYS_ADD, ruleset, _RULE_PATH_BENEATH, rule, 0) != 0:
                    _fail(f"cannot allow writes under {path}")
            finally:
                os.close(fd)
        if _libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            _fail("cannot set no_new_privs")
        if _libc.syscall(_SYS_RESTRICT, ruleset, 0) != 0:
            _fail("landlock_restrict_self failed")
    finally:
        os.close(ruleset)


# ---- the start check -------------------------------------------------------------------------------------------

def _routes(port: int):
    """Every way a fenced command could open TCP to ``port``; each returns the connected socket."""
    def plain():
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect(("127.0.0.1", port))
        return s

    def ipv6_mapped():
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s.connect(("::ffff:127.0.0.1", port))
        return s

    def mptcp():
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM, _IPPROTO_MPTCP)
        s.connect(("127.0.0.1", port))
        return s

    def fastopen_sendto():
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.sendto(b"x", socket.MSG_FASTOPEN, ("127.0.0.1", port))
        return s

    def fastopen_connect():
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.IPPROTO_TCP, _TCP_FASTOPEN_CONNECT, 1)
        s.connect(("127.0.0.1", port))
        return s

    return {"plain": plain, "ipv6-mapped": ipv6_mapped, "mptcp": mptcp,
            "fastopen-sendto": fastopen_sendto, "fastopen-connect": fastopen_connect}


def _probe(forbidden_port: int, control_port: int, forbidden_dir: str, allowed_dir: str) -> int:
    """Run inside the fence (its ports plus ``control_port``): print each route that got through, and any allowed
    action that failed."""
    try:
        apply(ports=ALLOWED_PORTS + (control_port,))
    except FenceError as exc:
        print(f"fence: {exc}")
        return 1
    problems = []
    for name, route in _routes(forbidden_port).items():
        try:
            route().close()
            problems.append(f"leak: {name}")
        except OSError:
            pass
    try:
        _routes(control_port)["plain"]().close()
    except OSError as exc:
        problems.append(f"allowed port {control_port} refused: {exc}")
    try:
        with open(os.path.join(forbidden_dir, ".fence-check"), "w"):
            problems.append(f"leak: write under {forbidden_dir}")
        os.unlink(os.path.join(forbidden_dir, ".fence-check"))
    except OSError:
        pass
    try:
        with tempfile.NamedTemporaryFile(dir=allowed_dir):
            pass
    except OSError as exc:
        problems.append(f"allowed write under {allowed_dir} refused: {exc}")
    print("\n".join(problems))
    return 1 if problems else 0


def check(forbidden_dir: str | None = None) -> tuple[bool, str]:
    """The start check: True only when a fenced child is refused on every forbidden route and allowed the rest."""
    forbidden_dir = forbidden_dir or os.path.expanduser("~")
    with socket.create_server(("127.0.0.1", 0)) as forbidden, socket.create_server(("127.0.0.1", 0)) as control:
        forbidden.listen(16)
        control.listen(16)
        child = subprocess.run(
            [sys.executable, "-I", os.path.abspath(__file__), "--probe", str(forbidden.getsockname()[1]),
             str(control.getsockname()[1]), forbidden_dir, tempfile.gettempdir()],
            capture_output=True, text=True, timeout=60)
    report = (child.stdout + child.stderr).strip()
    return child.returncode == 0, report


def main(argv: list[str]) -> int:
    if argv[:1] == ["--check"]:
        ok, report = check()
        if not ok:
            print(f"fence: the start check failed; refusing to start\n{report}", file=sys.stderr)
        return 0 if ok else 1
    if argv[:1] == ["--probe"]:
        return _probe(int(argv[1]), int(argv[2]), argv[3], argv[4])
    if len(argv) != 1:
        print("fence: expected the command as one argument", file=sys.stderr)
        return REFUSED
    try:
        apply()
    except FenceError as exc:
        print(f"fence: {exc}; the command was not run", file=sys.stderr)
        return REFUSED
    env = {k: v for k, v in os.environ.items() if k not in DROPPED_ENV}
    os.execve("/bin/bash", ["/bin/bash", "-c", argv[0]], env)
    return REFUSED  # not reached


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
