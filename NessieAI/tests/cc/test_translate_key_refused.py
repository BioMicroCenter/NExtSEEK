"""A Bedrock key AWS refuses ends a Container-CC turn in plain text, not AWS's raw line.

The result frame below is Claude Code 2.1.294's own, captured on the agent image with the
bedrock-proxy holding a key AWS refused (free: AWS refuses before any model runs). Before this
rule the user was shown the raw "AWS authentication failed · refresh your AWS credentials ..."
line with no reason. Now: the approved sentence, reason ``model_key_refused``, raw text in
``detail``. A relay 403 for a model id it does not serve is not a refused key, though Claude Code
wraps it in the same "AWS authentication failed" line and the same ``provider_credentials`` tag.
"""
from __future__ import annotations

from NessieAI.cc.translate import CCStreamTranslator
from chat_nextseek.failure_replies import KEY_REFUSED_REASON, KEY_REFUSED_REPLY

RAW = ("AWS authentication failed · refresh your AWS credentials (SSO sign-in, access keys, API key or "
       "proxy token) and retry · if credentials are current, check AWS permissions and model access · "
       'API Error: 403 {"Message":"Authentication failed: Please make sure your API Key is valid."}')


def _frame(result: str, **extra) -> dict:
    return {"type": "result", "subtype": "success", "is_error": True, "result": result,
            "session_id": "s-1", **extra}


def test_a_refused_key_gives_the_approved_sentence():
    (event, data), = CCStreamTranslator().handle(
        _frame(RAW, api_error_status=403, api_error="provider_credentials"))
    assert event == "query_error"
    assert data["error"] == KEY_REFUSED_REPLY
    assert data["reason"] == KEY_REFUSED_REASON
    assert data["detail"] == RAW


def test_the_text_alone_is_enough():
    (event, data), = CCStreamTranslator().handle(_frame(RAW))
    assert data["reason"] == KEY_REFUSED_REASON


def test_a_relay_refusal_of_a_model_id_is_not_a_refused_key():
    raw = ('AWS authentication failed · refresh your AWS credentials (SSO sign-in, access keys, API key or '
           'proxy token) and retry · API Error: 403 {"error":"path not permitted"}')
    (event, data), = CCStreamTranslator().handle(
        _frame(raw, api_error_status=403, api_error="provider_credentials"))
    assert data.get("reason") != KEY_REFUSED_REASON


def test_claude_codes_credential_tag_is_enough_whatever_aws_said():
    raw = 'AWS authentication failed · refresh your AWS credentials · API Error: 403 {"Message":"API key expired"}'
    (event, data), = CCStreamTranslator().handle(
        _frame(raw, api_error_status=403, api_error="provider_credentials"))
    assert data["reason"] == KEY_REFUSED_REASON
