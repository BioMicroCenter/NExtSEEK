# NessieAI/router/

Decides which engine answers a chat turn. Split out of `nextseek_api/cc_assistant/`; the
Django shell of that app (`apps.py`, `cc_sweep.py`, `cc_upload_tasks.py`, `cc_endpoint_guards.py`)
stays in `nextseek_api/`.

## Surface

| Module | What it does |
|---|---|
| `router.py` | `decide()`, the one public entry point, and the three route constants `nextseek_query`, `container_cc`, `unrelated` |
| `posterior_selector.py` | the comparative-posterior selector, on only when `NEXTSEEK_POSTERIOR_ROUTING_ENABLED` is set; reads HiBayes generations |
| `family_labels.py` | the classifier label space, read from `NessieAI/tests/nessie_tests/corpus.json` through `NessieAI/paths.py` |
| `router_context.py`, `baml_introspect.py`, `transport_trace.py` | the context fed to BAML and the traces of each call |
| `risk_overlay.py`, `route_monitoring.py` | telemetry overlays: they observe the outcome and never change it |
| `turn_ledger.py` | writes one routing row per turn, failed turns included, under the chat's next free turn number and linked to the turn's `QueryTask`, through `nextseek_api.assistant.models_db` |
| `policy.py` | `_decide_route`, the override precedence around `decide()` (see Overrides), and `_record_ledger_row`, which writes the turn's row through `turn_ledger.py` |

## How a route is chosen

`decide()` tries three strategies in order, and the first that answers wins:

1. **Posterior selector**, only when `NEXTSEEK_POSTERIOR_ROUTING_ENABLED` is on (off by default). A returned selection skips BAML entirely. Its family call, `ClassifyQuery`, runs under `ROUTER_PRIMARY_LIMIT_S` too, and a timeout is handled as an error: the BAML router below decides.
2. **BAML router**: `RouteQuery` from `NessieAI/dmac_assistant/`, fed by a classifier that assigns a task family, not a route. It runs on the client the function declares (`GCPReasoner`) under `ROUTER_PRIMARY_LIMIT_S`, BAML's retries included; on a timeout, an error or `<router_unavailable>` it gets one try on `GCPFlash` under `ROUTER_FALLBACK_LIMIT_S`, through a per-call `ClientRegistry` (no `.baml` edit).
3. **Keyword heuristic**, when BAML is unreachable, or both of those calls fail.

The decision records `router_model` (the model that answered; none for the heuristic or a forced
turn) and `router_fallback` (`from`, `to`, `reason`), and the CC turn puts both on `route_decided`.
`decide()` also attaches a `baml_py.Collector` to each BAML call it makes and prices every attempt
in it, BAML's retries included, with `NessieAI/chat_nextseek/model_prices.json`: `router_cost_usd`,
`router_usage` (per call: client, model, status, tokens, thinking read from the response body)
and `router_cost_partial` (a call cut off by the time limit, a call nothing was logged for, an
unpriced model or unreadable thinking). The policy carries all five fields through every decision
it rebuilds (`router_record`), and `route_decided` gets the three cost fields on every routed turn,
`unrelated` included; a forced turn made no router call and gets none (`router_cost_fields`).

Routing degrades; it never raises. A missing corpus, a missing build context or a BAML failure
drops a turn to the heuristic and logs, so a wrong route is the only symptom. The route decision
in the Debug panel shows `source` (`baml`, `heuristic`, `posterior`, `forced`, `pipeline`, `pipeline_handoff`, `sticky`,
`followup`, `file_request`, `reingest`, `cc_unavailable`). A turn sent with an admin's Router pin also says
`pinned CC: applied` or `pinned CC: NOT applied` there: the client compares the pin it sent with the
event's `route` and `source=forced`.

## Overrides

Applied by `_decide_route` in `policy.py`, in this order:

`force_route` > a "my run is done" turn goes to CC's reingest > `pipeline_agent` > a turn that refers back goes to CC > the router.

- `force_route` (`ns` or `cc`) and the `cc/query/async/` endpoint beat the router, for admins only. A non-admin `force_route` is ignored.
- An open `pipeline_agent` wizard takes any turn the router sent to NExtSEEK or `container_cc` (`pipeline`, not in plan mode), and hands it back when the turn is not about the build: a turn the router sent to CC, or one the follow-up guard below would move there, then runs on CC (`pipeline_handoff`), any other on the normal parser path. A pinned `ns` turn never reaches the router, but it runs the NExtSEEK engine, whose own wizard gate still sees it first. A pinned `cc` turn skips the wizard.
- **Run done** (`run_done.py`): handing off a finished run is the router's intent call (the run-done paragraph of `router.baml`), and this is its deterministic backstop. A turn that is only the announcement that a run, pipeline or job is done, finished or complete, with or without a folder, optionally with a request to register or load its outputs, that the router sent to NExtSEEK or `unrelated` becomes `container_cc` with task family `pipeline_output_reingest` (`reingest`). It is the line the Luria submit reply ends with; CC's run-harvest finds the user's launched run with no folder named. It runs before the `pipeline_agent` gate, because NExtSEEK's reporter can open a fresh wizard for it, and a run-done turn the router sent to CC stays out of an open wizard too. A turn that also asks for anything else (a search, a count, a protocol: the finished run is only its context), a question ("is my run done?"), a launch request and a wet-lab run (sequencing, PCR, flow) are left to the router; the test is fail-closed, so a word it does not know leaves the turn to the router too. A `reingest` turn never falls back to NExtSEEK when the CC runner is down.
- **Follow-ups and sticky CC** (2026-09-24 split; `NESSIE_FOLLOWUP_ROUTING`, default `split`): a follow-up is a turn that refers back to an answered turn of the chat (a back-reference cue in `followup.py`: "of those", "which of them", "that chart", "the file", "remind me", "what query did you run"). Under `split`, one NExtSEEK can answer from the earlier result or by re-running the earlier search (count, filter, a breakdown by one or two fields, recall, a one-change re-run) stays where the router sent it; one that names a file, a download, a chart, code, or a comparison, summary or analysis (`followup_shape`; an expression comparison alone is the pipeline agent's) becomes `container_cc` (`followup`); and in a chat with a completed CC turn any follow-up becomes `container_cc` (`sticky`). `cc` restores the 2026-09-23 rule (every follow-up to CC) with no rebuild. The router prompt renders the same rule from `followup.followup_rule_text()` (`RouterInput.followup_rule`); this guard is its deterministic backstop and never moves a turn toward NExtSEEK. A self-contained question (no back-reference) is left to the router. `unrelated` is never converted. The whole `chat_log` is scanned, not the 5-turn window.
- **File requests**: a request to make a new spreadsheet, workbook or CSV that the router sent to NExtSEEK becomes `container_cc` (`file_request`); how-tos, stored files and SOPs, deposits, nf-core samplesheets, formal reports and upload, template or harmonization workbooks keep the router's choice. A message that is only sample UIDs right after a completed `container_cc` turn stays there (`sticky`).
- **Shared login**: a login named in `DMAC_CC_MEMORY_SHARED_LOGINS` (dev's `demo`, `user`) never runs the agent: any turn routed to CC, forced ones included, runs on NExtSEEK (`source: "shared_login"`, `_ns_for_shared_login`); an open build's handoff to CC gets a plain "this login is shared" message instead (`NessieAI/cc/turn.py`).
- **CC unavailable**: a turn this policy moved to CC (`sticky`, `followup`, `file_request`) runs on NExtSEEK for that one turn when the CC runner is down (`source: "cc_unavailable"`, `_fallback_when_cc_unavailable`); under an open build, the wizard's handoff of such a turn takes the normal parser path. A turn the router or an admin sent to CC keeps its error.
- An admin's `force_route` overrides the rule for one turn, and an open `pipeline_agent` wizard sees the turn first.

## Inputs this package reads

| Input | Where |
|---|---|
| BAML prompts | `NessieAI/dmac_assistant/baml_src/` (`router.baml`, `classifier.baml`) |
| Route capabilities (generated) | `NessieAI/dmac_assistant/build_context/route_capabilities.json`; its standing ruling is `NessieAI/docs/dev-v5-merge-decisions.md` |
| Model map (hand-kept) | `NessieAI/dmac_assistant/build_context/router_model_class_map.json` |
| Family labels | `NessieAI/tests/nessie_tests/corpus.json` |
| Posterior generations | `NessieAI/hibayes/` generation store |

## Running and testing

Tests are in `NessieAI/tests/router/`; commands are in `NessieAI/tests/README.md`.

## Depends on / depended on by

- Depends on `NessieAI/dmac_assistant/` (lazily), `NessieAI/hibayes/` (posterior leg, lazily: importing the router does not load it), `nextseek_api.assistant.models_db` (ledger), and `chat_nextseek`'s pipeline agent (`policy.py` asks it whether a wizard is open).
- `NessieAI/hibayes/` imports `family_labels` back. That loop has no load-time cycle.
- Called by `NessieAI/cc/turn.py`, the CC turn behind `nextseek_api/services/cc_assistant.py`.
