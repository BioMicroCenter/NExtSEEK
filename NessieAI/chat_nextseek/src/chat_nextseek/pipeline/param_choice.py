"""Choose an nf-core run's parameters from the cohort's own evidence.

Like pipeline selection (``selection.py``), this is one stateless model call kept out of
the pipeline agent's conversation: the evidence (the cohort's metadata summary and the full
text of its protocols) is large, and carrying it in the agent's history would cost it again
on every later turn. The call reads the pipeline's parameter menu (``seqera/param_menus/``):
every scientific parameter, its default, and the reasons to change it. It returns only the
parameters it changes, each with its reason and the evidence it relied on, plus the
questions the user must answer.

Every proposal is checked against the menu before it reaches the agent: a parameter the
menu does not list, a value of the wrong type, a file path (only the user can give one) or
a change with no reason is dropped and reported. Nothing in this module raises: any failure
becomes a ``ParamChoice`` with ``ok`` false, and the agent builds the run from the defaults
and its own reading, as it did before this call existed.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from ..seqera.param_menu import coerce_value, load_menu, render_menu
from ..seqera.pipeline_params import load_pipeline_context
from .selection_context import render_digest

#: More changes than this is not a choice, it is a model rewriting the run.
MAX_CHANGES = 25

SYSTEM_PROMPT = """You choose the launch parameters of an nf-core pipeline run for a working scientist.

You will be given, in order:

  1. PARAMETER MENU: every parameter you may set, with the default the run uses, its type,
     what it does, its risk, and the known reasons, with the evidence that shows them, to
     change it.
  2. SAMPLE DIGEST: what is known about THESE samples: their metadata (library strategy and
     selection, sequencing type, kit, instrument, read lengths, species, source) and the full
     text of any protocol documents attached to them.
  3. RUN: the samples in this run and their read layout.

Then the scientist's QUESTION.

Start from every default. Change a parameter only when the digest or the question gives a
reason to, and say which: quote or name the field, protocol passage or words of the question.
A reason listed in the menu is a known one, not the only one; a different reason is fine when
the evidence supports it. Do not change a parameter to restate its default, and do not change
one because a value "might help" without evidence. The one exception is a must_choose parameter
whose evidence points to its default: send that value with its reason, so it counts as chosen.

Read the protocol text closely: the library kit, whether only the 3' end of transcripts is
sequenced, UMIs and where they sit in the read, spike-ins, rRNA depletion or poly(A)
selection, and the instrument are often stated only there.

Risk matters. A "silent" parameter set wrongly does not fail the run: it gives a confident
wrong result. When the evidence for a silent parameter is ambiguous, conflicting or missing,
do not choose: ask. A parameter marked ask_only is a file path nobody can derive: never give it
a value; when the evidence says it is needed, ask for it. A parameter marked must_choose must
end with a value: set it from the evidence, or ask; never leave it to its default.

Respond with ONLY a single JSON object, no markdown fence, no text around it:

{"changes": [{"param": "<menu name>", "value": <value of the menu's type>, "reason": "<why, one sentence>", "evidence": "<the field, passage or words it rests on>"}],
 "asks": [{"param": "<menu name>", "question": "<what to ask the scientist, plainly>", "why": "<what in the evidence raised it>"}],
 "summary": "<one sentence on what this run changes from the defaults, or that it keeps them>"}

Both lists may be empty. A value of null means the parameter's null option."""

USER_TEMPLATE = """{payload}

## QUESTION

{question}

Respond with ONLY the JSON object described in your instructions."""

#: The digest's notice when protocol text is missing, worded for this call.
UNAVAILABLE_ADVICE = (
    "Where a silent parameter depends on how the library was built (a 3' tag kit, UMIs, "
    "spike-ins, rRNA depletion), the metadata alone cannot settle it: ask rather than "
    "choose, and say the protocol text was unavailable."
)

_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.MULTILINE)


@dataclass
class ParamChoice:
    ok: bool
    #: param -> {"value", "reason", "evidence"}, values already in the menu's type.
    changes: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: [{"param", "question", "why"}]
    asks: list[dict[str, Any]] = field(default_factory=list)
    #: Proposals refused by the menu check, each as "param: why".
    dropped: list[str] = field(default_factory=list)
    summary: str = ""
    error: str = ""
    raw: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "changes": self.changes, "asks": self.asks, "dropped": self.dropped,
                "summary": self.summary, "error": self.error}


def failed(error: str, raw: str = "") -> ParamChoice:
    return ParamChoice(ok=False, error=error, raw=raw)


def run_facts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """What the samplesheet says about the run: how many samples and runs, and their read layout."""
    samples = [str(r.get("sample") or "") for r in rows if r.get("sample")]
    paired = sum(1 for r in rows if str(r.get("fastq_2") or "").strip())
    single = sum(1 for r in rows if str(r.get("fastq_1") or "").strip() and not str(r.get("fastq_2") or "").strip())
    facts: dict[str, Any] = {"n_samples": len(set(samples)), "n_rows": len(rows)}
    if paired or single:
        facts["read_layout"] = {"paired_end_rows": paired, "single_end_rows": single}
    else:
        facts["read_layout"] = "not known yet (FASTQs are filled in at launch); read it from the digest"
    strands = sorted({str(r.get("strandedness")) for r in rows if r.get("strandedness")})
    if strands:
        facts["strandedness"] = strands
    return facts


def build_payload(pipeline_key: str, digest: dict[str, Any], facts: dict[str, Any]) -> str:
    return "\n\n".join([
        render_menu(pipeline_key),
        render_digest(digest, unavailable_advice=UNAVAILABLE_ADVICE),
        "## RUN\n" + json.dumps(facts, indent=1),
    ])


def _extract_json_object(text: str) -> dict[str, Any]:
    stripped = _FENCE.sub("", text or "").strip()
    if not stripped:
        raise ValueError("empty response")
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        start, end = stripped.find("{"), stripped.rfind("}")
        if start == -1 or end <= start:
            raise ValueError(f"no JSON object in response: {stripped[:200]!r}") from None
        parsed = json.loads(stripped[start:end + 1])
    if not isinstance(parsed, dict):
        raise ValueError(f"response is not a JSON object: {type(parsed).__name__}")
    return parsed


def check_proposals(pipeline_key: str, parsed: dict[str, Any], raw: str = "") -> ParamChoice:
    """Hold the model's answer to the menu: keep what is valid, report what is not."""
    menu = load_menu(pipeline_key)
    if menu is None:
        return failed(f"{pipeline_key} has no parameter menu", raw)
    params = menu["params"]
    template = load_pipeline_context(pipeline_key).get("params") or {}
    changes_in = parsed.get("changes")
    asks_in = parsed.get("asks")
    if not isinstance(changes_in, list) or not isinstance(asks_in, list):
        return failed("'changes' and 'asks' must both be lists", raw)
    if len(changes_in) > MAX_CHANGES:
        return failed(f"the model proposed {len(changes_in)} changes, which is not a choice", raw)

    choice = ParamChoice(ok=True, summary=str(parsed.get("summary") or "").strip(), raw=raw)
    for item in changes_in:
        if not isinstance(item, dict):
            choice.dropped.append(f"{item!r}: not an object")
            continue
        name = str(item.get("param") or "").strip()
        spec = params.get(name)
        if spec is None:
            choice.dropped.append(f"{name or '(unnamed)'}: not in the {pipeline_key} menu")
            continue
        if name in choice.changes:
            choice.dropped.append(f"{name}: proposed twice; the first is kept")
            continue
        if spec.get("ask_only"):
            choice.dropped.append(f"{name}: a file path only the user can give; ask for it instead")
            continue
        reason = str(item.get("reason") or "").strip()
        if not reason:
            choice.dropped.append(f"{name}: no reason given")
            continue
        value, why = coerce_value(spec, item.get("value"))
        if why:
            choice.dropped.append(f"{name}: {item.get('value')!r} {why}")
            continue
        narrowed = template.get(name) or {}
        if narrowed.get("type") == "enum" and value not in (narrowed.get("allowed") or []):
            # The schema allows it, but the launcher only offers the template's subset.
            choice.dropped.append(f"{name}: {value!r} is not offered here (choose from {narrowed.get('allowed')})")
            continue
        # Restating a default is no change, except for a must_choose parameter, where the default
        # backed by evidence is the choice that keeps configure_run from asking.
        if value == spec.get("default") and "must_choose" not in spec:
            continue
        choice.changes[name] = {"value": value, "reason": reason,
                                "evidence": str(item.get("evidence") or "").strip()}
    for item in asks_in:
        if not isinstance(item, dict) or not str(item.get("question") or "").strip():
            choice.dropped.append(f"ask {item!r}: no question")
            continue
        name = str(item.get("param") or "").strip()
        if name and name not in params:
            choice.dropped.append(f"ask about {name}: not in the {pipeline_key} menu")
            continue
        choice.asks.append({"param": name or None, "question": str(item["question"]).strip(),
                            "why": str(item.get("why") or "").strip()})
    return choice


def decide(*, client, model: str, budget: int | None, pipeline_key: str, payload: str,
           question: str) -> ParamChoice:
    """Ask one model, once, and hold its answer to the menu. Never raises."""
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": USER_TEMPLATE.format(payload=payload, question=question)},
    ]
    try:
        resp = client.chat(model=model, temperature=0, messages=messages, thinking_budget=budget)
    except Exception as exc:  # noqa: BLE001 - any failure degrades, none propagates
        return failed(f"the parameter model call failed: {exc}")
    raw = getattr(resp, "content", None) or ""
    try:
        parsed = _extract_json_object(raw)
    except (ValueError, json.JSONDecodeError) as exc:
        return failed(f"the parameter model did not return usable JSON: {exc}", raw)
    try:
        return check_proposals(pipeline_key, parsed, raw)
    except Exception as exc:  # noqa: BLE001
        return failed(f"checking the proposals failed: {type(exc).__name__}: {exc}", raw)
