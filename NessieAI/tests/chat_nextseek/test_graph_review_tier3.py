"""The graph reviewer's Tier 3: a model reads the finished answer against the question, part by part.

Tier 1 runs fixed code checks and Tier 2 settles counts; neither can see that a part of the question has no filter
standing for it, or that a filter is a spelling nobody checked against the stored values. Tier 3 asks one model call,
with no tools, to split the question into its parts and say for each whether the query covers it and whether the
looks checked it against the data. A gap becomes a fired check in the same review, its fact joins the disclosure the
reply writer is told, and a self-contained next question can become the review's chip. It never raises.

Invented questions and values only: the check is about any question, never a case.
"""
from __future__ import annotations

import pytest

from chat_nextseek import graph_review_model as t3
from chat_nextseek.graph_review import Check, GraphReview, ReviewInput


def _inp(question="how many ZZZ samples hold the quux status", cypher="MATCH (s:T_ZZZ) RETURN count(*) AS n"):
    return ReviewInput(question=question, cypher=cypher, parameters={}, keyword_fields={}, rows=[{"n": 3}],
                       count=1, total=1, ok=True, error=None)


def _ok_review():
    return GraphReview("ok", [Check("stem_miss", False)], None, None)


def _coverage(gaps=(), next_question=""):
    parts = [t3.CoveragePart(part="ZZZ samples", covered=True, how="the T_ZZZ label", checked=True)]
    parts += [t3.CoveragePart(part=g, covered=False, how="", checked=False) for g in gaps]
    return t3.Coverage(parts=parts, gaps=list(gaps), next_question=next_question)


def test_a_gap_becomes_a_fired_check_and_a_fact_for_the_reply(monkeypatch):
    monkeypatch.setattr(t3, "_call", lambda config, payload: _coverage(["the quux status is never filtered"]))
    review, coverage = t3.review_tier3(object(), _inp(), _ok_review())
    fired = [c for c in review.checks if c.fired]
    assert [c.name for c in fired] == [t3.COVERAGE_CHECK]
    assert "quux status" in review.disclosure
    assert review.verdict == "note"
    assert coverage.gap_lines() == ["the quux status is never filtered"]


def test_a_covered_answer_records_the_check_and_changes_nothing(monkeypatch):
    monkeypatch.setattr(t3, "_call", lambda config, payload: _coverage())
    before = _ok_review()
    review, coverage = t3.review_tier3(object(), _inp(), before)
    assert review.verdict == "ok" and review.disclosure is None
    assert any(c.name == t3.COVERAGE_CHECK and not c.fired for c in review.checks)
    assert coverage.gap_lines() == []


def test_an_existing_note_keeps_its_facts_and_gains_the_gap(monkeypatch):
    monkeypatch.setattr(t3, "_call", lambda config, payload: _coverage(["the time span is not applied"]))
    noted = GraphReview("note", [Check("value_split_rows", True, "x")], "The term matches 3 stored values.", None)
    review, _ = t3.review_tier3(object(), _inp(), noted)
    assert review.disclosure.startswith("The term matches 3 stored values.")
    assert "time span" in review.disclosure
    assert len(review.disclosure) <= t3.DISCLOSURE_MAX


def test_a_next_question_becomes_the_chip_only_when_the_review_has_none(monkeypatch):
    monkeypatch.setattr(t3, "_call", lambda config, payload: _coverage(
        ["the quux status is never filtered"], next_question="How many ZZZ samples have a quux status of positive?"))
    review, _ = t3.review_tier3(object(), _inp(), _ok_review())
    assert review.verdict == "suggest"
    assert review.suggestion["query"] == "How many ZZZ samples have a quux status of positive?"
    assert review.suggestion["kind"] == t3.COVERAGE_CHECK and review.suggestion["label"]
    chip = {"kind": "other", "label": "Other", "query": "q", "reason": "r"}
    kept, _ = t3.review_tier3(object(), _inp(), GraphReview("suggest", [], "facts", chip))
    assert kept.suggestion is chip


def test_the_model_sees_the_question_the_query_the_result_tier1_and_the_looks(monkeypatch):
    seen = {}

    def call(config, payload):
        seen.update(payload)
        return _coverage()

    monkeypatch.setattr(t3, "_call", call)
    noted = GraphReview("note", [Check("value_split_rows", True, "x")], "The term matches 3 stored values.", None)
    looks = [{"tool": "field_values", "input": {"sample_type": "ZZZ", "field": "Quux"}, "saw": {"values": ["1", "0"]}}]
    t3.review_tier3(object(), _inp(), noted, looks=looks)
    assert seen["question"].startswith("how many ZZZ")
    assert seen["query"]["cypher"].startswith("MATCH (s:T_ZZZ)")
    assert seen["result"]["total"] == 1 and seen["result"]["first_rows"] == [{"n": 3}]
    assert seen["code_review"] == {"fired": ["value_split_rows"], "facts": "The term matches 3 stored values."}
    assert seen["looks"] == looks


def test_a_failed_model_call_leaves_the_review_as_it_was(monkeypatch):
    def boom(config, payload):
        raise RuntimeError("provider down")

    monkeypatch.setattr(t3, "_call", boom)
    before = _ok_review()
    review, coverage = t3.review_tier3(object(), _inp(), before)
    assert review is before and coverage is None


def test_the_prompt_names_no_case():
    """The rule is general: the prompt holds no sample type code, field name or stored value of any case."""
    text = t3.prompt_text()
    for word in ("biops", "lung", "tubercul", "mtb", "HIV", "NDMA", "T_TIS", "T_PAT", "Treatment"):
        assert word.lower() not in text.lower(), word


@pytest.mark.parametrize("coverage,lines", [
    (t3.Coverage(parts=[], gaps=[], next_question=""), []),
    (t3.Coverage(parts=[t3.CoveragePart(part="a time span", covered=True, how="d >= '240101'", checked=False)],
                 gaps=[], next_question=""), ["a time span: covered by a filter never checked against stored values"]),
])
def test_an_unchecked_part_is_a_gap_even_when_the_model_lists_no_gap(coverage, lines):
    assert coverage.gap_lines() == lines


def test_the_next_question_passes_the_chip_rules_like_any_reviewer_suggestion(monkeypatch):
    from chat_nextseek.graph_review import as_debug
    from chat_nextseek.helpers.suggestions import suggestions_from_review
    monkeypatch.setattr(t3, "_call", lambda config, payload: _coverage(
        ["the quux status is never filtered"], next_question="How many ZZZ samples have a quux status of positive?"))
    review, _ = t3.review_tier3(object(), _inp(), _ok_review())
    chips = suggestions_from_review(as_debug(review), bundle_id=7)
    assert [c["query"] for c in chips] == ["How many ZZZ samples have a quux status of positive?"]
