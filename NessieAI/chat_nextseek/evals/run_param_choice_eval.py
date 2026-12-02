#!/usr/bin/env python3
"""The parameter-choice eval: on real and test cohorts, does choose_params set the parameters a
curator expects, and ask where it should?

Cases come from two places:

  - `param_choice_cases.json`: hand-written cases. Each names a pipeline, a cohort (a
    groundtruth cohort `STUDY::ANALYSIS` from `groundtruth_cohorts.json`, or a test cohort
    `test::<name>` from `NessieAI/tests/pipeline_scenarios/test_cohorts.json`), a question, the
    values a curator expects (`expected`) and the parameters it should ask about rather than set
    (`must_ask`). A case counts only once a person has checked it and set `verified`.
  - the owner-ruled pipeline-scenario stories (`NessieAI/tests/pipeline_scenarios/stories/`): every
    ruled story with one acceptable pipeline, a built launch and `launch.must_match` settings becomes
    a verified case. Parameters only the user can supply (the template's `required_user_params`) are
    left out: configure_run asks for those, not choose_params. A parameter the cases file's
    `cohort_asks` names for the story's cohort becomes must_ask: the story's value is where the
    conversation ends once the user answers. `--no-stories` skips them.

The eval builds each cohort's digest against the live instance (a test cohort only on a stack it
was uploaded to), makes the same call production makes (`pipeline.param_choice.decide`, on the
`pipeline_agent` model), and grades:

  - an expected parameter is correct when the choice sets exactly that value; an expected value
    equal to the menu default is correct when the choice leaves it alone; `{"includes": [...]}`
    is correct when the comma-separated value contains each name;
  - a must_ask parameter is correct when the choice asks about it and does not set it;
  - every other change is listed for review, not counted against the run.

It calls a model and reads production-shaped data, so it costs money and its outputs stay out of
git (`demo-output-*/` is ignored). Run it in the app container:

    docker compose exec -T nextseek uv run python /app/NessieAI/chat_nextseek/evals/run_param_choice_eval.py --dry-run
    docker compose exec -T nextseek uv run python /app/NessieAI/chat_nextseek/evals/run_param_choice_eval.py --pipeline methylseq --repeats 3
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

EVALS_DIR = Path(__file__).resolve().parent
REPO = EVALS_DIR.parents[2]
sys.path.insert(0, str(EVALS_DIR))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from chat_nextseek.pipeline import param_choice  # noqa: E402
from chat_nextseek.seqera.param_menu import has_menu, menu_params  # noqa: E402
from chat_nextseek.seqera.user_params import required_user_params  # noqa: E402

CASES_PATH = EVALS_DIR / "param_choice_cases.json"
DEFAULT_OUTPUT_DIR = EVALS_DIR / "demo-output-param-choice"

#: The first N of a cohort's UIDs, sorted: the same cap the data-fit eval uses, for the same reason.
SAMPLE_CAP = 10


def _stories():
    from NessieAI.tests.pipeline_scenarios import stories
    return stories


def story_cases(cohort_asks: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """A verified case per ruled story that pins launch settings on one menu pipeline.

    ``cohort_asks`` (from the cases file) names, per cohort, parameters the call must ask about rather
    than set: the story's launch value is where the conversation ends once the user has answered, so on
    that cohort the parameter moves from ``expected`` to ``must_ask``."""
    cohort_asks = cohort_asks or {}
    out = []
    for story in _stories().load_stories():
        must = (story.launch or {}).get("must_match") or {}
        if not (story.ruled and story.launch.get("built") and must and len(story.acceptable) == 1
                and len(story.acceptable[0]) == 1):
            continue
        pipeline = story.acceptable[0][0]
        if not has_menu(pipeline):
            continue
        user_only = {s["name"] for s in required_user_params(pipeline)}
        asks = [p for p in (cohort_asks.get(story.cohort) or {}).get("params") or [] if p in must]
        expected = {k: v for k, v in must.items() if k not in user_only and k not in asks}
        if expected or asks:
            out.append({"id": f"story:{story.id}", "pipeline": pipeline, "cohort": story.cohort,
                        "question": story.question, "expected": expected, "must_ask": asks,
                        "verified": True, "notes": f"owner-ruled story {story.id}"})
    return out


def cohort_uids(cohort: str) -> list[str]:
    return sorted(_stories().cohort_uids(cohort))[:SAMPLE_CAP]


def _matches(want: Any, got: Any) -> bool:
    if isinstance(want, dict) and "includes" in want:
        names = {x.strip() for x in str(got or "").split(",") if x.strip()}
        return set(want["includes"]) <= names
    if isinstance(want, str) and got is not None:
        return str(got) == want      # a string-typed menu entry may hold "50" where a story says "50"
    return got == want


def grade(case: dict[str, Any], choice: param_choice.ParamChoice, defaults: dict[str, Any]) -> dict[str, Any]:
    checks = []
    for name, want in (case.get("expected") or {}).items():
        got = choice.changes.get(name, {}).get("value", defaults.get(name))
        checks.append({"param": name, "kind": "expected", "want": want, "got": got, "ok": _matches(want, got)})
    asked = {a.get("param") for a in choice.asks}
    for name in case.get("must_ask") or []:
        ok = name in asked and name not in choice.changes
        checks.append({"param": name, "kind": "must_ask", "asked": name in asked,
                       "set_anyway": name in choice.changes, "ok": ok})
    graded = set(case.get("expected") or {}) | set(case.get("must_ask") or [])
    return {
        "checks": checks,
        "all_ok": choice.ok and all(c["ok"] for c in checks),
        "other_changes": {k: v for k, v in choice.changes.items() if k not in graded},
        "other_asks": [a for a in choice.asks if a.get("param") not in graded],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", type=Path, default=CASES_PATH)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--case", action="append", default=None, help="Run only these case ids (repeatable).")
    parser.add_argument("--pipeline", action="append", default=None, help="Run only these pipelines (repeatable).")
    parser.add_argument("--no-stories", action="store_true", help="Leave out the owner-ruled story cases.")
    parser.add_argument("--verified-only", action="store_true", help="Run only the cases a person has checked.")
    parser.add_argument("--dry-run", action="store_true", help="List the cases and stop; no model calls.")
    parser.add_argument("--repeats", type=int, default=1,
                        help="Ask each case N times; a case passes only if it passes every time.")
    args = parser.parse_args()

    case_file = json.loads(args.cases.read_text())
    cases = case_file["cases"]
    if not args.no_stories:
        cases += story_cases(case_file.get("cohort_asks"))
    cases = [c for c in cases if (not args.case or c["id"] in args.case)
             and (not args.pipeline or c["pipeline"] in args.pipeline)
             and (not args.verified_only or c.get("verified"))]
    if args.dry_run:
        for c in cases:
            print(f"  {c['id']:40} {c['pipeline']:20} {c['cohort']:24} "
                  f"{'verified' if c.get('verified') else 'unverified':10} {json.dumps(c.get('expected'))}")
        print(f"{len(cases)} cases")
        return 0

    from chat_nextseek.config import ChatConfig
    from chat_nextseek.pipeline.sample_digest import DigestError
    from demo_cohort_real import build_real_digest

    config = ChatConfig()
    client, model, budget = config.get_agent_model("pipeline_agent")
    args.output_dir.mkdir(parents=True, exist_ok=True)

    results = []
    digests: dict[str, dict] = {}
    for case in cases:
        pipeline = case["pipeline"]
        defaults = {name: p.get("default") for name, p in menu_params(pipeline).items()}
        try:
            uids = cohort_uids(case["cohort"])
            if not uids:
                raise KeyError(f"{case['cohort']} has no UIDs on this stack")
            if case["cohort"] not in digests:
                digests[case["cohort"]] = build_real_digest(config, uids=uids)
        except (KeyError, DigestError) as exc:
            print(f"  [ERROR] {case['id']}: {exc}")
            results.append({"id": case["id"], "pipeline": pipeline, "error": str(exc)})
            continue
        payload = param_choice.build_payload(
            pipeline, digests[case["cohort"]],
            {"n_samples": len(uids), "read_layout": "not known yet; read it from the digest"})
        runs = []
        for i in range(args.repeats):
            started = time.monotonic()
            choice = param_choice.decide(client=client, model=model, budget=budget, pipeline_key=pipeline,
                                         payload=payload, question=case["question"])
            runs.append({"repeat": i, "seconds": round(time.monotonic() - started, 1),
                         "choice": choice.to_dict(), "raw": choice.raw, **grade(case, choice, defaults)})
        passed = all(r["all_ok"] for r in runs)
        results.append({"id": case["id"], "pipeline": pipeline, "verified": bool(case.get("verified")),
                        "passed": passed, "payload_chars": len(payload), "runs": runs})
        print(f"  {'PASS' if passed else 'FAIL'} {case['id']}{'' if case.get('verified') else ' (unverified)'}")

    def _tally(rows):
        return {"n": len(rows), "passed": sum(1 for r in rows if r["passed"])}

    scored = [r for r in results if "error" not in r]
    summary = {
        "model": model, "repeats": args.repeats,
        "verified": _tally([r for r in scored if r["verified"]]),
        "unverified": _tally([r for r in scored if not r["verified"]]),
        "by_pipeline": {p: _tally([r for r in scored if r["pipeline"] == p and r["verified"]])
                        for p in sorted({r["pipeline"] for r in scored})},
        "errors": [r["id"] for r in results if "error" in r],
    }
    (args.output_dir / "results.json").write_text(json.dumps(results, indent=1))
    (args.output_dir / "summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
