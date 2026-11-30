"""The chat page lets the browser load images from this site only (hardening item 3, 2026-11-30).

A reply rendered on this page could carry an outside image whose address holds data; the front end
already shows such images as links, and this header makes the browser refuse them even if a renderer
slips. Images only: the page's outside fonts, CSS and scripts are untouched.
"""
from unittest.mock import MagicMock, patch

from django.http import HttpResponse
from django.test import RequestFactory


def test_the_chat_page_sends_an_images_only_policy():
    from seek.views.search import smartSearch

    req = RequestFactory().get("/seek/assistant/")
    req.user = MagicMock(is_authenticated=True)
    with patch("seek.views.search.render", return_value=HttpResponse("ok")):
        resp = smartSearch(req)
    policy = resp["Content-Security-Policy"]
    assert policy == "img-src 'self' data: blob:"
