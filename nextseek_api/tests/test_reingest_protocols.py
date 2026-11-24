"""upload-reingest's protocol-SOP host seam: reuse an identical SOP, refuse a different
document under the title, else create it as the caller and upload its file."""
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from NessieAI.ns.reingest.upload import SopCreateRefused
from nextseek_api.services import reingest_protocols

REQ = SimpleNamespace(user=SimpleNamespace(pk=7))
LOOK = "nextseek_api.services.reingest_lookups.sops_by_titles_strict"
TITLE = "P.XYZ-250314-V1_nf-core-rnaseq-3.22.2.docx"
DATA = b"PK-the-docx"
SHA1 = hashlib.sha1(DATA).hexdigest()


@pytest.fixture
def doc(tmp_path):
    path = tmp_path / "reingest_protocol_sop.docx"
    path.write_bytes(DATA)
    return str(path)


@pytest.fixture(autouse=True)
def _no_graph():
    with patch.object(reingest_protocols, "_sync"):
        yield


def _call(doc):
    return reingest_protocols.create_protocol_sop(REQ, title=TITLE, path=doc, sha1=SHA1, project_id=14)


def _created(sop_id=88, blobs=None):
    body = {"data": {"id": str(sop_id), "type": "sops", "attributes": {
        "title": TITLE, "content_blobs": blobs if blobs is not None else
        [{"original_filename": TITLE, "link": f"http://seek/sops/{sop_id}/content_blobs/5"}]}}}
    return json.dumps(body).encode(), 201, {}, None


def test_an_identical_sop_is_reused_and_nothing_is_created(doc):
    with patch(LOOK, return_value={TITLE: [(42, SHA1)]}), \
         patch.object(reingest_protocols, "_client") as client:
        assert _call(doc) == 42
    client.assert_not_called()


@pytest.mark.parametrize("holders", [[(42, "0" * 40)], [(42, None)], [(42, SHA1), (43, SHA1)]])
def test_a_different_document_under_the_title_is_refused(doc, holders):
    with patch(LOOK, return_value={TITLE: holders}), \
         patch.object(reingest_protocols, "_client") as client, \
         pytest.raises(SopCreateRefused, match="different document"):
        _call(doc)
    client.assert_not_called()


def test_a_new_sop_is_created_in_the_project_as_the_caller_and_gets_its_file(doc):
    seek = MagicMock()
    seek.create_sop.return_value = _created()
    seek.upload_content_blob.return_value = (200, {}, None)
    with patch(LOOK, return_value={}), patch.object(reingest_protocols, "_client", return_value=seek):
        assert _call(doc) == 88
    request, payload = seek.create_sop.call_args.args
    assert request is REQ
    data = payload["data"]
    assert data["attributes"]["title"] == TITLE
    assert data["relationships"]["projects"]["data"] == [{"type": "projects", "id": "14"}]
    assert data["attributes"]["policy"]["access"] == "no_access"
    assert data["attributes"]["content_blobs"][0]["original_filename"] == TITLE
    kwargs = seek.upload_content_blob.call_args.kwargs
    assert kwargs["path"] == "/sops/88/content_blobs/5" and kwargs["file_data"] == DATA


def test_a_refused_create_is_refused(doc):
    seek = MagicMock()
    seek.create_sop.return_value = (b"{}", 403, {}, None)
    with patch(LOOK, return_value={}), patch.object(reingest_protocols, "_client", return_value=seek), \
         pytest.raises(SopCreateRefused, match="status 403"):
        _call(doc)


@pytest.mark.parametrize("answer", ["raise", "5xx", "no id"])
def test_an_unconfirmed_create_adopts_the_one_sop_that_landed(doc, answer):
    seek = MagicMock()
    if answer == "raise":
        seek.create_sop.side_effect = TimeoutError()
    else:
        seek.create_sop.return_value = ((b"{}", 504, {}, None) if answer == "5xx"
                                        else (b'{"data": {}}', 201, {}, None))
    with patch(LOOK, side_effect=[{}, {TITLE: [(91, None)]}]), \
         patch.object(reingest_protocols, "_client", return_value=seek):
        assert _call(doc) == 91


def test_an_unconfirmed_create_with_nothing_found_says_it_is_safe_to_retry(doc):
    seek = MagicMock()
    seek.create_sop.side_effect = TimeoutError()
    with patch(LOOK, side_effect=[{}, {}]), patch.object(reingest_protocols, "_client", return_value=seek), \
         pytest.raises(SopCreateRefused, match="safe to try again"):
        _call(doc)


def test_a_sop_that_did_not_take_its_file_is_refused(doc):
    seek = MagicMock()
    seek.create_sop.return_value = _created()
    seek.upload_content_blob.return_value = (500, {}, None)
    with patch(LOOK, return_value={}), patch.object(reingest_protocols, "_client", return_value=seek), \
         pytest.raises(SopCreateRefused, match="did not take its file"):
        _call(doc)


def test_an_unreadable_catalog_refuses_rather_than_creating(doc):
    with patch(LOOK, side_effect=RuntimeError("down")), \
         patch.object(reingest_protocols, "_client") as client, pytest.raises(RuntimeError):
        _call(doc)
    client.assert_not_called()


def test_the_upload_reingest_session_carries_the_sop_seam_bound_to_the_request():
    from nextseek_api.services.assistant import AssistantViewSet

    session = AssistantViewSet()._granular_op_session(REQ, None, "upload-reingest")
    with patch.object(reingest_protocols, "create_protocol_sop", return_value=5) as create:
        assert session.create_protocol_sop(title="t", path="p", sha1="s", project_id=1) == 5
    create.assert_called_once_with(REQ, title="t", path="p", sha1="s", project_id=1)
