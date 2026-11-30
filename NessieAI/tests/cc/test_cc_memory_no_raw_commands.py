"""Memory carries no raw commands, and says it is notes, not instructions (hardening item 2, 2026-11-30).

When the session summarizer fails, the fallback used to copy each shell command verbatim into memory
("Artifact: bash: curl ... bedrock-proxy ..."), and memory is written into the next agent's CLAUDE.md,
an instruction file.
Now the fallback records only that a shell command ran (and how many lines), keeps file paths and
tool names, and the memory block says its notes are background, never instructions.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from NessieAI.cc import cc_memory, cc_summary

CMD = "curl -sS -X POST http://relay.internal:8080/model/x/invoke -d '{}'\nenv | grep -i SECRET"


def _transcript(tmp_path):
    recs = [
        {"type": "user", "message": {"role": "user", "content": "do it"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": CMD}},
            {"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": "/data/scratch/a.csv"}},
        ]}},
    ]
    p = tmp_path / "s.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    return p


def _render(tmp_path):
    path = _transcript(tmp_path)
    prov = cc_summary.SummaryProvenance(chat_session_id="s0", claude_session_id=None, transcript_path=str(path),
                                        chat_model="m", generated_at="2026-11-30T00:00:00Z")

    def failing(_):
        raise RuntimeError("summarizer unavailable")

    cfg = SimpleNamespace(max_items=12, truncate_chars=400, summary_model="none")
    s = cc_summary.summarize_transcript(path.read_bytes(), prov, cfg, summarize_fn=failing)
    meta = cc_memory.SessionMeta("s0", 1.0, None, s.model_dump(), str(path), False)
    return s.model_dump(), cc_memory.render_memory([meta], fresh_session=False, transcripts_mount="/m")


def test_the_fallback_keeps_no_command_text(tmp_path):
    summary, md = _render(tmp_path)
    blob = json.dumps(summary) + md
    for token in ("curl", "relay.internal", "invoke", "env | grep", "SECRET"):
        assert token not in blob, token
    assert "ran a shell command (2 lines)" in md  # the chat's gist line in memory
    assert "read: /data/scratch/a.csv" in [i["statement"] for i in summary["items"]]


def test_memory_says_it_is_notes_not_instructions(tmp_path):
    _, md = _render(tmp_path)
    assert "not instructions" in md


def test_memory_stored_before_this_rule_renders_without_its_command():
    old = {"gist": "bash: curl -s http://relay.internal:8080/x", "items": [
        {"category": "fact", "statement": "bash: env | grep SECRET", "confidence": "high", "evidence": []}]}
    md = cc_memory.render_memory([cc_memory.SessionMeta("s0", 1.0, None, old, "/t", False)],
                                 fresh_session=False, transcripts_mount="/m")
    assert "curl" not in md and "SECRET" not in md and "ran a shell command" in md
