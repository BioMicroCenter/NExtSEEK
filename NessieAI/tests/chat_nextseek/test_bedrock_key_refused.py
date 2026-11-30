"""A Bedrock key that AWS refuses moves the call like a refused model, whatever code AWS sends.

AWS answers a bad or revoked Bedrock API key with ``403 AccessDeniedException`` ("Authentication
failed: Please make sure your API Key is valid."), which ``_MODEL_UNUSABLE_CODES`` already covers.
What it answers for an EXPIRED key is not documented, and other credential failures use other codes
(``UnrecognizedClientException``, ``ExpiredTokenException``, ``InvalidSignatureException``, a bare
401 or 403). Any of those used to leave as a bare ``LLMError``: no move to the non-Bedrock fallback,
and the turn ended at once. The rule pinned here: a 401 or 403 from Bedrock, or a credential error
code, is ``LLMModelUnusableError``, so the recovery ladder moves the call once, as it does for
``AccessDeniedException``. No network: every SDK call is a stub.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from chat_nextseek.llm_clients import BedrockClient, LLMError, LLMModelUnusableError

OPUS = "us.anthropic.claude-opus-4-7"  # accepts a forced tool call, so chat_structured sends


def _err(code: str, message: str, status: int | None) -> ClientError:
    resp = {"Error": {"Code": code, "Message": message}}
    if status is not None:
        resp["ResponseMetadata"] = {"HTTPStatusCode": status}
    return ClientError(resp, "Converse")


KEY_REFUSED = {
    "access-denied-auth": _err("AccessDeniedException",
                               "Authentication failed: Please make sure your API Key is valid.", 403),
    "unrecognized-client": _err("UnrecognizedClientException", "The security token included in the request is invalid.", 403),
    "expired-token": _err("ExpiredTokenException", "The security token included in the request is expired", 403),
    "invalid-signature": _err("InvalidSignatureException", "Signature expired", 403),
    "unknown-code-403": _err("SomeFutureKeyException", "API key expired", 403),
    "unknown-code-401": _err("Unauthorized", "Unauthorized", 401),
}


def _bedrock(exc) -> BedrockClient:
    client = BedrockClient.__new__(BedrockClient)
    client.max_output_tokens = 4096

    def converse(**kwargs):
        raise exc

    client.client = SimpleNamespace(converse=converse)
    client.reset_connections = lambda: True
    return client


CALLS = {
    "chat": lambda c: c.chat(messages=[{"role": "user", "content": "hi"}], model=OPUS),
    "chat_with_tools": lambda c: c.chat_with_tools(messages=[{"role": "user", "content": "hi"}], tools=[],
                                                   system="s", model=OPUS),
    "chat_structured": lambda c: c.chat_structured(messages=[{"role": "user", "content": "hi"}], system="s",
                                                   model=OPUS, schema={"type": "object", "properties": {}}),
}


@pytest.mark.parametrize("call", list(CALLS), ids=list(CALLS))
@pytest.mark.parametrize("exc", list(KEY_REFUSED.values()), ids=list(KEY_REFUSED))
def test_a_refused_key_is_model_unusable_on_every_surface(call, exc):
    with pytest.raises(LLMModelUnusableError) as excinfo:
        CALLS[call](_bedrock(exc))
    assert excinfo.value.__cause__ is exc


@pytest.mark.parametrize("call", ["chat"], ids=["chat"])
def test_a_plain_bad_request_still_does_not_move(call):
    bad = _err("ValidationException", "A conversation must start with a user message.", 400)
    with pytest.raises(LLMError) as excinfo:
        CALLS[call](_bedrock(bad))
    assert not isinstance(excinfo.value, LLMModelUnusableError)
