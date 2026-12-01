#!/usr/bin/env python3
"""The parameter-choice eval: on real cohorts, does choose_params set the parameters a curator
expects, and ask where it should?

Each case in `param_choice_cases.json` names a cohort from `groundtruth_cohorts.json`, a question,
the values a curator expects (`expected`) and the parameters it should ask about rather than set
(`must_ask`). The eval builds each cohort's digest against the live instance, makes the same call
production makes (`pipeline.param_choice.decide`, on the `pipeline_agent` model), and grades:

  - an expected parameter is correct when the choice sets exactly that value; an expected value
    equal to the menu default is correct when the choice leaves it alone;
  - a must_ask parameter is correct when the choice asks about it and does not set it;
  - every other change is listed for review, not counted against the run.

Cases stay unverified until a person who knows the cohort fills in and checks `expected`; the
summary reports verified and unverified cases separately and the headline counts verified ones only.

It calls a model and reads production-shaped data, so it costs money and its outputs stay out of
git (`demo-output-*/` is ignored). Run it in the app container:

    docker compose exec -T nextseek uv run python /app/NessieAI/chat_nextseek/evals/run_param_choice_eval.py
    docker compose exec -T nextseek uv run python /app/NessieAI/chat_nextseek/evals/run_param_choice_eval.py --case 250605SHO --repeats 3
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from chat_nextseek.config import ChatConfig
from chat_nextseek.pipeline import param_choice
from chat_nextseek.pipeline.sample_digest import DigestError
from chat_nextseek.seqera.param_menu import menu_params

sys.path.insert(0, str(Path(__file__).resolve().parent))
from demo_cohort_real import build_real_digest  # noqa: E402

EVALS_DIR = Path(__file__).resolve().parent
CASES_PATH = EVALS_DIR / "param_choice_cases.json"
GROUNDTRUTH_PATH = EVALS_DIR / "groundtruth_cohorts.json"
DEFAULT_OUTPUT_DIR = EVALS_DIR / "demo-output-param-choice"

#: The first N of a cohort's UIDs, sorted: the same cap the data-fit eval uses, for the same reason.
SAMPLE_CAP = 10


def _cohort_uids(groundtruth: list[dict], study: str, analysis: str) -> list[str]:
    for cohort in groundtruth:
        if cohort["study"] == study and cohort["analysis"] == analysis:
            return sorted(cohort["uids"])[:SAMPLE_CAP]
    raise KeyError(f"{study}::{analysis} is not in {GROUNDTRUTH_PATH.name}")


def grade(case: dict[str, Any], choice: param_choice.ParamChoice, defaults: dict[str, Any]) -> dict[str, Any]:
    checks = []
    for name, want in (case.get("expected") or {}).items():
        got = choice.changes.get(name, {}).get("value", defaults.get(name))
        checks.append({"param": name, "kind": "expected", "want": want, "got": got, "ok": got == want})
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
    parser.add_argument("--repeats", type=int, default=1,
                        help="Ask each case N times; a case passes only if it passes every time.")
    args = parser.parse_args()

    spec = json.loads(args.cases.read_text())
    pipeline = spec["pipeline"]
    defaults = {name: p.get("default") for name, p in menu_params(pipeline).items()}
    cases = [c for c in spec["cases"] if not args.case or c["id"] in args.case]
    groundtruth = json.loads(GROUNDTRUTH_PATH.read_text())

    config = ChatConfig()
    client, model, budget = config.get_agent_model("pipeline_agent")
    args.output_dir.mkdir(parents=True, exist_ok=True)

    results = []
    digests: dict[tuple[str, str], dict] = {}
    for case in cases:
        key = (case["study"], case["analysis"])
        try:
            uids = _cohort_uids(groundtruth, *key)
            if key not in digests:
                digests[key] = build_real_digest(config, uids=uids)
        except (KeyError, DigestError) as exc:
            print(f"  [ERROR] {case['id']}: {exc}")
            results.append({"id": case["id"], "error": str(exc)})
            continue
        payload = param_choice.build_payload(
            pipeline, digests[key],
            {"n_samples": len(uids), "read_layout": "not known yet; read it from the digest"})
        runs = []
        for i in range(args.repeats):
            started = time.monotonic()
            choice = param_choice.decide(client=client, model=model, budget=budget, pipeline_key=pipeline,
                                         payload=payload, question=case["question"])
            runs.append({"repeat": i, "seconds": round(time.monotonic() - started, 1),
                         "choice": choice.to_dict(), "raw": choice.raw, **grade(case, choice, defaults)})
        passed = all(r["all_ok"] for r in runs)
        results.append({"id": case["id"], "verified": bool(case.get("verified")), "passed": passed,
                        "payload_chars": len(payload), "runs": runs})
        print(f"  {'PASS' if passed else 'FAIL'} {case['id']}{'' if case.get('verified') else ' (unverified)'}")

    verified = [r for r in results if r.get("verified")]
    summary = {
        "pipeline": pipeline, "model": model, "repeats": args.repeats,
        "verified": {"n": len(verified), "passed": sum(1 for r in verified if r["passed"])},
        "unverified": {"n": sum(1 for r in results if "verified" in r and not r["verified"]),
                       "passed": sum(1 for r in results if "verified" in r and not r["verified"] and r["passed"])},
        "errors": [r["id"] for r in results if "error" in r],
    }
    (args.output_dir / "results.json").write_text(json.dumps(results, indent=1))
    (args.output_dir / "summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
