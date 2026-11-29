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

It runs on the ``evaluator`` agent's model (the plan evaluator's, registered in every catalog profile), and it never
raises: a failed call leaves the review as it was.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .graph_review import DISCLOSURE_MAX, Check, GraphReview, ReviewInput, _clip

COVERAGE_CHECK = "question_coverage"
AGENT_LABEL = "evaluator"
#: Rows of the result the model sees.
ROWS_SHOWN = 10
#: Characters of one gap kept in the check's detail.
DETAIL_MAX = 300
#: Chip limits (``helpers.suggestions``).
LABEL_MAX = 60
QUERY_MAX = 300

PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "graph_review_coverage.txt"


class CoveragePart(BaseModel):
    part: str = Field(..., description="One part of the question: a thing asked for, or a condition, qualifier or scope.")
    covered: bool = Field(..., description="A filter, scope or returned column of the query stands for this part.")
    how: str = Field("", description="Which one, in a few words.")
    checked: bool = Field(True, description="The looks show the filter matches how the data stores it, or the part "
                                            "needs no check.")


class Coverage(BaseModel):
    parts: list[CoveragePart] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list, description="One plain sentence per part that is not answered as "
                                                              "asked.")
    next_question: str = Field("", description="A self-contained question that would cover the gaps, or empty.")

    def gap_lines(self) -> list[str]:
        """The gaps the model listed, plus any part it marked not covered or not checked without listing it."""
        lines = [g.strip() for g in self.gaps if isinstance(g, str) and g.strip()]
        for p in self.parts:
            if not p.covered:
                line = f"{p.part}: no filter in the query stands for it"
            elif not p.checked:
                line = f"{p.part}: covered by a filter never checked against stored values"
            else:
                continue
            if not any(p.part.strip().lower() in existing.lower() for existing in lines):
                lines.append(line)
        return lines


def prompt_text() -> str:
    return PROMPT_FILE.read_text(encoding="utf-8")


def _payload(inp: ReviewInput, review: GraphReview, looks: list | None) -> dict:
    total = inp.total if inp.total is not None else inp.count
    fired = [c.name for c in review.checks if c.fired and c.name != COVERAGE_CHECK]
    return {
        "question": inp.question,
        "query": {"cypher": inp.cypher, "parameters": inp.parameters},
        "result": {"ok": inp.ok, "error": inp.error, "total": total, "first_rows": list(inp.rows or [])[:ROWS_SHOWN]},
        "code_review": {"fired": fired, "facts": review.disclosure} if (fired or review.disclosure) else {},
        "looks": list(looks or []),
    }


def _call(config, payload: dict) -> Coverage:
    from .schemas.schema_helper import call_llm_structured
    client, model_name, budget = config.get_agent_model(AGENT_LABEL)
    return call_llm_structured(
        config=config, prompt=json.dumps(payload, default=str), model=Coverage, system=prompt_text(),
        model_name=model_name, temperature=0, agent_label=AGENT_LABEL, log_label="graph_review_tier3",
        usage_label="GRAPH_REVIEW_TIER3", thinking_budget=budget, client=client)


def merge(review: GraphReview, coverage: Coverage) -> GraphReview:
    """``review`` with Tier 3's check recorded, and its gaps as a fact for the reply and, when the review offers no
    chip yet, a chip for its next question."""
    lines = coverage.gap_lines()
    checks = [c for c in review.checks if c.name != COVERAGE_CHECK]
    checks.append(Check(COVERAGE_CHECK, bool(lines), _clip("; ".join(lines), DETAIL_MAX) if lines else ""))
    if not lines:
        return dataclasses.replace(review, checks=checks)
    fact = "Not covered by this search: " + "; ".join(lines).rstrip(".") + "."
    disclosure = fact if not review.disclosure else f"{review.disclosure} {fact}"
    verdict = "suggest" if review.verdict == "suggest" else "note"
    suggestion = review.suggestion
    question = (coverage.next_question or "").strip()
    if suggestion is None and question and len(question) <= QUERY_MAX:
        suggestion = {"kind": COVERAGE_CHECK, "label": _clip(question, LABEL_MAX), "query": question,
                      "reason": _clip(lines[0], 200)}
        verdict = "suggest"
    return dataclasses.replace(review, checks=checks, verdict=verdict, suggestion=suggestion,
                               disclosure=_clip(disclosure, DISCLOSURE_MAX))


def review_tier3(config, inp: ReviewInput, review: GraphReview, *, looks: list | None = None
                 ) -> tuple[GraphReview, Coverage | None]:
    """Tier 3 over a finished answer: ``(review with its check, the model's coverage)``, or ``(review, None)``
    unchanged when the call fails. Never raises."""
    try:
        coverage = _call(config, _payload(inp, review, looks))
        if not isinstance(coverage, Coverage):
            return review, None
        return merge(review, coverage), coverage
    except Exception as exc:  # noqa: BLE001 (a reviewer failure must never cost the user the answer)
        print(f"[GRAPH_REVIEW][TIER3] skipped: {type(exc).__name__}: {str(exc)[:200]}")
        return review, None


def as_debug(coverage: Coverage | None) -> dict | None:
    return coverage.model_dump() if coverage is not None else None


__all__: list[Any] = ["COVERAGE_CHECK", "Coverage", "CoveragePart", "as_debug", "merge", "prompt_text",
                      "review_tier3"]
