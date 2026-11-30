"""A turn that ended because AWS refused the Bedrock key gets the approved key sentence.

The tool loops (follow-up, pipeline, system, stepwise) can move only to another Bedrock model,
which the same key also fails, so the turn ends in ``LLMFatalError``. When its cause is a refused
key, "ask again in a few minutes" is wrong: the user gets the approved key sentence, reason
``model_key_refused``. An ordinary outage keeps today's text.
"""
from __future__ import annotations

from chat_nextseek import failure_replies as fr
from chat_nextseek.llm_clients import LLMFatalError

KEY = ("All tool-capable providers exhausted: agent 'followup': model refused: An error occurred "
       "(AccessDeniedException) when calling the Converse operation: Authentication failed: Please make "
       "sure your API Key is valid.")
OUTAGE = "All provider fallbacks exhausted: agent 'followup': 503 ServiceUnavailableException"


def _fatal(msg):
    return LLMFatalError(msg, agent="followup", unavailable=True, reason="model_unusable",
                         model_fallback=[{"agent": "followup", "from": "a", "to": "b", "reason": "model_unusable"}])


def test_a_refused_key_gets_the_key_sentence():
    reply, data = fr.fatal_query_error(_fatal(KEY), agent="followup")
    assert reply == fr.KEY_REFUSED_REPLY
    assert data["reason"] == fr.KEY_REFUSED_REASON and data["detail"] == KEY


def test_an_outage_keeps_todays_text():
    reply, data = fr.fatal_query_error(_fatal(OUTAGE), agent="followup")
    assert reply == fr.MODELS_UNAVAILABLE_TRIED_TWO_REPLY
    assert data["reason"] == fr.MODEL_UNAVAILABLE_REASON


def test_key_refused_text_is_recognised():
    assert fr.is_key_refused("ExpiredTokenException: The security token included in the request is expired")
    assert not fr.is_key_refused("AWS authentication failed · refresh your AWS credentials")  # wraps any 403
    assert not fr.is_key_refused('API Error: 403 {"error":"path not permitted"}')
