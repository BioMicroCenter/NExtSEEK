"""Shared logins never run the agent: the graph engine answers (operator ruling 2026-11-30, hardening item 4).

dev's seed logins (demo, user) are used by several people; one of them used the agent to probe the sandbox
on 26 Nov. Any turn routed to Container-CC for a login named in DMAC_CC_MEMORY_SHARED_LOGINS (the router's
choice, a follow-up, a sticky chat or an admin's force) goes to the graph engine instead, on the record as
source ``shared_login``. A named login is unchanged.
"""
from __future__ import annotations

import pytest

from NessieAI.router import policy
from NessieAI.router import router as cc_router

SHARED = frozenset({"demo", "user"})


def _cc(source):
    return cc_router.RouteDecision(route=cc_router.ROUTE_CC, model_class="opus", model_id="m",
                                   reasoning="r", source=source)


@pytest.mark.parametrize("source", ["baml", "forced", "sticky", "followup"])
def test_a_shared_login_cc_turn_goes_to_the_graph_engine(source):
    d = policy._ns_for_shared_login(_cc(source), "Demo", SHARED)
    assert d.route == cc_router.ROUTE_NS and d.model_id is None
    assert d.source == "shared_login"
    assert d.attempted_route == cc_router.ROUTE_CC and d.attempted_source == source


def test_a_named_login_is_unchanged():
    d = _cc("baml")
    assert policy._ns_for_shared_login(d, "alice", SHARED) is d


def test_a_graph_turn_is_unchanged():
    d = cc_router.RouteDecision(route=cc_router.ROUTE_NS, model_class=None, model_id=None, reasoning="r",
                                source="baml")
    assert policy._ns_for_shared_login(d, "demo", SHARED) is d
