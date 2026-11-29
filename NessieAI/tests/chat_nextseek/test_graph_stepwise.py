"""The stepwise graph agent: it looks at the data before it writes the final query.

The one-shot graph agent writes one statement blind and code checks it afterwards. The stepwise agent gets a few look
tools (run a read query, the stored values of a field, which records hold a word, a project by name) and a finish tool,
so a guessed spelling, a dropped word or a text-only match is seen before the answer is final. Every statement goes
through ``tool_neo4j_query`` (the scope), every model statement through the same guards as the one-shot agent, and
anything it cannot finish hands the turn back to the one-shot agent.

Invented types and fields only (ZZZ, StatusFoo): the rule is about a kind of question, never a case.
"""
from __future__ import annotations

import json
import time
from unittest.mock import MagicMock

import pytest

from chat_nextseek import orchestrator as orch
from chat_nextseek.agents import graph_stepwise as gs
from chat_nextseek.schemas import EntityAgentOutput
from chat_nextseek.schemas.graph import GraphAgentPlan
from chat_nextseek.schemas.router import ParserPlan


class _Client:
    """Scripted chat_with_tools; keeps a copy of the messages each call was sent."""

    def __init__(self, scripted):
        self._scripted = list(scripted)
        self.sent: list[list] = []

    def chat_with_tools(self, *, messages, tools, system, model, **kwargs):
        self.sent.append(json.loads(json.dumps(messages, default=str)))
        self.tools = tools
        return self._scripted.pop(0)


class _Cfg:
    LOG_DIR = "/tmp"
    GRAPH_AGENT_MODE = "stepwise"

    def __init__(self, client):
        self._client = client

    def get_agent_model(self, label):
        self.label = label
        return self._client, "global.anthropic.claude-sonnet-5-5", None


def _use(name, inp, i="t1"):
    return {"stop_reason": "tool_use", "content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}


def _finish(cypher, parameters=None, explanation="what it matches", i="tf"):
    return _use("finish", {"cypher": cypher, "parameters": parameters or {}, "explanation": explanation}, i)


def _last_tool_result(client, call_index) -> str:
    """The text of the tool results the model was sent on call ``call_index``."""
    last = client.sent[call_index][-1]
    return json.dumps(last["content"])


def _zzz_snapshot():
    """A catalog with one type, ZZZ, holding StatusFoo."""
    from types import MappingProxyType

    from chat_nextseek import graph_catalog as gcat
    row = gcat.TypeIndexRow(title="ZZZ", label="T_ZZZ", name=None, clade=None, sample_count=10, deprecated=False,
                            attributes_with_values=1)
    return gcat.CatalogSnapshot(catalog_hash="h1", synced_at=None, has_usage=False, index=(row,),
                                guard=MappingProxyType({"T_ZZZ": frozenset({"StatusFoo"})}))


@pytest.fixture
def wired(monkeypatch):
    """Context and guard stubbed; Neo4j answered by ``state['answer'](cypher, parameters)``."""
    state = {"ran": [], "answer": lambda cypher, params: {"ok": True, "data": [{"n": 0}], "count": 1}}
    monkeypatch.setattr(gs, "_context", lambda config, q, e, p, refine=None: gs._Ctx(
        system="SYS", opening="QUESTION", snapshot=_zzz_snapshot(), scoped=False, procedures=frozenset(),
        project_titles={}, fields_named={}))
    monkeypatch.setattr(gs, "_guard", lambda ctx, cypher, params: (cypher, None))

    def neo(config, cypher, parameters=None, **kw):
        state["ran"].append((cypher, parameters, kw))
        return state["answer"](cypher, parameters)

    monkeypatch.setattr(gs, "tool_neo4j_query", neo)
    # The reviewer before the final answer: Tier 1 finds nothing, Tier 3 answers from state["coverage"].
    from chat_nextseek import graph_review_model as t3
    from chat_nextseek.graph_review import GraphReview
    state["coverage"] = []
    state["tier3_payloads"] = []

    def tier3_call(config, payload):
        state["tier3_payloads"].append(payload)
        nxt = state["coverage"].pop(0) if state["coverage"] else t3.Coverage()
        return nxt

    monkeypatch.setattr(t3, "_call", tier3_call)
    return state


def _run(client, question="q"):
    return gs.stepwise_graph_agent(_Cfg(client), question, EntityAgentOutput(), {"mode": "graph_query"})


def test_the_agent_reads_stored_values_before_it_filters(wired):
    final = "MATCH (s:T_ZZZ) WHERE toString(s.StatusFoo) = $v RETURN count(*) AS n"

    def answer(cypher, params):
        if "StatusFoo IS NOT NULL" in cypher:
            return {"ok": True, "data": [{"v": "1", "n": 107}, {"v": "0", "n": 300}], "count": 2}
        return {"ok": True, "data": [{"n": 107}], "count": 1}

    wired["answer"] = answer
    client = _Client([_use("field_values", {"sample_type": "ZZZ", "field": "StatusFoo"}),
                      _finish(final, {"v": "1"})])
    out = _run(client)
    assert out.plan is not None and out.plan.cypher == final
    assert out.result["data"] == [{"n": 107}]
    assert out.parameters == {"v": "1"}
    assert "MATCH (s:T_ZZZ) WHERE s.StatusFoo IS NOT NULL" in wired["ran"][0][0]
    seen = _last_tool_result(client, 1)
    assert '\\"1\\"' in seen and "107" in seen  # the stored value, with its count, reached the model
    assert [s["tool"] for s in out.steps] == ["field_values", "finish"]


def test_find_word_shows_the_values_that_hold_the_letters_and_whether_the_word_is_whole(wired):
    wired["answer"] = lambda cypher, params: {"ok": True, "count": 2, "data": [
        {"v": "Splenocytes (Balb/C)", "n": 1}, {"v": "BAL fluid", "n": 4}]}
    client = _Client([_use("find_word", {"word": "bal", "sample_types": ["ZZZ"]}),
                      _finish("", explanation="no record holds the word itself")])
    out = _run(client)
    seen = json.loads(json.loads(_last_tool_result(client, 1))[0]["content"])
    by_type = seen["by_type"][0]
    assert by_type["records_with_the_whole_word"] == 4 and by_type["records_with_the_letters_only"] == 1
    assert {"value": "Splenocytes (Balb/C)", "records": 1, "whole_word": False} in by_type["values"]
    assert len(wired["ran"]) == 1 and "UNWIND" in wired["ran"][0][0]  # one aggregate statement per type
    assert wired["ran"][0][1] == {"w": "bal"}
    # A finish with no query and a reason is the agent's reasoned refusal: no statement, its reason kept.
    assert out.plan.cypher == "" and out.result is None
    assert "no record holds" in out.plan.explanation


def test_find_word_names_codes_the_catalog_does_not_have_and_accepts_a_label(wired):
    client = _Client([_use("find_word", {"word": "x", "sample_types": ["T_ZZZ", "Mouse"]}),
                      _finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    _run(client)
    seen = json.loads(json.loads(_last_tool_result(client, 1))[0]["content"])
    assert [c for c, _, _ in wired["ran"]][0].startswith("MATCH (s:T_ZZZ)")
    assert {"sample_type": "Mouse", "error": "not a type code in the type index"} in seen["by_type"]


def test_field_values_says_when_the_list_is_cut(wired):
    from chat_nextseek.graph_review import VALUES_CAP
    wired["answer"] = lambda cypher, params: {"ok": True, "data": [{"v": str(i), "n": 1} for i in range(VALUES_CAP)]}
    client = _Client([_use("field_values", {"sample_type": "ZZZ", "field": "StatusFoo"}),
                      _finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    _run(client)
    seen = json.loads(json.loads(_last_tool_result(client, 1))[0]["content"])
    assert seen["complete"] is False and "run_query" in seen["note"]


def test_find_project_gives_the_same_answer_every_time(monkeypatch):
    levels = {"study": (), "investigation": ("Alpha Cohort",), "project": ("ALPHAc",)}
    monkeypatch.setattr(gs, "_containers", lambda config: (levels, []))
    first = json.loads(gs._find_project(object(), {"name": "alphac"}))
    second = json.loads(gs._find_project(object(), {"name": "AlphaC"}))
    assert first["resolved"] == second["resolved"] == {"level": "project", "title": "ALPHAc"}
    loose = json.loads(gs._find_project(object(), {"name": "alpha"}))
    assert loose["resolved"] is None
    assert {"level": "investigation", "title": "Alpha Cohort"} in loose["candidates"]
    assert {"level": "project", "title": "ALPHAc"} in loose["candidates"]


def test_a_guard_problem_goes_back_to_the_model_and_nothing_runs(wired, monkeypatch):
    monkeypatch.setattr(gs, "_guard", lambda ctx, cypher, params: (
        cypher, "s.Nope does not exist on T_ZZZ" if "Nope" in cypher else None))
    client = _Client([_use("run_query", {"cypher": "MATCH (s:T_ZZZ) WHERE s.Nope = 1 RETURN count(*) AS n"}),
                      _finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    out = _run(client)
    assert not any("Nope" in c for c, _, _ in wired["ran"])
    assert "does not exist" in _last_tool_result(client, 1)
    assert out.plan.cypher == "MATCH (s:T_ZZZ) RETURN count(*) AS n"


def test_a_final_query_that_fails_goes_back_to_the_model(wired):
    answers = iter([{"ok": False, "error": "SyntaxError: bad", "data": []},
                    {"ok": True, "data": [{"n": 3}], "count": 1}])
    wired["answer"] = lambda cypher, params: next(answers)
    client = _Client([_finish("MATCH (s:T_ZZZ RETURN 1"), _finish("MATCH (s:T_ZZZ) RETURN count(*) AS n", i="t2")])
    out = _run(client)
    assert "SyntaxError" in _last_tool_result(client, 1)
    assert out.plan.cypher == "MATCH (s:T_ZZZ) RETURN count(*) AS n"
    assert out.result["data"] == [{"n": 3}]


def test_a_look_reads_a_capped_number_of_rows(wired):
    client = _Client([_use("run_query", {"cypher": "MATCH (s:T_ZZZ) RETURN s.id AS id"}),
                      _use("run_query", {"cypher": "MATCH (s:T_ZZZ) RETURN s.id AS id LIMIT 5"}, i="t2"),
                      _finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    _run(client)
    assert wired["ran"][0][0].endswith(f"LIMIT {gs.LOOK_ROWS_READ}")
    assert wired["ran"][1][0].endswith("LIMIT 5")
    assert not wired["ran"][2][0].endswith(f"LIMIT {gs.LOOK_ROWS_READ}")  # the final query is not capped


def test_rows_shown_to_the_model_are_capped_and_the_total_is_said(wired):
    wired["answer"] = lambda cypher, params: {"ok": True, "data": [{"id": i} for i in range(50)], "count": 50,
                                              "total": 50}
    client = _Client([_use("run_query", {"cypher": "MATCH (s:T_ZZZ) RETURN s.id AS id"}),
                      _finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    _run(client)
    shown = json.loads(json.loads(_last_tool_result(client, 1))[0]["content"])
    assert len(shown["rows"]) == gs.ROWS_SHOWN
    assert shown["total"] == 50


def test_a_look_query_has_a_time_limit(wired):
    client = _Client([_use("run_query", {"cypher": "MATCH (s:T_ZZZ) RETURN count(*) AS n"}),
                      _finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    _run(client)
    assert wired["ran"][0][2].get("timeout_s") == gs.LOOK_TIMEOUT_S


def test_a_refused_final_with_no_cure_goes_to_the_turns_own_refusal_handling(wired, monkeypatch):
    refused = {"ok": False, "error": "refused", "data": [], "scope": {"decision": "refused", "codes": ["x"]}}
    wired["answer"] = lambda cypher, params: refused
    monkeypatch.setattr(gs, "scope_repair_context", lambda result: None)
    client = _Client([_finish("MATCH (st:Study) RETURN count(*) AS n")])
    out = _run(client)
    assert out.plan.cypher == "MATCH (st:Study) RETURN count(*) AS n" and out.result is refused
    assert len(client.sent) == 1


def test_a_curable_refusal_gets_one_rewrite_then_is_final(wired, monkeypatch):
    refused = {"ok": False, "error": "refused", "data": [], "scope": {"decision": "refused", "codes": ["x"]}}
    wired["answer"] = lambda cypher, params: refused
    monkeypatch.setattr(gs, "scope_repair_context", lambda result: "REWRITE IT ONCE")
    client = _Client([_finish("MATCH (a) RETURN 1"), _finish("MATCH (b) RETURN 1", i="t2")])
    out = _run(client)
    assert "REWRITE IT ONCE" in _last_tool_result(client, 1)
    assert out.plan.cypher == "MATCH (b) RETURN 1" and out.result is refused


def test_bad_finish_input_goes_back_to_the_model_and_a_json_string_is_read(wired, monkeypatch):
    client = _Client([_use("finish", {"cypher": "MATCH (s:T_ZZZ) RETURN 1", "explanation": "e", "parameters": "nope"}),
                      _use("finish", {"cypher": "MATCH (s:T_ZZZ) WHERE s.StatusFoo = $v RETURN 1", "explanation": "e",
                                      "parameters": "{\"v\": \"1\"}"}, i="t2")])
    out = _run(client)
    assert "parameters must be a JSON object" in _last_tool_result(client, 1)
    assert out.parameters == {"v": "1"}


def test_a_guard_that_raises_goes_back_to_the_model(wired, monkeypatch):
    def guard(ctx, cypher, params):
        if "boom" in cypher:
            raise RuntimeError("regex tripped")
        return cypher, None

    monkeypatch.setattr(gs, "_guard", guard)
    client = _Client([_finish("MATCH (boom) RETURN 1"), _finish("MATCH (s:T_ZZZ) RETURN 1", i="t2")])
    out = _run(client)
    assert "regex tripped" in _last_tool_result(client, 1)
    assert out.plan.cypher == "MATCH (s:T_ZZZ) RETURN 1"


def test_a_finish_with_no_query_and_no_reason_hands_back(wired):
    out = _run(_Client([_use("finish", {})]))
    assert out.plan is None and "no query and no reason" in out.fallback


def test_a_finish_beside_looks_is_sent_back(wired):
    client = _Client([{"stop_reason": "tool_use", "content": [
        {"type": "tool_use", "id": "a", "name": "field_values", "input": {"sample_type": "ZZZ", "field": "StatusFoo"}},
        {"type": "tool_use", "id": "b", "name": "finish", "input": {"cypher": "MATCH (s) RETURN 1", "explanation": "e"}}]},
        _finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    out = _run(client)
    assert "Read your looks first" in _last_tool_result(client, 1)
    assert out.plan.cypher == "MATCH (s:T_ZZZ) RETURN count(*) AS n"


def test_a_statement_that_timed_out_is_never_sent_again(wired):
    wired["answer"] = lambda cypher, params: ({"ok": False, "error": "TransactionTimedOut", "data": []}
                                              if "slow" in cypher else {"ok": True, "data": [{"n": 1}], "count": 1})
    slow = {"cypher": "MATCH (s:T_ZZZ) WHERE s.slow = 1 RETURN count(*) AS n"}
    client = _Client([_use("run_query", slow), _use("run_query", slow, i="t2"),
                      _finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    _run(client)
    assert sum("slow" in c for c, _, _ in wired["ran"]) == 1
    assert "already ran out of time" in _last_tool_result(client, 2)


def test_past_the_soft_budget_the_model_is_told_to_finish(wired, monkeypatch):
    monkeypatch.setattr(gs, "SOFT_BUDGET_S", -1)
    client = _Client([_finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    _run(client)
    assert "last step" in json.dumps(client.sent[0]).lower()


def test_past_the_hard_budget_the_turn_goes_back(wired, monkeypatch):
    monkeypatch.setattr(gs, "HARD_BUDGET_S", -1)
    out = _run(_Client([]))
    assert out.plan is None and "budget" in out.fallback


def test_no_finish_within_the_step_cap_hands_back_to_the_one_shot_agent(wired):
    client = _Client([_use("run_query", {"cypher": "MATCH (s:T_ZZZ) RETURN count(*) AS n"}, i=f"t{i}")
                      for i in range(gs.MAX_STEPS)])
    out = _run(client)
    assert out.plan is None and "step" in out.fallback
    assert len(client.sent) == gs.MAX_STEPS
    assert "last step" in json.dumps(client.sent[-1][-1]).lower()


def test_a_model_without_tools_hands_back_to_the_one_shot_agent(wired):
    out = gs.stepwise_graph_agent(_Cfg(object()), "q", EntityAgentOutput(), {})  # no tool-capable client anywhere
    assert out.plan is None and "no tool-capable model" in out.fallback


def test_the_switch_is_off_unless_set_to_stepwise():
    assert gs.enabled(_Cfg(None)) is True
    assert gs.enabled(MagicMock()) is False
    assert gs.enabled(object()) is False


# --- the orchestrator's graph turn ----------------------------------------------------------------------------


def _turn(monkeypatch, tmp_path, *, mode, outcome=None, refine_context=None, parameters_extra=None):
    calls = {"one_shot": 0, "stepwise": 0, "neo4j": 0}

    def one_shot(config, user_text, entity_result, plan, retry_context=None, refine_context=None):
        calls["one_shot"] += 1
        return GraphAgentPlan(cypher="MATCH (s) RETURN count(*) AS n", context_mode="catalog")

    def stepwise(config, user_text, entity_result, plan, refine_context=None):
        calls["stepwise"] += 1
        return outcome

    def neo(config, cypher, params=None, **kw):
        calls["neo4j"] += 1
        return {"ok": True, "count": 1, "data": [{"n": 5}]}

    monkeypatch.setattr(orch, "graph_agent", one_shot)
    monkeypatch.setattr(gs, "stepwise_graph_agent", stepwise)
    monkeypatch.setattr(orch, "tool_neo4j_query", neo)
    monkeypatch.setattr(orch, "chatter_agent_answer", lambda *a, **k: "reply")
    monkeypatch.setattr(orch, "append_turn", lambda *a, **k: None)
    config = MagicMock()
    config.MODEL_MODE = "test"
    if mode:
        config.GRAPH_AGENT_MODE = mode
    debug: dict = {}
    orch._execute_graph_turn(
        config=config, session={}, user_text="how many", entity_result=EntityAgentOutput(),
        plan=ParserPlan(mode="graph_query", intent_summary="count"), log_dir=str(tmp_path),
        artifact_store=MagicMock(register_path=MagicMock(return_value=None)),
        send_event=lambda *a, **k: None, debug_payload=debug, t_total_start=time.perf_counter(),
        refine_context=refine_context, parameters_extra=parameters_extra)
    return debug, calls


def test_switch_off_runs_the_one_shot_agent_only(monkeypatch, tmp_path):
    debug, calls = _turn(monkeypatch, tmp_path, mode=None)
    assert calls == {"one_shot": 1, "stepwise": 0, "neo4j": 1}
    assert "graph_engine" not in debug


def test_switch_on_keeps_the_stepwise_result_and_runs_nothing_again(monkeypatch, tmp_path):
    plan = GraphAgentPlan(cypher="MATCH (s:T_ZZZ) RETURN count(*) AS n", context_mode="catalog")
    outcome = gs.StepwiseOutcome(plan=plan, result={"ok": True, "count": 1, "data": [{"n": 9}]}, elapsed_ms=12,
                                 parameters={}, steps=[{"tool": "finish", "ok": True}])
    debug, calls = _turn(monkeypatch, tmp_path, mode="stepwise", outcome=outcome)
    assert calls == {"one_shot": 0, "stepwise": 1, "neo4j": 0}
    assert debug["graph_engine"] == "stepwise"
    assert debug["graph_steps"] == [{"tool": "finish", "ok": True}]
    assert debug["graph_attempts"][-1]["reason"] == "stepwise_final"


def test_switch_on_falls_back_to_the_one_shot_agent_and_says_why(monkeypatch, tmp_path):
    outcome = gs.StepwiseOutcome(plan=None, fallback="no finish within 6 steps", steps=[{"tool": "run_query"}])
    debug, calls = _turn(monkeypatch, tmp_path, mode="stepwise", outcome=outcome)
    assert calls["one_shot"] == 1 and calls["stepwise"] == 1
    assert debug["graph_engine"] == "single"
    assert debug["graph_stepwise_fallback"] == "no finish within 6 steps"


# --- the real guards, on a small catalog ----------------------------------------------------------------------


def _real_ctx():
    return gs._Ctx(system="", opening="", snapshot=_zzz_snapshot(), scoped=False, procedures=frozenset(),
                   project_titles={}, fields_named={})


def test_the_real_guard_refuses_a_field_the_type_does_not_hold():
    _, problem = gs._guard(_real_ctx(), "MATCH (s:T_ZZZ) WHERE s.Nope = 1 RETURN count(*) AS n", {})
    assert problem and "Nope" in problem


def test_the_real_guard_refuses_a_whole_sample_node():
    _, problem = gs._guard(_real_ctx(), "MATCH (s:T_ZZZ) RETURN s", {})
    assert problem


def test_the_real_guard_passes_the_field_values_statement():
    from chat_nextseek.graph_review_counts import values_statement
    cypher, problem = gs._guard(_real_ctx(), values_statement("T_ZZZ", "StatusFoo"), {})
    assert problem is None and "StatusFoo" in cypher


# --- a member's scope, and the real prompt and catalog context ---------------------------------------------------


@pytest.mark.parametrize("cypher", [
    gs.word_statement("T_ZZZ"),
    __import__("chat_nextseek.graph_review_counts", fromlist=["values_statement"]).values_statement("T_ZZZ", "StatusFoo"),
])
def test_the_look_statements_are_scoped_for_a_member_not_refused(cypher):
    from chat_nextseek.cypher_scope import Scoped, scope_cypher
    from chat_nextseek.graph_scope import GraphScope
    from chat_nextseek.graph_scope import SCOPE_PARAM
    out = scope_cypher(cypher, {"w": "x"} if "$w" in cypher else {}, GraphScope.for_projects([1], source="test"))
    assert isinstance(out, Scoped), out
    assert SCOPE_PARAM in out.cypher and out.parameters.get(SCOPE_PARAM) == [1]  # the scope is in the statement


def test_the_context_carries_the_graph_prompt_the_look_rules_and_the_question(monkeypatch):
    from pathlib import Path

    from chat_nextseek import graph_catalog, graph_context
    from chat_nextseek.agents import graph as one_shot

    prompts = Path(gs.__file__).resolve().parent.parent / "prompts"
    snapshot = _real_ctx().snapshot
    catalog = one_shot.CatalogContext(
        snapshot=snapshot, schema="STRUCTURE\n\n" + graph_context.RESOLVED_TYPES_HEADING + "\nZZZ: StatusFoo",
        vocabulary="Investigation: Alpha Cohort", project_titles={"Alpha": "ALPHAc"}, fields_named={})
    monkeypatch.setattr(one_shot, "resolve_catalog_context", lambda *a, **k: catalog)
    monkeypatch.setattr(graph_catalog, "shows_committed_vocabulary", lambda config: True)

    class Cfg:
        GRAPH_AGENT_SYSTEM_PROMPT = (prompts / "graph_agent.txt").read_text(encoding="utf-8")

        def _load_prompt(self, name):
            return (prompts / name).read_text(encoding="utf-8")

    ctx = gs._context(Cfg(), "how many ZZZ hold StatusFoo 1", {}, {"mode": "graph_query"}, refine="UID CHECK: none")
    assert "You are the Graph Agent" in ctx.system
    assert "look, then answer" in ctx.system and str(gs.MAX_STEPS) in ctx.system and "{max_steps}" not in ctx.system
    assert "any record above the samples" in ctx.system  # a qualifier or an organism may sit on an ancestor
    assert "STRUCTURE" in ctx.system and "ZZZ: StatusFoo" not in ctx.system  # the resolved types vary: opening
    assert "ZZZ: StatusFoo" in ctx.opening and "Alpha Cohort" in ctx.opening and "UID CHECK" in ctx.opening
    assert ctx.opening.endswith("how many ZZZ hold StatusFoo 1")
    assert ctx.project_titles == {"Alpha": "ALPHAc"}


@pytest.mark.parametrize("kw", [{"refine_context": "FOLLOW-UP CONTEXT"},
                                {"refine_context": "FOLLOW-UP CONTEXT", "parameters_extra": {"uids": ["ZZZ-1"]}},
                                {"parameters_extra": {"uids": ["ZZZ-1"]}}])
def test_follow_ups_refines_and_chip_reruns_stay_on_the_one_shot_agent(monkeypatch, tmp_path, kw):
    debug, calls = _turn(monkeypatch, tmp_path, mode="stepwise", **kw)
    assert calls["stepwise"] == 0 and calls["one_shot"] == 1
    assert "graph_engine" not in debug


def test_the_reviewer_reads_the_stepwise_result(monkeypatch, tmp_path):
    seen = {}
    real = orch._review_graph_turn

    def review(config, user_text, graph_plan, graph_result, **kw):
        seen["cypher"], seen["result"] = graph_plan.cypher, graph_result
        return real(config, user_text, graph_plan, graph_result, **kw)

    monkeypatch.setattr(orch, "_review_graph_turn", review)
    plan = GraphAgentPlan(cypher="MATCH (s:T_ZZZ) RETURN count(*) AS n", context_mode="catalog")
    result = {"ok": True, "count": 1, "data": [{"n": 9}]}
    _turn(monkeypatch, tmp_path, mode="stepwise",
          outcome=gs.StepwiseOutcome(plan=plan, result=result, elapsed_ms=3, parameters={}, steps=[]))
    assert seen["cypher"] == plan.cypher and seen["result"]["data"] == [{"n": 9}]


def test_a_box_catalog_without_the_agents_row_uses_the_packaged_row_loudly(wired):
    """Dev 11-23: the box's CATALOG_FILE predated the agent, so the config gave it the global Gemini client."""
    bedrock = _Client([_finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    seen = {}
    real = bedrock.chat_with_tools

    def chat_with_tools(**kw):
        seen["model"] = kw["model"]
        return real(**kw)

    bedrock.chat_with_tools = chat_with_tools

    class Box(_Cfg):
        LLM_CLIENTS = {"anth": bedrock, "gcp": object()}

    out = gs.stepwise_graph_agent(Box(object()), "q", EntityAgentOutput(), {})
    assert out.plan is not None and out.plan.cypher == "MATCH (s:T_ZZZ) RETURN count(*) AS n"
    assert seen["model"] == gs._packaged_rows()[0][1]
    assert out.steps[0]["tool"] == "_model" and "packaged row" in out.steps[0]["note"]


def test_the_packaged_catalog_names_a_tool_model_for_the_agent():
    rows = gs._packaged_rows()
    assert rows and rows[0] == ("anth", "global.anthropic.claude-sonnet-5-5")
    assert rows[-1] == ("anth", "us.anthropic.claude-opus-5-5")


# --- the graph reviewer before the final answer (Tier 1 + Tier 3) ------------------------------------------------


def _gap(part):
    from chat_nextseek import graph_review_model as t3
    return t3.Coverage(parts=[t3.CoveragePart(part=part, covered=False)],
                       gaps=[t3.Gap(part=part, kind="missing", evidence="the query never uses it")])


def test_a_gap_the_review_finds_goes_back_to_the_agent_once(wired):
    from chat_nextseek import graph_review_model as t3
    wired["coverage"] = [_gap("the qualifier in the question"), t3.Coverage(parts=[t3.CoveragePart(part="x", covered=True)])]
    client = _Client([_finish("MATCH (s:T_ZZZ) RETURN count(*) AS n"),
                      _finish("MATCH (s:T_ZZZ) WHERE s.StatusFoo = '1' RETURN count(*) AS n", i="t2")])
    out = _run(client)
    back = _last_tool_result(client, 1)
    assert "not_final_yet" in back and "the qualifier in the question (missing)" in back
    assert out.plan.cypher == "MATCH (s:T_ZZZ) WHERE s.StatusFoo = '1' RETURN count(*) AS n"
    assert out.coverage is not None and out.coverage.gap_lines() == []  # the final answer's own review
    assert len(wired["tier3_payloads"]) == 2


def test_a_gap_still_there_after_the_one_retry_is_kept_for_the_reply_not_sent_back_again(wired):
    wired["coverage"] = [_gap("the qualifier"), _gap("the qualifier")]
    client = _Client([_finish("MATCH (s:T_ZZZ) RETURN count(*) AS n"),
                      _finish("MATCH (s:T_ZZZ) RETURN count(*) AS n", i="t2")])
    out = _run(client)
    assert len(client.sent) == 2  # accepted on the second finish
    assert out.coverage.part_names() == ["the qualifier"]


def test_a_covered_answer_is_final_on_the_first_finish(wired):
    client = _Client([_finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    out = _run(client)
    assert out.plan is not None and len(client.sent) == 1 and len(wired["tier3_payloads"]) == 1
    assert out.coverage is None  # the stub said nothing: no verdict, no claim


def test_the_review_reads_the_question_the_final_result_and_what_the_looks_saw(wired):
    wired["answer"] = lambda cypher, params: (
        {"ok": True, "data": [{"v": "1", "n": 107}, {"v": "0", "n": 300}], "count": 2}
        if "StatusFoo IS NOT NULL" in cypher else {"ok": True, "data": [{"n": 107}], "count": 1})
    client = _Client([_use("field_values", {"sample_type": "ZZZ", "field": "StatusFoo"}),
                      _finish("MATCH (s:T_ZZZ) WHERE s.StatusFoo = '1' RETURN count(*) AS n")])
    gs.stepwise_graph_agent(_Cfg(client), "how many ZZZ have status foo", EntityAgentOutput(), {"mode": "graph_query"})
    payload = wired["tier3_payloads"][0]
    assert payload["question"] == "how many ZZZ have status foo"
    assert payload["result"]["first_rows"] == [{"n": 107}]
    assert payload["looks"][0]["tool"] == "field_values"
    assert {"value": "1", "samples": 107} in payload["looks"][0]["saw"]["values"]
    assert payload["query"]["explanation"] == "what it matches"


def test_a_failed_review_never_blocks_the_answer(wired, monkeypatch):
    from chat_nextseek import graph_review_model as t3

    def boom(config, payload):
        raise RuntimeError("provider down")

    monkeypatch.setattr(t3, "_call", boom)
    out = _run(_Client([_finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")]))
    assert out.plan is not None and out.coverage is None


def test_a_remaining_gap_reaches_the_reply_and_the_review(monkeypatch, tmp_path):
    from chat_nextseek import graph_review_model as t3
    plan = GraphAgentPlan(cypher="MATCH (s:T_ZZZ) RETURN count(*) AS n", context_mode="catalog")
    outcome = gs.StepwiseOutcome(plan=plan, result={"ok": True, "count": 1, "data": [{"n": 9}]}, elapsed_ms=3,
                                 parameters={}, steps=[],
                                 coverage=_gap("the qualifier in the question"))
    notes = {}
    monkeypatch.setattr(orch, "chatter_agent_answer", lambda *a, **k: notes.update(k) or "reply")
    debug, _ = _turn_keep_chatter(monkeypatch, tmp_path, outcome)
    fired = [c["name"] for c in debug["graph_review"]["checks"] if c.get("fired")]
    assert t3.COVERAGE_CHECK in fired
    assert any("Not covered by this search: the qualifier in the question." in n for n in notes.get("query_notes") or [])
    assert debug["graph_coverage"]["gaps"][0]["part"] == "the qualifier in the question"


def _turn_keep_chatter(monkeypatch, tmp_path, outcome):
    """_turn with the chatter stub left as the test set it."""
    calls = {"stepwise": 0}

    def stepwise(config, user_text, entity_result, plan, refine_context=None):
        calls["stepwise"] += 1
        return outcome

    monkeypatch.setattr(gs, "stepwise_graph_agent", stepwise)
    monkeypatch.setattr(orch, "graph_agent", lambda *a, **k: (_ for _ in ()).throw(AssertionError("one-shot ran")))
    monkeypatch.setattr(orch, "tool_neo4j_query", lambda *a, **k: {"ok": True, "count": 1, "data": [{"n": 5}]})
    monkeypatch.setattr(orch, "append_turn", lambda *a, **k: None)
    config = MagicMock()
    config.MODEL_MODE = "test"
    config.GRAPH_AGENT_MODE = "stepwise"
    debug: dict = {}
    orch._execute_graph_turn(
        config=config, session={}, user_text="how many", entity_result=EntityAgentOutput(),
        plan=ParserPlan(mode="graph_query", intent_summary="count"), log_dir=str(tmp_path),
        artifact_store=MagicMock(register_path=MagicMock(return_value=None)),
        send_event=lambda *a, **k: None, debug_payload=debug, t_total_start=time.perf_counter())
    return debug, calls


# --- the retry never costs the answer that already ran --------------------------------------------------------


def test_a_retry_that_gives_up_keeps_the_first_answer(wired):
    wired["coverage"] = [_gap("the qualifier")]
    first = "MATCH (s:T_ZZZ) RETURN count(*) AS n"
    client = _Client([_finish(first), _finish("", explanation="cannot cover the qualifier", i="t2")])
    out = _run(client)
    assert out.plan.cypher == first and out.result is not None
    assert out.coverage.part_names() == ["the qualifier"]  # still noted for the reply


def test_a_retry_that_runs_out_of_steps_keeps_the_first_answer(wired):
    wired["coverage"] = [_gap("the qualifier")]
    first = "MATCH (s:T_ZZZ) RETURN count(*) AS n"
    looks = [_use("run_query", {"cypher": f"MATCH (s:T_ZZZ) RETURN {i} AS k"}, i=f"r{i}") for i in range(gs.MAX_STEPS)]
    out = _run(_Client([_finish(first)] + looks))
    assert out.plan.cypher == first and out.fallback is None
    assert out.steps[-1]["tool"] == "_kept"


def test_a_retry_refused_for_scope_keeps_the_first_answer(wired, monkeypatch):
    wired["coverage"] = [_gap("the qualifier")]
    first = "MATCH (s:T_ZZZ) RETURN count(*) AS n"
    refused = {"ok": False, "error": "refused", "data": [], "scope": {"decision": "refused", "codes": ["x"]}}
    wired["answer"] = lambda cypher, params: refused if "Study" in cypher else {"ok": True, "data": [{"n": 1}], "count": 1}
    monkeypatch.setattr(gs, "scope_repair_context", lambda result: None)
    out = _run(_Client([_finish(first), _finish("MATCH (st:Study) RETURN count(*) AS n", i="t2")]))
    assert out.plan.cypher == first and out.result["ok"]


def test_a_gap_found_with_no_turns_left_is_not_sent_back(wired):
    wired["coverage"] = [_gap("the qualifier")]
    looks = [_use("run_query", {"cypher": f"MATCH (s:T_ZZZ) RETURN {i} AS k"}, i=f"r{i}")
             for i in range(gs.MAX_STEPS - gs.REVIEW_TURNS_LEFT)]
    client = _Client(looks + [_finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    out = _run(client)
    assert out.plan is not None and len(client.sent) == gs.MAX_STEPS - gs.REVIEW_TURNS_LEFT + 1
    assert out.coverage.part_names() == ["the qualifier"]


def test_a_gap_found_past_the_soft_budget_is_not_sent_back(wired, monkeypatch):
    wired["coverage"] = [_gap("the qualifier")]
    monkeypatch.setattr(gs, "SOFT_BUDGET_S", -1)
    client = _Client([_finish("MATCH (s:T_ZZZ) RETURN count(*) AS n")])
    out = _run(client)
    assert out.plan is not None and len(client.sent) == 1


# --- r4 (29 Nov): the check reads the data itself before it judges -------------------------------------------


def test_the_check_reads_the_stored_values_of_every_field_the_final_query_filters(wired):
    """A field the final query filters on, whose values no look read, is read by the check itself, so the check can
    see a stored spelling the filter misses."""
    def answer(cypher, params):
        if "StatusFoo IS NOT NULL" in cypher:
            return {"ok": True, "data": [{"v": "Long form of quux", "n": 392}, {"v": "quux x", "n": 26}], "count": 2}
        return {"ok": True, "data": [{"n": 26}], "count": 1}

    wired["answer"] = answer
    final = "MATCH (s:T_ZZZ) WHERE toLower(toString(s.StatusFoo)) CONTAINS 'quux' RETURN count(*) AS n"
    gs.stepwise_graph_agent(_Cfg(_Client([_finish(final)])), "how many ZZZ have quux", EntityAgentOutput(), {})
    looks = wired["tier3_payloads"][0]["looks"]
    auto = [l for l in looks if l["tool"] == "field_values (run by the check)"]
    assert auto and auto[0]["input"] == {"sample_type": "ZZZ", "field": "StatusFoo"}
    assert {"value": "Long form of quux", "samples": 392} in auto[0]["saw"]["values"]


def test_a_field_a_look_already_read_is_not_read_again(wired):
    def answer(cypher, params):
        return ({"ok": True, "data": [{"v": "1", "n": 3}], "count": 1} if "IS NOT NULL" in cypher
                else {"ok": True, "data": [{"n": 3}], "count": 1})

    wired["answer"] = answer
    final = "MATCH (s:T_ZZZ) WHERE s.StatusFoo = '1' RETURN count(*) AS n"
    client = _Client([_use("field_values", {"sample_type": "ZZZ", "field": "StatusFoo"}), _finish(final)])
    gs.stepwise_graph_agent(_Cfg(client), "q", EntityAgentOutput(), {})
    assert sum("IS NOT NULL" in c for c, _, _ in wired["ran"]) == 1


def test_a_zero_answer_is_checked_for_its_words_on_every_type_the_query_walks(wired, monkeypatch):
    """A zero from a word placed on one record type: the check looks for the word on the other types the query
    walks, so a word held one level up shows."""
    from types import MappingProxyType

    from chat_nextseek import graph_catalog as gcat

    def row(t):
        return gcat.TypeIndexRow(title=t, label=f"T_{t}", name=None, clade=None, sample_count=10, deprecated=False,
                                 attributes_with_values=1)

    snap = gcat.CatalogSnapshot(catalog_hash="h", synced_at=None, has_usage=False, index=(row("ZZZ"), row("YYY")),
                                guard=MappingProxyType({"T_ZZZ": frozenset({"StatusFoo"}), "T_YYY": frozenset()}))
    monkeypatch.setattr(gs, "_context", lambda config, q, e, p, refine=None: gs._Ctx(
        system="SYS", opening="Q", snapshot=snap, scoped=False, procedures=frozenset(), project_titles={},
        fields_named={}))

    def answer(cypher, params):
        if "UNWIND" in cypher and "T_YYY" in cypher:
            return {"ok": True, "data": [{"v": "Quuxed", "n": 9}], "count": 1}
        if "UNWIND" in cypher:
            return {"ok": True, "data": [], "count": 0}
        return {"ok": True, "data": [{"n": 0}], "count": 1}

    wired["answer"] = answer
    final = ("MATCH (z:T_ZZZ) WHERE toLower(z.search_text) CONTAINS 'quux' "
             "AND EXISTS { (z)-[:DERIVED_FROM*1..12]->(:T_YYY) } RETURN count(*) AS n")
    gs.stepwise_graph_agent(_Cfg(_Client([_finish(final)])), "q", EntityAgentOutput(), {})
    looks = wired["tier3_payloads"][0]["looks"]
    zero = [l for l in looks if l["tool"] == "find_word (run by the check)"]
    assert zero and zero[0]["input"] == {"word": "quux", "sample_types": ["ZZZ", "YYY"]}
    assert any(t.get("values") for t in zero[0]["saw"]["by_type"] if t["sample_type"] == "YYY")


def test_a_non_zero_answer_runs_no_word_check(wired):
    wired["answer"] = lambda cypher, params: {"ok": True, "data": [{"n": 5}], "count": 1}
    final = "MATCH (z:T_ZZZ) WHERE toLower(z.search_text) CONTAINS 'quux' RETURN count(*) AS n"
    gs.stepwise_graph_agent(_Cfg(_Client([_finish(final)])), "q", EntityAgentOutput(), {})
    assert not any("UNWIND" in c for c, _, _ in wired["ran"])


def test_on_a_retry_the_checks_earlier_reads_still_count_and_are_not_run_again(wired):
    from chat_nextseek import graph_review_model as t3

    def answer(cypher, params):
        if "IS NOT NULL" in cypher:
            return {"ok": True, "data": [{"v": "Long form of quux", "n": 392}], "count": 1}
        return {"ok": True, "data": [{"n": 26}], "count": 1}

    wired["answer"] = answer
    wired["coverage"] = [_gap("the qualifier"), t3.Coverage(parts=[t3.CoveragePart(part="x", covered=True)])]
    final = "MATCH (s:T_ZZZ) WHERE toLower(toString(s.StatusFoo)) CONTAINS 'quux' RETURN count(*) AS n"
    gs.stepwise_graph_agent(_Cfg(_Client([_finish(final), _finish(final, i="t2")])), "q", EntityAgentOutput(), {})
    assert sum("IS NOT NULL" in c for c, _, _ in wired["ran"]) == 1
    second = wired["tier3_payloads"][1]["looks"]
    assert any(l["tool"] == "field_values (run by the check)" for l in second)


def test_the_zero_check_reads_every_quoted_word_whatever_its_length_or_quotes(wired):
    """A one-letter literal before the word, a double-quoted literal and an apostrophe must not pair the wrong quotes."""
    wired["answer"] = lambda cypher, params: ({"ok": True, "data": [], "count": 0} if "UNWIND" in cypher
                                              else {"ok": True, "data": [{"n": 0}], "count": 1})
    final = ("MATCH (s:T_ZZZ) WHERE s.StatusFoo = 'F' AND toLower(s.search_text) CONTAINS 'quux' "
             "AND toLower(s.search_text) CONTAINS \"baz's\" RETURN count(*) AS n")
    gs.stepwise_graph_agent(_Cfg(_Client([_finish(final)])), "q", EntityAgentOutput(), {})
    words = [l["input"]["word"] for l in wired["tier3_payloads"][0]["looks"] if l["tool"] == "find_word (run by the check)"]
    assert words == ["quux", "baz's"]


def test_the_zero_check_skips_patterns_and_identifiers(wired):
    wired["answer"] = lambda cypher, params: ({"ok": True, "data": [], "count": 0} if "UNWIND" in cypher
                                              else {"ok": True, "data": [{"n": 0}], "count": 1})
    final = ("MATCH (s:T_ZZZ) WHERE s.uuid = 'ZZZ-240101ABC-1' AND s.title =~ '(?i).*foo.*' "
             "AND toLower(s.search_text) CONTAINS $w RETURN count(*) AS n")
    gs.stepwise_graph_agent(_Cfg(_Client([_finish(final, {"w": "quux", "ids": ["ZZZ-1"]})])), "q", EntityAgentOutput(), {})
    words = [l["input"]["word"] for l in wired["tier3_payloads"][0]["looks"] if l["tool"] == "find_word (run by the check)"]
    assert words == ["quux"]


def test_a_retry_that_turns_an_answer_into_zero_keeps_the_first_answer(wired):
    """A gap that was wrong must not cost a right answer: a retry that finds nothing where the first found rows keeps
    the first, its gaps still noted for the reply."""
    wired["coverage"] = [_gap("the qualifier")]
    first = "MATCH (s:T_ZZZ) RETURN s.id AS id"
    wired["answer"] = lambda cypher, params: ({"ok": True, "data": [], "count": 0} if "StatusFoo = 'x'" in cypher
                                              else {"ok": True, "data": [{"id": 1}, {"id": 2}], "count": 2})
    out = _run(_Client([_finish(first), _finish("MATCH (s:T_ZZZ) WHERE s.StatusFoo = 'x' RETURN s.id AS id", i="t2")]))
    assert out.plan.cypher == first and out.result["data"] == [{"id": 1}, {"id": 2}]
    assert out.coverage.part_names() == ["the qualifier"]


def test_the_checks_own_reads_stop_past_the_soft_budget(wired, monkeypatch):
    def answer(cypher, params):
        return ({"ok": True, "data": [{"v": "1", "n": 3}], "count": 1} if "IS NOT NULL" in cypher
                else {"ok": True, "data": [{"n": 3}], "count": 1})

    wired["answer"] = answer
    monkeypatch.setattr(gs, "SOFT_BUDGET_S", -1)
    final = "MATCH (s:T_ZZZ) WHERE toLower(toString(s.StatusFoo)) CONTAINS 'quux' RETURN count(*) AS n"
    gs.stepwise_graph_agent(_Cfg(_Client([_finish(final)])), "q", EntityAgentOutput(), {})
    assert not any("IS NOT NULL" in c for c, _, _ in wired["ran"])


def test_a_float_zero_is_a_zero():
    assert gs._is_zero({"ok": True, "data": [{"n": 0.0}]}) and not gs._is_zero({"ok": True, "data": [{"n": 2}]})
