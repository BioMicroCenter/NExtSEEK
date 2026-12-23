"""A turn that only counted one kind of sample still leaves ``samples.csv``: the counted samples are read through
the caller's scoped graph read, so "put them all in a spreadsheet" has its rows."""
import csv
import io
import json

import pytest

from NessieAI.cc import prior_turns
from NessieAI.tests.cc.test_prior_turns import _Graph, _graph_bundle, _ns_entry, _stage, outputs  # noqa: F401

from chat_nextseek.cypher_scope import Refused, scope_cypher
from chat_nextseek.graph_scope import GraphScope

NODES = {u: {"uuid": u, "id": i, "type": t, "title": u, "project_ids": [p], "Species": "x"}
         for i, (u, t, p) in enumerate([("NHP-1", "NHP", 2), ("NHP-2", "NHP", 2), ("NHP-3", "NHP", 9),
                                        ("TIS-1", "TIS", 2), ("TIS-2", "TIS", 2)], start=1)}
NHP_COUNT = ("MATCH (n:T_NHP) WHERE EXISTS { MATCH (f:T_D_FLOW)-[:DERIVED_FROM*1..12]->(n) } "
             "RETURN count(DISTINCT n) AS n")
TIS_COUNT = "MATCH (s:Sample) WHERE s.type = $t RETURN count(s) AS total"


class _Reader:
    """The scoped read: the real scope prover on every statement, then the nodes the caller may see."""

    def __init__(self, scope, prefix):
        self.scope, self.prefix, self.calls, self.cache_key = scope, prefix, [], repr(scope)

    def __call__(self, cypher, parameters):
        self.calls.append((cypher, dict(parameters)))
        out = scope_cypher(cypher, dict(parameters), self.scope)
        assert not isinstance(out, Refused), out.codes
        seen = out.parameters.get("__scope_projects")
        nodes = [n for u, n in sorted(NODES.items())
                 if (seen is None or set(n["project_ids"]) & set(seen))
                 and (u in parameters["uids"] if "uids" in parameters else u.startswith(self.prefix))]
        if "uids" in parameters:
            data = [{"sample": dict(n)} for n in nodes]
        else:
            limit = int(cypher.rsplit("LIMIT", 1)[1])
            data = [{"uuid": n["uuid"]} for n in nodes][:limit]
        return {"ok": True, "data": data, "count": len(data), "total": len(data), "truncated": False}


def _counted(outputs, cypher, n, parameters=None, column="n"):
    bundle = _graph_bundle(outputs)
    bundle["graph_plan"] = {"cypher": cypher, "explanation": "a count", "parameters": parameters or {}}
    bundle["graph_result"] = {"ok": True, "count": 1, "total": 1, "truncated": False, "data": [{column: n}]}
    return bundle


def _uuids(path):
    return [r["uuid"] for r in csv.DictReader(io.StringIO(path.read_text()))]


@pytest.mark.parametrize("cypher, parameters, column, prefix, n, expected", [
    (NHP_COUNT, {}, "n", "NHP", 3, ["NHP-1", "NHP-2", "NHP-3"]),
    (TIS_COUNT, {"t": "TIS"}, "total", "TIS", 2, ["TIS-1", "TIS-2"]),
])
def test_a_count_of_one_sample_variable_stages_the_counted_samples(tmp_path, outputs, cypher, parameters, column,
                                                                   prefix, n, expected):
    reader = _Reader(GraphScope.admin("test"), prefix)
    bundle = _counted(outputs, cypher, n, parameters, column)
    dest, manifest = _stage(tmp_path, outputs, [_ns_entry()], [bundle], graph_query=reader)
    assert _uuids(dest / "turn-01" / "samples.csv") == expected
    first, first_parameters = reader.calls[0]
    assert first.startswith(cypher.split("RETURN")[0]) and "RETURN DISTINCT" in first
    assert first_parameters == parameters
    md = (dest / "MANIFEST.md").read_text()
    assert f"sample UIDs: {n}, in `samples.csv`" in md and "no sample UIDs" not in md
    assert "change only its RETURN" not in md
    # Read once: a later staging keeps the file.
    again = _Reader(GraphScope.admin("test"), prefix)
    _stage(tmp_path, outputs, [_ns_entry()], [bundle], graph_query=again)
    assert again.calls == [] and _uuids(dest / "turn-01" / "samples.csv") == expected


def test_a_limited_caller_gets_only_the_samples_the_counting_turn_could_see(tmp_path, outputs):
    reader = _Reader(GraphScope.for_projects([2]), "NHP")
    dest, _ = _stage(tmp_path, outputs, [_ns_entry()], [_counted(outputs, NHP_COUNT, 2)], graph_query=reader)
    assert _uuids(dest / "turn-01" / "samples.csv") == ["NHP-1", "NHP-2"]


def test_a_read_that_disagrees_with_the_count_stages_nothing(tmp_path, outputs):
    """A count made with wider access than the caller has now (or a changed graph): no partial file."""
    reader = _Reader(GraphScope.for_projects([2]), "NHP")
    dest, manifest = _stage(tmp_path, outputs, [_ns_entry()], [_counted(outputs, NHP_COUNT, 3)], graph_query=reader)
    assert not (dest / "turn-01" / "samples.csv").exists()
    assert {"file": "samples.csv", "reason": "count_mismatch"} in manifest["turns"][0]["skipped"]
    # Kept: the same disagreement is not read again before every later turn.
    again = _Reader(GraphScope.for_projects([2]), "NHP")
    _, later = _stage(tmp_path, outputs, [_ns_entry()], [_counted(outputs, NHP_COUNT, 3)], graph_query=again)
    assert again.calls == [] and later["turns"][0]["skipped"] == manifest["turns"][0]["skipped"]


@pytest.mark.parametrize("failure", [{"ok": False, "error": "syntax"}, TimeoutError("slow")])
def test_a_failed_listing_does_not_cost_an_older_turn_its_samples(tmp_path, outputs, failure):
    reader = _Reader(GraphScope.admin("test"), "NHP")

    def query(cypher, parameters):
        if "uids" in parameters:
            return reader(cypher, parameters)
        if isinstance(failure, Exception):
            raise failure
        return failure

    older = _graph_bundle(outputs, 1)
    newer = _counted(outputs, NHP_COUNT, 3)
    newer["id"] = 2
    dest, manifest = _stage(tmp_path, outputs, [_ns_entry(), _ns_entry(turn_id=2, bundle_id=2)], [older, newer],
                            graph_query=query)
    assert _uuids(dest / "turn-01" / "samples.csv") == ["NHP-1", "NHP-2", "NHP-3"]
    assert {"file": "samples.csv", "reason": "graph_error"} in manifest["turns"][0]["skipped"]


def test_a_second_failed_listing_ends_the_listings_but_not_an_older_turns_samples(tmp_path, outputs):
    """Staging runs before the agent starts and a read may take 60 s, so a chat of counted turns pays for two failed
    listings, not one a turn. Two statements can each be at fault, so an older turn whose rows name samples is read."""
    reader = _Reader(GraphScope.admin("test"), "NHP")
    listings = []

    def query(cypher, parameters):
        if "uids" in parameters:
            return reader(cypher, parameters)
        listings.append(cypher)
        return {"ok": False, "error": "syntax"}

    bundles = [_graph_bundle(outputs, 1), *({**_counted(outputs, NHP_COUNT, 3), "id": i} for i in range(2, 6))]
    entries = [_ns_entry(turn_id=i, bundle_id=i) for i in range(1, 6)]
    dest, manifest = _stage(tmp_path, outputs, entries, bundles, graph_query=query)
    assert len(listings) == 2
    assert _uuids(dest / "turn-01" / "samples.csv") == ["NHP-1", "NHP-2", "NHP-3"]
    assert all({"file": "samples.csv", "reason": "graph_error"} in t["skipped"] for t in manifest["turns"][:-1])


def test_a_count_past_the_cap_says_the_file_is_capped(tmp_path, outputs, monkeypatch):
    monkeypatch.setattr(prior_turns, "MAX_SAMPLE_UIDS", 2)
    reader = _Reader(GraphScope.admin("test"), "NHP")
    dest, _ = _stage(tmp_path, outputs, [_ns_entry()], [_counted(outputs, NHP_COUNT, 3)], graph_query=reader)
    assert _uuids(dest / "turn-01" / "samples.csv") == ["NHP-1", "NHP-2"]
    md = (dest / "MANIFEST.md").read_text()
    assert "(the first 2 of 3" in md
    assert "sample UIDs: the first 2 of 3, in `samples.csv`" in md
    assert "these are the samples it counted" not in md
    # A later staging keeps the file, and still says it is capped.
    _stage(tmp_path, outputs, [_ns_entry()], [_counted(outputs, NHP_COUNT, 3)], graph_query=reader)
    assert "sample UIDs: the first 2 of 3, in `samples.csv`" in (dest / "MANIFEST.md").read_text()


@pytest.mark.parametrize("cypher, data", [
    ("MATCH (s:T_TIS)-[:IN_STUDY]->(st:Study) RETURN count(DISTINCT st) AS n", [{"n": 4}]),
    ("MATCH (a:T_TIS)-[r:DERIVED_FROM]->(:Sample) RETURN count(r) AS n", [{"n": 4}]),
    ("MATCH (s:T_TIS) RETURN count(*) AS n", [{"n": 4}]),
    ("MATCH (s:T_TIS) RETURN s.Organ AS organ, count(s) AS n", [{"organ": "Lung", "n": 4}]),
    ("MATCH (s:T_TIS), (m:T_MUS) RETURN count(DISTINCT s) AS n, count(DISTINCT m) AS m", [{"n": 4, "m": 2}]),
    ("MATCH (s:T_TIS) RETURN count(s) AS n UNION MATCH (s:T_MUS) RETURN count(s) AS n", [{"n": 4}]),
    ("MATCH (s:T_TIS) RETURN count(DISTINCT s.Organ) AS n", [{"n": 4}]),
    ("MATCH (s:T_TIS) RETURN count(s) AS n", [{"n": 0}]),
])
def test_any_other_result_stages_nothing_and_reads_nothing(tmp_path, outputs, cypher, data):
    graph = _Graph()
    bundle = _counted(outputs, cypher, 0)
    bundle["graph_result"]["data"] = data
    dest, _ = _stage(tmp_path, outputs, [_ns_entry()], [bundle], graph_query=graph)
    assert graph.calls == [] and not (dest / "turn-01" / "samples.csv").exists()
