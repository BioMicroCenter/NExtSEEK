#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pydantic>=2,<3", "jsonschema>=4,<5"]
# ///
"""Render a reviewable HTML report from a nessie_tests run + a validated triage.

Inputs
------
  manifest.json  what the harness recorded          (from fetch_run.py)
  turns.json     routing + full engine calls        (from fetch_run.py)
  corpus.json    every case expectation             (nessie_tests/corpus.json)
  triage.json    YOUR analysis: verdicts, findings, gaps, next steps. Validated against the
                 triage form (NessieAI/tests/nessie_tests/output_skill/triage.py) before
                 anything renders: a malformed triage, or a verdict for a case the run
                 does not hold, exits 2 with every problem named.

Everything a reviewer needs to judge a case ends up in that one case's record:
each turn's query, how it routed and why, the exact call the engine ran (cypher
with bound parameters, or the full REST request body), what came back, and how
that landed against the asserted criteria. The mechanical join is done here; the
judgement lives in triage.json. See examples/triage.json.

Output is ONE self-contained HTML file. No external assets, no network fetches.
By default it omits <!doctype>/<html>/<body> because the Artifact publisher
supplies them; pass --standalone for a complete document to open or send.

The page is rendered ONLY from a data object validated against schema/review.schema.json
(extra or missing fields exit 2 before anything is written), which is embedded in the page
with a fingerprint. scripts/check_page.py proves a page came from here; publish nothing else.

Usage
-----
    uv run build_report.py --run ./run-2026-07-24 \
        --repo /path/to/dev-v3-merge \
        --triage ./triage.json \
        --out ./report.html
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import pathlib
import re
import sys
from collections import Counter
from html import escape as html_escape

# This script lives in .claude/skills/nessie-run-review/scripts/, so the repo root is
# four levels up; the triage form lives in the importable package.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[4]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import review_data  # noqa: E402
from NessieAI.tests.nessie_tests.output_skill.common import FormError  # noqa: E402
from NessieAI.tests.nessie_tests.output_skill.triage import load_triage  # noqa: E402

TPL_DEFAULT = pathlib.Path(__file__).resolve().parent.parent / "templates" / "report.html.tpl"
# limits.py lives in the harness package, reached from the repo root.
LIMITS_DEFAULT = pathlib.Path(__file__).resolve().parents[4] / "NessieAI" / "tests" / "nessie_tests" / "limits.py"

VERDICTS = {"pass", "real", "drift", "policy", "masked", "notrun"}

# What an UNTRIAGED case is called. Only `failed` defaults to `real`, and the
# report captions the `real` tally "real product defects" — so the previous
# `"pass" if status == "passed" else "real"` filed a provider outage, a stale
# known_fail expectation and a case that evaluated zero criteria as product bugs.
# Every mapping below is the verdict SKILL.md's status table already tells a human
# to reach for; the tool now writes the same answer by default.
#
#   error + outage   the fallback chain 503'd before the turn ran, so nothing was
#                    tested. `notrun`, per SKILL.md — not `real` (no product
#                    behaviour was exercised) and not `drift` (the assertion is fine).
#   error            a dead endpoint or five consecutive poll failures. The harness
#                    observed nothing, which is `notrun` too; it still fails the
#                    gate, which is `gate_failed`'s job and not the verdict's.
#   skipped          the harness never issued a request for this case at all.
#   xpass            a known_fail that passed. The expectation is stale: drift.
#   no_assertions    the case evaluated zero criteria. Proving nothing is drift.
#
# An unknown status still falls through to `real`, which is the fail-safe
# direction: a status this map has not heard of should be loud.
DEFAULT_VERDICT = {
    "passed": "pass",
    "failed": "real",
    "error": "notrun",
    "skipped": "notrun",
    "xpass": "drift",
    "no_assertions": "drift",
}


def default_verdict(entry) -> str:
    if entry.get("outage"):
        return "notrun"
    return DEFAULT_VERDICT.get(entry.get("status"), "real")


def harness_dir(repo):
    """The harness package inside the checkout at `repo`.

    `NessieAI/tests/nessie_tests/` since the NessieAI move. A checkout from
    before it holds the harness at `nessie_tests/`, and an old run is often
    reported against the tree it ran on, so that layout is tried second.
    """
    repo = pathlib.Path(repo)
    new = repo / "NessieAI" / "tests" / "nessie_tests"
    for cand in (new, repo / "nessie_tests"):
        if cand.is_dir():
            return cand
    return new


def load_graph_limit_sentinels(repo):
    """`GRAPH_LIMIT_SENTINELS` read from the tree being reported on.

    It used to be the literal `250` in the META block — the cap the corpus ran
    under in 2026-07, 20x below the current 5000 — so every report built since
    flagged the wrong row counts as LIMIT hits and missed every real one. The
    number now comes from `nessie_tests/limits.py`, which is dependency-free
    precisely so it can be read from anywhere, and it moves when the cap moves.

    `--repo` first, because the report describes THAT tree's corpus; the copy
    beside this script is the fallback for a skill checked out on its own.
    """
    for p in (harness_dir(repo) / "limits.py", LIMITS_DEFAULT):
        if p.exists():
            spec = importlib.util.spec_from_file_location("_nessie_limits", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod.GRAPH_LIMIT_SENTINELS
    sys.exit(f"cannot find the harness limits.py under {repo} or beside this script")

def lj(p):
    return json.loads(pathlib.Path(p).read_bytes().decode("utf-8", errors="replace"))


def flatten(cat):
    out = {}
    for fam in cat.get("families", {}).values():
        for v in fam.get("variants", []):
            out[v["id"]] = v
    return out


def norm(s):
    return (s or "").strip().replace("—", "-").replace("�", "-").lower()


def task_key(task_id):
    """A task id in one form: the pull has 32 hex without hyphens, the manifest hyphenated."""
    return str(task_id).replace("-", "").lower()


def turn_defs(entry, variants, cgroups, tasks=()):
    """The declared turns of a case. Consistency groups keep their queries elsewhere.

    A case outside the corpus (a production extra) has no declaration: its turns come from the
    manifest's own per-turn records, matched to the pulled turns by task id, which carry the query.
    """
    v = variants.get(entry["id"], {})
    if v.get("turns"):
        return [{"label": t.get("label", ""), "query": t.get("query", ""),
                 "criteria": [{"f": c["field"], "op": c["op"], "v": c.get("value")}
                              for c in t.get("pass_criteria", [])]}
                for t in v["turns"]]
    g = cgroups.get(entry["id"])
    if g:
        return [{"label": f"q{i+1}", "query": q, "criteria": []}
                for i, q in enumerate(g.get("queries", []))]
    if v or g:
        return []
    by_task = {task_key(t["task_uuid"]): t for t in tasks if t.get("task_uuid")}
    ids = [m.get("task_id") for m in entry.get("turns_meta") or [] if m.get("task_id")] or entry.get("task_ids") or []
    out = []
    for i, tid in enumerate(ids):
        src = by_task.get(task_key(tid))
        if src is None:
            continue
        out.append({"label": f"q{i+1}", "query": src.get("q") or "", "criteria": [], "task": src.get("id"),
                    **{k: src[k] for k in CARRY if src.get(k) is not None}})
    return out


# `reply` is the chatter's final answer — the thing the user actually reads. It is
# carried because a criterion can only ever check what someone thought to assert,
# and stale criteria are the main reason a run needs reviewing at all. Seeing the
# answer next to the call that produced it is what lets a reviewer judge a case the
# corpus scored wrongly in either direction.
CARRY = ("route", "src", "why", "mode", "aplan", "ameta", "gplan", "gmeta",
         "rplan", "model", "cost", "status", "reply",
         # The turn's router plus engine cost, summed by fetch_run.py with the
         # harness's rule, and whether any of its models fell back.
         "turn_cost", "turn_cost_partial", "fell_back")


def align(flat_turns, tasks):
    """Greedily match each declared turn to its task, forward-only.

    Forward-only matters: query text repeats across variants ("Find mice treated
    with NDMA" appears in several), so a global text lookup mis-assigns. Walking
    both sequences in execution order keeps each occurrence with its own case,
    and lets leading tasks from an earlier run be skipped.
    """
    i = matched = 0
    for t in flat_turns:
        if "task" in t:   # already joined by task id (a case outside the corpus)
            matched += 1
            continue
        want = norm(t["query"])[:60]
        j = i
        while j < len(tasks) and norm(tasks[j].get("q"))[:60] != want:
            j += 1
        if j < len(tasks):
            src = tasks[j]
            t["task"] = src.get("id")
            for k in CARRY:
                if src.get(k) is not None:
                    t[k] = src[k]
            i = j + 1
            matched += 1
    return matched


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--triage", required=True)
    ap.add_argument("--cases", action="append", default=[],
                    help="probe/--cases file whose INLINE variants are not in the corpus. "
                         "Repeatable. Without it a probe run renders with no turns, no "
                         "criteria and no engine call, because the corpus does not contain "
                         "its variants.")
    ap.add_argument("--template", default=str(TPL_DEFAULT))
    ap.add_argument("--out", required=True)
    ap.add_argument("--standalone", action="store_true",
                    help="emit a complete HTML document (for opening locally or sending); "
                         "omit when publishing via the Artifact tool, which supplies the skeleton")
    a = ap.parse_args()

    run, repo = pathlib.Path(a.run), pathlib.Path(a.repo)
    manifest = lj(run / "manifest.json")
    tasks = lj(run / "turns.json")
    try:
        triage, converted = load_triage(a.triage, entry_ids=[e["id"] for e in manifest["entries"]])
    except FormError as e:
        print("\n".join(e.problems), file=sys.stderr)
        sys.exit(2)
    for c in converted:
        print(f"triage: CONVERTED {c}")

    # ONE source since 2026-08-04. It used to read the vendored catalog and the
    # superseded overlay file and merge them here, so this script had to reproduce
    # `corpus.merged`'s override rule to describe the right case. corpus.json has
    # one definition per id, retired ones included -- and reading those matters,
    # because an OLD manifest can name a case retired since.
    corpus_raw = lj(harness_dir(repo) / "corpus.json")
    variants = flatten(corpus_raw)
    # A --cases run is driven by variants defined INLINE in the probe file, which
    # `corpus.select_cases` returns at run time but which never enter the corpus. The
    # report joins each manifest entry to its declared turns via this dict, so without
    # the probe file every inline case renders empty: no query, no criteria, no call.
    #
    # Applied AFTER the corpus load, not before: an inline definition is what the run
    # actually drove, so where a probe redefines a corpus id the probe wins.
    for cf in a.cases:
        variants.update(flatten(lj(pathlib.Path(cf))))
    cgroups = {g["id"]: g for g in corpus_raw.get("consistency_groups", [])}

    verdicts = triage.get("verdicts", {})
    cases, flat_turns = [], []
    for e in manifest["entries"]:
        tds = turn_defs(e, variants, cgroups, tasks)
        flat_turns.extend(tds)
        tri = verdicts.get(e["id"], {})
        verdict = tri.get("verdict") or default_verdict(e)
        if verdict not in VERDICTS:
            sys.exit(f"unknown verdict {verdict!r} for {e['id']}")
        cases.append({
            "id": e["id"], "family": e["family"], "status": e["status"],
            "route": e.get("route"), "engine": e.get("engine"), "elapsed": e.get("elapsed_s"),
            "failed": e.get("failed_criteria", []), "xfail": e.get("expected_fail", False),
            # Carried so the record is self-describing AND so rehydrate_report.py can
            # rebuild a manifest that still gates the same way. `outage` in
            # particular: without it a rebuild turns a gate-exempt provider outage
            # back into a gate-failing error.
            "outage": e.get("outage", False), "cost": e.get("cost"),
            # With `cost`, or a rebuilt manifest presents a floor as the whole spend.
            "cost_partial": e.get("cost_partial", False),
            "fallback_turns": e.get("fallback_turns", 0),
            # The per-turn records `fallback_turns` counts, so a rebuilt manifest's
            # fallback line and its count agree, and the sent-turn count the pull
            # needs to spot a turn with no task id.
            "turns_meta": e.get("turns_meta", []),
            "turns_sent": e.get("turns_sent", 0),
            "route_source": e.get("route_source"),
            "route_sources": e.get("route_sources", []),
            "reason": e.get("reason", ""),
            "turns": tds, "verdict": verdict, "head": tri.get("head"),
            "observed": tri.get("observed"), "note": tri.get("note"),
        })

    matched = align(flat_turns, tasks)
    print(f"turn->task alignment: {matched}/{len(flat_turns)} declared turns matched a task")
    for t in flat_turns:
        if "task" not in t:
            print(f"  never ran: {t['query'][:60]!r}")

    for c in cases:
        run_turns = [t for t in c["turns"] if t.get("task")]
        c["task"] = run_turns[-1]["task"] if run_turns else None
        gm = next((t.get("gmeta") for t in reversed(c["turns"]) if t.get("gmeta")), None)
        c["gcount"] = (gm or {}).get("count")

    coverage = triage.get("coverage")
    if not coverage:
        ran = Counter(e["family"] for e in manifest["entries"])
        # Active definitions only: a retired case cannot be run, so counting it
        # in the denominator would report permanent under-coverage.
        corpus = Counter(v["family"] for v in variants.values()
                         if v.get("status", "active") == "active")
        coverage = [[f, corpus.get(f, 0) or ran.get(f, 0), ran.get(f, 0)]
                    for f in sorted(set(corpus) | set(ran))]

    status = Counter(c["status"] for c in cases)
    # An outage is an `error`, so counting `error` alone put it in the `errored`
    # tile toned `drift` — "the assertion is stale, the product is fine" — which is
    # precisely the mis-read the flag exists to prevent. It gets its own tile, toned
    # `mute` because it is not a product result at all, and `errored` now counts the
    # infrastructure faults that really do have to be answered for.
    #
    # `xpass` and `no_assertions` had no tile whatsoever: they sat inside "cases
    # run" and nowhere else, so a run with five vacuous cases just showed five fewer
    # passes and no explanation. Both count as REAL failures in
    # `runner._is_real_failure`, hence the `real` tone — the corpus is out of step
    # with what the harness can observe, and that is the run's problem to fix.
    outaged = sum(1 for c in cases if c.get("outage"))
    stats = triage.get("stats") or [
        {"n": len(cases), "label": "cases run"},
        {"n": status.get("passed", 0), "label": "passed", "tone": "pass"},
        {"n": status.get("failed", 0), "label": "failed", "tone": "real"},
        {"n": sum(1 for c in cases if c["status"] == "error" and not c.get("outage")),
         "label": "errored", "tone": "drift"},
        {"n": outaged, "label": "provider outages", "tone": "mute"},
        {"n": status.get("xpass", 0), "label": "xpass", "tone": "real"},
        {"n": status.get("no_assertions", 0), "label": "asserted nothing", "tone": "real"},
        {"n": f"{100*sum(r[2] for r in coverage)/max(1,sum(r[1] for r in coverage)):.1f}%",
         "label": "of corpus", "tone": "mute"},
    ]

    title = triage.get("title", "nessie_tests run review")
    reframe = triage.get("reframe", "")
    # A `--max-usd` run that stopped looks like a complete smaller run unless the page says so.
    if manifest.get("budget_stop"):
        not_run = manifest.get("not_run") or []
        reframe = (f"<b>{html_escape(manifest['budget_stop'])}.</b> Not run ({len(not_run)}): "
                   f"{html_escape(', '.join(not_run) or 'none')}<br>{reframe}")
    data = {
        "schema_version": review_data.SCHEMA_VERSION,
        "header": {"title": title, "eyebrow": triage.get("eyebrow", ""),
                   "headline": triage.get("headline", ""), "subhead": triage.get("subhead", ""),
                   "runroot": triage.get("runroot", "/app/outputs/<run>")},
        "meta": {"runline": triage.get("runline", []), "stats": stats,
                 "reframe": reframe,
                 "coverage_lede": triage.get("coverage_lede"),
                 # The CURRENT cap, taken from limits.py rather than frozen here. A triage may
                 # still pin an older one to review a run that really was capped at 250.
                 "graph_limit": triage.get("graph_limit", max(load_graph_limit_sentinels(repo))),
                 "title": title,
                 # notes_id keys browser-local autosave; bump it per run so two reports never
                 # share a notes store
                 "notes_id": triage.get("notes_id", pathlib.Path(a.run).name),
                 "notes_file": triage.get("notes_file", "nessie-notes")},
        "cases": cases, "turns": tasks,
        "findings": triage.get("findings", []), "coverage": coverage,
        "gaps": triage.get("gaps", []), "next": triage.get("next", []),
    }
    bad = review_data.problems(data)
    if bad:
        print("review data fails schema/review.schema.json, nothing written:\n  " + "\n  ".join(bad[:30]),
              file=sys.stderr)
        sys.exit(2)

    tpl = pathlib.Path(a.template).read_text(encoding="utf-8")
    html = review_data.render(data, tpl, standalone=a.standalone)
    if (left := set(re.findall(r"__[A-Z]+__", tpl)) - review_data.PLACEHOLDERS):
        sys.exit(f"template has placeholders the generator does not fill: {sorted(left)}")

    pathlib.Path(a.out).write_text(html, encoding="utf-8")
    print(f"wrote {a.out} ({len(html)} bytes){'  [standalone document]' if a.standalone else ''}")
    print(f"  cases {len(cases)}  verdicts {dict(Counter(c['verdict'] for c in cases))}")
    withcall = sum(1 for c in cases for t in c["turns"] if t.get("aplan") or t.get("gplan"))
    print(f"  turns carrying a graph/REST call: {withcall}")
    unjudged = [c for c in cases if c["status"] != "passed" and c["id"] not in verdicts]
    if unjudged:
        # Names the default each one got. A blanket "(defaulted to 'real')" was
        # both wrong and reassuring in the wrong direction now that an outage
        # defaults to `notrun` and a vacuous case to `drift`.
        by_verdict = Counter(c["verdict"] for c in unjudged)
        print(f"  WARNING {len(unjudged)} non-passing cases have no triage entry "
              f"(defaults applied: {dict(by_verdict)}): {[c['id'] for c in unjudged][:6]}")


if __name__ == "__main__":
    main()
