"""
DRF ViewSet for the NExtSEEK Assistant (chat) endpoints.

Provides 9 actions:
  GET  /assistant/me/
  POST /assistant/sessions/
  GET  /assistant/sessions/{session_id}/
  POST /assistant/query/                         (SSE streaming)
  POST /assistant/query/async/                   (async, returns task_id)
  GET  /assistant/tasks/{task_id}/progress/      (polling for progress)
  GET  /assistant/sessions/{sid}/bundles/{bid}/
  GET  /assistant/sessions/{sid}/download/       (the whole chat as one zip)
  GET  /assistant/test-cases/
"""

from __future__ import annotations

import copy
import json
import logging
import os
import queue
import re
import threading  # noqa: F401  (tests patch threading.Thread through this module)
import time
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import orjson
from dmac.session_login import seek_password
from django.http import StreamingHttpResponse, HttpResponse
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated, BasePermission
from rest_framework.response import Response
from drf_spectacular.utils import extend_schema, OpenApiExample
from pydantic import ValidationError

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.handlers.asgi import ASGIRequest
from django.db.models import Q

ASSISTANT_PARTICIPATING_PROJECTS = settings.ASSISTANT_PARTICIPATING_PROJECTS
TEST_CASES = settings.TEST_CASES
#: The 403 a caller who is neither a superuser nor a turn pass gets for mode "plan" (SEC-002).
PLAN_MODE_FORBIDDEN = 'Mode "plan" is for superusers; send mode "standard".'

from nextseek_api.assistant.descriptions import (
    ASSISTANT_BUNDLE_DOWNLOAD_DESC,
    ASSISTANT_ME_DESC,
    ASSISTANT_QUERY_ASYNC_DESC,
    ASSISTANT_QUERY_DESC,
    ASSISTANT_SESSION_CREATE_DESC,
    ASSISTANT_SESSION_DELETE_DESC,
    ASSISTANT_SESSION_DETAIL_DESC,
    ASSISTANT_SESSION_DOWNLOAD_DESC,
    ASSISTANT_SESSION_PATCH_DESC,
    ASSISTANT_SESSIONS_LIST_DESC,
    ASSISTANT_SESSIONS_SEARCH_DESC,
    ASSISTANT_TASK_PROGRESS_DESC,
    ASSISTANT_TEST_CASES_DESC,
)
from nextseek_api.assistant.models_api import (
    AssistantUserResponse,
    AsyncQueryResponse,
    BundleDownloadParams,
    QueryRequest,
    SessionCreateResponse,
    SessionDetailResponse,
    SessionListItem,
    SessionListResponse,
    SessionPatchRequest,
    SessionSearchResponse,
    TaskProgressResponse,
    TestCaseItem,
    TestCaseListResponse,
)
from nextseek_api.assistant.models_api import (
    ApiReadRequest,
    ApiReadResponse,
    ApiWriteRequest,
    ApiWriteResponse,
    AggregateOpRequest,
    AggregateOpResponse,
    EntityOpRequest,
    EntityOpResponse,
    GraphOpRequest,
    GraphSchemaOpRequest,
    GraphSchemaOpResponse,
    GraphOpResponse,
    OpErrorResponse,
    ParseOpRequest,
    ParseOpResponse,
    ReportOpRequest,
    ReportOpResponse,
    RunChecksumRequest,
    UploadReingestRequest,
    RunHarvestRequest,
    RunLsRequest,
    BuildUploadXlsxRequest,
    SubmissionRequest,
    SubmissionResponse,
)
from NessieAI.ns.granular import OpBusyError, OpValidationError, run_op
from NessieAI.ns.turn_memory import release_op_slot, take_op_slot
from NessieAI.ns.op_limits import (DEADLINE_HEADER_META, MIN_USABLE_S, MODEL_OPS, NO_MODEL_FLOOR_S, SIDECAR_ROAD_CAP_S,
                                   nested_deadline, op_limit_s, turn_deadline_epoch)
from NessieAI.cc.ops_road import SIDECAR, ops_road
from NessieAI.ns.write_gate import WriteBlockedError, build_gate, load_allowlist
from rest_framework.exceptions import APIException
from nextseek_api.assistant.op_errors import HTTP_STATUS, error_body, failure_reason, op_error, validation_fields
from nextseek_api.permissions import is_turn_pass, may_read_any, plan_mode_refused, require_session_owner
from nextseek_api.assistant.models_db import ChatSession, QueryTask
from NessieAI.ns.bundle_download import bundle_metadata
# Moved to NessieAI/ns/ (NessieAI Phase B): the NS turn in turn.py, the on-disk
# artifact helpers in artifacts.py. The endpoints below call them; the pipeline
# bodies of query and query_async run in turn.py on the threads started here.
from NessieAI.ns.turn import (
    _granular_args,
    apply_prod_credentials,
    _select_chat_config,
    make_sse_send_event,
    run_async_pipeline,
    run_sse_pipeline,
)
from NessieAI.ns.artifacts import (
    _discard_empty_dir,
    _granular_outputs_dir,
    _resolve_saved_path,
    _safe_artifact_path,
)
from nextseek_api.assistant import session_export, session_search
from rest_framework.authentication import (
    BasicAuthentication,
    TokenAuthentication,
)
from nextseek_api.assistant.turn_pass_auth import TurnPassAuthentication

# Re-exported: these two moved to nextseek_api/authentication.py (NessieAI Phase B, B1).
# Other nextseek_api modules still import them from here, so keep both names importable.
from nextseek_api.authentication import (  # noqa: F401
    CsrfExemptSessionAuthentication,  # deprecated alias, one release
    SeekSessionAuthentication,
    _error_response,
)

from nextseek_api.helpers import resolve_seek_auth, SeekAPIClient
from nextseek_api.throttles import TURN_THROTTLES
from nextseek_api.graph_search.scope import caller_block, current_project_ids, plain_scope

# No module-scope chat_nextseek import: the orchestrator entry points are called from
# NessieAI/ns/turn.py, so patch them there. Importing them here again would let a
# stale patch of nextseek_api.services.assistant.run_query no-op silently.
if TYPE_CHECKING:
    from chat_nextseek.config import ChatConfig
from nextseek_api.assistant.session_adapter import DictSessionAdapter
from nextseek_api.assistant.pipeline_adapter import make_db_event_callback
from nextseek_api.assistant.turn_drain import draining, draining_response, start_turn_thread

logger = logging.getLogger(__name__)

class SeekNotAnswering(APIException):
    """SEEK could not be read for the project check: a retryable outage (503, TRANSPORT_ERROR), never a refusal."""
    status_code = HTTP_STATUS["TRANSPORT_ERROR"]

    def __init__(self):
        super().__init__()
        self.detail = error_body("TRANSPORT_ERROR")


class UserInParticipatingProject(BasePermission):
    message = "User needs to be in a participating project to use assistant"
    # SEEK project membership changes rarely; cache the positive result briefly so
    # the assistant does not re-fetch the ~16 KB /people/current on every request
    # (the batch-upload flow alone makes dozens of assistant calls per turn).
    _CACHE_TTL_SECONDS = 60
    # A member who has left every pilot project keeps reading their own past chats (these GETs answer the owner or
    # a superuser only); everything else stays gated.
    _OWN_CHAT_READS = frozenset({"list_sessions", "search_sessions", "get_session", "download_bundle",
                                 "download_artifact", "download_session", "task_progress"})

    def has_permission(self, request, view):
        user = getattr(request, "user", None)
        cache_key = None
        if user is not None and getattr(user, "is_authenticated", False):
            cache_key = f"assistant_participating:{user.pk}"
            if cache.get(cache_key):
                return True
        # Told apart on purpose: SEEK that did not answer (no reply, a 5xx) is an outage and answers a retryable code.
        # SEEK that ANSWERED without the project, or with a 200 that is not a person record (its HTML page for a
        # wrong password), is a refusal (403). Neither ever allows.
        try:
            reply = SeekAPIClient().get_current_person(request)
            # (content, status, headers, response); only the content is guaranteed by older callers.
            content, status_code = reply[0], (reply[1] if len(reply) > 1 else 200)
        except Exception:
            logger.warning("participating-project check: SEEK did not answer", exc_info=True)
            raise SeekNotAnswering() from None
        if status_code is not None and status_code >= 500:
            logger.warning("participating-project check: SEEK answered HTTP %s", status_code)
            raise SeekNotAnswering()
        if status_code != 200:
            return False
        try:
            person = orjson.loads(content)['data']
            project_ids = set(map(lambda project: project['id'], person['relationships']['projects']['data']))
        except Exception:
            logger.warning("participating-project check: SEEK sent an unreadable person record", exc_info=True)
            return False
        ever = project_ids & ASSISTANT_PARTICIPATING_PROJECTS  # SEEK REST keeps the projects a person has left
        if getattr(user, "is_superuser", False) is not True:
            try:
                project_ids &= {str(p) for p in current_project_ids(int(person['id']))}
            except Exception:
                logger.warning("participating-project check: the projects the person still holds could not be read",
                               exc_info=True)
                return False
        allowed = project_ids & ASSISTANT_PARTICIPATING_PROJECTS != set()
        if not allowed:
            # Not cached: the cache below means "may do everything".
            return bool(ever) and getattr(request, "method", None) in ("GET", "HEAD") \
                and getattr(view, "action", None) in self._OWN_CHAT_READS
        # Cache only positive results: a transient SEEK failure must re-check, and a
        # newly-added member should not be blocked for the TTL.
        if allowed and cache_key is not None:
            cache.set(cache_key, True, self._CACHE_TTL_SECONDS)
        return allowed

    def has_object_permission(self, request, view, obj):
        return self.has_permission(request, view)

def _most_recent_session(user) -> "ChatSession | None":
    """The user's most recently updated ChatSession, or None.

    Two-step lookup: only ``session_id`` enters the ORDER BY query, so the
    multi-MB JSON columns (``results_history`` / ``last_debug``) never land in
    the MySQL sort buffer. A plain ``.order_by("-updated_at").first()`` selects
    every column and raises "Out of sort memory, consider increasing
    server sort buffer size" (errno 1038) once ``results_history`` outgrows
    ``sort_buffer_size``. Same rationale as ``list_sessions`` below.

    Deliberately NOT ``.defer("results_history")``: every caller hands the
    returned object to ``DictSessionAdapter``, which reads ``results_history``
    in ``__init__``, so a deferred field would just trigger a second query.
    The second ``get()`` here fetches the full row by primary key with no
    filesort at all.

    Two queries with no transaction around them is a TOCTOU window: a
    concurrent delete landing between them makes ``get()`` raise
    ``DoesNotExist``. The pre-split implementation was a single ``.first()``
    that returned ``None``, and every caller treats ``None`` as "make a fresh
    session", so the miss is swallowed here to keep that contract rather than
    turning a lost race into a 500 on the hot Container-CC path.
    """
    session_id = (
        ChatSession.objects.filter(user=user)
        .order_by("-updated_at")
        .values_list("session_id", flat=True)
        .first()
    )
    if session_id is None:
        return None
    try:
        return ChatSession.objects.get(session_id=session_id)
    except ChatSession.DoesNotExist:
        return None


#: Child NS turns (nextseek-query, -plan, -pipeline) one Container-CC turn may start in all. Real turns use 1 to 3.
CHILD_TURNS_PER_CC_TURN = 4


def _chat_config_for(request, req):
    """The ChatConfig for this request: the default one under a turn pass, else ``_select_chat_config``'s choice.

    A pass never reaches the prod ChatConfig. TurnPassAuthentication already refuses a body that sets ``use_prod``;
    this is the second lock, so no future request model can open it by accident.
    """
    if is_turn_pass(request):
        return settings.NEXTSEEK_CHAT_CONFIG
    return _select_chat_config(request, req)


def _request_login(request) -> tuple[str | None, str | None]:
    """The (username, password) this request acts as downstream.

    A Basic header first, then the Django session; under a turn pass, only the login the turn holds
    (``resolve_seek_auth``), so a pass never picks up a session's login.
    """
    basic_tuple, _ = resolve_seek_auth(request, ["BASIC", "SESSION"])
    if basic_tuple and basic_tuple[0] and basic_tuple[1]:
        return basic_tuple[0], basic_tuple[1]
    if is_turn_pass(request):
        return None, None
    username = request.session.get("username")
    return username, seek_password(request.session, username)


# ----------------------------------------------------------------------
# Granular ops (native) — shared helpers
# ----------------------------------------------------------------------

_GRANULAR_REQUEST_MODELS = {
    "aggregate": AggregateOpRequest,
    "entity": EntityOpRequest,
    "parse": ParseOpRequest,
    "graph": GraphOpRequest,
    "graph-schema": GraphSchemaOpRequest,
    "api-read": ApiReadRequest,
    "api-write": ApiWriteRequest,
    "report": ReportOpRequest,
    "generate-submission": SubmissionRequest,
    "run-ls": RunLsRequest,
    "build-upload-xlsx": BuildUploadXlsxRequest,
    "run-harvest": RunHarvestRequest,
    "run-checksum": RunChecksumRequest,
    "upload-reingest": UploadReingestRequest,
}


def _with_caller(chat_config, user):
    """A per-request copy of ``chat_config`` carrying the CALLER block (``scope.caller_block``) for the system agent."""
    cfg = copy.copy(chat_config)
    cfg.CALLER = caller_block(user)
    return cfg


def _granular_chat_config(request, req) -> ChatConfig:
    """Per-request ChatConfig copy carrying the caller's resolved credentials and graph scope.

    Mirrors the credential handling in ``query``/``query_async`` and
    ``run_query``'s ``copy.copy(config)`` so outbound NExtSEEK calls run as the
    requesting user and the shared singleton is never mutated. The copy also
    carries the caller's project scope (``plain_scope``), which the Neo4j tool and
    the graph catalog read; an unresolved or malformed scope is stored as ``None``,
    which refuses every graph query.
    """
    chat_config = _chat_config_for(request, req)
    api_user, api_pass = apply_prod_credentials(is_turn_pass(request), chat_config, *_request_login(request))
    cfg = copy.copy(chat_config)
    if is_turn_pass(request):
        # A pass acts only as its own turn's user, never as the shared config's login.
        cfg.API_USER, cfg.API_PASS = api_user or "", api_pass or ""
    else:
        if api_user:
            cfg.API_USER = api_user
        if api_pass:
            cfg.API_PASS = api_pass
    from chat_nextseek.graph_scope import GraphScope, with_scope

    plain = plain_scope(request.user)
    try:
        scope = GraphScope.from_plain(plain) if plain else None
    except ValueError as exc:
        logger.warning("granular op: malformed graph scope, graph queries are refused: %s", exc)
        scope = None
    return with_scope(cfg, scope)


# Content-type by file extension for report artifacts served from disk.
_ARTIFACT_CONTENT_TYPES = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".json": "application/json",
    ".tsv": "text/tab-separated-values",
    ".sdrf": "text/tab-separated-values",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".px": "text/plain",
    ".html": "text/html",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".xml": "application/xml",
}


def artifact_download_entries(saved_files, base: str) -> list[dict]:
    """The ``download.artifacts`` list for an op's saved files.

    Each entry is ``{key, url, filename}``. The key is the URL segment, word
    characters only, so it cannot carry the extension (``reingest_A.ALN.xlsx``
    is keyed ``reingest_A_ALN``); ``filename`` is the file's real basename, which
    the sidecar stages it under so it still opens as what it is. A key holding
    several paths is served as its first one, so that one names it.
    """
    entries = []
    for key, value in (saved_files or {}).items():
        first = value[0] if isinstance(value, (list, tuple)) and value else value
        entry = {"key": key, "url": f"{base}/{key}/"}
        if isinstance(first, str) and first:
            entry["filename"] = os.path.basename(first)
        entries.append(entry)
    return entries


#: The ops that answer on a throwaway parser session. Under a turn pass they take no session id: the chat's history
#: would reach the parser and change answers.
_THROWAWAY_SESSION_OPS = frozenset({"entity", "parse", "graph", "aggregate"})
#: The ops whose outputs are files, registered as a bundle in the asking chat and downloaded by the tool.
_ARTIFACT_OPS = frozenset({"report", "generate-submission", "build-upload-xlsx"})


def _refuse_for_pass(op: str, req, turn) -> Response | None:
    """A turn-pass request's body rules, checked here as well as in plan 02's allow table: a throwaway-session op
    names no session, and an artifact op names only the turn's own chat. None when the request may go on."""
    if turn is None:
        return None
    session_id = getattr(req, "session_id", None)
    if op in _THROWAWAY_SESSION_OPS and session_id is not None:
        return op_error("VALIDATION", fields=[{"field": "session_id", "type": "not_accepted_with_turn_pass"}],
                        status=HTTP_STATUS["VALIDATION"])
    if op in _ARTIFACT_OPS and session_id is not None and str(session_id) != str(turn.chat_id):
        return op_error("PASS_NOT_ALLOWED", status=HTTP_STATUS["PASS_NOT_ALLOWED"])
    return None


def _launched_runs(state) -> list:
    """The ``remote_dir`` of each Luria run a chat's pipeline wizard records as launched (``tool_submit_to_luria``).

    Only the wizard writes ``extra_state["pipeline_agent"]``; nothing a user types lands there.
    """
    wizard = state.get("pipeline_agent") if isinstance(state, dict) else None
    artifacts = wizard.get("artifacts") if isinstance(wizard, dict) else None
    runs = artifacts.get("luria_runs") if isinstance(artifacts, dict) else None
    return [os.path.normpath(str(r["remote_dir"])) for r in (runs if isinstance(runs, list) else [])
            if isinstance(r, dict) and r.get("remote_dir")]


def _refuse_run_ls(request, req, chat_config) -> Response | None:
    """run-ls, run-harvest and run-checksum take one run the caller launched (any run for a superuser off a turn pass), never the runs root.

    A run is the caller's when one of the caller's own chats records it as launched (``_launched_runs``); its
    folders are the caller's too. None when the op may go on; without a configured Luria the op answers itself,
    and so does a path outside the runs root.
    """
    working = str((getattr(chat_config, "LURIA_ENV", None) or {}).get("working_path") or "").rstrip("/")
    if not working:
        return None
    runs_root = working + "/runs"
    if not getattr(req, "run_dir", None):
        return None  # run-harvest with no folder: the op picks the caller's own waiting run
    run_dir = os.path.normpath(str(req.run_dir))
    if run_dir == runs_root:
        return op_error("VALIDATION", fields=[{"field": "run_dir", "type": "the_runs_root"}],
                        status=HTTP_STATUS["VALIDATION"])
    if not run_dir.startswith(runs_root + "/") or may_read_any(request):
        return None
    run = runs_root + "/" + run_dir[len(runs_root) + 1:].split("/", 1)[0]
    # A run list too big for the row sits in a spill file and the row holds only its link (assistant/spill.py), so
    # the rows that hold a link are read through the field too.
    states = (ChatSession.objects.filter(user=request.user)
              .filter(Q(extra_state__icontains=run) | Q(extra_state__icontains="$spill"))
              .values_list("extra_state", flat=True))
    if any(run in _launched_runs(state) for state in states):
        return None
    # A later wizard in the chat wipes that list; the launch record still names who launched the run.
    from nextseek_api.assistant.models_db import PipelineRun

    if PipelineRun.objects.filter(run_dir=run, launched_by=request.user).exists():
        return None
    return op_error("VALIDATION", fields=[{"field": "run_dir", "type": "not_your_run"}],
                    status=HTTP_STATUS["VALIDATION"])


def _bundle_opener(request):
    """run-harvest --bundle's one way in: open a file, by name, in the caller's own chat input
    folder (where the chat's upload button saves files, ``cc-assistant/upload/``), and nothing
    else. The name must be a single file name; the file is opened without following a link and
    must be a regular file. Resolved only when called, so a harvest without a bundle never
    looks the caller's project up."""
    def open_bundle(name: str):
        import stat

        from NessieAI.cc.cc_config import CCPaths
        from NessieAI.cc.cc_provision import build_user_dirs, resolve_user_project
        from NessieAI.cc.cc_upload_validate import validate_upload_filename

        safe = validate_upload_filename(name)  # ValueError for a path, "..", an empty name
        api_user, api_pass = _request_login(request)
        project = resolve_user_project(api_user, api_pass)
        dirs = build_user_dirs(CCPaths.from_env(), project.dirname, request.user.username)
        fd = os.open(os.path.join(dirs.input_mnt, safe), os.O_RDONLY | os.O_NOFOLLOW)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise IsADirectoryError(safe)
        return os.fdopen(fd, "rb")
    return open_bundle


def _artifact_content_type(path) -> str:
    ext = os.path.splitext(str(path))[1].lower()
    return _ARTIFACT_CONTENT_TYPES.get(ext, "application/octet-stream")


@extend_schema(tags=["Nessie"])
class AssistantViewSet(viewsets.ViewSet):
    """ViewSet for the NExtSEEK Assistant (multi-agent chat)."""

    # The turn pass first (spec piece 1); CCAssistantViewSet deliberately does not list it, so a pass can never
    # start a Container-CC turn.
    authentication_classes = [TurnPassAuthentication, TokenAuthentication, SeekSessionAuthentication,
                              BasicAuthentication]
    permission_classes = [IsAuthenticated, UserInParticipatingProject]

    # ------------------------------------------------------------------
    # Helpers for the sessions list/detail
    # ------------------------------------------------------------------

    @staticmethod
    def _project_session_list_row(cs: ChatSession) -> dict:
        """Project a ChatSession into the SessionListItem shape.

        Reads `results_history` once to compute `query_count` and `preview`.
        Falls back to "New chat" when `title` is null.
        """
        history = cs.results_history or []
        first_user_query = ""
        for bundle in history:
            uq = (bundle or {}).get("user_query")
            if uq:
                first_user_query = uq
                break
        preview = " ".join(first_user_query.split())[:80]
        return SessionListItem(
            session_id=cs.session_id,
            title=cs.title or "New chat",
            created_at=cs.created_at,
            updated_at=cs.updated_at,
            query_count=len(history),
            preview=preview,
        ).model_dump(mode="json")

    def _check_auth(self, request):
        """Check authentication via BASIC, SESSION, or TOKEN."""
        basic_tuple, extra_headers = resolve_seek_auth(request, ["BASIC", "SESSION", "TOKEN"])
        if not basic_tuple and not extra_headers and not request.user.is_authenticated:
            return False, _error_response(
                "Authentication required",
                "Provide Basic, Session, or Token credentials.",
                status.HTTP_401_UNAUTHORIZED,
            )
        return True, None

    # ------------------------------------------------------------------
    # 1. GET /assistant/me/
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: Current User",
        description=ASSISTANT_ME_DESC,
        responses={200: AssistantUserResponse},
    )
    @action(detail=False, methods=["get"], url_path="me")
    def me(self, request):
        authed, err = self._check_auth(request)
        if not authed:
            return err
        return Response(
            AssistantUserResponse(
                username=request.user.username,
                # is_superuser ALONE — see _select_chat_config. This flag drives the
                # "Admin" badge and the Debug panel in chat_frontend (useAuth.ts).
                is_admin=bool(request.user.is_superuser),
            ).model_dump(),
            status=status.HTTP_200_OK,
        )

    # ------------------------------------------------------------------
    # 1b. GET /assistant/sessions/
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: List Sessions",
        description=ASSISTANT_SESSIONS_LIST_DESC,
        responses={200: SessionListResponse},
    )
    @action(detail=False, methods=["get"], url_path="sessions")
    def list_sessions(self, request):
        authed, err = self._check_auth(request)
        if not authed:
            return err

        # Two-step lookup: only the PK enters the ORDER BY query so the
        # JSON columns (results_history / last_debug) never land in the
        # MySQL sort buffer (regression: error 1038 once results_history
        # grew beyond sort_buffer_size).
        ids = list(
            ChatSession.objects.filter(user=request.user)
            .order_by("-updated_at")
            .values_list("session_id", flat=True)[:50]
        )
        rows = []
        for sid in ids:
            cs = ChatSession.objects.get(session_id=sid)
            rows.append(self._project_session_list_row(cs))
        return Response(
            {"total": len(rows), "sessions": rows},
            status=status.HTTP_200_OK,
        )

    # ------------------------------------------------------------------
    # 2. POST /assistant/sessions/
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: Create Session",
        description=ASSISTANT_SESSION_CREATE_DESC,
        responses={201: SessionCreateResponse},
    )
    @list_sessions.mapping.post
    def create_session(self, request):
        authed, err = self._check_auth(request)
        if not authed:
            return err
        session = ChatSession.objects.create(user=request.user)
        return Response(
            SessionCreateResponse(
                session_id=session.session_id,
                created_at=session.created_at,
            ).model_dump(mode="json"),
            status=status.HTTP_201_CREATED,
        )

    # ------------------------------------------------------------------
    # 2b. GET /assistant/sessions/search/
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: Search Sessions",
        description=ASSISTANT_SESSIONS_SEARCH_DESC,
        responses={200: SessionSearchResponse},
        examples=[OpenApiExample(name="Search my chats", response_only=True, value={
            "query": "ndma liver", "terms": ["ndma", "liver"], "sources": ["chats", "records"], "total": 1,
            "results": [{"source": "chat", "session_id": "abc12345-def6-7890-abcd-ef1234567890",
                         "title": "NDMA mice", "updated_at": "2026-10-21T14:02:11Z", "owner": None, "turn_id": 3,
                         "matched_in": "question", "snippet": "find mice treated with NDMA in the liver",
                         "match_count": 2}],
            "facets": {"record_type": {"MUS": 1}, "project": {"MetNet": 1}, "where": {"result": 1}}})],
    )
    @action(detail=False, methods=["get"], url_path="sessions/search")
    def search_sessions(self, request):
        authed, err = self._check_auth(request)
        if not authed:
            return err

        params = request.query_params
        def invalid(detail):
            return _error_response("Validation error", detail, status.HTTP_422_UNPROCESSABLE_ENTITY)

        record_type = params.get("record_type") or None
        project = params.get("project") or None
        where = params.get("where") or None
        facets_only = params.get("facets_only") in ("1", "true")
        want_facets = params.get("facets") in ("1", "true")
        if record_type and not re.fullmatch(r"[A-Z][A-Z.]{0,15}", record_type):
            return invalid("Parameter 'record_type' must be a type code such as TIS or D.SEQ.")
        if project and len(project) > 64:
            return invalid("Parameter 'project' must be at most 64 characters.")
        if where and where not in session_search.WHERE:
            return invalid(f"Parameter 'where' accepts: {', '.join(session_search.WHERE)}.")
        q = (params.get("q") or "").strip()
        words_optional = facets_only or bool(record_type or project or where)
        if len(q) > 200 or (len(q) < 2 and not (words_optional and not q)):
            return invalid("Parameter 'q' must be 2 to 200 characters (it may be empty with a record filter).")
        sources = [s.strip() for s in (params.get("sources") or "chats,records").split(",") if s.strip()]
        if not sources or any(s not in session_search.SOURCES for s in sources):
            return _error_response("Validation error",
                                   f"Parameter 'sources' accepts: {', '.join(sorted(session_search.SOURCES))}.",
                                   status.HTTP_422_UNPROCESSABLE_ENTITY)
        since = params.get("since") or None
        if since not in (None, "7", "30", "90"):
            return _error_response("Validation error", "Parameter 'since' must be 7, 30 or 90.",
                                   status.HTTP_422_UNPROCESSABLE_ENTITY)
        all_users = params.get("all_users") in ("1", "true")
        if all_users and not may_read_any(request):
            return _error_response("Forbidden", "Only a superuser may search every user's chats.",
                                   status.HTTP_403_FORBIDDEN)
        try:
            limit = min(max(int(params.get("limit", 20)), 1), 50)
        except ValueError:
            limit = 20

        result = session_search.search_sessions(
            request.user.pk, q, all_users=all_users, sources=sources, since_days=int(since) if since else None,
            limit=limit, record_type=record_type, project=project, where=where, facets_only=facets_only,
            facets=want_facets)
        return Response(SessionSearchResponse.model_validate(result).model_dump(mode="json"),
                        status=status.HTTP_200_OK)

    # ------------------------------------------------------------------
    # 3. GET /assistant/sessions/{session_id}/
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: Get Session",
        description=ASSISTANT_SESSION_DETAIL_DESC,
        responses={200: SessionDetailResponse},
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"sessions/(?P<session_id>[0-9a-f-]+)",
    )
    def get_session(self, request, session_id=None):
        authed, err = self._check_auth(request)
        if not authed:
            return err

        try:
            session = ChatSession.objects.get(session_id=session_id)
        except ChatSession.DoesNotExist:
            return _error_response("Not found", "Session not found.", status.HTTP_404_NOT_FOUND)

        if (denied := require_session_owner(request, session, admin_read=True)) is not None:
            return denied

        history = session.results_history or []
        payload = SessionDetailResponse(
            session_id=session.session_id,
            created_at=session.created_at,
            query_count=len(history),
            has_results=bool(history),
        ).model_dump(mode="json")

        include = request.query_params.get("include", "")
        include_set = {p.strip() for p in include.split(",") if p.strip()}
        if "turns" in include_set:
            payload["title"] = session.title or "New chat"
            # One turn walk, shared with anything that exports a session.
            payload["turns"] = [row.payload for row in session_export.turn_rows(session)]

        return Response(payload, status=status.HTTP_200_OK)

    # ------------------------------------------------------------------
    # 3b. PATCH /assistant/sessions/{session_id}/
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: Rename Session",
        description=ASSISTANT_SESSION_PATCH_DESC,
        request=SessionPatchRequest,
        responses={200: SessionListItem},
    )
    @get_session.mapping.patch
    def patch_session(self, request, session_id=None):
        authed, err = self._check_auth(request)
        if not authed:
            return err

        try:
            session = ChatSession.objects.get(session_id=session_id)
        except ChatSession.DoesNotExist:
            return _error_response("Not found", "Session not found.", status.HTTP_404_NOT_FOUND)

        if (denied := require_session_owner(request, session)) is not None:
            return denied

        raw_title = (request.data or {}).get("title")
        if not isinstance(raw_title, str):
            return _error_response("Validation error", "Field 'title' is required and must be a string.", status.HTTP_422_UNPROCESSABLE_ENTITY)
        trimmed = raw_title.strip()
        if not trimmed:
            return _error_response("Validation error", "Field 'title' must not be empty after trim.", status.HTTP_422_UNPROCESSABLE_ENTITY)
        if len(trimmed) > 200:
            return _error_response("Validation error", "Field 'title' is too long (max 200 chars).", status.HTTP_422_UNPROCESSABLE_ENTITY)

        session.title = trimmed
        session.save(update_fields=["title", "updated_at"])
        return Response(
            self._project_session_list_row(session),
            status=status.HTTP_200_OK,
        )

    # ------------------------------------------------------------------
    # 3c. DELETE /assistant/sessions/{session_id}/
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: Delete Session",
        description=ASSISTANT_SESSION_DELETE_DESC,
        responses={204: None},
    )
    @get_session.mapping.delete
    def delete_session(self, request, session_id=None):
        authed, err = self._check_auth(request)
        if not authed:
            return err

        try:
            session = ChatSession.objects.get(session_id=session_id)
        except ChatSession.DoesNotExist:
            return _error_response("Not found", "Session not found.", status.HTTP_404_NOT_FOUND)

        if (denied := require_session_owner(request, session)) is not None:
            return denied

        session.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    # ------------------------------------------------------------------
    # 4. POST /assistant/query/  (SSE streaming)
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: Query (SSE)",
        description=ASSISTANT_QUERY_DESC,
        request=QueryRequest,
        responses={200: None},
        examples=[
            OpenApiExample(
                name="Simple query (auto-session)",
                value={"query": "Find me mice treated with NDMA", "mode": "standard"},
                request_only=True,
            ),
            OpenApiExample(
                name="Query with explicit session",
                value={"session_id": "abc12345-def6-7890-abcd-ef1234567890", "query": "Find me mice treated with NDMA", "mode": "standard"},
                request_only=True,
            ),
        ],
    )
    @action(detail=False, methods=["post"], url_path="query", throttle_classes=TURN_THROTTLES)
    def query(self, request):
        authed, err = self._check_auth(request)
        if not authed:
            return err

        # A child turn of a running Container-CC turn is part of that turn: it finishes, it is not refused.
        if draining() and not is_turn_pass(request):
            return draining_response()

        try:
            req = QueryRequest.model_validate(request.data)
        except ValidationError as e:
            return _error_response(
                "Validation error",
                str(e),
                status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        if plan_mode_refused(request, req.mode):
            return _error_response("Forbidden", PLAN_MODE_FORBIDDEN, status.HTTP_403_FORBIDDEN)

        if is_turn_pass(request) and not all(_request_login(request)):
            # The turn's login is gone: never fall back to the service login.
            return _error_response(
                "Authentication required",
                "The turn's login is no longer held.",
                status.HTTP_401_UNAUTHORIZED,
            )

        if req.session_id:
            # Explicit session_id — validate ownership
            try:
                chat_session = ChatSession.objects.get(
                    session_id=req.session_id,
                    user=request.user,
                )
            except ChatSession.DoesNotExist:
                return _error_response(
                    "Not found",
                    "Session not found or you do not own it.",
                    status.HTTP_404_NOT_FOUND,
                )
        elif req.force_new:
            # Frontend "New chat" path — unconditionally create.
            chat_session = ChatSession.objects.create(user=request.user)
        else:
            # No session_id — reuse most recent or auto-create
            chat_session = _most_recent_session(request.user)
            if chat_session is None:
                chat_session = ChatSession.objects.create(user=request.user)

        # Event queue for thread → SSE generator communication
        event_queue: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()
        resolved_session_id = str(chat_session.session_id)

        send_event = make_sse_send_event(event_queue, resolved_session_id)

        adapter = DictSessionAdapter(chat_session)

        # Resolve credentials: a Basic header, else the session; under a turn pass, the login its turn holds.
        api_user, api_pass = _request_login(request)

        chat_config = _chat_config_for(request, req)

        # When the request routed to the prod ChatConfig, swap the
        # session-derived credentials for the prod config's baked-in
        # API_USER/API_PASS. The pipeline's outbound Basic-auth calls must hit
        # prod NExtSEEK with prod credentials — the local session user (e.g.
        # "demo") doesn't exist on prod and would otherwise produce a 401.
        api_user, api_pass = apply_prod_credentials(is_turn_pass(request), chat_config, api_user, api_pass)

        # The caller's project scope for graph queries, resolved here in the request
        # thread and handed down as plain data (None refuses every graph query).
        graph_scope = plain_scope(request.user)
        # The system agent's CALLER block (round 4): this user's own session, on a per-request copy
        # so the shared config never carries one user's details.
        chat_config = _with_caller(chat_config, request.user)

        # The pipeline body runs in NessieAI/ns/turn.py (run_sse_pipeline); the
        # thread and the SSE stream stay here.
        thread = start_turn_thread(
            uuid.uuid4(), run_sse_pipeline,
            **dict(
                adapter=adapter, chat_config=chat_config, req=req,
                send_event=send_event, api_user=api_user, api_pass=api_pass,
                chat_session=chat_session,
                resolved_session_id=resolved_session_id,
                event_queue=event_queue,
                graph_scope=graph_scope,
            ),
        )

        def event_stream():
            while True:
                item = event_queue.get()
                if item is None:
                    break
                event_type, data = item
                yield f"event: {event_type}\ndata: {json.dumps(data)}\n\n"

        response = StreamingHttpResponse(
            event_stream(),
            content_type="text/event-stream",
        )
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response

    # ------------------------------------------------------------------
    # 5. POST /assistant/query/async/  (returns task_id immediately)
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: Query (Async)",
        description=ASSISTANT_QUERY_ASYNC_DESC,
        request=QueryRequest,
        responses={202: AsyncQueryResponse},
        examples=[
            OpenApiExample(
                name="Async query (auto-session)",
                value={"query": "Find me mice treated with NDMA", "mode": "standard"},
                request_only=True,
            ),
        ],
    )
    @action(detail=False, methods=["post"], url_path="query/async", throttle_classes=TURN_THROTTLES)
    def query_async(self, request):
        authed, err = self._check_auth(request)
        if not authed:
            return err

        # A child turn of a running Container-CC turn is part of that turn: it finishes, it is not refused.
        if draining() and not is_turn_pass(request):
            return draining_response()

        try:
            req = QueryRequest.model_validate(request.data)
        except ValidationError as e:
            return _error_response(
                "Validation error",
                str(e),
                status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        if plan_mode_refused(request, req.mode):
            return _error_response("Forbidden", PLAN_MODE_FORBIDDEN, status.HTTP_403_FORBIDDEN)

        if is_turn_pass(request) and not all(_request_login(request)):
            # The turn's login is gone: never fall back to the service login.
            return _error_response(
                "Authentication required",
                "The turn's login is no longer held.",
                status.HTTP_401_UNAUTHORIZED,
            )

        # The Container-CC turn behind a turn pass, or None for a browser or Basic caller.
        pass_turn = request.auth if is_turn_pass(request) else None
        # Piece 4: a nested turn started with the turn pass runs under the Container-CC turn's deadline less the
        # answer reserve; with no usable time left it is not started (and takes no slot).
        nested_deadline_epoch, time_up = nested_deadline(pass_turn, request.META.get(DEADLINE_HEADER_META),
                                                         time.time())
        if time_up:
            return op_error("TIME_UP", status=HTTP_STATUS["TIME_UP"])
        # At most CHILD_TURNS_PER_CC_TURN child turns per Container-CC turn in all (hardening item 5, 2026-11-30):
        # the two slots below bound how many run at once, not how many run one after another (about 8 in a 300 s
        # turn, about $2.30 over its budget). TIME_UP tells the agent to answer with what it has; a dedicated code
        # would need the agent's own skill and CLAUDE.md changed.
        # ponytail: count-then-create is not atomic; two racing requests can make a 5th (the slots cap it there).
        if pass_turn is not None and (
                QueryTask.objects.filter(parent_cc_turn=pass_turn).count() >= CHILD_TURNS_PER_CC_TURN):
            logger.info("nested turn refused: CC turn %s already started %d child turns", pass_turn.pk,
                        CHILD_TURNS_PER_CC_TURN)
            return op_error("TIME_UP", status=HTTP_STATUS["TIME_UP"])

        # Resolve session (same logic as /query/)
        if req.session_id:
            try:
                chat_session = ChatSession.objects.get(
                    session_id=req.session_id,
                    user=request.user,
                )
            except ChatSession.DoesNotExist:
                return _error_response(
                    "Not found",
                    "Session not found or you do not own it.",
                    status.HTTP_404_NOT_FOUND,
                )
        elif req.force_new:
            # Frontend "New chat" path — unconditionally create.
            chat_session = ChatSession.objects.create(user=request.user)
        else:
            chat_session = _most_recent_session(request.user)
            if chat_session is None:
                chat_session = ChatSession.objects.create(user=request.user)

        # A child turn a Container-CC pass starts (nextseek-query, nextseek-plan, nextseek-pipeline) is one of that
        # turn's two slots, the same two its ops share (operator ruling 2026-09-30). Taken before anything is made;
        # given back by the child's runner (NessieAI/ns/turn.py run_async_pipeline) when the child ends, or here when
        # the child never started.
        if pass_turn is not None and not take_op_slot(pass_turn):
            return op_error("BUSY", status=HTTP_STATUS["BUSY"])
        try:
            # Create task record. A nested turn a Container-CC pass starts names that turn (set once, here): the
            # pass's progress check and the turn's cost read it.
            query_task = QueryTask.objects.create(
                session=chat_session,
                user=request.user,
                query=req.query,
                status="running",
                parent_cc_turn=pass_turn,
            )

            resolved_session_id = str(chat_session.session_id)
            task_id_str = str(query_task.task_id)

            # Build DB-backed event callback
            send_event = make_db_event_callback(task_id_str, resolved_session_id)
            adapter = DictSessionAdapter(chat_session)

            # Resolve credentials: a Basic header, else the session; under a turn pass, the login its turn holds.
            api_user, api_pass = _request_login(request)

            chat_config = _chat_config_for(request, req)

            # When the request routed to the prod ChatConfig, swap the
            # session-derived credentials for the prod config's baked-in
            # API_USER/API_PASS. The pipeline's outbound Basic-auth calls must hit
            # prod NExtSEEK with prod credentials — the local session user (e.g.
            # "demo") doesn't exist on prod and would otherwise produce a 401.
            api_user, api_pass = apply_prod_credentials(is_turn_pass(request), chat_config, api_user, api_pass)

            # The caller's project scope for graph queries, resolved here in the request
            # thread and handed down as plain data (None refuses every graph query).
            graph_scope = plain_scope(request.user)
            # The system agent's CALLER block (round 4): this user's own session, on a per-request copy
            # so the shared config never carries one user's details. On a turn pass request.user is the
            # turn's own user (TurnPassAuthentication returns turn.user), never the pass.
            chat_config = _with_caller(chat_config, request.user)

            # The pipeline body runs in NessieAI/ns/turn.py (run_async_pipeline);
            # the thread start stays here.
            thread = start_turn_thread(
                task_id_str, run_async_pipeline,
                **dict(
                    adapter=adapter, chat_config=chat_config, req=req,
                    send_event=send_event, api_user=api_user, api_pass=api_pass,
                    chat_session=chat_session,
                    resolved_session_id=resolved_session_id,
                    graph_scope=graph_scope,
                    parent_cc_turn=pass_turn,
                    deadline_epoch=nested_deadline_epoch,
                ),
            )
        except BaseException:
            # Nothing will run the child's finally: give the slot back here.
            if pass_turn is not None:
                release_op_slot(pass_turn)
            raise

        return Response(
            AsyncQueryResponse(
                task_id=query_task.task_id,
                session_id=chat_session.session_id,
            ).model_dump(mode="json"),
            status=status.HTTP_202_ACCEPTED,
        )

    # ------------------------------------------------------------------
    # 6. GET /assistant/tasks/{task_id}/progress/
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: Task Progress",
        description=ASSISTANT_TASK_PROGRESS_DESC,
        responses={200: TaskProgressResponse},
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"tasks/(?P<task_id>[0-9a-f-]+)/progress",
    )
    def task_progress(self, request, task_id=None):
        authed, err = self._check_auth(request)
        if not authed:
            return err

        try:
            query_task = QueryTask.objects.select_related("session").get(
                task_id=task_id,
                **({} if may_read_any(request)
                   else {"user": request.user}),
            )
        except QueryTask.DoesNotExist:
            return _error_response(
                "Not found",
                "Task not found or you do not own it.",
                status.HTTP_404_NOT_FOUND,
            )

        return Response(
            TaskProgressResponse(
                task_id=query_task.task_id,
                session_id=query_task.session.session_id,
                status=query_task.status,
                progress=[
                    {"event": p.get("event", ""), "data": p.get("data", {})}
                    for p in (query_task.progress or [])
                ],
                result=query_task.result if query_task.status in ("completed", "error") else None,
            ).model_dump(mode="json"),
            status=status.HTTP_200_OK,
        )

    # ------------------------------------------------------------------
    # 7. GET /assistant/sessions/{session_id}/bundles/{bundle_id}/
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: Download Bundle",
        description=ASSISTANT_BUNDLE_DOWNLOAD_DESC,
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"sessions/(?P<session_id>[0-9a-f-]+)/bundles/(?P<bundle_id>\d+)",
    )
    def download_bundle(self, request, session_id=None, bundle_id=None):
        authed, err = self._check_auth(request)
        if not authed:
            return err

        try:
            chat_session = ChatSession.objects.get(session_id=session_id)
        except ChatSession.DoesNotExist:
            return _error_response("Not found", "Session not found.", status.HTTP_404_NOT_FOUND)

        if (denied := require_session_owner(request, chat_session, admin_read=True)) is not None:
            return denied

        history = chat_session.results_history or []
        bundle_id_int = int(bundle_id)
        bundle = next((b for b in history if b.get("id") == bundle_id_int), None)
        if bundle is None:
            return _error_response("Not found", f"Bundle {bundle_id} not found.", status.HTTP_404_NOT_FOUND)

        # The panel's two buttons select with ``part``, NOT ``format``: DRF owns
        # ``format`` for content negotiation, and with no renderer named
        # "metadata" it raised 404 in initial() before this body ran, which is
        # why the Metadata button had never worked in any environment.
        part = request.query_params.get("part") or "full"
        if part not in ("full", "metadata"):
            return _error_response(
                "Bad request",
                f"Unknown part {part!r}. Expected 'full' or 'metadata'.",
                status.HTTP_400_BAD_REQUEST,
            )

        if part == "metadata":
            payload = bundle_metadata(bundle)
            suffix = ".metadata"
        else:
            # Rehydrate the full result for consumers on the far side of HTTP.
            # The DB now stores only raw_result_path, but the Container-CC plugin
            # reads bundles through this endpoint (_nextseek_runner.py:311) from a
            # container with no access to /app/outputs, so the wire format has to
            # keep carrying what it always carried. A pruned file simply leaves
            # the key absent rather than failing the download.
            from chat_nextseek.artifacts import load_api_result_full

            payload = bundle
            if "api_result_full" not in bundle:
                full = load_api_result_full(bundle)
                if full:
                    payload = {**bundle, "api_result_full": full}
            suffix = ""

        # Rendered here rather than through DRF so the file a human opens is
        # indented; JSONRenderer emits one compact line.
        return HttpResponse(
            json.dumps(payload, indent=2, default=str, sort_keys=False),
            content_type="application/json",
            headers={
                "Content-Disposition":
                    f'attachment; filename="bundle_{bundle_id_int}{suffix}.json"',
            },
        )

    # ------------------------------------------------------------------
    # 8. GET /assistant/sessions/{sid}/bundles/{bid}/artifacts/{key}/
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: Download Artifact",
        description="Download a specific artifact from a bundle as an Excel file.",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"sessions/(?P<session_id>[0-9a-f-]+)/bundles/(?P<bundle_id>\d+)/artifacts/(?P<artifact_key>[\w]+)",
    )
    def download_artifact(self, request, session_id=None, bundle_id=None, artifact_key=None):
        """Download a specific artifact from a bundle."""
        import io
        from pathlib import Path
        from django.http import FileResponse
        from nextseek_api.assistant.excel_export import (
            build_tables_from_bundle,
            generate_table_xlsx,
            generate_search_xlsx,
        )

        authed, err = self._check_auth(request)
        if not authed:
            return err

        try:
            chat_session = ChatSession.objects.get(session_id=session_id)
        except ChatSession.DoesNotExist:
            return _error_response("Not found", "Session not found.", status.HTTP_404_NOT_FOUND)

        if (denied := require_session_owner(request, chat_session, admin_read=True)) is not None:
            return denied

        history = chat_session.results_history or []
        bundle_id_int = int(bundle_id)
        bundle = next((b for b in history if b.get("id") == bundle_id_int), None)
        if bundle is None:
            return _error_response("Not found", f"Bundle {bundle_id} not found.", status.HTTP_404_NOT_FOUND)

        xlsx_content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        # --- Serve any file the run registered, whatever route produced it ---
        # ``files`` is the normalized manifest every orchestrator route writes
        # (chat_nextseek.artifacts.build_file_manifest_entry), carrying the path,
        # the display filename and the mime. Resolving it here is what makes the
        # non-reporter routes downloadable at all: ``report_saved_files`` below
        # is populated only by the reporter and generate-submission routes, so
        # without this branch a search's "Full API result JSON" has no address.
        for entry in bundle.get("files") or []:
            if not isinstance(entry, dict) or entry.get("key") != artifact_key:
                continue
            filepath = _safe_artifact_path(entry.get("path"))
            if filepath is None:
                return _error_response(
                    "Forbidden", "File path not within allowed artifact directory.",
                    status.HTTP_403_FORBIDDEN,
                )
            if not filepath.is_file():
                return _error_response(
                    "Not found", f"File for artifact '{artifact_key}' is no longer on disk.",
                    status.HTTP_404_NOT_FOUND,
                )
            return FileResponse(
                filepath.open("rb"),
                content_type=entry.get("mime") or "application/octet-stream",
                as_attachment=True,
                filename=entry.get("filename") or filepath.name,
            )

        # --- Serve GEO workbook from disk ---
        if artifact_key == "geo_seq_workbooks":
            saved = bundle.get("report_saved_files") or {}
            workbooks = saved.get("geo_seq_workbooks") or []
            if not workbooks:
                return _error_response("Not found", "No GEO workbooks found.", status.HTTP_404_NOT_FOUND)
            filepath = _safe_artifact_path(workbooks[0])
            if filepath is None:
                return _error_response("Forbidden", "File path not within allowed artifact directory.", status.HTTP_403_FORBIDDEN)
            if not filepath.is_file():
                return _error_response("Not found", "GEO workbook file not found on disk.", status.HTTP_404_NOT_FOUND)
            return FileResponse(
                filepath.open("rb"),
                content_type=xlsx_content_type,
                as_attachment=True,
                filename=filepath.name,
            )

        # --- Serve PRIDE submission files (submission.px / SDRF tsv) from disk ---
        if artifact_key in ("pride_submission_px", "pride_sdrf"):
            saved = bundle.get("report_saved_files") or {}
            files = saved.get(artifact_key) or []
            if not files:
                return _error_response("Not found", f"No PRIDE {artifact_key} found.", status.HTTP_404_NOT_FOUND)
            filepath = _safe_artifact_path(files[0])
            if filepath is None:
                return _error_response("Forbidden", "File path not within allowed artifact directory.", status.HTTP_403_FORBIDDEN)
            if not filepath.is_file():
                return _error_response("Not found", "PRIDE submission file not found on disk.", status.HTTP_404_NOT_FOUND)
            content_type = "text/tab-separated-values" if artifact_key == "pride_sdrf" else "text/plain"
            return FileResponse(
                filepath.open("rb"),
                content_type=content_type,
                as_attachment=True,
                filename=filepath.name,
            )

        # --- Generic: serve ANY report_saved_files key as its real on-disk file ---
        # Covers every output type beyond the geo/pride special cases above:
        # merged_report, sra_submission_workbooks, sra_biosample_workbooks,
        # nfcore_* samplesheets, reporter_result, metadata, protocols, etc. The
        # content-type is inferred from the file extension. (geo_seq_workbooks and
        # the pride_* keys are handled by the dedicated branches above and return
        # before reaching here.)
        saved = bundle.get("report_saved_files") or {}
        if artifact_key in saved:
            src = _resolve_saved_path(saved.get(artifact_key))
            if not src:
                return _error_response(
                    "Not found", f"No file for artifact '{artifact_key}'.",
                    status.HTTP_404_NOT_FOUND,
                )
            filepath = _safe_artifact_path(src)
            if filepath is None:
                return _error_response(
                    "Forbidden", "File path not within allowed artifact directory.",
                    status.HTTP_403_FORBIDDEN,
                )
            if not filepath.is_file():
                return _error_response(
                    "Not found", f"Artifact '{artifact_key}' file not found on disk.",
                    status.HTTP_404_NOT_FOUND,
                )
            return FileResponse(
                filepath.open("rb"),
                content_type=_artifact_content_type(filepath),
                as_attachment=True,
                filename=filepath.name,
            )

        # --- Generate search results xlsx ---
        if artifact_key == "search_results":
            mode = bundle.get("mode", "")
            if mode not in ("new_search", "refine_last_search"):
                return _error_response("Not found", "Not a search bundle.", status.HTTP_404_NOT_FOUND)
            xlsx_bytes = generate_search_xlsx(bundle)
            return FileResponse(
                io.BytesIO(xlsx_bytes),
                content_type=xlsx_content_type,
                as_attachment=True,
                filename=f"search_results_{bundle_id}.xlsx",
            )

        # --- Generate all tables combined xlsx ---
        if artifact_key == "all_tables":
            tables = build_tables_from_bundle(bundle)
            if not tables:
                return _error_response("Not found", "No report data.", status.HTTP_404_NOT_FOUND)
            try:
                xlsx_bytes = generate_table_xlsx(tables)
            except Exception:
                logger.exception("Failed to generate xlsx for bundle %s", bundle_id)
                return _error_response("Error", "Failed to generate Excel file.", status.HTTP_500_INTERNAL_SERVER_ERROR)
            return FileResponse(
                io.BytesIO(xlsx_bytes),
                content_type=xlsx_content_type,
                as_attachment=True,
                filename=f"report_{bundle_id}.xlsx",
            )

        # --- Generate single table xlsx ---
        tables = build_tables_from_bundle(bundle)
        table = next((t for t in tables if t["key"] == artifact_key), None)
        if table:
            try:
                xlsx_bytes = generate_table_xlsx([table])
            except Exception:
                logger.exception("Failed to generate xlsx for artifact %s", artifact_key)
                return _error_response("Error", "Failed to generate Excel file.", status.HTTP_500_INTERNAL_SERVER_ERROR)
            return FileResponse(
                io.BytesIO(xlsx_bytes),
                content_type=xlsx_content_type,
                as_attachment=True,
                filename=f"{artifact_key}_{bundle_id}.xlsx",
            )

        return _error_response("Not found", f"Artifact '{artifact_key}' not found.", status.HTTP_404_NOT_FOUND)

    # ------------------------------------------------------------------
    # 9. GET /assistant/sessions/{sid}/download/
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: Download Session",
        description=ASSISTANT_SESSION_DOWNLOAD_DESC,
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"sessions/(?P<session_id>[0-9a-f-]+)/download",
    )
    def download_session(self, request, session_id=None):
        """The whole chat as one zip, streamed (``session_export``)."""
        authed, err = self._check_auth(request)
        if not authed:
            return err

        try:
            chat_session = ChatSession.objects.get(session_id=session_id)
        except (ChatSession.DoesNotExist, DjangoValidationError):
            return _error_response("Not found", "Session not found.", status.HTTP_404_NOT_FOUND)

        if (denied := require_session_owner(request, chat_session, admin_read=True)) is not None:
            return denied

        # The CC tree comes from the session itself (the project folder its CC turns
        # ran in, and the owner's username), never from the login that asks, so a
        # superuser reading someone else's chat gets the owner's files too.
        plan = session_export.plan_export(chat_session)
        # Match the iterator to the server: handed a synchronous iterator, Django's
        # ASGI response (daphne is this app's default server) reads all of it into a
        # list before sending a byte, and a WSGI response does the same to an
        # asynchronous one.
        if isinstance(getattr(request, "_request", request), ASGIRequest):
            content = session_export.astream_export(plan)
        else:
            content = session_export.stream_export(plan)
        response = StreamingHttpResponse(content, content_type="application/zip")
        response["Content-Disposition"] = f'attachment; filename="{plan.filename}"'
        response["X-Accel-Buffering"] = "no"
        return response

    # ------------------------------------------------------------------
    # 6. GET /assistant/test-cases/
    # ------------------------------------------------------------------
    @extend_schema(
        operation_id="Assistant: List Test Cases",
        description=ASSISTANT_TEST_CASES_DESC,
        responses={200: TestCaseListResponse},
    )
    @action(detail=False, methods=["get"], url_path="test-cases")
    def test_cases(self, request):
        authed, err = self._check_auth(request)
        if not authed:
            return err

        if not request.user.is_superuser:
            return _error_response("Forbidden", "Superuser access required.", status.HTTP_403_FORBIDDEN)

        test_cases = {}
        for tc in TEST_CASES.values():
            test_cases = test_cases | tc
        items = [TestCaseItem(id=tc_id, prompt=tc["prompt"]) for tc_id, tc in test_cases.items()]
        return Response(
            TestCaseListResponse(total=len(items), test_cases=items).model_dump(),
            status=status.HTTP_200_OK,
        )

    # ==================================================================
    # Granular ops (native) — entity / parse / graph / api-read /
    # api-write / report / generate-submission.
    #
    # Each op calls the same chat_nextseek portable function the dmac sidecar
    # calls (see nextseek_api/assistant/granular.py), reusing this viewset's
    # auth, _select_chat_config, and the per-request credential copy. Responses
    # use a typed {op, result} envelope; errors carry the canonical dmac code.
    # ==================================================================

    def _granular_session(self, request, req):
        """A read-only session for the parser agent. Reuses an owned ChatSession
        when ``session_id`` is supplied, else a transient (unsaved) one."""
        session_id = getattr(req, "session_id", None)
        chat_session = None
        if session_id:
            try:
                chat_session = ChatSession.objects.get(session_id=session_id, user=request.user)
            except ChatSession.DoesNotExist:
                chat_session = None
        if chat_session is None:
            chat_session = ChatSession(user=request.user)  # transient; not persisted
        return DictSessionAdapter(chat_session)

    def _granular_op_session(self, request, req, op: str):
        """The session ``run_op`` hands the op, or None for the ops that never touch one."""
        # parse, graph and aggregate all run parser_agent, which reads results_history
        # off the session: build a (transient) session for them, else parser_agent
        # crashes on None. build-upload-xlsx, run-harvest and upload-reingest need
        # only the user and the seams below.
        if op in ("parse", "graph", "aggregate"):
            return self._granular_session(request, req)
        if op == "build-upload-xlsx":
            # The build record is filed under this user, and Scientist is
            # this user (mapper's @nextseek_user); without a session both are blank.
            # The record also names the chat turn the build ran in, looked up from
            # this server's own records, so upload-reingest can require a later turn.
            from nextseek_api.assistant import chat_turns

            return SimpleNamespace(
                user=request.user,
                chat_turn=lambda: chat_turns.running_cc_turn(request.user))
        if op == "run-harvest":
            # With no run_dir the op picks the caller's waiting launched run;
            # without a session it sees nobody and reports that no run is waiting.
            # Before it picks, it reads (never settles) the caller's upload jobs
            # that outlived their call, through the same job lookup upload-reingest
            # waits with, so it does not offer their runs again; the next
            # upload-reingest settles them (deferred: batch_upload.views pulls in Celery).
            from nextseek_api.batch_upload import views as batch_views

            return SimpleNamespace(user=request.user, job_state=batch_views.job_outcome,
                                   open_bundle=_bundle_opener(request))
        if op == "upload-reingest":
            # The identity lookup is handed over uncalled: the op resolves it
            # only after the write gate passes, so an unconfirmed call never
            # reaches SEEK. The request model forbids extra keys, so the
            # resolver's admin person_id override can never arrive here. The
            # import is deferred too: batch_upload.views pulls in Celery. The
            # job dispatch and workbook staging seams travel on the session as
            # well, so the engine never imports the batch-upload views. So do the
            # chat-turn lookups: a build is uploaded only from a later turn of the
            # chat it was shown in, and the agent never names the chat or the turn.
            # The dispatch carries the caller's project scope (SEC-001), read
            # when a job starts, so a member uploads only into their own projects.
            from nextseek_api.assistant import chat_turns
            from nextseek_api.batch_upload import views as batch_views
            from nextseek_api.services import reingest_assays, reingest_protocols

            def _upload_context():
                return batch_views._resolve_user_context(request)

            def _dispatch_job(**kwargs):
                return batch_views.dispatch_batch_job(
                    scope_project_ids=batch_views._caller_project_scope(request.user), **kwargs)

            return SimpleNamespace(
                user=request.user, upload_context=_upload_context,
                dispatch_job=_dispatch_job, stage_workbook=batch_views.stage_workbook_copy,
                chat_turn=lambda: chat_turns.running_cc_turn(request.user),
                turn_delivered=lambda task_id: chat_turns.turn_delivered(request.user, task_id),
                job_state=batch_views.job_outcome,
                create_study_assay=lambda **kw: reingest_assays.create_study_assay(request, **kw),
                register_parents=lambda pairs: reingest_assays.register_parents(request, pairs),
                create_protocol_sop=lambda **kw: reingest_protocols.create_protocol_sop(
                    request, **kw))
        return None

    def _run_granular_op(self, request, op: str) -> Response:
        timing = [("view", time.monotonic())]
        authed, err = self._check_auth(request)
        if not authed:
            return err

        model = _GRANULAR_REQUEST_MODELS[op]
        try:
            req = model.model_validate(request.data)
        except ValidationError as e:
            return op_error("VALIDATION", fields=validation_fields(e), status=HTTP_STATUS["VALIDATION"])

        # Under a turn pass (plan 02) request.auth is the turn's CCTurn row.
        turn = request.auth if is_turn_pass(request) else None
        refused = _refuse_for_pass(op, req, turn)
        if refused is not None:
            return refused
        timing.append(("checked", time.monotonic()))

        # Piece 4: the limit is the table's value capped by the turn's own deadline (a X-Nextseek-Deadline header may
        # only bring it forward), and on the sidecar road by the sidecar's wait. A model op with too little of it
        # usable is refused before any slot is taken or model called; an op that calls no model is never refused and
        # keeps a floor of NO_MODEL_FLOOR_S.
        deadline = turn_deadline_epoch(turn, request.META.get(DEADLINE_HEADER_META))
        limit_s = op_limit_s(op, deadline, time.time())
        if ops_road() == SIDECAR:
            limit_s = min(limit_s, SIDECAR_ROAD_CAP_S)
        if op in MODEL_OPS and deadline is not None and limit_s < MIN_USABLE_S:
            return op_error("TIME_UP", status=HTTP_STATUS["TIME_UP"])
        if op not in MODEL_OPS:
            limit_s = max(limit_s, NO_MODEL_FLOOR_S)

        if not all(_request_login(request)):
            # An op runs only with the caller's own login, never with the shared ChatConfig login. The NS turn keeps
            # the same rule.
            return op_error("AUTH_FAILED", status=HTTP_STATUS["AUTH_FAILED"])
        chat_config = _granular_chat_config(request, req)
        if op in ("run-ls", "run-harvest", "run-checksum"):
            refused = _refuse_run_ls(request, req, chat_config)
            if refused is not None:
                return refused
        timing.append(("config", time.monotonic()))
        # A BaseException, so the except Exception below never sees it (F6). Imported here:
        # this module keeps chat_nextseek out of its module scope (see the note on imports).
        from chat_nextseek.llm_clients import LLMFatalError

        outputs_dir = None
        # Every failure from here on maps to a closed code (Task 4 Step 6), the bundle registration included.
        try:
            session = self._granular_op_session(request, req, op)
            gate = build_gate(load_allowlist())
            args = _granular_args(op, req)
            timing.append(("session", time.monotonic()))
            # The artifact ops persist real files, so they need a writable run-root under an
            # allowed artifact root.
            outputs_dir = _granular_outputs_dir() if op in _ARTIFACT_OPS else None
            result = run_op(
                op, args, config=chat_config, session=session,
                write_gate=gate, outputs_dir=outputs_dir, limit_s=limit_s, turn=turn, timing=timing,
            )
            # The artifact ops register a bundle so their files are fetchable over HTTP via
            # download_artifact, and hand back the URLs.
            download = self._register_artifact_bundle(request, req, op, result) if op in _ARTIFACT_OPS else None
        except OpBusyError:
            _discard_empty_dir(outputs_dir)
            return op_error("BUSY", status=HTTP_STATUS["BUSY"])
        except OpValidationError as e:
            _discard_empty_dir(outputs_dir)
            # The value the caller sent may be in the message: it goes to the log, never the reply.
            logger.info("granular op %s refused its arguments: %s", op, e)
            return op_error("VALIDATION", fields=[e.field_error()], status=HTTP_STATUS["VALIDATION"])
        except WriteBlockedError:
            return op_error("WRITE_BLOCKED", status=HTTP_STATUS["WRITE_BLOCKED"])
        except LLMFatalError as fatal:
            logger.exception("granular op %s failed", op)
            return op_error("AGENT_FAILED", reason=failure_reason(fatal), status=HTTP_STATUS["AGENT_FAILED"])
        except Exception as e:  # noqa: BLE001 - any agent failure maps to AGENT_FAILED
            logger.exception("granular op %s failed", op)
            return op_error("AGENT_FAILED", reason=failure_reason(e), status=HTTP_STATUS["AGENT_FAILED"])

        resp_body = {"op": op, "result": result}
        if download is not None:
            resp_body["download"] = download
        return Response(resp_body, status=status.HTTP_200_OK)

    def _register_artifact_bundle(self, request, req, op: str, result) -> dict:
        """Persist a lightweight bundle in the asking chat so the op's outputs are downloadable via the
        (ownership-checked) download_artifact endpoint. Returns ``{session_id, bundle_id, artifacts:[{key,url}]}``.

        Under a turn pass the chat is always the turn's own (plan 02's allow table and ``_refuse_for_pass`` refuse any
        other), so the files land in the chat that asked (issue 13) and the tool's artifact GET is allowed. The bundle
        id comes from the chat's one allocator (bundle_ids.py), taken and written under the same row lock as the
        append: the chat is live, and a nested NS turn may be numbering its own bundle at the same moment.
        """
        from django.db import transaction

        from nextseek_api.assistant.bundle_ids import next_bundle_id_locked

        turn = request.auth if is_turn_pass(request) else None
        chat_pk = turn.chat_id if turn is not None else None
        session_id = getattr(req, "session_id", None)
        if chat_pk is None and session_id:
            chat_pk = (ChatSession.objects.filter(session_id=session_id, user=request.user)
                       .values_list("pk", flat=True).first())
        if chat_pk is None:
            chat_pk = ChatSession.objects.create(user=request.user).pk

        saved_files = result.get("saved_files") if isinstance(result, dict) else None
        if op == "build-upload-xlsx":
            # The op returns proposals; persisting them is a service-layer
            # concern, so build-upload-xlsx keeps its "writes nothing" invariant.
            pending = (result or {}).get("proposals") or []
            if pending:
                from NessieAI.ns.reingest.proposals import record
                record(pending, pipeline=pending[0].get("pipeline", ""),
                       run_dir=pending[0].get("run_dir", ""),
                       manifest_digest=pending[0].get("manifest_digest", ""),
                       user_id=getattr(request.user, "id", None))

        with transaction.atomic():
            locked = ChatSession.objects.select_for_update().get(pk=chat_pk)
            bundle_id = next_bundle_id_locked(locked)
            if op == "generate-submission":
                # real emitter workbooks in saved_files PLUS the on-the-fly all_tables xlsx.
                bundle = {"id": bundle_id, "mode": "generate-submission",
                          "report_saved_files": saved_files or {}, "report_writer_output": result}
            else:  # report / build-upload-xlsx: saved_files (report file / reingest workbooks) are served directly.
                bundle = {"id": bundle_id,
                          "mode": "reingest" if op == "build-upload-xlsx" else "reporter",
                          "report_saved_files": saved_files or {}, "report_writer_output": {}}
            locked.results_history = [*(locked.results_history or []), bundle]
            locked.save(update_fields=["results_history", "extra_state", "updated_at"])

        base = f"/nextseek_api/assistant/sessions/{chat_pk}/bundles/{bundle_id}/artifacts"
        artifacts = artifact_download_entries(saved_files, base)
        if op == "generate-submission":
            # The submission output has no on-disk file; expose it as a combined xlsx.
            artifacts.append({"key": "all_tables", "url": f"{base}/all_tables/",
                              "filename": "all_tables.xlsx"})
        return {"session_id": str(chat_pk), "bundle_id": bundle_id, "artifacts": artifacts}

    @extend_schema(
        operation_id="Assistant: Entity Extract",
        description="Resolve sampletypes/assays/keywords from a query (entity_agent).",
        request=EntityOpRequest,
        responses={200: EntityOpResponse, 401: OpErrorResponse, 422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="entity")
    def entity(self, request):
        return self._run_granular_op(request, "entity")

    @extend_schema(
        operation_id="Assistant: Parse",
        description="Build a parser plan for a query (entity_agent -> parser_agent).",
        request=ParseOpRequest,
        responses={200: ParseOpResponse, 401: OpErrorResponse, 422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="parse")
    def parse(self, request):
        return self._run_granular_op(request, "parse")

    @extend_schema(
        operation_id="Assistant: Graph",
        description="Build a Cypher plan (graph_agent) and execute it against Neo4j.",
        request=GraphOpRequest,
        responses={200: GraphOpResponse, 401: OpErrorResponse, 422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="graph")
    def graph(self, request):
        return self._run_granular_op(request, "graph")

    @extend_schema(
        operation_id="Assistant: Aggregate",
        description=(
            "Counts and breakdowns inside the caller's projects, in one call: the question, or 1 to 4 "
            "plain-language parts, each answered by the graph op's own chain in parallel, as a small table "
            "per part (`groups`, `sum_of_group_counts`, `groups_may_overlap`, `null_group`), never sample "
            "records; a breakdown's `sum_of_group_counts` counts a sample once per group it falls in, so it is "
            "not a number of samples when `groups_may_overlap` is true. Answers what finished 5 s inside "
            "the op's time limit (85 s of 90 s) and marks the rest `timed_out`. A part refused for its "
            "project scope carries the project-scoped sample search's total only (`status` fallback). The "
            "body takes no Cypher and no scope."
        ),
        request=AggregateOpRequest,
        responses={200: AggregateOpResponse, 401: OpErrorResponse, 422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="aggregate")
    def aggregate(self, request):
        return self._run_granular_op(request, "aggregate")

    @extend_schema(
        operation_id="Assistant: Graph Schema",
        description=(
            "Return the deployed graph's schema, read live from the Neo4j catalog: the "
            "structure, the sample type index, any requested types in full, and the "
            "keyword-gated vocabulary. No model call. `result.source` is `catalog` when "
            "the live graph answered and `fallback` when the committed neo4j_schema.json "
            "did, in which case `unavailable_reason` says why."
        ),
        request=GraphSchemaOpRequest,
        responses={200: GraphSchemaOpResponse, 401: OpErrorResponse, 422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="graph-schema")
    def graph_schema(self, request):
        return self._run_granular_op(request, "graph-schema")

    @extend_schema(
        operation_id="Assistant: API Read",
        description="Build an API request from a parser plan and execute a read-safe call.",
        request=ApiReadRequest,
        responses={200: ApiReadResponse, 401: OpErrorResponse, 403: OpErrorResponse,
                   422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="api-read")
    def api_read(self, request):
        return self._run_granular_op(request, "api-read")

    @extend_schema(
        operation_id="Assistant: API Write",
        description=(
            "Execute a write API call from a parser plan. Gated: runs only when "
            "confirmed_write is the boolean true; otherwise returns WRITE_BLOCKED."
        ),
        request=ApiWriteRequest,
        responses={200: ApiWriteResponse, 401: OpErrorResponse, 403: OpErrorResponse,
                   422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="api-write")
    def api_write(self, request):
        return self._run_granular_op(request, "api-write")

    @extend_schema(
        operation_id="Assistant: Report",
        description="Run a summary report (samples/protocols/published/rppr) via run_reporter_summary.",
        request=ReportOpRequest,
        responses={200: ReportOpResponse, 401: OpErrorResponse, 422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="report")
    def report(self, request):
        return self._run_granular_op(request, "report")

    @extend_schema(
        operation_id="Assistant: Generate Submission",
        description="Generate a repository submission report (GEO/SRA/NFCORE/PRIDE) via report_writer_agent.",
        request=SubmissionRequest,
        responses={200: SubmissionResponse, 401: OpErrorResponse, 422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="generate-submission")
    def generate_submission(self, request):
        return self._run_granular_op(request, "generate-submission")

    @extend_schema(
        operation_id="Assistant: Run Ls",
        description="Recursive read-only listing (ls -laR) of a finished Luria run dir (reingest step 1).",
        request=RunLsRequest,
        responses={401: OpErrorResponse, 422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="run-ls")
    def run_ls(self, request):
        return self._run_granular_op(request, "run-ls")

    @extend_schema(
        operation_id="Assistant: Build Upload Xlsx",
        description="Render NExtSEEK 4-sheet upload workbook(s) from reingest rows (one per sample type).",
        request=BuildUploadXlsxRequest,
        responses={401: OpErrorResponse, 422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="build-upload-xlsx")
    def build_upload_xlsx(self, request):
        return self._run_granular_op(request, "build-upload-xlsx")

    @extend_schema(
        operation_id="Assistant: Run Harvest",
        description="Stage a finished Luria run's allowlisted outputs off the cluster and "
                    "parse them into a manifest (reingest step 1). Never writes to Luria "
                    "or to NExtSEEK.",
        request=RunHarvestRequest,
        responses={401: OpErrorResponse, 422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="run-harvest")
    def run_harvest(self, request):
        return self._run_granular_op(request, "run-harvest")

    @extend_schema(
        operation_id="Assistant: Run Checksum",
        description="md5 a caller-named set of settled primary-data files under a finished "
                    "Luria run (reingest step 2). Never writes to Luria or to NExtSEEK.",
        request=RunChecksumRequest,
        responses={401: OpErrorResponse, 422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="run-checksum")
    def run_checksum(self, request):
        return self._run_granular_op(request, "run-checksum")

    @extend_schema(
        operation_id="Assistant: Upload Reingest",
        description="Upload reviewed reingest workbooks (by build id) to NExtSEEK. "
                    "Write-class: requires confirmed_write=true. One batch-upload job "
                    "per workbook, new samples first.",
        request=UploadReingestRequest,
        responses={401: OpErrorResponse, 403: OpErrorResponse, 422: OpErrorResponse},
    )
    @action(detail=False, methods=["post"], url_path="upload-reingest")
    def upload_reingest(self, request):
        return self._run_granular_op(request, "upload-reingest")
