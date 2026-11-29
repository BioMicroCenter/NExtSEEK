"""The graph reviewer's Tier 3: one model call reads a finished graph answer against the question, part by part.

Tier 1 (``graph_review.review_tier1``) runs fixed code checks on a result and Tier 2 (``graph_review_counts``) settles
counts. Neither can see that a part of the question has no filter standing for it, or that a filter is a spelling no
one checked against the stored values: dev 11-23, a describing word dropped from a search and a name matched in one
spelling of several both passed Tier 1 as ``ok``. Tier 3 asks a model, with no tools, to split the question into its
parts and say for each whether the query covers it and whether what was read from the data (the stepwise agent's
looks) checked it. It holds no rule about any word, field, type or case: the prompt
(``prompts/graph_review_coverage.txt``) is the same for every question.

What it adds goes through the reviewer's own channels: a gap is the fired check ``question_coverage`` in the same
``GraphReview``, its fact joins the disclosure the reply writer is told (``REVIEW_NOTE``), and a self-contained next
question becomes the review's suggestion (a chip, checked by ``helpers.suggestions.check_suggestion`` like any other)
when the review has none. The stepwise graph agent runs it before its answer is final and sends a gap back to the
agent once (``agents/graph_stepwise.py``); what is still uncovered after that reaches the reply.

It runs on the ``evaluator`` agent's model (the plan evaluator's, registered in every catalog profile), under its
own short time budget (``call_budgets`` row ``graph_review_tier3``, whose timeout marks no model failed for the rest of
the turn), and it never raises: a failed or empty call leaves the review as it was.

A gap must say what kind it is and why (``Gap``): no part of the query stands for that part of the question, the
query narrows it more than the question does, or a fact in what was read from the data shows records the question
asks for that the query misses. A filter that was simply not checked is not a gap: that would flag right answers.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

from .graph_review import DISCLOSURE_MAX, Check, GraphReview, ReviewInput, _clip

COVERAGE_CHECK = "question_coverage"
#: The model the call runs on (the plan evaluator's), and the key of its time budget.
AGENT_LABEL = "evaluator"
BUDGET_LABEL = "graph_review_tier3"
#: Rows of the result the model sees, and the characters of any value in them.
ROWS_SHOWN = 10
VALUE_CHARS = 160
#: Characters of one part's name in the reply's fact and in the check's detail.
PART_MAX = 80
DETAIL_MAX = 300
#: Chip limits (``helpers.suggestions``); the label is code-written, never the model's text.
QUERY_MAX = 300
CHIP_LABEL = "Search again, covering what was left out"
#: The shortest room the reply's fact keeps when earlier facts fill the disclosure.
FACT_MIN = 90

PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "graph_review_coverage.txt"
GAP_KINDS = ("missing", "narrowed", "widened", "misses_stored_form")


class CoveragePart(BaseModel):
    part: str = Field(..., description="One part of the question: a thing asked for, or a condition, qualifier or scope.")
    covered: bool = Field(True, description="A filter, scope or returned column of the query stands for this part.")
    how: str = Field("", description="Which one, in a few words.")

    @field_validator("how", mode="before")
    @classmethod
    def _text(cls, v):
        return "" if v is None else str(v)

    @field_validator("covered", mode="before")
    @classmethod
    def _covered(cls, v):
        return True if v is None else v


class Gap(BaseModel):
    part: str = Field(..., description="The part of the question, in a few words.")
    kind: str = Field("other", description="One of: " + ", ".join(GAP_KINDS) + ".")
    evidence: str = Field("", description="Why: the query text that narrows or widens it, or the fact from the looks or "
                                          "the code review that shows records the query misses. Empty means no gap.")

    @field_validator("kind", mode="before")
    @classmethod
    def _kind(cls, v):
        """A kind the schema does not list is read as ``other``, never a parse failure (dev 29 Nov: 6 turns lost)."""
        v = str(v or "").strip().lower().replace(" ", "_")
        return v if v in GAP_KINDS else "other"

    @field_validator("part", "evidence", mode="before")
    @classmethod
    def _str(cls, v):
        return "" if v is None else str(v)


class Coverage(BaseModel):
    parts: list[CoveragePart] = Field(default_factory=list)
    gaps: list[Gap] = Field(default_factory=list)
    next_question: str = Field("", description="A self-contained question that would cover the gaps, or empty.")

    @field_validator("gaps", mode="before")
    @classmethod
    def _gaps(cls, v):
        """A gap written as a plain sentence carries no reason: it is kept (the debug panel shows it) but is not a gap,
        so "none" or "N/A" never sends an answer back. A single gap object is read as a list; nulls are dropped."""
        if isinstance(v, dict):
            v = [v]
        if not isinstance(v, list):
            return []
        return [{"part": g, "kind": "other", "evidence": ""} if isinstance(g, str) else g
                for g in v if isinstance(g, (str, dict, BaseModel))]

    @field_validator("parts", mode="before")
    @classmethod
    def _parts(cls, v):
        if isinstance(v, dict):
            v = [v]
        if not isinstance(v, list):
            return []
        return [{"part": p} if isinstance(p, str) else p for p in v if isinstance(p, (str, dict, BaseModel))]

    @field_validator("next_question", mode="before")
    @classmethod
    def _nq(cls, v):
        return "" if v is None else str(v)

    def found(self) -> list[Gap]:
        """The gaps that name a part and give a reason; a gap with no reason is not one."""
        return [g for g in self.gaps if g.part.strip() and g.evidence.strip()]

    def gap_lines(self) -> list[str]:
        """One line per gap, for the agent: the part, its kind and the reason."""
        return [f"{_one_line(g.part, PART_MAX)} ({g.kind.replace('_', ' ')}): {_one_line(g.evidence, 240)}"
                for g in self.found()]

    def part_names(self) -> list[str]:
        return [_one_line(g.part, PART_MAX) for g in self.found()]


def _one_line(text: str, n: int) -> str:
    return _clip(" ".join(str(text or "").split()).rstrip(" .;"), n)


def prompt_text() -> str:
    return PROMPT_FILE.read_text(encoding="utf-8")


def _cut(value):
    if isinstance(value, str):
        return value if len(value) <= VALUE_CHARS else value[:VALUE_CHARS] + "..."
    if isinstance(value, dict):
        return {k: _cut(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_cut(v) for v in value[:50]]
    return value


def _payload(inp: ReviewInput, review: GraphReview, looks: list | None, explanation: str) -> dict:
    total = inp.total if inp.total is not None else inp.count
    fired = [c.name for c in review.checks if c.fired and c.name != COVERAGE_CHECK]
    return {
        "question": inp.question,
        "query": {"cypher": inp.cypher, "parameters": _cut(inp.parameters), "explanation": explanation,
                  "keyword_fields": inp.keyword_fields},
        "result": {"ok": inp.ok, "error": inp.error, "total": total,
                   "first_rows": [_cut(r) for r in list(inp.rows or [])[:ROWS_SHOWN]]},
        "code_review": {"fired": fired, "facts": review.disclosure} if (fired or review.disclosure) else {},
        "looks": list(looks or []),
    }


def _call(config, payload: dict) -> Coverage:
    from .schemas.schema_helper import call_llm_structured
    client, model_name, budget = config.get_agent_model(AGENT_LABEL)
    return call_llm_structured(
        config=config, prompt=json.dumps(payload, default=str), model=Coverage, system=prompt_text(),
        model_name=model_name, temperature=0, agent_label=BUDGET_LABEL, log_label="graph_review_tier3",
        usage_label="GRAPH_REVIEW_TIER3", thinking_budget=budget, client=client, retries=0, timeout_retries=0)


def _fit(existing: str | None, fact: str) -> str:
    """The disclosure with Tier 3's fact last; earlier facts are cut first so the fact always fits."""
    fact = _clip(fact, DISCLOSURE_MAX)
    if not existing:
        return fact
    room = DISCLOSURE_MAX - len(fact) - 1
    if room < 20:
        fact = _clip(fact, max(FACT_MIN, DISCLOSURE_MAX - len(existing) - 1))
        room = DISCLOSURE_MAX - len(fact) - 1
    return (_clip(existing, room) + " " + fact) if room >= 20 else fact


def merge(review: GraphReview, coverage: Coverage) -> GraphReview:
    """``review`` with Tier 3's check recorded, its gaps as a fact for the reply and, when the review offers no chip
    yet, a chip for its next question."""
    found = coverage.found()
    checks = [c for c in review.checks if c.name != COVERAGE_CHECK]
    checks.append(Check(COVERAGE_CHECK, bool(found), _clip("; ".join(coverage.gap_lines()), DETAIL_MAX) if found else ""))
    if not found:
        return dataclasses.replace(review, checks=checks)
    fact = "Not covered by this search: " + "; ".join(coverage.part_names()) + "."
    verdict = "suggest" if review.verdict == "suggest" else "note"
    suggestion = review.suggestion
    question = " ".join((coverage.next_question or "").split())
    if suggestion is None and question and len(question) <= QUERY_MAX:
        suggestion = {"kind": COVERAGE_CHECK, "label": CHIP_LABEL, "query": question,
                      "reason": _clip(coverage.gap_lines()[0], 200)}
        verdict = "suggest"
    return dataclasses.replace(review, checks=checks, verdict=verdict, suggestion=suggestion,
                               disclosure=_fit(review.disclosure, fact))


def review_tier3(config, inp: ReviewInput, review: GraphReview, *, looks: list | None = None, explanation: str = ""
                 ) -> tuple[GraphReview, Coverage | None]:
    """Tier 3 over a finished answer: ``(review with its check, the model's coverage)``, or ``(review, None)``
    unchanged when the call fails or says nothing. Never raises."""
    try:
        coverage = _call(config, _payload(inp, review, looks, explanation))
        if not isinstance(coverage, Coverage) or not (coverage.parts or coverage.gaps):
            return review, None
        return merge(review, coverage), coverage
    except Exception as exc:  # noqa: BLE001 (a reviewer failure must never cost the user the answer)
        print(f"[GRAPH_REVIEW][TIER3] skipped: {type(exc).__name__}: {str(exc)[:200]}")
        return review, None


def as_debug(coverage: Coverage | None) -> dict | None:
    return coverage.model_dump() if coverage is not None else None


__all__: list[Any] = ["COVERAGE_CHECK", "Coverage", "CoveragePart", "Gap", "as_debug", "merge", "prompt_text",
                      "review_tier3"]
