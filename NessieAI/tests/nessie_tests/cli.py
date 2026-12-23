from __future__ import annotations
import argparse
import urllib.error
from pathlib import Path
from NessieAI.tests.nessie_tests import runner, http_driver

_CORPUS = Path(__file__).resolve().parent / "corpus.json"


EXIT_CODES = """exit codes
  0  the run completed
  1  a normal run had real failures (--bayesian never returns this: in a paired
     run a wrong answer is the measurement, not a gate failure)
  2  bad arguments. Owned by argparse, which is why no abort below reuses it:
     a wrapper that retried "the budget code" would loop forever on a typo.
  3  the --max-usd ceiling stopped the run. MONEY WAS SPENT. A normal run lists
     the cases not run in its manifest and report.html. Under --bayesian every
     completed arm is on disk; rerun with a higher --max-usd and --resume.
  4  --bayesian: refused, --out already holds a paired run. Nothing was billed.
  5  --bayesian: the preflight refused the run -- the server did not honour
     force_route, or its image emits no ns_run_root event. The preflight's own
     probe turn WAS sent, so one turn was billed; no paired arm was.
  6  --bayesian: refused, the corpus changed under a --resume. Nothing was billed.
  7  --bayesian: could not talk to --base-url. Any completed arms are on disk.
  8  --bayesian: refused, --resume was given but --out holds no paired run to
     continue. Nothing was billed.
  9  --tier full: refused, the bundle reader cannot read here (on the host,
     Django is not installed), or it reads a different instance's database from
     the one --base-url names. Nothing was billed. Run it in the app container of
     the instance --base-url names.
"""

# Its own code, not 1: 1 means "the product failed a case", and this run never
# asked the product anything.
EXIT_BUNDLE_READER_UNAVAILABLE = 9

# The default per-turn deadline. It is a named constant so the parser's help and
# this module agree on one value; it is NOT how the mutual-exclusion checks tell a
# supplied flag from a default one. Comparing `a.full_timeout != 600.0` cannot:
# `--full-timeout 600` is indistinguishable from silence and slipped straight
# through. `_supplied_flags` answers that question directly.
FULL_TIMEOUT_DEFAULT_S = 600.0


class _NotSupplied:
    """Sentinel for "argparse never saw this flag on the command line"."""

    def __repr__(self) -> str:
        return "<not supplied>"


_NOT_SUPPLIED = _NotSupplied()

# The two mutual-exclusion lists, as (flag name, parser dest). Named here rather
# than inline so the refusal messages and the supplied-ness probe cannot drift
# apart, and so the order the flags are reported in is fixed.
_SELECTION_FLAGS = (
    ("--tier", "tier"), ("--scope", "scope"), ("--sample", "sample"),
    ("--seed", "seed"), ("--family", "family"), ("--variant", "variant"),
    ("--consistency", "consistency"),
)
_PAIRED_ONLY_FLAGS = (
    ("--resume", "resume"), ("--full-timeout", "full_timeout"),
)
# The route and parser forces of a normal run. `--bayesian` forces both routes
# itself, so it refuses these as it refuses a second selection source.
_FORCE_FLAGS = (
    ("--force-route", "force_route"), ("--force-parser-mode", "force_parser_mode"),
    ("--prompt-variant", "prompt_variant"),
)


def _supplied_flags(argv) -> set[str]:
    """The dests the operator actually typed, whatever value they typed.

    Value-based exclusion is not the same question and got the answer wrong in
    both directions: `--bayesian --tier route` was ACCEPTED (route is the default
    value, so nothing looked conflicting) and bought a ~322-arm full-depth paid
    run for an operator who had explicitly asked for the cheap tier; on the other
    side `--full-timeout 600` on a normal run was accepted and silently ignored.

    Answered by re-parsing the same argv through a parser whose watched defaults
    are a sentinel: anything still holding the sentinel was not supplied. That
    delegates every parsing rule -- `--tier=full`, prefix abbreviations, `store_true`
    -- to argparse instead of re-implementing them over raw argv. `set_defaults`
    is argparse's own public API for this, and the sentinel is deliberately not a
    `str`, so argparse's string-default conversion and `choices` checks never see
    it. The first parse in `main` has already accepted this argv, so this parse
    cannot be the one that errors.
    """
    watched = {dest for _name, dest in _SELECTION_FLAGS + _PAIRED_ONLY_FLAGS + _FORCE_FLAGS}
    p = build_parser()
    p.set_defaults(**{d: _NOT_SUPPLIED for d in watched})
    seen = p.parse_args(argv)
    return {d for d in watched if getattr(seen, d) is not _NOT_SUPPLIED}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="nessie_tests", description="Router-aware assistant e2e harness",
                                epilog=EXIT_CODES,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base-url", required=True, help="e.g. http://localhost:8000")
    p.add_argument("--tier", choices=["route", "full"], default="route")
    p.add_argument("--scope", choices=["specific", "all"], default="specific")
    p.add_argument("--family", default=None)
    p.add_argument("--variant", default=None)
    p.add_argument("--user", default="demo")
    p.add_argument("--password", default="demopassword")
    p.add_argument("--pace", type=float, default=0.0,
                   help="Seconds to sleep between the TURNS of one multi-turn case. It does "
                        "not pace between cases, and under --bayesian it does not pace "
                        "between the two arms of a pair or between pairs.")
    p.add_argument("--consistency", action="store_true", default=False,
                   help="Run the #33 consistency groups (auto-on for --tier full)")
    p.add_argument("--sample", type=float, default=1.0,
                   help="Fraction of selected variants to run, sampled per family (e.g. 0.1 for a tenth). Default 1.0 = all.")
    p.add_argument("--seed", type=int, default=0, help="Deterministic sampling seed.")
    p.add_argument("--out", type=Path, default=None,
                   help="Output directory. Default nessie_out, or nessie_out_bayes under "
                        "--bayesian, which keeps a paired run out of a normal run's directory.")
    p.add_argument("--bayesian", action="store_true", default=False,
                   help="PAID, ~254 arms / ~316 turns. Paired dual-route run over the corpus's "
                        "is_bayesian selection (127 variants today): each is driven down BOTH engines, "
                        "NS then CC, interleaved per question, with the router forced out. "
                        "Full depth, every case, no sampling. Needs a STAFF account, since "
                        "force_route is silently dropped for anyone else. Budget it with "
                        "--max-usd and resume it with --resume.")
    p.add_argument("--max-usd", type=float, default=None,
                   help="Run-level USD ceiling; exit 3 when it stops the run. A normal run starts "
                        "no further case once spent + reserve would pass it (reserve: $0.50 or the "
                        "dearest case so far), so one unusually dear case can still pass it; a turn "
                        "with no observed cost counts $0.50. Every turn's router and engine cost, "
                        "NS and CC, counts toward it. Under --bayesian it is cumulative across "
                        "resumes, keeps every completed arm, and a turn whose cost was not "
                        "observed adds nothing.")
    p.add_argument("--spend-file", type=Path, default=None,
                   help="Normal run with --max-usd only. Carries the spend across the runs of one "
                        "launch. It must exist: start it as {\"spent\": 0, \"largest\": 0}. A "
                        "missing or unreadable one stops the run.")
    p.add_argument("--resume", action="store_true", default=False,
                   help="--bayesian only. Continue the paired run in --out: every (variant, arm) "
                        "already recorded there is skipped rather than repaid.")
    p.add_argument("--full-timeout", type=float, default=FULL_TIMEOUT_DEFAULT_S,
                   help="--bayesian only. Per-turn deadline in seconds for full-depth turns.")
    p.add_argument("--force-route", choices=["ns", "cc"], default=None,
                   help="Normal run only. Force every turn to one engine instead of the "
                        "router. Admin-only server side: a non-superuser's value is dropped "
                        "silently. The route criteria are stripped, as on any forced arm.")
    p.add_argument("--force-parser-mode", choices=["graph", "api"], default=None,
                   help="Normal run only, with --force-route ns. Evaluation only: force the "
                        "NS parser to the graph or the API path. Honoured only for a "
                        "superuser on a server that sets NEXTSEEK_EVAL_PARSER_FORCE=1, and "
                        "ignored without a word otherwise.")
    p.add_argument("--prompt-variant", choices=list(runner.PROMPT_VARIANTS), default=None,
                   help="Normal run only, with --force-route ns. Evaluation only: run every turn "
                        "on that alternative prompt set (chat_nextseek/prompts/variants/<name>/), "
                        "with or without --force-parser-mode. Same gate as --force-parser-mode; "
                        "the turn's debug.prompt_variant says whether it landed.")
    return p


def _run_bayesian(a, auth, supplied) -> int:
    """The paired dual-route run. Split out of `main` so the abort paths read as
    one unit and `main` stays a dispatcher over two unrelated run shapes."""
    # `is_bayesian` IS the selection. Accepting a second selection source would
    # make "what ran" depend on two things at once.
    #
    # Keyed on SUPPLIED-ness, not on value: `--bayesian --tier route` names the
    # default value, so a value comparison saw no conflict and let it through --
    # a full-depth ~322-arm paid run for an operator who asked for the cheap tier.
    #
    # --family and --variant are in this list even though the plan omitted them:
    # --scope defaults to "specific", so `--bayesian --family reporting` cleared
    # the whole check and was then SILENTLY IGNORED. --consistency is here for the
    # same reason: `run_paired` has no consistency-group parameter at all, so it
    # was accepted and dropped on the floor. --cases is not, because this branch's
    # parser has no such flag (run_suite takes cases_path; nothing exposes it) and
    # argparse already rejects it as unrecognized.
    conflicting = [name for name, dest in _SELECTION_FLAGS if dest in supplied]
    if conflicting:
        build_parser().error(
            f"--bayesian selects on the corpus's is_bayesian flag and cannot be "
            f"combined with {', '.join(conflicting)}.")
    forced = [name for name, dest in _FORCE_FLAGS if dest in supplied]
    if forced:
        build_parser().error(
            f"--bayesian forces both routes itself and cannot be combined with "
            f"{', '.join(forced)}.")

    from NessieAI.tests.nessie_tests import bayes_manifest, bayesian, preflight
    try:
        m = bayesian.run_paired(
            base_url=a.base_url, auth_header=auth, out_dir=a.out,
            # Named, not left to `run_paired`'s default, so both run shapes
            # resolve the corpus by the same rule. The paired run fingerprints
            # this file and refuses a `--resume` onto a different one.
            corpus_path=_CORPUS,
            max_usd=a.max_usd, resume=a.resume,
            full_timeout_s=a.full_timeout, pace_s=a.pace)
    # Six aborts, six exit codes, none of them 0, 1 or 2. They share nothing an
    # operator would act on: the first spent real money and left resumable work on
    # disk, three of the rest refused before a single turn was billed, one refused
    # after the preflight's single probe turn, and each has a different remedy. A
    # single code would force a wrapper script to parse English out of stdout to
    # tell "raise the ceiling and continue" from "you are on the wrong account" --
    # and 2 in particular is argparse's own usage error, so a wrapper that retried
    # on "the budget code" would loop forever on a mistyped flag if the budget
    # code were 2.
    except bayesian.BudgetExceeded as e:
        print("nessie: budget ceiling reached, run stopped (exit 3).")
        print(f"nessie: {e}")
        print(f"nessie: {a.out}/{bayes_manifest.MANIFEST_NAME} holds every completed "
              f"arm. Rerun the SAME command with a higher --max-usd and --resume; "
              f"completed arms are skipped, not repaid.")
        return 3
    except bayesian.PriorRunWouldBeOverwritten as e:
        print("nessie: refused, nothing was billed (exit 4).")
        print(f"nessie: {e}")
        return 4
    except bayesian.NoRunToResume as e:
        print("nessie: refused the resume, nothing was billed (exit 8).")
        print(f"nessie: {e}")
        return 8
    # NOT "nothing was billed". The preflight drives a REAL forced-NS turn against
    # the endpoint, and a turn keeps billing after the harness stops polling it
    # (http_driver.py:96-98 vs cc_assistant.py:352-366) -- which is exactly why
    # the normal run's cost line below reports `unmeasured` rather than $0.00.
    # Claiming $0 here would be the one claim `manifest.cost_summary` refuses to
    # make. One probe turn was sent; the run's ~322 arms were not.
    # The BASE class, so both refusals land here: a dropped force_route and an
    # endpoint whose image predates the ns_run_root event. Different remedies,
    # carried in the exception's own message; identical consequence, which is
    # what an exit code encodes -- refused, one probe turn billed, no paired arm.
    except preflight.PreflightRefused as e:
        print("nessie: preflight refused the run, no paired arm was billed (exit 5).")
        print(f"nessie: {e}")
        print("nessie: the preflight's own probe turn WAS sent to the endpoint and "
              "keeps billing after the harness stops polling it, so this cost one "
              "turn -- not zero, and not ~322.")
        return 5
    except bayesian.CorpusChanged as e:
        print("nessie: refused the resume, nothing was billed (exit 6).")
        print(f"nessie: {e}")
        return 6
    # The likeliest first-run failure of all is a wrong port, and it is raised by
    # urllib inside the preflight's own POST -- before any harness guard can see
    # it. Uncaught it reached the operator as fifteen lines of urllib frames under
    # exit 1, the code that means "a normal run had real failures". HTTPError is a
    # URLError subclass, so a 500 or a 403 lands here too and prints its own status.
    except urllib.error.URLError as e:
        print("nessie: could not talk to the endpoint, run stopped (exit 7).")
        print(f"nessie: {a.base_url}: {e}")
        print(f"nessie: check the stack is up and --base-url is right. Any arms "
              f"that did complete are in {a.out}/{bayes_manifest.MANIFEST_NAME} "
              f"and --resume will skip them.")
        return 7

    both = sum(1 for p in m.pairs if p.ns and p.cc)
    print(f"nessie: {both}/{len(m.pairs)} complete pairs "
          f"({2 * len(m.pairs)} arms); manifest → {a.out}/{bayes_manifest.MANIFEST_NAME}")
    return 0


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    # Resolved here rather than as an argparse default because it depends on
    # another flag. A paired run gets its own directory: its manifest, its report
    # and a normal run's are three different schemas that must not share a home.
    if a.out is None:
        a.out = Path("nessie_out_bayes" if a.bayesian else "nessie_out")
    auth = http_driver.basic_auth(a.user, a.password)
    supplied = _supplied_flags(argv)

    if a.spend_file and (a.bayesian or a.max_usd is None):
        build_parser().error("--spend-file needs --max-usd on a normal run (not --bayesian).")
    if a.bayesian:
        return _run_bayesian(a, auth, supplied)

    # The mirror of `_run_bayesian`'s mutual exclusion, and keyed on supplied-ness
    # for the same reason: `--full-timeout 600` names the default value, so a
    # value comparison saw nothing and accepted it. `run_suite` has no resume
    # and no per-turn deadline parameter, so silently accepting these would leave an
    # operator believing they are in force on a paid full-tier run.
    paired_only = [name for name, dest in _PAIRED_ONLY_FLAGS if dest in supplied]
    if paired_only:
        build_parser().error(
            f"{', '.join(paired_only)} only applies to --bayesian; a normal run has "
            f"no resume and no per-turn deadline.")
    if a.force_parser_mode and a.force_route != "ns":
        build_parser().error(
            "--force-parser-mode needs --force-route ns: the switch lives in the NS "
            "parser, and an unforced turn may be routed to Container-CC, where the field "
            "is ignored without a word.")
    if a.prompt_variant and a.force_route != "ns":
        build_parser().error(
            "--prompt-variant needs --force-route ns: the variant changes the NS agents' "
            "prompts, and an unforced turn may be routed to Container-CC, where the field is "
            "ignored without a word.")

    bundle_reader = None
    if a.tier == "full":
        # Configures Django itself when nothing has (bundle.ensure_django), and the
        # runner proves it can read before the first turn (runner.check_bundle_reader).
        from NessieAI.tests.nessie_tests.bundle import summary_for_session
        bundle_reader = summary_for_session
    run_consistency = a.consistency or (a.tier == "full")
    try:
        manifest = runner.run_suite(
            base_url=a.base_url, auth_header=auth, tier=a.tier, scope=a.scope,
            family=a.family, variant_id=a.variant, corpus_path=_CORPUS,
            out_dir=a.out, bundle_reader=bundle_reader, pace_s=a.pace,
            run_consistency=run_consistency, sample=a.sample, seed=a.seed,
            force_route=a.force_route, force_parser_mode=a.force_parser_mode,
            prompt_variant=a.prompt_variant,
            max_usd=a.max_usd, spend_file=a.spend_file)
    except runner.BundleReaderUnavailable as e:
        print(f"nessie: {e}")
        print(f"nessie: exit {EXIT_BUNDLE_READER_UNAVAILABLE}. The full tier works inside the "
              f"app container of the instance --base-url names: "
              f"`docker exec nextseek uv run manage.py nessie --tier full ...`.")
        return EXIT_BUNDLE_READER_UNAVAILABLE
    summary = runner.classify_entries(manifest)
    fails = runner.gate_failed(manifest)
    # Outages get their own clause rather than vanishing: they are excluded from
    # `real failures` by design, and a run that quietly lost ten cases to a dead
    # provider must not read as a run that tested them.
    outaged = (f", {len(summary['outage'])} lost to a provider outage (not scored)"
               if summary["outage"] else "")
    # ...and so do the cases that asserted nothing. They ARE inside `fails` by
    # design, but "1 real failure" with no qualifier reads as a product
    # regression, and a case that evaluated zero criteria is corpus drift — a
    # different triage entirely.
    vacuous = (f", {summary['counts']['no_assertions']} asserted nothing "
               f"(counted as failures)" if summary["counts"]["no_assertions"] else "")
    # Cost is printed from the single preformatted string so this line, the HTML
    # report and `manage.py nessie` cannot describe the same run differently. It
    # says `unmeasured` when nothing was observed: a route-tier run keeps billing
    # after the poll loop breaks (http_driver.py:96-98 vs cc_assistant.py:352-366),
    # so `$0.00` there is a claim the harness cannot support.
    print(f"nessie: {len(manifest.entries)} cases, {fails} real failures{outaged}{vacuous} "
          f"(tier={a.tier} scope={a.scope}); cost {summary['cost_display']}; "
          f"report → {a.out}/report.html")
    # The same string report.html and `manage.py nessie` print. The turns
    # themselves are each case's `turns_meta` in the manifest.
    print(f"nessie: fallback: {summary['fallback_display']}")
    if manifest.budget_stop:
        print(f"nessie: {manifest.budget_stop} (exit 3). Not run ({len(manifest.not_run)}): "
              f"{', '.join(manifest.not_run) or 'none'}")
        return 3
    return 1 if fails else 0
