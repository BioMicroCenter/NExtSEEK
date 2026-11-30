"""Per-login limits on agent turns (operator ruling 2026-11-30, hardening item 4).

A login may start at most NEXTSEEK_CC_TURNS_PER_HOUR (30) Container-CC turns in a rolling hour and
NEXTSEEK_CC_TURNS_PER_DAY (150) in a rolling day; logins in NEXTSEEK_CC_LIMIT_EXEMPT (each box's CI and
test-run logins) have no limit. Graph-engine turns are not counted. Counted from the turn-pass rows, one per
agent turn.
"""
from __future__ import annotations

import datetime as dt

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from NessieAI.cc import cc_config
from NessieAI.cc.turn import _cc_turn_limit_reached
from nextseek_api.assistant.models_db import CCTurn, ChatSession, QueryTask
from nextseek_api.assistant.turn_pass import issue_pass


class TurnLimitTests(TestCase):
    databases = {"default"}

    def setUp(self):
        self.user = User.objects.create_user("alice", password="p")
        self.chat = ChatSession.objects.create(user=self.user)

    def _turns(self, n, ago=dt.timedelta(minutes=5)):
        for _ in range(n):
            task = QueryTask.objects.create(session=self.chat, user=self.user, query="q", status="done")
            turn, _raw = issue_pass(task=task, chat=self.chat, user=self.user, login=("alice", "p"))
            CCTurn.objects.filter(pk=turn.pk).update(created_at=timezone.now() - ago)

    def _limits(self, **env):
        return cc_config.CCLimits.from_env({"NEXTSEEK_CC_TURNS_PER_HOUR": "3", "NEXTSEEK_CC_TURNS_PER_DAY": "5", **env})

    def test_defaults(self):
        lim = cc_config.CCLimits.from_env({})
        assert (lim.per_hour, lim.per_day, lim.exempt) == (30, 150, frozenset())

    def test_under_the_hourly_limit_runs(self):
        self._turns(2)
        assert _cc_turn_limit_reached(self.user, self._limits()) is False

    def test_at_the_hourly_limit_stops(self):
        self._turns(3)
        assert _cc_turn_limit_reached(self.user, self._limits()) is True

    def test_older_turns_count_only_toward_the_day(self):
        self._turns(4, ago=dt.timedelta(hours=3))
        assert _cc_turn_limit_reached(self.user, self._limits()) is False
        self._turns(1, ago=dt.timedelta(hours=5))
        assert _cc_turn_limit_reached(self.user, self._limits()) is True

    def test_an_exempt_login_has_no_limit(self):
        self._turns(6)
        assert _cc_turn_limit_reached(self.user, self._limits(NEXTSEEK_CC_LIMIT_EXEMPT="Alice, ci")) is False
