"""tool_select_pipeline: evidence in, one small verdict out, never an exception."""
import json

import pytest

from chat_nextseek.pipeline import agent_tools
from chat_nextseek.pipeline.sample_digest import DigestError
from chat_nextseek.pipeline.selection import Verdict
from chat_nextseek.pipeline.selection_context import PayloadTooLargeError

DIGEST = {"n_uids": 2, "metadata_summary": {}, "grouping_candidates": {}, "protocols": {}}


class _Config:
    LOG_DIR = "."

    def get_agent_model(self, key):
        return object(), "test-model", None


class _RaisingConfig(_Config):
    """A config whose model catalog is broken — get_agent_model raises."""

    def get_agent_model(self, key):
        raise KeyError("model")


@pytest.fixture(autouse=True)
def _clean():
    """No cache to clear any more (Task 6 removed metadata_cache), but
    test_the_tool_is_exposed_first still names this fixture explicitly, so it
    must keep existing."""
    yield


@pytest.fixture
def patched(monkeypatch):
    """Stub every boundary: the digest build, the payload build, and the model."""
    calls = {"digest": 0, "decide": 0}

    def fake_digest(config, uids, **kwargs):
        calls["digest"] += 1
        return DIGEST

    class _Ctx:
        def to_prompt_text(self, sections=None):
            return "PAYLOAD"

        def size_report(self, sections=None):
            return {"est_tokens": 1234}

    def fake_context(**kwargs):
        calls["context"] = kwargs
        return _Ctx()

    def fake_decide(**kwargs):
        calls["decide"] += 1
        calls["decide_kwargs"] = kwargs
        return Verdict(kind="chosen", pipelines=["rnaseq"], reason="bulk polyA")

    monkeypatch.setattr(agent_tools, "build_sample_digest", fake_digest)
    monkeypatch.setattr(agent_tools, "build_selection_context", fake_context)
    monkeypatch.setattr(agent_tools.selection, "decide", fake_decide)
    monkeypatch.setattr(agent_tools, "load_atlas",
                        lambda: {"pipelines": {"rnaseq": {"revision": "3.18.0"}}})
    return calls


def _call(tool_input, config=None, session=None, state=None, **kw):
    return json.loads(agent_tools.tool_select_pipeline(
        config or _Config(), session or {}, state if state is not None else {},
        tool_input, **kw))


def test_chosen_verdict_round_trips(patched):
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "expression?"})
    assert out["ok"] is True
    assert out["verdict"] == "chosen"
    assert out["pipelines"] == ["rnaseq"]
    assert out["reason"] == "bulk polyA"


def test_the_question_reaches_the_model_verbatim(patched):
    _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"],
           "question": "Which isoforms shift between groups?"})
    assert patched["decide_kwargs"]["question"] == "Which isoforms shift between groups?"


def test_only_the_three_live_sections_are_requested(patched):
    _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"})
    assert patched["context"]["sections"] == ("atlas", "digest", "schemas")


def test_atlas_keys_are_passed_so_invented_keys_can_be_caught(patched):
    _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"})
    assert patched["decide_kwargs"]["atlas_keys"] == {"rnaseq"}
    assert patched["decide_kwargs"]["launchable_keys"] == {"rnaseq"}


def _call_real_decide(monkeypatch, content, state=None, extra_pipelines=None):
    """Drive tool_select_pipeline through the REAL selection.decide, with only the
    digest, the payload and the model stubbed, over an atlas holding one
    launchable key (rnaseq) and one atlas-only key (differentialabundance)."""
    monkeypatch.setattr(agent_tools, "build_sample_digest",
                        lambda config, uids, **kw: DIGEST)

    class _Ctx:
        def to_prompt_text(self, sections=None):
            return "PAYLOAD"

        def size_report(self, sections=None):
            return {}

    monkeypatch.setattr(agent_tools, "build_selection_context", lambda **kw: _Ctx())
    monkeypatch.setattr(agent_tools, "load_atlas", lambda: {
        "pipelines": {
            "rnaseq": {"revision": "3.18.0"},
            # Real atlas key, absent from NFCORE_PIPELINE_CATALOG.
            "differentialabundance": {
                "revision": "1.5.0",
                "answers": "Which features differ significantly between two groups?",
                "assumes_prep": "The input is a matrix produced by an earlier run.",
            },
            **(extra_pipelines or {}),
        },
    })

    class _Resp:
        pass

    _Resp.content = content

    class _StubClient:
        def chat(self, **kwargs):
            return _Resp()

    class _ModelConfig:
        LOG_DIR = "."

        def get_agent_model(self, key):
            return _StubClient(), "test-model", None

    return _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"},
                 config=_ModelConfig(), state=state)


def test_an_atlas_only_key_absent_from_the_catalog_degrades_to_out_of_scope(monkeypatch):
    """differentialabundance is real in the atlas but is not in
    NFCORE_PIPELINE_CATALOG — no downstream tool (resolve_samples,
    write_samplesheet, configure_run) can build it. A verdict naming ONLY it
    must degrade to out_of_scope instead of coming back as a `chosen` verdict
    the build path cannot execute."""
    out = _call_real_decide(
        monkeypatch, '{"pipelines": ["differentialabundance"], "reason": "compares counts"}')
    assert out["verdict"] == "out_of_scope"
    assert "differentialabundance" in out["reason"]


def test_an_atlas_only_key_beside_a_launchable_one_keeps_the_launchable_one(monkeypatch):
    """Measured live 2026-09-30 on the IL-1B organoid question: the model answered
    rnaseq + differentialabundance, which the eval set accepts, and the whole
    verdict was discarded. The launchable half is the answer; the other is
    recorded as dropped."""
    state = {}
    out = _call_real_decide(
        monkeypatch,
        '{"pipelines": ["rnaseq", "differentialabundance"], "reason": "counts, then DE"}',
        state=state)
    assert out["verdict"] == "chosen"
    assert out["pipelines"] == ["rnaseq"]
    assert state["selection"]["dropped"] == ["differentialabundance"]


def test_a_dropped_pipeline_is_shown_to_the_agent_with_what_it_answers(monkeypatch):
    """The comparison offer must say plainly what the launched run does NOT answer.
    The agent can only say that if the dropped pipeline reaches it, not just state."""
    out = _call_real_decide(
        monkeypatch,
        '{"pipelines": ["rnaseq", "differentialabundance"], "reason": "counts, then DE"}')
    assert out["verdict"] == "chosen"
    assert out["dropped"] == [{
        "pipeline": "differentialabundance",
        "answers": "Which features differ significantly between two groups?",
        "input": "The input is a matrix produced by an earlier run.",
    }]
    assert "cannot be launched from here" in out["message"]


def test_an_unread_protocol_is_flagged_for_the_user(monkeypatch, patched):
    status = {"n_protocols": 2, "n_ok": 0, "n_failed": 2, "failure_reasons": ["no attachments found"]}
    monkeypatch.setattr(agent_tools, "build_sample_digest",
                        lambda config, uids, **kw: {**DIGEST, "protocol_text_status": status})
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "expression?"})
    assert out["verdict"] == "chosen"
    assert out["protocol_text_unavailable"] == {"n_failed": 2, "n_protocols": 2}
    assert "could not be read" in out["message"]
    assert "tell the user" in out["message"].lower()


@pytest.mark.parametrize("status", [None, {"n_protocols": 1, "n_ok": 1, "n_failed": 0, "failure_reasons": []}])
def test_a_read_protocol_or_none_at_all_is_not_flagged(monkeypatch, patched, status):
    digest = DIGEST if status is None else {**DIGEST, "protocol_text_status": status}
    monkeypatch.setattr(agent_tools, "build_sample_digest", lambda config, uids, **kw: digest)
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "expression?"})
    assert "protocol_text_unavailable" not in out
    assert "could not be read" not in out["message"]


def test_no_dropped_pipeline_means_no_dropped_field(patched):
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"})
    assert "dropped" not in out
    assert "cannot be launched" not in out["message"]


def test_an_unlaunchable_answer_is_explained_not_replaced(monkeypatch):
    """A verdict naming only an atlas-only pipeline must not send the agent off to
    pick some other catalog pipeline as if selection had not run: that is a forced
    pick for a question the build path cannot answer."""
    state = {}
    out = _call_real_decide(
        monkeypatch, '{"pipelines": ["differentialabundance"], "reason": "has counts"}',
        state=state)
    assert out["verdict"] == "out_of_scope"
    assert [d["pipeline"] for d in out["dropped"]] == ["differentialabundance"]
    assert state["selection"]["dropped"] == ["differentialabundance"]
    assert "conclude(outcome='rejected')" in out["message"]
    assert "exactly as you would if this tool did not exist" not in out["message"]


def test_a_pooled_library_is_offered_with_a_question_and_nothing_built(monkeypatch):
    """Owner's ruling, 2026-10-27: each FASTQ of a prime-seq cohort is a pool of 48 samples
    barcoded at reverse transcription. rnaseq is never offered; scrnaseq is, the barcode layout
    and barcode list are asked for before anything is built, and the comparison is named as
    differentialabundance, which cannot be launched here."""
    state = {}
    out = _call_real_decide(
        monkeypatch, '{"pipelines": ["rnaseq", "differentialabundance"], '
                     '"reason": "counts, then DE", "sample_pools": true}',
        state=state, extra_pipelines={"scrnaseq": {"revision": "4.2.0"}})
    assert out["verdict"] == "chosen" and out["pipelines"] == ["scrnaseq"]
    assert out["sample_pools"] is True and state["selection"]["sample_pools"] is True
    assert state["selection"]["pipelines"] == ["scrnaseq"]
    message = out["message"]
    assert message == agent_tools._SAMPLE_POOL_NEXT_STEP
    assert "Do NOT call resolve_samples" in message and "STOP" in message
    assert "barcode layout" in message and "list of sample barcodes" in message
    assert "differentialabundance" in message and "cannot launch" in message
    assert "rnaseq would count each pool as one sample" in message
    # The dropped step still rides along as data.
    assert [d["pipeline"] for d in out["dropped"]] == ["differentialabundance"]


def test_an_unpooled_library_gets_no_pool_message(monkeypatch):
    out = _call_real_decide(
        monkeypatch, '{"pipelines": ["rnaseq"], "reason": "3\' tag counts with UMIs", '
                     '"sample_pools": false}', extra_pipelines={"scrnaseq": {"revision": "4.2.0"}})
    assert out["verdict"] == "chosen" and out["pipelines"] == ["rnaseq"]
    assert "sample_pools" not in out
    assert out["message"] == agent_tools._SELECTION_NEXT_STEP["chosen"]


def test_a_pooled_flag_on_another_pipeline_leaves_the_message_alone(monkeypatch):
    # One donor per pool: HLA typing reads the donor's alleles whatever the pooling.
    out = _call_real_decide(
        monkeypatch, '{"pipelines": ["hlatyping"], "reason": "alleles", "sample_pools": true}',
        extra_pipelines={"hlatyping": {"revision": "2.1.0"}})
    assert out["verdict"] == "chosen" and out["pipelines"] == ["hlatyping"]
    assert "sample_pools" not in out


def test_missing_question_is_a_tool_error_not_a_verdict():
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"]})
    assert out["ok"] is False
    assert "question" in out["error"]


def test_explicit_uids_with_empty_list_is_a_tool_error_not_a_verdict():
    out = _call({"kind": "explicit_uids", "uids": [], "question": "q"})
    assert out["ok"] is False
    assert "uids" in out["error"]


def test_unknown_kind_is_a_tool_error_not_a_verdict():
    out = _call({"kind": "bogus", "question": "q"})
    assert out["ok"] is False
    assert "bogus" in out["error"]


def test_accessions_are_out_of_scope_with_a_reason():
    out = _call({"kind": "accessions", "accessions": ["SRR123"], "question": "q"})
    assert out["verdict"] == "out_of_scope"
    assert "accession" in out["reason"].lower()


def test_no_pinned_search_is_out_of_scope():
    out = _call({"kind": "last_search", "question": "q"}, session={})
    assert out["verdict"] == "out_of_scope"


def test_a_cohort_over_the_cap_is_out_of_scope_naming_the_cap(patched):
    uids = [f"D.SEQ-{i}" for i in range(agent_tools.MAX_SELECTION_UIDS + 1)]
    out = _call({"kind": "explicit_uids", "uids": uids, "question": "q"})
    assert out["verdict"] == "out_of_scope"
    assert str(agent_tools.MAX_SELECTION_UIDS) in out["reason"]
    assert patched["digest"] == 0          # and it never paid for the digest


def test_digest_error_is_out_of_scope(monkeypatch, patched):
    def boom(config, uids, **kwargs):
        raise DigestError("Sample metadata fetch failed: 403")
    monkeypatch.setattr(agent_tools, "build_sample_digest", boom)
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"})
    assert out["verdict"] == "out_of_scope"
    assert "403" in out["reason"]


def test_payload_too_large_is_out_of_scope(monkeypatch, patched):
    def boom(**kwargs):
        raise PayloadTooLargeError("exceeds ceiling")
    monkeypatch.setattr(agent_tools, "build_selection_context", boom)
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"})
    assert out["verdict"] == "out_of_scope"


def test_an_unexpected_exception_is_out_of_scope_not_a_crash(monkeypatch, patched):
    def boom(**kwargs):
        raise ZeroDivisionError("nope")
    monkeypatch.setattr(agent_tools, "build_selection_context", boom)
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"})
    assert out["verdict"] == "out_of_scope"
    assert "ZeroDivisionError" in out["reason"]


def test_a_slow_digest_times_out_into_out_of_scope(monkeypatch, patched):
    import time

    def slow(config, uids, **kwargs):
        time.sleep(2)
        return DIGEST

    monkeypatch.setattr(agent_tools, "build_sample_digest", slow)
    monkeypatch.setattr(agent_tools, "DIGEST_TIMEOUT_SECONDS", 0.05)
    t0 = time.perf_counter()
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"})
    elapsed = time.perf_counter() - t0
    assert out["verdict"] == "out_of_scope"
    assert "timed out" in out["reason"].lower()
    # The actual behaviour under test: the call must return promptly once the
    # DIGEST_TIMEOUT_SECONDS deadline passes, not wait out the abandoned
    # future's 2-second sleep. A `with ThreadPoolExecutor(...) as pool:` still
    # returns the right verdict here but only after ~2s, because __exit__
    # calls shutdown(wait=True) — this bound is what catches that regression.
    assert elapsed < 1.0


def test_a_slow_selection_model_call_times_out_into_out_of_scope(monkeypatch, patched):
    """selection.decide's Bedrock call has no ceiling of its own (only botocore's
    600s read_timeout, times retries, on a daemon thread gunicorn will not reap).
    tool_select_pipeline must bound it the same way it bounds the digest build."""
    import time

    def slow_decide(**kwargs):
        time.sleep(2)
        return Verdict(kind="chosen", pipelines=["rnaseq"], reason="bulk polyA")

    monkeypatch.setattr(agent_tools.selection, "decide", slow_decide)
    monkeypatch.setattr(agent_tools, "SELECTION_MODEL_TIMEOUT_SECONDS", 0.05)
    t0 = time.perf_counter()
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"})
    elapsed = time.perf_counter() - t0
    assert out["verdict"] == "out_of_scope"
    assert "timed out" in out["reason"].lower()
    # As with the digest timeout above: the call must return promptly once the
    # SELECTION_MODEL_TIMEOUT_SECONDS deadline passes, not wait out the
    # abandoned future's 2-second sleep. A verdict-only assertion here would
    # pass against a version that still waited out the full call, which is
    # the exact bug this pattern exists to prevent.
    assert elapsed < 1.0


def test_the_verdict_is_recorded_in_state(patched):
    state = {}
    _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"}, state=state)
    assert state["selection"]["verdict"] == "chosen"
    assert state["selection"]["pipelines"] == ["rnaseq"]


def test_selection_never_sets_pipeline_key(patched):
    """resolve_samples reads state['pipeline_key'] BEFORE tool_input. Writing it
    here would make a fork the user redirects resolve on the wrong pipeline."""
    state = {}
    _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"}, state=state)
    assert "pipeline_key" not in state


def test_progress_events_are_emitted_in_order(patched):
    seen = []
    _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"},
          send_event=lambda name, payload: seen.append(name))
    assert seen == ["selection_started", "selection_evidence_ready", "selection_done"]


@pytest.mark.parametrize("tool_input", [
    {"kind": "accessions", "accessions": ["SRR123"], "question": "q"},
    {"kind": "last_search", "question": "q"},
    {"kind": "explicit_uids",
     "uids": [f"D.SEQ-{i}" for i in range(agent_tools.MAX_SELECTION_UIDS + 1)],
     "question": "q"},
], ids=["accessions", "no_pinned_search", "over_cap"])
def test_early_verdicts_still_pair_started_with_done(patched, tool_input):
    """These three exits return a verdict before the digest is ever built, but a
    verdict is still a verdict — a UI that opened a progress row on
    selection_started must not be left with an orphan selection_done."""
    seen = []
    _call(tool_input, session={}, send_event=lambda name, payload: seen.append(name))
    assert seen == ["selection_started", "selection_done"]


def test_a_malformed_call_emits_nothing(patched):
    """kind='explicit_uids' with an empty list is a tool error, not a verdict —
    it must not open a progress row that nothing will ever close."""
    seen = []
    _call({"kind": "explicit_uids", "uids": [], "question": "q"},
          send_event=lambda name, payload: seen.append(name))
    assert seen == []


def test_no_send_event_is_fine(patched):
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"},
                send_event=None)
    assert out["ok"] is True


def test_a_broken_model_config_is_out_of_scope_not_a_crash(patched):
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"},
                config=_RaisingConfig())
    assert out["verdict"] == "out_of_scope"
    assert "model" in out["reason"].lower()


def test_a_raising_send_event_does_not_crash_the_call(patched):
    def boom(name, payload):
        raise RuntimeError("websocket gone")
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"},
                send_event=boom)
    assert out["ok"] is True
    assert out["verdict"] == "chosen"


def test_a_raising_size_report_does_not_crash_the_call(monkeypatch, patched):
    class _BrokenSizeCtx:
        def to_prompt_text(self, sections=None):
            return "PAYLOAD"

        def size_report(self, sections=None):
            raise RuntimeError("size boom")

    monkeypatch.setattr(agent_tools, "build_selection_context",
                        lambda **kwargs: _BrokenSizeCtx())
    out = _call({"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"})
    assert out["ok"] is True
    assert out["verdict"] == "chosen"


def test_the_tool_is_exposed_first(_clean):
    names = [t["name"] for t in agent_tools.build_pipeline_tool_schemas(_Config())]
    assert names[0] == "select_pipeline"
    assert names[1] == "resolve_samples"


def test_the_schema_demands_a_verbatim_question():
    schema = agent_tools._SCHEMA_BY_NAME["select_pipeline"]
    props = schema["input_schema"]["properties"]
    assert schema["input_schema"]["required"] == ["kind", "question"]
    assert "verbatim" in props["question"]["description"].lower()


def test_dispatch_routes_select_pipeline(patched):
    out = json.loads(agent_tools.dispatch_pipeline_tool_call(
        config=_Config(), session={}, state={}, name="select_pipeline",
        tool_input={"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"},
        log_dir="."))
    assert out["verdict"] == "chosen"


def test_dispatch_forwards_send_event(patched):
    seen = []
    agent_tools.dispatch_pipeline_tool_call(
        config=_Config(), session={}, state={}, name="select_pipeline",
        tool_input={"kind": "explicit_uids", "uids": ["D.SEQ-1"], "question": "q"},
        log_dir=".", send_event=lambda n, p: seen.append(n))
    assert "selection_done" in seen


def test_max_iter_has_headroom_for_the_extra_tool():
    from chat_nextseek.pipeline import agent
    assert agent.MAX_ITER >= 13


def test_the_prompt_teaches_every_verdict():
    from pathlib import Path

    import chat_nextseek

    text = (Path(chat_nextseek.__file__).parent / "prompts" / "pipeline_agent.txt").read_text()
    for token in ("select_pipeline", "chosen", "fork", "refused", "out_of_scope"):
        assert token in text, f"the prompt never mentions {token!r}"
    # The skip condition is the thing most likely to be dropped in an edit, and
    # dropping it makes every named-pipeline build pay for a selection call.
    assert "named a pipeline" in text.lower()
    # The agent must not tell the user about the machinery.
    assert "Do not mention select_pipeline" in text
    # A pooled library is offered with a question, never built straight away.
    assert "sample_pools" in text and "STOP before resolve_samples" in text


def test_agent_loop_threads_send_event_into_the_tool(monkeypatch):
    """The events exist only if the loop passes the callback down."""
    from chat_nextseek.pipeline import agent

    seen = []
    captured = {}

    def fake_dispatch(*, config, session, state, name, tool_input, log_dir, send_event=None):
        captured["send_event"] = send_event
        if send_event:
            send_event("selection_started", {})
        return json.dumps({"ok": True, "verdict": "chosen", "pipelines": ["rnaseq"]})

    class _Client:
        def __init__(self):
            self.n = 0

        def chat_with_tools(self, *, messages, tools, system, model, **kwargs):
            self.n += 1
            if self.n == 1:
                return {"content": [{"type": "tool_use", "id": "t1",
                                     "name": "select_pipeline",
                                     "input": {"kind": "explicit_uids",
                                               "uids": ["D.SEQ-1"], "question": "q"}}]}
            return {"content": [{"type": "text", "text": "Using nf-core/rnaseq."}]}

    class _Cfg:
        LOG_DIR = "."
        PIPELINE_LAUNCH_MODE = "luria"

        def get_agent_model(self, key):
            return _Client(), "m", None

        def _load_prompt(self, name):
            return "prompt {catalog} {launch_mode}"

    monkeypatch.setattr(agent, "dispatch_pipeline_tool_call", fake_dispatch)
    monkeypatch.setattr(agent, "catalog_for_prompt", lambda: "CATALOG")

    session = {}
    agent.start(session, _Cfg(), user_query="which isoforms change?",
                send_event=lambda n, p: seen.append(n))
    assert captured["send_event"] is not None
    assert "selection_started" in seen


def test_agent_start_without_send_event_still_works(monkeypatch):
    """The CC bridge calls start() with no callback; that must stay legal."""
    from chat_nextseek.pipeline import agent
    import inspect

    sig = inspect.signature(agent.start)
    assert sig.parameters["send_event"].default is None
    sig2 = inspect.signature(agent.handle_turn)
    assert sig2.parameters["send_event"].default is None


def test_the_tool_and_the_prompt_describe_the_atlas_as_it_is_not_as_rna_only():
    """The atlas holds RNA, DNA-variant, HLA, chromatin and methylation pipelines; text saying the
    tool covers only RNA would steer the model to second-guess a DNA verdict as normal fallback."""
    from pathlib import Path
    import chat_nextseek
    desc = next(t["description"] for t in agent_tools.PIPELINE_TOOL_SCHEMAS if t["name"] == "select_pipeline")
    prompt = (Path(chat_nextseek.__file__).parent / "prompts" / "pipeline_agent.txt").read_text()
    for text in (desc, prompt):
        low = text.lower()
        assert "only rna" not in low and "only covers rna" not in low
        assert all(word in low for word in ("rna", "dna variant", "hla", "chromatin", "methylation"))
        assert "cannot judge" in low


def test_an_atlas_miss_is_kept_as_data_with_no_user_sentence_at_selection_time(monkeypatch):
    """The sentence is added where the built pipeline is known, so it is never false here."""
    state = {}
    out = _call_real_decide(
        monkeypatch, '{"pipelines": ["bacass"], "reason": "bacterial isolate assembly"}', state=state)
    assert out["verdict"] == "out_of_scope"
    assert state["selection"]["atlas_miss"] == {"pipelines": ["bacass"]}
    assert agent_tools._ATLAS_MISS_NEXT_STEP.strip() not in out["message"]


def test_a_basis_atlas_decline_stores_a_truthy_miss(monkeypatch):
    state = {}
    out = _call_real_decide(
        monkeypatch, '{"pipelines": [], "reason": "nothing does Hi-C", "basis": "atlas"}', state=state)
    assert out["verdict"] == "out_of_scope"
    assert state["selection"]["atlas_miss"]          # {"pipelines": []} is truthy
    assert agent_tools._ATLAS_MISS_NEXT_STEP.strip() not in out["message"]


def test_a_prefixed_or_cased_atlas_key_is_not_a_miss(monkeypatch):
    for name in ("nf-core/rnaseq", " RNAseq "):
        state = {}
        out = _call_real_decide(monkeypatch, '{"pipelines": ["%s"], "reason": "bulk"}' % name, state=state)
        assert out["verdict"] == "chosen" and out["pipelines"] == ["rnaseq"]
        assert "atlas_miss" not in state["selection"]


def test_a_chosen_atlas_pipeline_carries_no_miss(monkeypatch):
    out = _call_real_decide(monkeypatch, '{"pipelines": ["rnaseq"], "reason": "bulk"}')
    assert "atlas_miss" not in out
