"""The graph reviewer's Tier 3: a model reads the finished answer against the question, part by part.

Tier 1 runs fixed code checks and Tier 2 settles counts; neither can see that a part of the question has no filter
standing for it. Tier 3 asks one model call, with no tools, to split the question into its parts and list the gaps,
each with a kind and a reason it can point to: a gap with no reason is not one, so a filter that was merely not
checked never flags a right answer. A gap becomes a fired check in the same review, the parts not covered join the
disclosure the reply writer is told, and a self-contained next question can become the review's chip (its label is
code-written). It never raises.

Invented questions and values only: the check is about any question, never a case.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from chat_nextseek import graph_review_model as t3
from chat_nextseek.graph_review import DISCLOSURE_MAX, Check, GraphReview, ReviewInput


def _inp(question="how many ZZZ samples hold the quux status", cypher="MATCH (s:T_ZZZ) RETURN count(*) AS n",
         rows=None):
    return ReviewInput(question=question, cypher=cypher, parameters={}, keyword_fields={},
                       rows=rows if rows is not None else [{"n": 3}], count=1, total=1, ok=True, error=None)


def _ok_review():
    return GraphReview("ok", [Check("stem_miss", False)], None, None)


def _coverage(gaps=(), next_question=""):
    parts = [t3.CoveragePart(part="ZZZ samples", covered=True, how="the T_ZZZ label")]
    return t3.Coverage(parts=parts, gaps=[t3.Gap(part=p, kind=k, evidence=e) for p, k, e in gaps],
                       next_question=next_question)


QUUX = ("the quux status", "missing", "the query never filters on a quux status")


def test_a_gap_becomes_a_fired_check_and_the_part_a_fact_for_the_reply(monkeypatch):
    monkeypatch.setattr(t3, "_call", lambda config, payload: _coverage([QUUX]))
    review, coverage = t3.review_tier3(object(), _inp(), _ok_review())
    assert [c.name for c in review.checks if c.fired] == [t3.COVERAGE_CHECK]
    assert review.disclosure == "Not covered by this search: the quux status."
    assert review.verdict == "note"
    assert coverage.gap_lines() == ["the quux status (missing): the query never filters on a quux status"]


def test_a_gap_without_a_reason_is_not_a_gap(monkeypatch):
    """A filter the model could not see checked is not a gap by itself: that would flag right answers."""
    monkeypatch.setattr(t3, "_call", lambda config, payload: _coverage([("the time span", "misses_stored_form", " ")]))
    review, coverage = t3.review_tier3(object(), _inp(), _ok_review())
    assert review.verdict == "ok" and review.disclosure is None
    assert coverage.found() == []


def test_a_covered_answer_records_the_check_and_changes_nothing(monkeypatch):
    monkeypatch.setattr(t3, "_call", lambda config, payload: _coverage())
    review, coverage = t3.review_tier3(object(), _inp(), _ok_review())
    assert review.verdict == "ok" and review.disclosure is None
    assert any(c.name == t3.COVERAGE_CHECK and not c.fired for c in review.checks)


def test_an_empty_answer_from_the_model_is_no_verdict(monkeypatch):
    monkeypatch.setattr(t3, "_call", lambda config, payload: t3.Coverage())
    before = _ok_review()
    review, coverage = t3.review_tier3(object(), _inp(), before)
    assert review is before and coverage is None


def test_the_fact_always_fits_after_earlier_facts(monkeypatch):
    monkeypatch.setattr(t3, "_call", lambda config, payload: _coverage([QUUX]))
    long_facts = "The term matches 3 stored values: " + ", ".join(f"'value {i}'" for i in range(40)) + "."
    noted = GraphReview("note", [Check("value_split_rows", True, "x")], long_facts, None)
    review, _ = t3.review_tier3(object(), _inp(), noted)
    assert review.disclosure.startswith("The term matches 3 stored values")
    assert review.disclosure.endswith("Not covered by this search: the quux status.")
    assert len(review.disclosure) <= DISCLOSURE_MAX


def test_a_next_question_becomes_the_chip_with_a_code_written_label(monkeypatch):
    nq = "How many ZZZ samples have a quux status of positive, counting every stored spelling of positive?"
    monkeypatch.setattr(t3, "_call", lambda config, payload: _coverage([QUUX], next_question=nq))
    review, _ = t3.review_tier3(object(), _inp(), _ok_review())
    assert review.verdict == "suggest"
    assert review.suggestion["query"] == nq and review.suggestion["label"] == t3.CHIP_LABEL
    assert len(t3.CHIP_LABEL) <= 60
    chip = {"kind": "other", "label": "Other", "query": "q", "reason": "r"}
    kept, _ = t3.review_tier3(object(), _inp(), GraphReview("suggest", [], "facts", chip))
    assert kept.suggestion is chip


def test_the_model_sees_the_question_the_query_its_explanation_the_result_and_the_looks(monkeypatch):
    seen = {}
    monkeypatch.setattr(t3, "_call", lambda config, payload: seen.update(payload) or _coverage())
    noted = GraphReview("note", [Check("value_split_rows", True, "x")], "The term matches 3 stored values.", None)
    looks = [{"tool": "field_values", "input": {"sample_type": "ZZZ", "field": "Quux"}, "saw": {"values": ["1", "0"]}}]
    rows = [{"n": 3, "note": "x" * 500}] + [{"n": i} for i in range(20)]
    t3.review_tier3(object(), _inp(rows=rows), noted, looks=looks, explanation="Counts ZZZ by quux.")
    assert seen["question"].startswith("how many ZZZ")
    assert seen["query"]["cypher"].startswith("MATCH (s:T_ZZZ)")
    assert seen["query"]["explanation"] == "Counts ZZZ by quux."
    assert seen["result"]["total"] == 1 and len(seen["result"]["first_rows"]) == t3.ROWS_SHOWN
    assert len(seen["result"]["first_rows"][0]["note"]) <= t3.VALUE_CHARS + 3  # rows are cut
    assert seen["code_review"] == {"fired": ["value_split_rows"], "facts": "The term matches 3 stored values."}
    assert seen["looks"] == looks


def test_a_failed_model_call_leaves_the_review_as_it_was(monkeypatch):
    def boom(config, payload):
        raise RuntimeError("provider down")

    monkeypatch.setattr(t3, "_call", boom)
    before = _ok_review()
    review, coverage = t3.review_tier3(object(), _inp(), before)
    assert review is before and coverage is None


def test_the_call_runs_on_the_evaluator_model_under_a_short_budget_that_marks_no_model(monkeypatch):
    from chat_nextseek.schemas.call_budgets import budget_for
    b = budget_for(t3.BUDGET_LABEL)
    assert (b.first_try_s, b.moved_s, b.timeout_marks_model) == (20, 20, False)
    seen = {}

    class Cfg:
        def get_agent_model(self, label):
            seen["label"] = label
            return object(), "m", None

    import chat_nextseek.schemas.schema_helper as sh
    monkeypatch.setattr(sh, "call_llm_structured", lambda **kw: seen.update(kw) or _coverage())
    t3._call(Cfg(), {"question": "q"})
    assert seen["label"] == t3.AGENT_LABEL and seen["agent_label"] == t3.BUDGET_LABEL
    assert seen["retries"] == 0 and seen["timeout_retries"] == 0


def test_the_prompt_names_no_sample_type_code_and_no_field_of_the_catalog():
    """The rule is general: the prompt names no sample type and no attribute the catalog holds."""
    text = t3.prompt_text()
    words = set(re.findall(r"[A-Za-z][A-Za-z0-9_.]*", text))
    catalog = Path(t3.__file__).resolve().parent / "context" / "sampletypes_db.json"
    rows = json.loads(catalog.read_text(encoding="utf-8"))
    rows = rows if isinstance(rows, list) else list(rows.values())
    codes = {r.get("SampleType") for r in rows if r.get("SampleType")}
    fields = set()
    for r in rows:
        for key in ("Required Metadata", "Standard Metadata", "Possible Metadata Fields"):
            fields |= {f.strip() for f in str(r.get(key) or "").split(",") if len(f.strip()) > 3}
    assert not words & codes, words & codes
    assert not {w for w in words if w in fields and w[:1].isupper()}, {w for w in words if w in fields}


def test_the_next_question_passes_the_chip_rules_like_any_reviewer_suggestion(monkeypatch):
    from chat_nextseek.graph_review import as_debug
    from chat_nextseek.helpers.suggestions import suggestions_from_review
    nq = "How many ZZZ samples have a quux status of positive?"
    monkeypatch.setattr(t3, "_call", lambda config, payload: _coverage([QUUX], next_question=nq))
    review, _ = t3.review_tier3(object(), _inp(), _ok_review())
    assert [c["query"] for c in suggestions_from_review(as_debug(review), bundle_id=7)] == [nq]


# --- r4 (29 Nov): a lenient reader, and the "widened" kind ----------------------------------------------------


def test_the_reader_takes_plain_string_gaps_and_unknown_kinds_instead_of_failing():
    """Dev 29 Nov: 6 turns lost their check to a parse failure. A gap written as a plain sentence, or with a kind the
    schema does not list, is still read."""
    c = t3.Coverage.model_validate({"parts": [{"part": "a qualifier"}], "gaps": [
        "the qualifier has no filter", {"part": "the scope", "kind": "too wide", "evidence": "OR EXISTS {...}"}],
        "next_question": None})
    # A plain string carries no reason, so it is kept for the debug panel but is not a gap ("none", "N/A").
    assert [g.part for g in c.found()] == ["the scope"]
    assert c.found()[0].kind == "other" and len(c.gaps) == 2
    assert c.parts[0].covered is True and c.next_question == ""


def test_widened_is_a_gap_kind():
    assert "widened" in t3.GAP_KINDS
    g = t3.Gap(part="the condition", kind="widened", evidence="OR EXISTS { (s)-[:DERIVED_FROM]->(p) ... }")
    assert t3.Coverage(gaps=[g]).gap_lines() == ["the condition (widened): OR EXISTS { (s)-[:DERIVED_FROM]->(p) ... }"]


def test_a_plain_none_is_never_a_gap():
    for text in ("none", "No gaps found.", "N/A"):
        assert t3.Coverage.model_validate({"parts": [{"part": "x"}], "gaps": [text]}).found() == []


def test_nulls_and_a_single_gap_object_are_read():
    c = t3.Coverage.model_validate({"parts": [None, {"part": "x", "covered": None}],
                                    "gaps": {"part": "the scope", "kind": "narrowed", "evidence": "LIMIT 5"}})
    assert [p.part for p in c.parts] == ["x"] and c.parts[0].covered is True
    assert [g.part for g in c.found()] == ["the scope"]
    assert t3.Coverage.model_validate({"parts": [{"part": "x"}], "gaps": [None]}).gaps == []
