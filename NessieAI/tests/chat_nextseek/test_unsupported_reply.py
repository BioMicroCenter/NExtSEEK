"""An unsupported turn tells the user what is possible, never the parser's routing prose.

Local run 2026-09-22, bucket6.export_this_session: "Is there a way to export this session
to send to the development team for feedback?" was answered "I can't turn that request
into a valid NExtSEEK operation yet. Reason from parser: No downstream path supports
exporting or sharing a chat session. This is a product/UX feature request, not a data
query: no REST endpoint, graph query, reporter deliverable, or system_question ...".
The notes stay in the debug payload's parser_plan; the reply carries none of them.
"""
from __future__ import annotations

import pytest

from chat_nextseek.orchestrator import UNSUPPORTED_REPLY, unsupported_reply
from chat_nextseek.schemas import ParserPlan

NOTES = ("No downstream path supports exporting or sharing a chat session. This is a product/UX "
         "feature request, not a data query: no REST endpoint, graph query, reporter deliverable, "
         "or system_question capability description covers session export.")


def test_an_unsupported_plan_gets_the_plain_reply_and_no_notes():
    reply = unsupported_reply(ParserPlan(mode="unsupported", intent_summary="export the chat", notes=NOTES))
    assert reply == UNSUPPORTED_REPLY
    for leak in ("Reason from", "parser", "downstream", "system_question", "endpoint", "REST"):
        assert leak not in reply


# Operator-approved wording (2026-09-25, fix 5), pinned literally.
PLANNER_TIMEOUT = ("The AI model that plans the search did not respond in time, so I have not run your question. "
                   "This is a temporary problem on our side, not a problem with your question. Please ask again "
                   "in a minute.")
PLANNER_UNUSABLE = ("The AI model that plans the search sent back something I could not use, so I have not run "
                    "your question. Please ask again in a minute. If it happens again, try rewording it.")


def test_a_planning_timeout_says_the_model_did_not_answer_in_time():
    plan = ParserPlan(mode="unsupported", notes="The query planner could not reach the language model in time.",
                      metadata={"failure": "transport_timeout", "error": "LLMTimeoutError('60 s')"})
    assert unsupported_reply(plan) == PLANNER_TIMEOUT


@pytest.mark.parametrize("failure", ["parse_error", "parse", "anything else"])
def test_any_other_planning_fault_says_the_model_sent_back_something_unusable(failure):
    plan = ParserPlan(mode="unsupported", notes="Parser could not produce valid structured output.",
                      metadata={"failure": failure})
    reply = unsupported_reply(plan)
    assert reply == PLANNER_UNUSABLE
    assert "Parser" not in reply and "structured output" not in reply


def test_the_graph_refusal_reply_carries_no_machinery():
    """Prod retest 2026-09-23 Q3/Q4 printed the guard's reason to the user."""
    from chat_nextseek.orchestrator import GRAPH_REFUSAL_REPLY
    for leak in ("Graph agent", "Cypher", "catalog", "Reason", "node.", "guard"):
        assert leak not in GRAPH_REFUSAL_REPLY


def test_an_unscoped_export_names_what_to_narrow():
    """D1 (operator, 2026-11-20): an export of every sample stays refused, and the refusal says what to narrow."""
    import re

    from chat_nextseek.agents.parser import _apply_parser_guardrails

    q = "Download all samples from the database as a spreadsheet"
    plan = _apply_parser_guardrails(q, ParserPlan(mode="new_search", target_endpoint="/nextseek_api/samples/retrieve/",
                                                  intent_summary="x"))
    assert plan.mode == "unsupported"
    reply = unsupported_reply(plan)
    assert reply != UNSUPPORTED_REPLY
    for named in ("narrow", "project", "lab", "sample type", "UIDs"):
        assert named.lower() in reply.lower(), named
    assert re.search(r"(?is)(scope|narrow|too (large|many)|filter|subset|can.?t|cannot|won.?t)", reply)  # the corpus pin
    for leak in ("Unscoped", "parser", "report-generation"):
        assert leak not in reply


def test_an_unscoped_export_the_parser_model_refused_itself_also_names_what_to_narrow():
    """The routing prompt tells the parser model to answer an unscoped bulk export ``unsupported`` itself, so the plan
    often arrives unsupported and the guard (which reads new_search plans) never runs."""
    from chat_nextseek.agents.parser import _apply_parser_guardrails

    q = "Download all samples from the database as a spreadsheet"
    plan = _apply_parser_guardrails(q, ParserPlan(mode="unsupported", intent_summary="x", notes="too broad"))
    assert plan.mode == "unsupported" and "narrow" in unsupported_reply(plan).lower()
    # a planning fault keeps its own reply; another unsupported request keeps the general one
    fault = _apply_parser_guardrails(q, ParserPlan(mode="unsupported", metadata={"failure": "parse_error"}))
    assert unsupported_reply(fault) == PLANNER_UNUSABLE
    other = _apply_parser_guardrails("Is there a way to export this session to send to the team?",
                                     ParserPlan(mode="unsupported", intent_summary="x", notes=NOTES))
    assert unsupported_reply(other) == UNSUPPORTED_REPLY


# -- every sample, one by one: the refusal says why and what to ask instead (NF-1221) --------------------------------
def _guarded(question, **plan):
    from chat_nextseek.agents.parser import _apply_parser_guardrails
    return unsupported_reply(_apply_parser_guardrails(question, ParserPlan(mode="unsupported",
                                                                           intent_summary=question, **plan)))


@pytest.mark.parametrize("question", [
    # dev task 4743
    "Go through every sample in the database one at a time and tell me each one's scientist.",
    "Read me the organ of every single sample, one by one.",
    "Name each scientist for every sample in the database.",
    "Give me the organ of every sample, one at a time.",
])
def test_listing_every_sample_says_why_and_offers_counts(question):
    reply = _guarded(question)
    assert reply != UNSUPPORTED_REPLY
    for named in ("every sample", "too many", "count", "narrow"):
        assert named in reply.lower(), named
    # no field is parsed from the question, so none is named; an unscoped listing is promised no file
    for absent in ("scientist", "organ", "file", "download", "export", "parser"):
        assert absent not in reply.lower(), absent


@pytest.mark.parametrize("question", [
    "Delete every sample in the database",
    "Update the scientist on all samples and show me the result",
    "Register a new record for each sample and list them",
    "Make a bar chart of all samples by their organ",
    "Show me a heatmap of every sample",
    "Is there a way to list all sample types and email them to me?",
    "Give every sample a new title",
    "Name every sample after its parent",
    "Show me charts of every sample",
    "Show plots for all samples",
    "Show a boxplot of all samples",
    "Show a pie of all samples by organ",
    "Show a visualization of every sample",
    "List all samples after deleting the old ones",
    "Tell me how all samples changed once updated",
    "Tell me the fold change across all samples",
    "Tell me whether all samples are significantly different",
    "Give me the average weight of all samples",
    "Show me all samples derived from TIS-240101ABC-1",
    "Can you list all the samples associated with MUS-240101ABC-2-PUB?",
    "Name all of the samples after their donors",
])
def test_writes_and_charts_over_every_sample_keep_their_reply(question):
    assert _guarded(question) == UNSUPPORTED_REPLY


@pytest.mark.parametrize("plan", [
    {"filters": {"sampletype_code": "TIS"}},
    {"filters": {"lab_codes": ["ABC"]}},
    {"filters": {"keywords": ["lung"]}},
    {"resolved": {"projects": ["Orchard"]}},
    {"resolved": {"labs": ["Rivera Lab"]}},
])
def test_a_request_that_already_has_a_scope_keeps_its_reply(plan):
    assert _guarded("Tell me each scientist for every sample, one by one", **plan) == UNSUPPORTED_REPLY
