"""``manage.py nessie`` — run the Nessie router-aware assistant test harness.

Runs the ``nessie_tests`` harness (see ``NessieAI/tests/nessie_tests/README.md``) from inside
the trusted Django process, so the full-tier bundle reader (which imports Django
models) works with no separate ``django.setup()`` bootstrap.

    docker exec nextseek uv run manage.py nessie --tier route --password-env NESSIE_PW   # cheap route gate
    docker exec nextseek uv run manage.py nessie --tier full --scope all --password-env NESSIE_PW   # paid full pass (needs seed)

The harness drives cases through the real top-level router at ``--base-url``
(default ``http://localhost:8000`` — gunicorn inside the same container),
writes ``manifest.json`` + ``report.html`` under ``--out``, prints a summary,
and exits 1 iff a real (non ``known_fail``) case failed. A run that ``--max-usd``
stopped exits 3 whatever its cases did, and lists the ids not run.

Forced runs (the graph_search Nessie POC, all PAID at ``--tier full``):

    manage.py nessie --tier full --cases C --force-route ns --force-parser-mode graph
    manage.py nessie --tier full --cases C --force-route ns --arms graph,api
    manage.py nessie --tier full --cases C --force-route ns --arms graph,api --resume --max-turns 60
    manage.py nessie --tier full --cases C --force-route ns --arms auto --prompt-variant v2_apoc

``--arms auto`` forces the NS route and NOT the parser, so the parser routes each question
itself; its payloads land under ``<out>/auto/payloads/`` like any arm's. ``--prompt-variant``
runs every turn (the preflight probes included) on an alternative prompt set, with or without a
parser force; the preflight refuses the run unless the turns record it in ``debug.prompt_variant``.

``--arms`` calls ``runner.run_arms``: a preflight that proves both forces land,
then every question through each arm back to back, with a manifest and a report
per arm, every turn's payload and ``arms.json`` under ``--out``. A wrong answer
in an arm is the measurement, so an arms run never exits non-zero for one.
"""
from __future__ import annotations

import os
import time
import urllib.error
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from NessieAI import paths

# The hand-owned harness corpus, NessieAI/tests/nessie_tests/corpus.json.
_CORPUS = paths.NESSIE_CORPUS


class Command(BaseCommand):
    help = "Run the Nessie router-aware assistant test harness (route/full tiers, forced arms)."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--tier", choices=["route", "full"], default="route")
        parser.add_argument("--scope", choices=["specific", "all"], default="specific")
        parser.add_argument("--base-url", default=os.environ.get("NEXTSEEK_INTERNAL_BASE_URL", "http://localhost:8000"))
        parser.add_argument("--family", default=None)
        parser.add_argument("--variant", default=None)
        parser.add_argument("--user", default="demo")
        parser.add_argument("--password-env", default=None, metavar="NAME",
                            help="Read the password from the environment variable NAME. The "
                                 "value is never printed.")
        parser.add_argument("--pace", type=float, default=0.0)
        parser.add_argument("--max-usd", type=float, default=None,
                            help="Run-level USD ceiling: no further case starts once spent + "
                                 "reserve would pass it (reserve: $0.50 or the dearest case so "
                                 "far), so one unusually dear case can still pass it. A turn with "
                                 "no observed cost counts $0.50. Exit 3 when it stops the run.")
        parser.add_argument("--spend-file", default=None,
                            help="With --max-usd. Carries the spend across the runs of one launch. "
                                 "It must exist: start it as {\"spent\": 0, \"largest\": 0}. A "
                                 "missing or unreadable one stops the run.")
        parser.add_argument(
            "--consistency", action="store_true",
            help="Run the #33 consistency groups (auto-on for --tier full).",
        )
        parser.add_argument("--sample", type=float, default=1.0,
                            help="Fraction of selected variants to run, sampled per family (e.g. 0.1 for a tenth). Default 1.0 = all.")
        parser.add_argument("--seed", type=int, default=0, help="Deterministic sampling seed.")
        parser.add_argument("--cases", default=None,
                            help="Path to a catalog-shaped JSON file listing exactly which cases to "
                                 "run, instead of a seeded sample. Keys: include_ids (existing corpus "
                                 "variants, by id, in file order) and/or families (new ad-hoc variants "
                                 "inline). Overrides --scope/--family/--variant/--sample/--seed; "
                                 "inline variants run exactly as written, with no family floor.")
        parser.add_argument("--out", default="/app/nessie_out")
        parser.add_argument("--force-route", choices=["ns", "cc"], default=None,
                            help="Force every turn to one engine instead of the router. "
                                 "Admin-only server side: a non-superuser's value is dropped "
                                 "silently. The route criteria are stripped, as on any forced arm.")
        parser.add_argument("--force-parser-mode", choices=["graph", "api"], default=None,
                            help="With --force-route ns. Evaluation only: force the NS parser to "
                                 "the graph or the API path. Honoured only for a superuser on a "
                                 "server that sets NEXTSEEK_EVAL_PARSER_FORCE=1, and ignored "
                                 "without a word otherwise.")
        parser.add_argument("--prompt-variant", choices=["v2_apoc"], default=None,
                            help="With --force-route ns. Evaluation only: run every turn on that "
                                 "alternative prompt set (chat_nextseek/prompts/variants/<name>/), "
                                 "with or without a parser force. Honoured only for a superuser "
                                 "on a server that sets NEXTSEEK_EVAL_PARSER_FORCE=1; with --arms "
                                 "the preflight proves it landed.")
        parser.add_argument("--arms", default=None, metavar="NAMES",
                            help="PAID. Comma-separated NS arms (graph,api, graph, or auto, the "
                                 "unforced parser): every "
                                 "--cases question through each arm back to back, after a "
                                 "preflight that proves both forces land. Needs --cases, "
                                 "--force-route ns and --tier full; excludes --force-parser-mode.")
        parser.add_argument("--resume", action="store_true", default=False,
                            help="--arms only. Continue the run in --out: every (question, arm) "
                                 "it holds is skipped, except a provider outage, which is rerun.")
        parser.add_argument("--max-turns", type=int, default=None,
                            help="--arms only. The turns this invocation may drive; it stops "
                                 "before a question that would exceed it. 0 runs only the "
                                 "preflight.")

    def handle(self, *args, **opts) -> None:
        from NessieAI.tests.nessie_tests import http_driver, runner

        # Every flag check comes before the password is read, and before any turn.
        arms = self._check_arms(opts, runner) if opts["arms"] is not None else None
        if arms is None:
            self._check_normal(opts)
        auth_header = http_driver.basic_auth(opts["user"], self._password(opts))
        if arms is not None:
            self._run_arms(opts, arms, auth_header, runner)
            return

        tier = opts["tier"]
        run_consistency = opts["consistency"] or tier == "full"
        bundle_reader = None
        if tier == "full":
            # Safe here: the management command runs inside a configured Django.
            from NessieAI.tests.nessie_tests.bundle import summary_for_session
            bundle_reader = summary_for_session

        try:
            manifest = runner.run_suite(
                base_url=opts["base_url"],
                auth_header=auth_header,
                tier=tier,
                scope=opts["scope"],
                family=opts["family"],
                variant_id=opts["variant"],
                corpus_path=_CORPUS,
                out_dir=Path(opts["out"]),
                bundle_reader=bundle_reader,
                pace_s=opts["pace"],
                run_consistency=run_consistency,
                sample=opts["sample"], seed=opts["seed"],
                cases_path=opts["cases"],
                force_route=opts["force_route"],
                force_parser_mode=opts["force_parser_mode"],
                prompt_variant=opts["prompt_variant"],
                on_case=self._progress_printer(),
                max_usd=opts["max_usd"],
                spend_file=opts["spend_file"],
            )
        except runner.BundleReaderUnavailable as e:
            # Raised before the first turn (runner.check_bundle_reader), e.g. when the
            # app database is unreachable from this process.
            raise CommandError(str(e)) from e
        self._summarize(manifest, tier, opts["scope"], opts["out"], runner)

    @staticmethod
    def _check_normal(opts) -> None:
        arms_only = [flag for flag, present in (("--resume", bool(opts["resume"])),
                                                ("--max-turns", opts["max_turns"] is not None))
                     if present]
        if arms_only:
            raise CommandError(
                f"{', '.join(arms_only)} only applies to --arms; a normal run has no resume "
                f"and no turn cap.")
        if opts["spend_file"] and opts["max_usd"] is None:
            raise CommandError("--spend-file needs --max-usd.")
        if opts["force_parser_mode"] and opts["force_route"] != "ns":
            raise CommandError(
                "--force-parser-mode needs --force-route ns: the switch lives in the NS "
                "parser, and an unforced turn may be routed to Container-CC, where the field "
                "is ignored without a word.")
        if opts["prompt_variant"] and opts["force_route"] != "ns":
            raise CommandError(
                "--prompt-variant needs --force-route ns: the variant changes the NS agents' "
                "prompts, and an unforced turn may be routed to Container-CC, where the field "
                "is ignored without a word.")

    @staticmethod
    def _check_arms(opts, runner) -> list[str]:
        if opts["max_usd"] is not None or opts["spend_file"]:
            raise CommandError("--max-usd and --spend-file do not apply to --arms; cap it with "
                               "--max-turns.")
        if not opts["cases"]:
            raise CommandError("--arms needs --cases: the arms run exactly the questions of a "
                               "cases file.")
        if opts["force_route"] != "ns":
            raise CommandError("--arms needs --force-route ns: every arm is an NS arm, and an "
                               "unforced turn may be routed to Container-CC.")
        if opts["force_parser_mode"]:
            raise CommandError("--arms sets the parser force per arm; drop --force-parser-mode.")
        if opts["tier"] != "full":
            raise CommandError("--arms drives full turns; add --tier full.")
        names = [a.strip() for a in opts["arms"].split(",")]
        if (not names or any(a not in runner.ARM_PRESETS for a in names)
                or len(set(names)) != len(names)):
            raise CommandError(f"--arms takes distinct names from {sorted(runner.ARM_PRESETS)}, "
                               f"comma-separated; got {opts['arms']!r}.")
        if opts["max_turns"] is not None and opts["max_turns"] < 0:
            raise CommandError("--max-turns must be 0 or more.")
        return names

    @staticmethod
    def _password(opts) -> str:
        name = opts["password_env"]
        if not name:
            raise CommandError("give --password-env NAME (the environment variable that holds the password).")
        value = os.environ.get(name)
        if not value:
            raise CommandError(f"--password-env {name}: that environment variable is unset "
                               f"or empty.")
        return value

    def _run_arms(self, opts, arms, auth_header, runner) -> None:
        from NessieAI.tests.nessie_tests import preflight
        from NessieAI.tests.nessie_tests.bundle import summary_for_session

        try:
            result = runner.run_arms(
                base_url=opts["base_url"], auth_header=auth_header, corpus_path=_CORPUS,
                cases_path=opts["cases"], out_dir=Path(opts["out"]), arms=arms,
                resume=opts["resume"], max_turns=opts["max_turns"],
                bundle_reader=summary_for_session, prompt_variant=opts["prompt_variant"])
        except preflight.PreflightRefused as e:
            raise CommandError(
                f"the preflight refused the run: its probe turns were sent and billed, no "
                f"question was.\n{e}") from e
        except runner.ArmsRunRefused as e:
            raise CommandError(f"refused, nothing was billed: {e}") from e
        except runner.BundleReaderUnavailable as e:
            # Checked before the preflight, so not even a probe turn was sent.
            raise CommandError(str(e)) from e
        except ValueError as e:
            raise CommandError(str(e)) from e
        except urllib.error.URLError as e:
            raise CommandError(
                f"could not talk to {opts['base_url']}: {e}. Every completed (question, arm) "
                f"is on disk under {opts['out']}, and --resume skips it.") from e
        self._summarize_arms(result, opts["out"], runner)

    #: How a status reads in the live line. The summary's own vocabulary, so the
    #: running tally and the final block cannot describe the same run differently.
    _STATUS_MARK = {
        "passed": "PASS", "failed": "FAIL", "error": "ERR ", "skipped": "SKIP",
        "xpass": "XPASS", "no_assertions": "NOASRT",
    }

    def _progress_printer(self):
        """One line per case, as it finishes, flushed.

        A paid full-tier run drives dozens of real model turns over half an hour or
        more and the manifest is written only at the end. Before this the terminal
        said nothing for the whole run, so there was no way to tell a working run
        from a hung one without going and reading the per-turn folders under
        outputs/ -- and a run that died near the end left no record at all of the
        cases that had worked.

        Deliberately one line, not a progress bar: this output is routinely piped to
        a file or read back out of a container log, where a redrawing bar is noise.

        Money is two cells, at four places like the summary's `cost_display`, so a
        router-only price of a fraction of a cent never prints as `$0.00`. `case`
        is this case's own cost: `$0.4200` when every turn was priced, `~$0.4200`
        when it is a floor (`cost_partial`), `$?` when nothing was observed, `-`
        when no turn was sent. `run` is the running sum of the observed costs,
        marked `>=` from the first case that was partial or unmeasured on, because
        from then on it is a floor too. An unmeasured case used to add nothing and
        say nothing, so the total read as the whole spend.
        """
        w, style = self.stdout.write, self.style
        state = {"cost": 0.0, "floor": False, "t0": time.monotonic()}

        def paint(status: str, text: str) -> str:
            if status in ("failed", "error", "xpass", "no_assertions"):
                return style.ERROR(text)
            if status == "skipped":
                return style.WARNING(text)
            return style.SUCCESS(text)

        def on_case(done: int, total: int, entry) -> None:
            cost = entry.cost
            if entry.status == "skipped":
                case_cell = "-"
            elif cost is None:
                case_cell, state["floor"] = "$?", True
            elif getattr(entry, "cost_partial", False):
                case_cell, state["floor"] = f"~${cost:.4f}", True
            else:
                case_cell = f"${cost:.4f}"
            if cost is not None:
                state["cost"] += cost
            run_cell = f"{'>=' if state['floor'] else ''}${state['cost']:.4f}"
            fallback = getattr(entry, "fallback_turns", 0)
            fell = f"  fallback {fallback}" if fallback else ""
            mark = self._STATUS_MARK.get(entry.status, entry.status.upper())
            # A known_fail that failed as expected is not a red: say so, so the
            # running tally cannot look worse than the summary that follows it.
            if entry.status == "failed" and getattr(entry, "expected_fail", False):
                mark = "xfail"
            route = entry.route or "-"
            # The first failed criterion is the one worth seeing while it runs; the
            # rest are in the report. Without it a FAIL line says nothing actionable.
            why = ""
            if entry.failed_criteria:
                why = f"  <- {entry.failed_criteria[0]}"
            elif getattr(entry, "outage", False):
                why = "  <- provider outage (rerun with --resume)"
            ran = time.monotonic() - state["t0"]
            w(paint(entry.status,
                    f"[{done:>3}/{total}] {mark:<6} {entry.id:<46} {route:<16} "
                    f"{entry.elapsed_s:>6.1f}s  case {case_cell:<9} run {run_cell:<11} "
                    f"{int(ran) // 60}m{int(ran) % 60:02d}s{fell}{why}"))
            self.stdout.flush()

        return on_case

    def _summarize_arms(self, result, out, runner) -> None:
        w = self.stdout.write
        progress = result.get("progress") or {}
        w("")
        w(f"Nessie arms  state={progress.get('state')}  "
          f"turns driven by this invocation: {progress.get('turns_driven')}")
        variant = (result.get("run_meta") or {}).get("prompt_variant")
        w(f"  prompt variant: {variant or 'none (the default prompts)'}")
        for arm, manifest in result["manifests"].items():
            summary = runner.classify_entries(manifest)
            count = summary["counts"]
            w(f"  arm {arm}: {summary['total']} questions  passed {count['passed']}  "
              f"failed {count['failed']}  error {count['error']} "
              f"({len(summary['outage'])} provider outage, rerun with --resume)  "
              f"no-assert {count['no_assertions']}  cost {summary['cost_display']}  "
              f"fallback: {summary['fallback_display']}")
            w(f"    report: {Path(out) / arm / 'report.html'}")
        w(f"  arms file: {result['arms_file']}")
        w("  A wrong answer is the measurement here, not a gate failure: score the arms "
          "against the ground truth.")

    def _summarize(self, manifest, tier, scope, out, runner) -> None:
        # Classification lives in runner.classify_entries so this summary and
        # runner.gate_failed cannot disagree again. They used to: "real failures" here
        # excluded xpass while the gate counted it, so a run printed "GATE: PASS" and
        # then raised SystemExit(1).
        summary = runner.classify_entries(manifest)
        count = summary["counts"]
        real_fails = summary["real_fails"]
        known_failed = summary["known_failed"]

        w = self.stdout.write
        w("")
        w(f"Nessie harness  tier={tier}  scope={scope}  ({summary['total']} cases)")
        w(f"  passed  : {count['passed']}")
        w(f"  failed  : {count['failed']}")
        w(f"  skipped : {count['skipped']}")
        w(f"  error   : {count['error']}")
        w(f"  xpass   : {count['xpass']}  (known_fail that PASSED — stale expectation, counted as a failure)")
        w(f"  no-assert: {count['no_assertions']}  (evaluated ZERO criteria — green here would be vacuous, counted as a failure)")
        w(f"  known-fail that failed as expected (excluded from gate): {len(known_failed)}")
        # `cost_display`, not `total_cost`. The latter is float-or-None by design —
        # a route-tier turn never emits `query_complete`, so its cost is unobservable
        # rather than zero — and interpolating it prints the literal "$None".
        w(f"  cost    : {summary['cost_display']}")
        # From the same summary as the CLI and report.html. Each case below is one to
        # open: its `turns_meta` in the manifest names the agent, the two models and
        # the reason for every turn that fell back.
        w(f"  fallback: {summary['fallback_display']}")
        for e in summary["fallback_cases"]:
            w(f"    - {e.family}/{e.id}  ({e.fallback_turns} turn(s))")
        if summary["outage"]:
            w("")
            w(self.style.WARNING(
                f"  INFRASTRUCTURE: {len(summary['outage'])} case(s) were lost to an LLM provider "
                f"outage — they were not scored and say nothing about the product:"))
            for e in summary["outage"]:
                w(f"    - {e.family}/{e.id}")
            w(self.style.WARNING(
                "  Re-run these before reading the headline. Without this line they would "
                "vanish from the printout entirely: an outaged known_fail is excluded from "
                "`known-fail that failed as expected` with nothing else reporting it."))
        if summary["heuristic_routed"]:
            w("")
            w(self.style.WARNING(
                f"  INFRASTRUCTURE: {len(summary['heuristic_routed'])} case(s) were not routed "
                f"by BAML — their route is not evidence about routing:"))
            for e in summary["heuristic_routed"]:
                w(f"    - {e.family}/{e.id}  (route_source={e.route_source})")
        w("")
        selection = (f"cases={manifest.cases_file}" if manifest.cases_file
                     else f"seed={manifest.seed}  sample={manifest.sample}")
        w(f"  {selection}  "
          f"corpus={(manifest.corpus_fingerprint or '')[:12]}  git={manifest.git_sha}")
        w("")
        if real_fails:
            w(self.style.ERROR(f"GATE: FAIL — {len(real_fails)} real failure(s):"))
            for e in real_fails:
                detail = e.reason or ", ".join(e.failed_criteria)
                w(f"    - {e.family}/{e.id}  [{e.status}]  {detail}")
        elif manifest.budget_stop:
            w(self.style.ERROR("GATE: INCOMPLETE (stopped on budget; no real failures among the cases run)"))
        else:
            w(self.style.SUCCESS("GATE: PASS (no real failures)"))
        if known_failed:
            w("")
            w("  known-fail cases that failed as expected (until #32/#33 are fixed):")
            for e in known_failed:
                w(f"    - {e.family}/{e.id}")
        w("")
        w(f"  report:   {out}/report.html")
        w(f"  manifest: {out}/manifest.json")

        if manifest.budget_stop:
            w("")
            w(self.style.ERROR(f"STOPPED ON BUDGET: {manifest.budget_stop}. "
                               f"Not run ({len(manifest.not_run)}):"))
            for case_id in manifest.not_run:
                w(f"    - {case_id}")
            raise SystemExit(3)

        # Non-zero exit iff a real (non known_fail) case failed, so CI/gates work.
        if runner.gate_failed(manifest):
            raise SystemExit(1)
