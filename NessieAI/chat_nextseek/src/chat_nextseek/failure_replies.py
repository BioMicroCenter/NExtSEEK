"""What the user is told when an AI model could not do its part of a turn.

The wording is operator-approved (2026-09-25, fix 5) and applied verbatim: change it only
with the operator. Two places use it.

* The parser's own failure is an unsupported plan, answered by ``unsupported_reply`` in
  ``orchestrator.py``: one text when the planning model did not answer in time
  (``failure = transport_timeout``), another for anything else it sent back unusable.
* A model failure anywhere that ends the turn is an ``LLMFatalError``. When it ended
  because the models did not answer (``unavailable``), the orchestrator's fatal handlers
  reply with ``model_unavailable_reply`` and emit ``query_error`` with
  ``reason = MODEL_UNAVAILABLE_REASON``; the raw provider message goes to the event's
  ``detail``, the debug payload's ``fatal_error`` and the chat log's ``error``, never to
  the reply. An over-limit input ("Input is too long") gets ``INPUT_TOO_LONG_REPLY`` the same
  way, with ``reason = INPUT_TOO_LONG_REASON``. Any other fatal error (a bare 400) keeps its old reply.
  Since 2026-09-28 (D2) every double failure ends this way, both models timing out
  included, except where real work already answers part of the question: the chatter's
  unformatted answer, the follow-up's partial answer (ending with
  ``FOLLOWUP_MODEL_OUTAGE_PARTIAL``) and seqera's catalog-default launch plan.
"""
from __future__ import annotations

import re

#: ``query_error`` data ``reason`` for a turn the models could not answer. The Container-CC
#: route uses the same value, so a run can list both engines' outages the same way.
MODEL_UNAVAILABLE_REASON = "model_unavailable"

PLANNER_TIMEOUT_REPLY = (
    "The AI model that plans the search did not respond in time, so I have not run your question. "
    "This is a temporary problem on our side, not a problem with your question. "
    "Please ask again in a minute."
)

PLANNER_UNUSABLE_REPLY = (
    "The AI model that plans the search sent back something I could not use, so I have not run your "
    "question. Please ask again in a minute. If it happens again, try rewording it."
)

#: A second model was tried (the call moved to the next provider) and failed too.
MODELS_UNAVAILABLE_TRIED_TWO_REPLY = (
    "The AI models we use were unavailable (we tried a second one as well), so I could not finish your "
    "question. Please ask again in a few minutes."
)

#: No second model was tried: the agent has no fallback chain.
MODELS_UNAVAILABLE_REPLY = (
    "The AI models we use were unavailable, so I could not finish your question. "
    "Please ask again in a few minutes."
)


#: How a follow-up's partial answer ends when the models stopped answering after it had already run a query or a
#: computation (operator-approved, 2026-09-28, D9). The step-limit ending stays for a loop that ran out of turns.
FOLLOWUP_MODEL_OUTAGE_PARTIAL = (
    "The AI model stopped answering before I could finish, so treat this as partial: "
    "ask it again in a few minutes."
)


#: ``query_error`` data ``reason`` for a turn that ended because AWS refused the Bedrock key itself (revoked,
#: expired or malformed). Asking again cannot help until the key is replaced, so it is not the "unavailable"
#: text. Operator-approved wording, 2026-11-30. The Container-CC route uses the same text and reason.
KEY_REFUSED_REASON = "model_key_refused"
KEY_REFUSED_REPLY = (
    "Nessie's main AI model is unavailable right now because of a setup problem on our side, so I could not "
    "finish. We have been alerted; please try again later."
)

#: The tag ``llm_clients`` puts at the front of a model error when Bedrock refused the KEY (by code and HTTP
#: status, whatever AWS's words), so a later reply can tell a refused key from a refused model.
KEY_REFUSED_MARKER = "Bedrock key refused"

#: What a refused Bedrock credential says: the tag above, AWS's own texts and codes. Claude Code's "AWS authentication
#: failed" line is not enough: it wraps every 403, the relay's "path not permitted" for a model id it does not
#: serve included, and that one is a model-map fault, not a key.
_KEY_REFUSED_TEXT = re.compile(
    re.escape(KEY_REFUSED_MARKER) + r"|Authentication failed: Please make sure your API Key is valid"
    r"|Invalid API Key format"
    r"|\b(?:UnrecognizedClientException|ExpiredTokenException|InvalidSignatureException|InvalidClientTokenId"
    r"|IncompleteSignatureException|MissingAuthenticationTokenException)\b"
    r"|security token included in the request is (?:invalid|expired)",
    re.IGNORECASE,
)


def is_key_refused(text: str | None) -> bool:
    """True when a provider error says AWS refused the Bedrock credential itself."""
    return bool(text) and bool(_KEY_REFUSED_TEXT.search(text))


#: ``query_error`` data ``reason`` for a turn whose model input was over the provider's limit.
INPUT_TOO_LONG_REASON = "input_too_long"

#: A model was handed more than its input limit (prod 10-14: a GEO package over 1,641 mice sent all their metadata
#: to the report writer, and Bedrock answered "Input is too long for requested model").
INPUT_TOO_LONG_REPLY = (
    "This request was too large for me to finish in one go. Please narrow it, for example to one study or "
    "project, and ask again."
)

#: Provider messages for an over-limit input (Bedrock, Anthropic, Gemini).
_TOO_LONG_MARKERS = ("input is too long", "prompt is too long", "exceeds the maximum number of tokens",
                     "maximum context length")


def model_unavailable_reply(fatal: BaseException) -> str | None:
    """The reply for a fatal model failure that was unavailability, or None when it was not."""
    if not getattr(fatal, "unavailable", False):
        return None
    if getattr(fatal, "model_fallback", None):
        return MODELS_UNAVAILABLE_TRIED_TWO_REPLY
    return MODELS_UNAVAILABLE_REPLY


def fatal_query_error(fatal: BaseException, *, agent: str | None) -> tuple[str | None, dict]:
    """The ``query_error`` data for a fatal model failure, and the reply that replaces the raw message.

    Unavailability: ``(plain text, {"error": plain text, "reason": "model_unavailable",
    "detail": raw message, "agent", "fatal": True, "model_fallback": [...]})``. Anything
    else: ``(None, {"error": raw message, "agent", "fatal": True})``, the event as it was.
    """
    message = str(fatal)
    if any(marker in message.lower() for marker in _TOO_LONG_MARKERS):
        return INPUT_TOO_LONG_REPLY, {"error": INPUT_TOO_LONG_REPLY, "reason": INPUT_TOO_LONG_REASON,
                                      "detail": message, "agent": agent, "fatal": True}
    reply = model_unavailable_reply(fatal)
    if reply is not None and is_key_refused(message):
        return KEY_REFUSED_REPLY, {
            "error": KEY_REFUSED_REPLY,
            "reason": KEY_REFUSED_REASON,
            "detail": message,
            "agent": agent,
            "fatal": True,
            "model_fallback": list(getattr(fatal, "model_fallback", None) or []),
        }
    if reply is None:
        return None, {"error": message, "agent": agent, "fatal": True}
    return reply, {
        "error": reply,
        "reason": MODEL_UNAVAILABLE_REASON,
        "detail": message,
        "agent": agent,
        "fatal": True,
        "model_fallback": list(getattr(fatal, "model_fallback", None) or []),
    }
