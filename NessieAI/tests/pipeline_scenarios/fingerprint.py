"""sha256 over everything that decides routing and pipeline choice (spec §4.2).

Covered, as INPUTS groups them: the routing code (the BAML RouteQuery function and its client,
the route capabilities, the router package, the family labels and taxonomy version the router reads from corpus.json, not its variants), the pipeline
agent's prompt, tool schemas, loop and catalog, what builds its first message (the chat memory, the
results helpers, and this runner's session and parser plan), the selection prompt and atlases, the parameter-choice prompt and menus, and the code
that builds both payloads (digest, metadata, protocols, schemas, param checks).
The replay serves the recorded router decision and model answers, so this hash is the only
guard on all of it. Not covered: the model id (it is kept in summary.json and each row, so a
swap is visible) and the code that runs after the model answers, which replay runs for real.

A recorded tape is valid only for the fingerprint it was recorded under: a changed input
means the model might now answer differently, so CI fails until a paid run re-records.
`files()` keeps a sha256 per input as well (the run's summary.json, each row and each recorded
fixture carry it), so a failed replay names the files that changed (`changed`).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
#: The harness corpus. Only what the router reads of it is hashed (see corpus_projection).
CORPUS = "NessieAI/tests/nessie_tests/corpus.json"
#: The key the corpus projection's hash goes under in files().
CORPUS_KEY = CORPUS + "#families"
_CHAT = "NessieAI/chat_nextseek/src/chat_nextseek/"
INPUTS: tuple[str, ...] = (
    # Routing: the replay serves the recorded decision, so these are its only guard.
    "NessieAI/dmac_assistant/baml_src/router.baml",       # RouteQuery and the types it takes
    "NessieAI/dmac_assistant/baml_src/clients.baml",      # the client RouteQuery names
    "NessieAI/dmac_assistant/build_context/route_capabilities.json",
    "NessieAI/dmac_assistant/src/dmac_assistant/router/*.py",
    "NessieAI/router/router.py",
    "NessieAI/router/router_context.py",
    "NessieAI/router/laya.py",
    "NessieAI/router/laya_common.py",
    "NessieAI/router/laya_options.json",
    "NessieAI/router/policy.py",
    "NessieAI/router/posterior_selector.py",
    "NessieAI/router/followup.py",
    "NessieAI/router/family_labels.py",
    "NessieAI/router/baml_introspect.py",
    "NessieAI/router/run_done.py",
    # What the model sees when it chooses a pipeline: prompts, tool schemas, the loop, the atlas
    # and the catalog.
    _CHAT + "prompts/pipeline_agent.txt",
    _CHAT + "pipeline/selection.py",
    _CHAT + "pipeline/selection_context.py",
    _CHAT + "pipeline/agent_tools.py",
    _CHAT + "pipeline/agent.py",
    # What start() puts in the agent's first message: the chat's earlier turns (chat_memory), the pinned
    # search's summary (helpers/results), and the session and parser plan the runner builds them from.
    _CHAT + "chat_memory.py",
    _CHAT + "helpers/results.py",
    "NessieAI/tests/pipeline_scenarios/run.py",
    _CHAT + "seqera/catalog.py",
    _CHAT + "seqera/nfcore_rna_atlas.json",
    _CHAT + "seqera/nfcore_dna_atlas.json",
    _CHAT + "seqera/nfcore_other_atlas.json",
    _CHAT + "seqera/input_kinds.py",
    _CHAT + "seqera/nfcore_param_atlas.json",
    # What the parameter-choice call sees: its prompt and check, and each pipeline's menu.
    _CHAT + "pipeline/param_choice.py",
    _CHAT + "seqera/param_menu.py",
    _CHAT + "seqera/param_menus/*.json",
    # The code that builds the selection payload from the cohort's metadata, protocols and schemas.
    _CHAT + "pipeline/sample_digest.py",
    _CHAT + "reports/metadata.py",
    _CHAT + "reports/protocols.py",
    _CHAT + "seqera/nfcore_atlas.py",
    _CHAT + "seqera/nfcore_schema.py",
    _CHAT + "seqera/pipeline_params.py",
    _CHAT + "seqera/schema_check.py",
    _CHAT + "reports/templates/nfcore/*.json",
    "NessieAI/tests/chat_nextseek/fixtures/nfcore/*.nextflow_schema.json",
    "NessieAI/tests/chat_nextseek/fixtures/nfcore/*.schema_input.json",
)


def corpus_projection() -> dict:
    """What family_labels.corpus_snapshot reads of the corpus: each family's description and the
    taxonomy version. The corpus's variants (the harness's own stories) are not routing input, so
    adding one must not invalidate a recording. Standard library only, so record.py runs on the host."""
    payload = json.loads((REPO / CORPUS).read_text(encoding="utf-8"))
    families = payload.get("families") or {}
    return {"taxonomy_version": str(payload.get("taxonomy_version") or payload.get("version") or "nessie_corpus_v1"),
            "families": {str(k): str((v or {}).get("description") or "") for k, v in sorted(families.items())}}


def current() -> str:
    h = hashlib.sha256()
    h.update(json.dumps(corpus_projection(), sort_keys=True).encode())
    h.update(b"\0")
    for pattern in INPUTS:
        for path in sorted(REPO.glob(pattern)):
            h.update(str(path.relative_to(REPO)).encode())
            h.update(b"\0")
            h.update(path.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


def files() -> dict[str, str]:
    """A sha256 per input (repo-relative path -> hex), and one for the corpus projection under
    CORPUS_KEY. current() is the hash over the same bytes; this says which of them moved."""
    out = {CORPUS_KEY: hashlib.sha256(json.dumps(corpus_projection(), sort_keys=True).encode()).hexdigest()}
    for pattern in INPUTS:
        for path in sorted(REPO.glob(pattern)):
            out[str(path.relative_to(REPO))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def changed(recorded: dict[str, str]) -> list[str]:
    """The inputs whose hash differs from `recorded`, or that were added or removed since, sorted."""
    now = files()
    return sorted(k for k in set(now) | set(recorded) if now.get(k) != recorded.get(k))
