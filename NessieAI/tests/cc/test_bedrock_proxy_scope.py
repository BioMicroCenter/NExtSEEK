"""The Bedrock proxy forwards only the model calls a Container-CC turn makes.

* A model id no turn of the current map names is refused with a 403 before anything is sent upstream.
* Claude Code's start-up inference-profile lookup is answered by the proxy itself with the 404 Bedrock's runtime
  host gives it, so the lookup never leaves the proxy.

Runs in the same host lane as ``test_bedrock_proxy_failover.py`` (FastAPI, httpx MockTransport, no network):
``uv run --no-project --with pytest --with fastapi --with httpx python -m pytest --noconftest -o addopts=""
NessieAI/tests/cc/test_bedrock_proxy_scope.py``.
"""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from NessieAI.tests.cc.test_bedrock_proxy_failover import _resp, _upstream, proxy  # noqa: E402,F401

BODY = {"anthropic_version": "bedrock-2023-05-31", "max_tokens": 16,
        "messages": [{"role": "user", "content": "hi"}]}


def _counting(proxy):
    sent = []

    def handler(request):
        sent.append(request.url.path)
        return _resp(200, {"ok": True})
    return _upstream(proxy, handler), sent


@pytest.mark.parametrize("model", ["us.anthropic.claude-opus-5-5", "us.anthropic.claude-opus-4-7"])
@pytest.mark.parametrize("verb", ["invoke", "invoke-with-response-stream"])
def test_a_model_no_turn_names_is_refused_before_upstream(proxy, model, verb):
    client, sent = _counting(proxy)
    r = client.post(f"/model/{model}/{verb}", json=BODY)
    assert r.status_code == 403
    assert sent == []


@pytest.mark.parametrize("path", ["/inference-profiles", "/inference-profiles?type=SYSTEM_DEFINED"])
def test_the_profile_lookup_is_answered_here_and_never_sent_upstream(proxy, path):
    client, sent = _counting(proxy)
    r = client.get(path)
    assert r.status_code == 404
    assert sent == []


@pytest.mark.parametrize("model", ["global.anthropic.claude-sonnet-5-5", "us.anthropic.claude-opus-4-8"])
def test_a_turns_own_streamed_call_is_still_forwarded(proxy, model):
    client, sent = _counting(proxy)
    r = client.post(f"/model/{model}/invoke-with-response-stream", json=BODY)
    assert r.status_code == 200
    assert sent == [f"/model/{model}/invoke-with-response-stream"]
