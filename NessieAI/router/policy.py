"""Routing policy: which engine a chat turn goes to, and the ledger row it leaves.

``_decide_route`` applies the override precedence around the router:
``force_route`` > a "my run is done" turn goes to CC's reingest (``reingest``) >
``pipeline_agent`` > a turn that refers back goes to CC (labelled
``sticky`` in a chat already on CC, ``followup`` otherwise) > :func:`router.decide`.
``run_done.run_done_reason`` is the run-done test,
``followup.followup_reason`` is the refers-back test and ``_chat_is_sticky_cc`` the
label. ``_fallback_when_cc_unavailable`` hands a turn the policy moved to CC back to
NExtSEEK when the CC runner is down, and ``_record_ledger_row`` writes the per-turn
routing row through :mod:`NessieAI.router.turn_ledger`, best effort.

Moved verbatim from ``nextseek_api/services/cc_assistant.py`` (Phase B of the
NessieAI consolidation). The CC turn, :mod:`NessieAI.cc.turn`, imports
``_decide_route`` and ``_record_ledger_row`` and calls them; nothing here
imports ``nextseek_api.services``. ``ChatSession`` appears only in an
annotation, which ``from __future__ import annotations`` keeps a string, so
this module adds no ORM edge of its own (the ledger write goes through
``turn_ledger``, lazily).
"""
from __future__ import annotations

import dataclasses
import logging
import re

from chat_nextseek.pipeline import agent as pipeline_agent

from NessieAI.router import followup as followup_rule
from NessieAI.router import router as cc_router
from NessieAI.router import router_context
from NessieAI.router import run_done

logger = logging.getLogger(__name__)


def _turn_route(turn) -> str | None:
    """The route a history turn or a raw ``chat_log`` entry ran on."""
    if isinstance(turn, dict):
        return router_context._derive_router_choice(turn)
    return turn.router_choice


def _turn_status(turn) -> str:
    if isinstance(turn, dict):
        status = turn.get("status")
        return status if status in ("completed", "error") else "completed"
    return turn.status


def _chat_is_sticky_cc(turns) -> bool:
    """True when ANY turn of this chat ran on Container-CC and completed.

    It no longer moves a turn by itself (2026-09-23 ruling): a turn moves to CC only
    when it also refers back to an earlier turn (``followup.followup_reason``), and
    this decides only whether that move is labelled ``sticky`` (the chat is on CC) or
    ``followup``. ``turns`` is the whole ``chat_log`` when the caller has it, so the
    label does not depend on the router's 5-turn window, and a later CC error or a
    forced NS turn does not change it. A chat whose only CC turns errored is not on CC.
    """
    for turn in turns or []:
        if _turn_route(turn) == cc_router.ROUTE_CC and _turn_status(turn) == "completed":
            return True
    return False


def _record_ledger_row(chat_session: ChatSession, decision: cc_router.RouteDecision,
                       query_task=None) -> None:
    """Best-effort ledger write; must not fail the user turn.

    ``len(chat_log) + 1`` is only the floor of the turn number: a turn that died before
    its chat-log append, a chat past the chat-log cap, or a second turn of the chat in
    flight all read the same length again, and ``record_next_turn`` moves past a number
    already taken instead of dropping the row. ``query_task`` ties the row to the
    ``QueryTask`` the turn ran as.
    """
    from NessieAI.router.turn_ledger import ALLOCATION_ATTEMPTS, LedgerCollision, record_next_turn

    chat_log = (chat_session.extra_state or {}).get("chat_log") or []
    turn_number = len(chat_log) + 1
    try:
        record_next_turn(
            str(chat_session.session_id),
            turn_number,
            decision.route,
            decision.source,
            decision.task_family,
            decision.family_source,
            query_task=query_task,
            pinned_generation_id=decision.generation_id,
            pinned_generation_hash=decision.generation_hash or "",
            attempted_route=decision.attempted_route,
            attempted_source=decision.attempted_source,
        )
    except LedgerCollision:
        logger.error(
            "ledger collision for session=%s from turn=%s: all %d numbers tried were taken "
            "first, so this turn has no ledger row",
            chat_session.session_id,
            turn_number,
            ALLOCATION_ATTEMPTS,
        )
    except Exception:
        logger.exception(
            "ledger write failed for session=%s turn=%s",
            chat_session.session_id,
            turn_number,
        )


# How-to rule (round 4, ruling 6; operator 2026-10-13): whether a how-to question belongs to the user docs or to an
# analysis is the router's intent call, stated in the router.baml how-to paragraph and the container_cc not_for text,
# not a regex here. Learning to use the site is the docs; finding samples or data is a NExtSEEK search; doing an
# analysis or applying a method is Container-CC.
_SUPPLIED_CONTENT = re.compile(
    r"\t|```|(?:^|\s)(?:/|~/|[A-Za-z]:\\)[\w.\-]+[/\\]|"
    r"\b[\w\-]+\.(?:xlsx?|csv|tsv|txt|json|docx?|pdf|py|zip|gz|fastq|fq|bam|h5|ya?ml)\b",
    re.IGNORECASE,
)


# Named-SOP rule (fix round 4.1, ruling 9): the file of ONE SOP named by its id or its exact title is NExtSEEK's sops/
# download, and Container-CC cannot read that endpoint. A turn the router sent to Container-CC moves to NExtSEEK when it
# names one SOP (singular, by id, a quoted title or "titled/called/named" title), asks for its file, supplies nothing
# else and asks for no new file to be made. The id and file-word forms mirror the parser's _SOP_ID and _SOP_FILE_WORD.
_SOP_ID_REF = re.compile(r"\bsop\s*(?:id\s*)?#?\s*\d+\b", re.IGNORECASE)
_SOP_TITLE_REF = re.compile(
    r"\b(?:titled|called|named)\s+[^\n?]*|[\"“][^\"“”\n]+[\"”]|(?<!\w)'[^'\n]+'(?!\w)",
    re.IGNORECASE)
_SOP_FILE = re.compile(r"\b(?:download|file|pdf|docx?|document|attachment|copy)\b", re.IGNORECASE)
# ponytail: a title that holds one of these words keeps the router's choice; parse titles if that ever bites.
_NEW_FILE = re.compile(
    r"\b(?:make|create|build|write|draft|generate|convert|merge|combine|compare|summari[sz]e|translate|rewrite|edit|"
    r"template)\b", re.IGNORECASE)


def _is_named_sop_file(query: str | None) -> bool:
    """True for a request for the file of one SOP named by id or exact title, with nothing supplied or to be made."""
    q = query or ""
    rest = _SOP_TITLE_REF.sub(" ", q)  # a named title is neither supplied content nor a second SOP
    titles = len(_SOP_TITLE_REF.findall(q)) if re.search(r"\b(?:sop|protocol)\b", rest, re.IGNORECASE) else 0
    if len(_SOP_ID_REF.findall(rest)) + titles != 1 or re.search(r"\b(?:sops|protocols)\b", rest, re.IGNORECASE):
        return False
    if not _SOP_FILE.search(q) or _NEW_FILE.search(q):
        return False
    return not (_SUPPLIED_CONTENT.search(rest) or len([ln for ln in q.splitlines() if ln.strip()]) > 2)


# File-request rule (round 2, 2026-11-20): a request to MAKE a new spreadsheet, workbook or CSV of sample metadata is
# Container-CC's work even when the samples it should cover are not in the message yet; Container-CC asks for them.
# The router's primary model reads such a request without its inputs as a how-to (it sent it to NExtSEEK, which cannot
# hand over an xlsx for it). This only ever moves an NS-bound turn to CC. A how-to opener, and files other rules own
# (a stored file or an SOP, a repository deposit, an nf-core samplesheet, a formal report, an upload, template or
# harmonization workbook), keep the router's choice.
# ponytail: a word list; a request it misses keeps the router's call. Widen it from a real miss, never a guess.
_NEW_FILE_NOUN = (r"(?:spread\s?sheets?|excel(?:\s+(?:files?|sheets?|workbooks?|spreadsheets?))?|xlsx|csv|tsv|"
                  r"workbooks?|(?:metadata|data|summary|output)\s+sheets?)")
_MAKE = (r"(?:download|export|make|create|build|generate|produce|prepare|write|give|send|get|provide|compile|"
         r"put\s+together)")
_FILE_ASK = re.compile(
    rf"\b{_MAKE}\s+(?:me\s+|us\s+)?(?:\S+\s+){{0,4}}?{_NEW_FILE_NOUN}\b"
    rf"|\b{_MAKE}\b[^?.!\n]{{0,80}}?\b(?:to|into|as|in)\s+(?:an?\s+)?(?:excel|csv|xlsx|tsv|spread\s?sheet|workbook)\b"
    rf"|\b(?:i|we)\s*(?:want|need|['’]d\s+like|would\s+like)\s+(?:an?\s+|the\s+)?(?:\S+\s+){{0,2}}?{_NEW_FILE_NOUN}\b",
    re.IGNORECASE)
_HOWTO_OPENER = re.compile(
    r"^\W*(?:how\b|where\b|is\s+there\b|what(?:'|’)?s\s+the\s+(?:best\s+)?way\b|can\s+i\b|could\s+i\b"
    r"|do\s+you\s+know\s+how)", re.IGNORECASE)
_OTHER_FILE_RULES = re.compile(
    r"\b(?:nf-?core|samplesheets?|sample\s+sheets?|geo|sra|pride|deposits?|submissions?|nih|rppr|progress\s+reports?|"
    r"annual\s+reports?|sops?|protocols?|uploads?|batch|harmoni[sz]\w*|templates?)\b", re.IGNORECASE)


# A how-to anywhere in the sentence ("tell me how I can export ...", "the easiest way to get ..."); a bare "how" is not
# one ("a spreadsheet showing how many samples each lab has").
_HOWTO_ANYWHERE = re.compile(r"\bhow\s+(?:do|can|could|would|should|to|i|we)\b|\b(?:way|steps)\s+to\b", re.IGNORECASE)
# D1 (operator, 2026-11-20): an export of the whole database, or of every sample with nothing to narrow it, stays
# refused on NExtSEEK. Subsets of the parser's _BULK_SCOPE_RE, which also refuses on the plan's empty filters; that
# wider pattern is not used here, because "a spreadsheet of all the samples in my list" asks for a file before its
# inputs (ruling Q1).
_UNSCOPED_EXPORT = re.compile(
    r"\b(?:all|every|entire|whole)\b[^.?!\n]{0,40}\b(?:database|db)\b"
    r"|\b(?:all|every)\s+(?:the\s+)?(?:samples?|records?)\b(?!\s+(?:in|of|from|for|with|that|which|where|whose|on|"
    r"derived|listed|below|above)\b)", re.IGNORECASE)


def _is_new_file_request(query: str | None) -> bool:
    """True for a request to make a new spreadsheet, workbook or CSV that no other routing rule owns."""
    q = " ".join(str(query or "").split())
    return (bool(_FILE_ASK.search(q)) and not _HOWTO_OPENER.search(q) and not _HOWTO_ANYWHERE.search(q)
            and not _OTHER_FILE_RULES.search(q) and not _UNSCOPED_EXPORT.search(q))


def _decide_route(user, req, *, force_cc: bool, session=None,
                  history: list[router_context.HistoryTurn] | None = None,
                  chat_log: list[dict] | None = None) -> cc_router.RouteDecision:
    """Pick the route for a query, honoring the admin-only ``force_route`` override.

    Precedence: ``force_route`` > a "my run is done" turn goes to CC's reingest >
    ``pipeline_agent`` > a turn that refers back to an
    answered turn goes to CC > the router. ``history`` is the router's 5-turn window;
    ``chat_log``, when the caller has it, is the whole chat, which the refers-back guard
    scans instead of the window.
    An explicit force (``force_cc`` or an admin's ``force_route``) wins first,
    THEN the BAML router (:func:`cc_router.decide`) decides. A run-done announcement
    the router kept off CC goes to CC (``reingest``), an active ``pipeline_agent``
    wizard takes the turn wherever the router sent it unless it was ``unrelated``
    (its handoff of a turn the router or the refers-back guard meant for CC runs on CC),
    and a chat whose previous turn completed on CC keeps an NS-bound turn on
    CC (A1 "sticky CC"). A non-admin's
    ``force_route`` is ignored and falls back to the router (mirrors
    ``use_prod``'s server-side admin gate). Forced decisions are
    ``ROUTE_NS``/``ROUTE_CC`` (never ``ROUTE_UNRELATED``), so a forced query
    always runs on the chosen path instead of hitting the out-of-scope canned
    reply.
    """
    forced = getattr(req, "force_route", None)
    if forced in ("ns", "cc"):
        # is_superuser ALONE. dmac/views.py:80,97 sets is_staff = 1 on every SEEK
    # user at registration and at every login, so `or is_staff` admitted every
    # authenticated account. Same predicate as seek/views.py verifySuperUser and
    # AdminSampleViewSet (#74).
        is_admin = bool(getattr(user, "is_superuser", False))
        if not is_admin:
            forced = None  # non-admins can never force a route

    if force_cc or forced == "cc":
        # CC runs the map's "opus" class (global Sonnet 5.5 today); hardcoding
        # sonnet here would pick the wrong model id.
        return cc_router.RouteDecision(
            route=cc_router.ROUTE_CC, model_class="opus",
            model_id=cc_router._resolve_cc_model_id(),
            reasoning="forced", source="forced",
        )
    if forced == "ns":
        return cc_router.RouteDecision(
            route=cc_router.ROUTE_NS, model_class=None,
            model_id=None, reasoning="forced", source="forced",
        )
    decision = cc_router.decide(req.query, history=history)
    # "My run is done" (the line the submit reply ends with) goes to CC's reingest, whose
    # run-harvest finds the user's launched run with no folder named. On NExtSEEK the
    # reporter can open a fresh pipeline wizard for it, so this runs before the pipeline
    # gate, and it takes an `unrelated` answer too: in this chat a finished run is never
    # off-topic. Like the follow-up guard below, it runs AFTER the router and only ever
    # moves a turn to CC. Whether a turn hands a run off is the router's intent call (the
    # run-done paragraph of router.baml); this is its backstop, and fires only when the
    # whole message is the hand-off (SF-9, 2026-10-30): a finished run named as context
    # for another request ("the run is done; how many D.SEQ samples are in project 12?")
    # keeps the router's route.
    try:
        run_cue = run_done.run_done_reason(req.query)
    except Exception:  # noqa: BLE001 - routing must never crash on a cue check
        logger.warning("CC router: run-done check failed", exc_info=True)
        run_cue = None
    if run_cue and decision.route != cc_router.ROUTE_CC:
        return cc_router.RouteDecision(
            route=cc_router.ROUTE_CC, model_class="opus",
            model_id=cc_router._resolve_cc_model_id(),
            reasoning=f"reingest ({run_cue}); router said {decision.route} ({decision.reasoning})",
            source="reingest",
            task_family="pipeline_output_reingest",
            family_source=decision.family_source,
            generation_id=decision.generation_id,
            generation_hash=decision.generation_hash,
            attempted_route=decision.route,
            attempted_source=decision.source,
            **cc_router.router_record(decision),
        )
    if decision.route == cc_router.ROUTE_CC and _is_named_sop_file(req.query):
        decision = dataclasses.replace(
            decision, route=cc_router.ROUTE_NS, model_class=None, model_id=None,
            reasoning=f"named SOP file; router said container_cc ({decision.reasoning})",
            source="sop_file",
        )
    not_plan = getattr(req, "mode", "standard") != "plan"
    # A run-done turn the router sent to CC goes straight there, like one it did not: an open wizard never takes it.
    router_said_cc = decision.route == cc_router.ROUTE_CC and not_plan and not run_cue
    # Follow-ups and sticky CC (2026-09-23 rulings: "have all follow ups go to
    # container_cc", and once a chat is on container_cc a turn that refers back stays
    # there). One guard, because the two rules are one test: an NS-bound turn that
    # REFERS BACK to an answered turn of this chat goes to CC. `followup.py` defines
    # "refers back" (a back-reference cue: "of those", "which of them", "that chart",
    # "the file", "remind me", ...) and so defines "self-contained" as its complement.
    # A self-contained question is routed normally, even in a chat already on CC: a
    # replay of 90 production turns found whole-chat stickiness pulled 20 extra turns
    # onto CC at ~128 s each against ~29 s on NS.
    #
    # The label says where the chat is: "sticky" when a turn of this chat has completed
    # on CC (the referent may be CC's own result; the literal is read by the harness
    # and the ledger), "followup" when only NS turns came before.
    #
    # ORDER IS LOAD-BEARING, for the same reason spelled out on the pipeline gate
    # below: a guard that short-circuits BEFORE the router captures every following
    # turn without the model ever seeing the query. It runs AFTER cc_router.decide and
    # only ever redirects an NS-bound turn. ROUTE_UNRELATED is deliberately excluded:
    # converting it would spin up an Opus container for an out-of-scope question
    # instead of returning the canned refusal.
    #
    # NESSIE_FOLLOWUP_ROUTING=split (the default) already gives NExtSEEK-shaped follow-ups back to
    # the NExtSEEK engine; see the split check below.
    turns = chat_log if chat_log is not None else history
    try:
        cue = (followup_rule.followup_reason(req.query, turns)
               if decision.route == cc_router.ROUTE_NS else None)
        on_cc = bool(cue) and _chat_is_sticky_cc(turns)
    except Exception:  # noqa: BLE001 - routing must never crash on bad history
        logger.warning("CC router: follow-up/sticky history inspection failed", exc_info=True)
        cue, on_cc = None, False
    # 2026-09-24 follow-up split (routing review 5.2): under the default "split" setting an
    # NExtSEEK-shaped follow-up (count, filter, breakdown, recall, a one-change re-run) stays where
    # the router sent it; only a Container-CC-shaped one, or any follow-up in a chat already on CC,
    # is converted. The "cc" setting is the 2026-09-23 rule. Code never moves a turn toward NS.
    try:
        if cue and not (on_cc or followup_rule.followup_mode() == "cc"
                        or followup_rule.followup_shape(req.query) == "cc"):
            cue = None
    except Exception:  # noqa: BLE001 - routing must never crash on a shape check
        logger.warning("CC router: follow-up shape check failed", exc_info=True)
    guard_source = ("sticky" if on_cc else "followup") if cue else None
    if not cue and decision.route == cc_router.ROUTE_NS:
        try:
            if _is_new_file_request(req.query):
                cue, guard_source = "new-file", "file_request"
        except Exception:  # noqa: BLE001 - routing must never crash on a cue check
            logger.warning("CC router: file-request check failed", exc_info=True)
    if (
        session is not None
        and pipeline_agent.is_active(session)
        and (decision.route == cc_router.ROUTE_NS or router_said_cc)
    ):
        # A pipeline wizard is mid-flow: keep confirm/tweak/launch turns on the NS
        # route so they reach pipeline_agent.handle_turn.
        #
        # This used to short-circuit BEFORE consulting the router, which let an
        # open build capture every following turn — a plain sample search got
        # answered by the samplesheet builder ("searching the database isn't
        # something I can do") because the model never saw the query. Now the
        # router decides first, and the wizard itself calls `handoff` when the turn
        # is not about the build, which the orchestrator turns into a passthrough.
        #
        # A turn the router sent to CC comes here too (operator 2026-10-30, prod chat
        # e80cee5a): after one CC turn the router's follow-up rule keeps "Submit" on CC, so
        # the build's own answers never reached it. On a handoff of such a turn the
        # router's CC call stands (attempted_route; `run_query`'s stop_on_handoff in
        # cc/turn.py). So does the follow-up guard's, when it fired: the wizard sees the
        # turn first, and only then does it go where the guard would have sent it. A plan
        # turn stays out: run_query_plan has no wizard.
        handoff_source = decision.source if router_said_cc else (guard_source if not_plan else None)
        said = "cc" if router_said_cc else (f"ns, {guard_source} ({cue})" if guard_source else "ns")
        return cc_router.RouteDecision(
            route=cc_router.ROUTE_NS, model_class=None, model_id=None,
            reasoning=f"pipeline_active; router said {said} ({decision.reasoning})",
            source="pipeline",
            attempted_route=cc_router.ROUTE_CC if handoff_source else None,
            attempted_source=handoff_source,
            task_family=decision.task_family,
            family_source=decision.family_source,
            generation_id=decision.generation_id,
            generation_hash=decision.generation_hash,
            # The router still decided first: which model answered it, any fallback,
            # and what its calls cost.
            **cc_router.router_record(decision),
        )
    if cue:
        label = "file_request" if guard_source == "file_request" else ("sticky_cc" if on_cc else "followup_cc")
        return cc_router.RouteDecision(
            route=cc_router.ROUTE_CC, model_class="opus",
            model_id=cc_router._resolve_cc_model_id(),
            reasoning=(f"{label} ({cue}); router said ns ({decision.reasoning})"),
            source=guard_source,
            task_family=decision.task_family,
            family_source=decision.family_source,
            generation_id=decision.generation_id,
            generation_hash=decision.generation_hash,
            attempted_route=decision.route,
            attempted_source=decision.source,
            **cc_router.router_record(decision),
        )
    return decision


#: Sources of a CC decision this module made out of an NS one. Only these fall back.
#: `reingest` does not: NExtSEEK cannot register a run's outputs, and its reporter
#: would open a new pipeline wizard instead.
POLICY_CC_SOURCES = frozenset({"sticky", "followup", "file_request"})


def _ns_for_shared_login(decision: cc_router.RouteDecision, username: str,
                         shared_logins) -> cc_router.RouteDecision:
    """A shared login (several people use it: dev's seed logins) never runs the agent; the graph engine answers.

    Operator ruling 2026-11-30 (hardening item 4): any turn routed to CC for such a login, the router's choice,
    a follow-up, a sticky chat or an admin's force alike, goes to NExtSEEK instead, recorded as
    ``source="shared_login"``. ``shared_logins`` is ``CCMemoryConfig.shared_logins`` (lower-cased names).
    """
    if decision.route != cc_router.ROUTE_CC or (username or "").lower() not in shared_logins:
        return decision
    return cc_router.RouteDecision(
        route=cc_router.ROUTE_NS, model_class=None, model_id=None,
        reasoning=f"shared login: the agent is off for it; was {decision.source}: {decision.reasoning}",
        source="shared_login",
        task_family=decision.task_family,
        family_source=decision.family_source,
        generation_id=decision.generation_id,
        generation_hash=decision.generation_hash,
        attempted_route=cc_router.ROUTE_CC,
        attempted_source=decision.source,
        **cc_router.router_record(decision),
    )


def _fallback_when_cc_unavailable(decision: cc_router.RouteDecision,
                                  available) -> cc_router.RouteDecision:
    """Hand a policy-made CC turn back to NExtSEEK when the CC runner is down.

    ``available`` is ``cc_engine.cc_runner_available`` (``() -> (ok, detail)``), passed
    in so this module stays free of the engine. Only a turn the router sent to
    NExtSEEK and this policy moved to CC (sticky or follow-up) falls back: the NExtSEEK
    engine can still answer it, with its own follow-up code, where the alternative is a
    "Container-CC route is not available" error on every turn of a chat on a box
    without the agent image. A turn the ROUTER sent to CC, or an admin forced there,
    keeps its error: nothing else can answer it. The fallback lasts one turn; the chat
    stays sticky and the next turn tries CC again. Under an open build the wizard keeps the
    turn either way; only where its handoff goes changes.
    """
    build_holds_it = decision.source == "pipeline" and decision.attempted_source in POLICY_CC_SOURCES
    if not build_holds_it and (decision.route != cc_router.ROUTE_CC or decision.source not in POLICY_CC_SOURCES
                               or decision.attempted_route != cc_router.ROUTE_NS):
        return decision
    try:
        ok, detail = available()
    except Exception as exc:  # noqa: BLE001 - an unanswerable probe is an unavailable runner
        ok, detail = False, type(exc).__name__
    if ok:
        return decision
    logger.warning("CC router: %s turn falls back to nextseek_query, CC unavailable: %s",
                   decision.source, detail)
    if build_holds_it:
        return dataclasses.replace(decision, attempted_route=None, attempted_source=None)
    return cc_router.RouteDecision(
        route=cc_router.ROUTE_NS, model_class=None, model_id=None,
        reasoning=f"cc_unavailable ({detail}); was {decision.source}: {decision.reasoning}",
        source="cc_unavailable",
        task_family=decision.task_family,
        family_source=decision.family_source,
        generation_id=decision.generation_id,
        generation_hash=decision.generation_hash,
        attempted_route=cc_router.ROUTE_CC,
        attempted_source=decision.source,
        **cc_router.router_record(decision),
    )
