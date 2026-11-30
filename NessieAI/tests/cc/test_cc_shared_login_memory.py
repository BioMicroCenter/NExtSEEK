"""Shared logins carry no memory from one chat to the next (operator ruling 2026-11-29).

A login several people use (dev's ``demo`` and ``user``) handed each person's agent the earlier
chats of everyone else: their summaries in the agent's CLAUDE.md and their transcripts mounted
read-only. One person's commands thereby steered the next person's agent. For a login named in
``DMAC_CC_MEMORY_SHARED_LOGINS`` (default ``demo,user``) every turn is a fresh session for memory:
no window, no transcripts, no sync summarizer call; and the background sweep writes no summary for
it. The within-chat digest and previous-turn files stay: same chat, same person.
"""
from __future__ import annotations

from NessieAI.cc import cc_config
from NessieAI.cc.turn import _memory_is_fresh
from nextseek_api.cc_assistant import cc_sweep


class _Req:
    def __init__(self, fresh=False):
        self.fresh_session = fresh


def test_default_shared_logins():
    assert cc_config.CCMemoryConfig.from_env({}).shared_logins == frozenset({"demo", "user"})


def test_shared_logins_from_env_and_empty_turns_it_off():
    cfg = cc_config.CCMemoryConfig.from_env({"DMAC_CC_MEMORY_SHARED_LOGINS": " lab1 , Lab2 ,"})
    assert cfg.shared_logins == frozenset({"lab1", "lab2"})
    assert cc_config.CCMemoryConfig.from_env({"DMAC_CC_MEMORY_SHARED_LOGINS": ""}).shared_logins == frozenset()


def test_a_shared_login_is_always_fresh():
    cfg = cc_config.CCMemoryConfig.from_env({})
    assert _memory_is_fresh(_Req(), "demo", cfg) is True
    assert _memory_is_fresh(_Req(), "DEMO", cfg) is True


def test_a_named_login_keeps_its_memory_unless_it_asked_for_a_fresh_session():
    cfg = cc_config.CCMemoryConfig.from_env({})
    assert _memory_is_fresh(_Req(), "alice", cfg) is False
    assert _memory_is_fresh(_Req(fresh=True), "alice", cfg) is True


def test_the_sweep_never_reads_a_shared_logins_sessions(monkeypatch):
    class U:
        def __init__(self, n):
            self.username = n

    class Users:
        class objects:
            @staticmethod
            def all():
                return [U("demo"), U("alice"), U("user")]

    asked = []
    monkeypatch.delenv("DMAC_CC_MEMORY_SHARED_LOGINS", raising=False)
    monkeypatch.setattr("django.contrib.auth.models.User", Users)
    monkeypatch.setattr("NessieAI.cc.turn._session_metas",
                        lambda user, current_id, paths, mem_cfg, project_dirname=None: asked.append(user.username) or [])
    cc_sweep._run_sweep()
    assert asked == ["alice"]
