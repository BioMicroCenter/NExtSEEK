"""A project report that cannot run says why, in words the caller may read.

An annual progress report on a name that is no project replied "Error: unknown error": an RPPR result carries its
errors on its three blocks and none on top, which is where the reply reads. The runners run for real up to the
project lookup, which raises before any database is touched.
"""
from __future__ import annotations

import types

import pytest
from mysql.connector.errors import InterfaceError
from neo4j.exceptions import ServiceUnavailable

from chat_nextseek.graph_scope import SCOPE_ATTR, GraphScope
from chat_nextseek.reports import runners

PROJECTS = {"PROJECT ONE": 1, "PROJECT TWO": 2}


def _config(scope):
    config = types.SimpleNamespace(PROJECT_NAME_TO_ID=dict(PROJECTS))
    setattr(config, SCOPE_ATTR, scope)
    return config


def _run(tmp_path, project, mode, scope):
    plan = types.SimpleNamespace(project=project, years=[], month_range=None, day_range=None, summary_mode=mode,
                                 reporter_context=None)
    result, _files, _summary = runners.run_reporter_summary(_config(scope), plan, tmp_path)
    return result


ADMIN = GraphScope(project_ids=(), is_admin=True)
MEMBER = GraphScope(project_ids=(1,), is_admin=False)


@pytest.mark.parametrize("mode", ["RPPR", "samples", "protocols", "published"])
@pytest.mark.parametrize("project", ["Zebrafish", "Qwerty"])
def test_an_unknown_project_is_named_on_top_without_a_repr(tmp_path, project, mode):
    result = _run(tmp_path, project, mode, ADMIN)
    assert result["ok"] is False
    assert result["error"].startswith(f"Unknown project '{project}'. Expected one of: ")
    assert "Error(" not in result["error"]


@pytest.mark.parametrize("mode", ["RPPR", "samples"])
@pytest.mark.parametrize("scope, listed", [(MEMBER, "['PROJECT ONE']"), (None, "[]")])
def test_only_the_callers_projects_are_listed(tmp_path, scope, listed, mode):
    error = _run(tmp_path, "Zebrafish", mode, scope)["error"]
    assert f"Expected one of: {listed} " in error
    assert "PROJECT TWO" not in error


@pytest.mark.parametrize("mode", ["RPPR", "samples"])
@pytest.mark.parametrize("exc, said", [
    (InterfaceError("Can't connect to server on 'db.internal' (111)"), "a database read failed (InterfaceError)"),
    (ServiceUnavailable("no route to 'graph.internal'"), "a database read failed (ServiceUnavailable)"),
    (runners._GraphReadError("bad Cypher on 'graph.internal'"), "a database read failed (_GraphReadError)"),
    (KeyError("db.internal"), "the report step failed (KeyError)"),
    (PermissionError("/srv/private"), "the report step failed (PermissionError)"),
])
def test_a_failure_that_is_not_about_the_request_names_only_its_class(monkeypatch, tmp_path, mode, exc, said):
    def boom(*a, **k):
        raise exc
    for name in ("run_project_sample_report", "run_project_protocols_report", "run_project_published_report"):
        monkeypatch.setattr(runners, name, boom)
    assert _run(tmp_path, "Project one", mode, ADMIN)["error"] == said
