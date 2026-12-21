---
name: deploy
description: >-
  Use when deploying, redeploying, rolling back, verifying or launching the NExtSEEK stack: a
  greenfield install, shipping a code or config change to a running instance, rollback, post-
  deploy verification, or a launch ("rebuild it at dev", "deploy to prod") that takes one box to
  a commit already on origin/dev, rebuilds the named images, runs CI, asks and grades the Nessie
  questions and reports. Routes to DEPLOYMENT.md (the authoritative runbook), enforces the
  deployment-hygiene gates, and carries the launch scripts. Box hosts, accounts and paths come
  from a local boxes.json, never from git.
---

# NExtSEEK deploy

**Read the repo-root `DEPLOYMENT.md` in full before acting**: it is the
authoritative runbook and the stand-in for a CI/CD pipeline. This skill only
routes you and holds the hard gates.

## Standard verbs

- **App code**: `./startup.sh rebuild`: rebuild the shared app image and
  recreate `nextseek`, which runs every app-code process (web, both Celery
  workers, the outbox dispatcher, the recovery loop, the assay-registration drain).
- **Phase 4 switchover** (the app image's first non-root build): the runner detects it (running `nextseek` has
  no USER, the checked-out Dockerfile names one), builds the app image first without a restart (`app-build`: the
  slow build and the preflight), rebuilds cc-agent, nextseek-sidecar, bedrock-proxy, then app (a cached build; it
  stops web, nextseek and the sidecar, fixes ownership, starts them), then runs
  `./startup.sh fix-ownership --check` and stops the launch on any count above 0. DEPLOYMENT.md section 3.5.
- **CC image**: `./startup.sh rebuild --component cc-agent`, build only; the
  next chat turn uses it, with no persistent agent container to restart.
- **Injection lane before an agent or relay launch**: when the launch range touches
  `NessieAI/docker/cc-runtime/**` or `NessieAI/docker/bedrock-proxy/**`, build the cc-agent image from the
  launch commit on the laptop and run the free lane (`NessieAI/tests/injection/README.md`, about 15 minutes,
  $0). A surprise stops the launch.
- **Bedrock key only** (a rotation, no code change): `./startup.sh set-bedrock-key` on the box, dev first;
  it writes the one key file, recreates `nextseek`, `web` and `bedrock-proxy` and checks them
  (DEPLOYMENT.md section 8). It takes the box lock, so it waits for no launch. Team note as for a restart.
- **Before a paid Nessie run on a box**: its CI and test-run logins must be in `NEXTSEEK_CC_LIMIT_EXEMPT`
  (docker/nextseek.env), or the run stops at 30 agent questions an hour.
- **CC spawner**: `--component cc-spawner` (`docker/cc-spawner/**`). Rebuilding it cuts a CC turn that is
  streaming through it at that moment, so avoid a moment with turns running; SEEK user create answers 503
  while it restarts.
- **Sidecar / proxy**: use `--component nextseek-sidecar` or
  `--component bedrock-proxy`.
- **Every first-party image**: use `--component custom-stack`. This never
  rebuilds or restarts nginx, databases, SEEK, or Solr.
- **Dirty shared runtime checkout**: use `--source-tree <clean-origin-dev>`.
  Images build from that verified clean checkout while recreation continues
  from the installed instance, preserving its existing bind-mounted paths.

Every rebuild verb first creates and verifies local rollback tags, uses
`--no-deps --force-recreate` for long-running targets, gates each fresh image
for baked secrets, and attempts its component-specific private GHCR baseline.
The app rebuild reattaches the existing `attribute_mutation_broker` SQLite
named volume; it does not renew or delete it. Only the explicitly destructive
`reset --drop-data` path deletes the data volumes.
Local rollback failure aborts before building; GHCR failure remains non-fatal
but produces a loud banner and red doctor check. Do not bypass this with raw
`docker compose build` / `up`.
- **Diagnose**: `./startup.sh doctor` (read-only) before touching anything.
- **First-ever install on a box**: `./startup.sh install` (full pipeline:
  prereqs → config render → volumes → seeds → build → users → health).
- **Nuke and reinstall**: `./startup.sh reset` keeps the data volumes; `./startup.sh reset --drop-data` is the real wipe (DESTRUCTIVE).

## Route by task

| Task | Go to |
|---|---|
| Fresh install on a new box | DEPLOYMENT.md §2 (then NExtSTEPS.md before exposure) |
| Ship a code change to a running instance | DEPLOYMENT.md §3 (`./startup.sh rebuild`) |
| Config-only change (env / local_settings) | DEPLOYMENT.md §4 |
| Roll back a bad deploy | DEPLOYMENT.md §5 |
| Verify a deploy | DEPLOYMENT.md §6 (always, after every deploy) |
| Container-CC specifics / OI-3 checks | `NessieAI/cc/DEPLOY.md` + DEPLOYMENT.md §9 |

## Non-negotiable gates (apply to every deploy)

1. Deploy only committed code from `origin/dev` or `origin/main` (DEPLOYMENT.md §3:
   `dev` is the most up to date and `main` is synced from it); never `docker cp`
   fixes into a running container (ephemeral; lost on recreate).
   `--source-tree` refuses a dirty tree, a SHA other than `origin/dev`, a
   runtime/source SHA mismatch, or dirty runtime deployment-control files, so a
   `main` deploy can use it only while `main` and `dev` are the same commit.
2. Require the rebuild CLI's verified pre-tags. If raw image work is explicitly
   approved, create and inspect equivalent tags before replacing any image.
3. mysqldump gate before any deploy whose range includes a Django migration.
   Never `migrate --fake` a wedged migration.
4. Recreate only the selected component (`--no-deps`). The app component is a
   cohort: web + all processes that execute the shared app image.
5. Never weaken the CC agent isolation: zero shared credentials in the agent
   env, Bedrock only via the proxy, `nextseek` never joins `dmac-cc-net`.
6. Secrets exist only in the gitignored files (DEPLOYMENT.md §8), never in
   git, images, logs, or docs. Never push a `docker commit` snapshot of a
   running container off the box (its image config embeds runtime secrets).
7. Paid/live lanes (`RUN_REALSTACK=1`, `-k realstack`) require explicit
   per-run owner approval. Free lanes and the §6 checklist do not.
8. Do not prune images/tags/volumes without per-item owner approval:
   rollback tags are backups. The `clean_up` skill is how to ask: it names each item and
   runs only on the owner's go.

After any deploy: run the DEPLOYMENT.md §6 checklist end-to-end and report
the results honestly, including anything skipped.

## Launch a box to a commit

The launch flow takes ONE box to exactly a commit already on `origin/dev`, rebuilds what the
brief names, runs CI, asks the brief's Nessie questions, grades the replies, reviews the commits
it shipped, and reports. It never merges, rebases, commits or pushes. Use it when handed a launch
brief (an instance, an expected sha, the images to rebuild, CI, Nessie questions) or told to
rebuild or launch at an instance.

**One-time setup:** create the local box config `~/.config/nextseek/boxes.json` (or set
`NEXTSEEK_BOXES`) from [`boxes.example.json`](boxes.example.json); fields in
[`references/boxes.md`](references/boxes.md). It is outside the repo and never committed. A missing
file or key stops the scripts with a message naming it.

You fill small JSON forms; `.claude/skills/deploy/scripts/launch.py` validates them and writes the preflight script,
the runner, the watcher, the commit review, the facts and the report. Every rule (known reds,
stop conditions, the nightly time windows, image needs, budgets, the one-ssh rule) lives in
`.claude/skills/deploy/scripts/rules.py`. Never hand-write or hand-edit a file the script writes: fix the form and rerun.

`K=.claude/skills/deploy/scripts`, `S=<your scratchpad>`, run every step as `uv run $K/launch.py ...`.
The launch folder `D` is printed by step 1 (`<reports_dir>/<instance>-launch-<TAG>/`).

**Read every launch output with the Read tool, never `cat` through Bash** (an extra Bash command is
one more approval, and auto mode has refused a plain `cat` of `$D/preflight.out`).

### The short form: the way to run a prod launch (allowed on dev)

Three commands run the steps of the table below in order, in one process, and stop at the first step
that does not exit 0, with that step's exit code. Every rule, refusal and exit code is the step's own,
so one operator approval (Ask mode) covers a whole step. Each prints what you need next.

| Command | Runs | Prints | Then you |
|---|---|---|---|
| `prepare --form $S/brief-form.json` | steps 1 to 3 up to the form: brief, preflight script (`$D/preflight.sh`), ssh preflight, preflight, `git fetch`, commits | the brief lines, the preflight table and verdict, one `COMMIT` line per commit, an `ANNOUNCE` line | say the announcement, fill `$D/commit-review-form.json` |
| `start --brief $D/brief.json --form $D/commit-review-form.json` | steps 3 to 5: review, runner, ssh start | `DELIVER`, the full commit review when there is a parent, the runner summary, the first status lines | SendMessage the review to the parent at once (here it goes as the rebuild begins, not before it) |
| `finish --brief $D/brief.json` | steps 6 to 8: ssh watch, ssh pull, judge. Long: run it with Bash `run_in_background: true`. The watch exits 1 when the runner has not written `ALL_DONE` (nothing pulled: report it stuck) | the judge verdict, `FACTS`, `REPORT_FORM`, one `NESSIE_RUN` line per run | read facts and replies, then step 9, `report`, as usual |

Which mode runs the prod steps (an allow rule, or `!`), the seed-dump handling and the backup: `references/prod.md`.
A rerun after a stop needs `--force` (exit 3: the brief or the review exists). `--after-failure
"<the operator's words>"` passes through to the ssh step, as below.

### Step by step

| # | Step | Command | You write |
|---|---|---|---|
| 1 | Brief | `brief --form $S/brief-form.json` | the brief form (`references/brief-form.md`) |
| 2 | Preflight | `preflight-script --brief $D/brief.json > $S/pre.sh`, then `ssh --brief $D/brief.json --purpose preflight --script $S/pre.sh --out $D/preflight.out`, then `preflight --brief $D/brief.json` | nothing |
| 3 | Commit review | `git -C <workstation_repo> fetch -q origin`, `commits --brief $D/brief.json`, fill `$D/commit-review-form.json`, `review --brief $D/brief.json --form $D/commit-review-form.json` | the review (`references/commit-review.md`) |
| 4 | Deliver the review | `review` prints `DELIVER:`. A named parent: SendMessage to it NOW, before building, with the full text of `$D/commit-review.md`. Parent null: it stays in your report | the message |
| 5 | Runner | `runner --brief $D/brief.json`; announce one line (what, why, cost or "free", minutes); `ssh --brief $D/brief.json --purpose start` | the announcement |
| 6 | Watch | `ssh --brief $D/brief.json --purpose watch --script $D/runner/watch.sh --out $D/watch.out`, with Bash `run_in_background: true`; wait for the notice | nothing |
| 7 | Pull | `ssh --brief $D/brief.json --purpose pull` | nothing |
| 8 | Judge | `judge --brief $D/brief.json`, then read `facts.json`, the logs and every Nessie reply (`references/nessie-questions.md`) | nothing yet |
| 9 | Report | fill the null slots of `$D/report-form.json` (`references/report-form.md`), `report --brief $D/brief.json` | the judgement only |

Your final message is the text of `$D/LAUNCH-REPORT.md`. Examples of each form are in `examples/`.

### The team note (optional, never blocks)

The box tells the team itself, by email to the team channel's address: the runner sends the `start` note right
before its pull (who, from which machine, what is rebuilt, the expected end time in ET), the `up` note at the end
(the sha and CI's result line), and a `stopped` note when the launch stops, when its runner is killed (its tmux
died: HUP) or when the watcher finds the runner gone. It uses the box's own `NEXTSEEK_SMTP_*` keys in
`docker/nextseek.env`, which never leave the box; the session does nothing and needs no browser. Each note is one
try, never retried, and writes one status line: `NOTE sent <event>`, `NOTE skipped <event>: no SMTP keys or
recipient on this box`, or `NOTE failed <event>, see <launch>/note.log`. Report those lines; a skipped or failed
note is never a stop.

Config: the top-level `slack_note` key of `boxes.json` (`references/boxes.md`), off by default; setup and checks:
[`references/slack-note-setup.md`](references/slack-note-setup.md). `uv run $K/launch.py slack-note --instance <i>
--event start --sha <sha>` says whether the runner will send (`NOTE_BY_BOX`) or not (`NOTE_OFF: <why>`). A
rollback is the operator's call: after it, `--event rollback` prints the line to send by hand. A launch that rebuilds
nothing (CI only, a Nessie test set) sends none, and a brief that puts the note in `ruled_out` renders a runner that
sends none.

### One launch per box

The runner holds `~/launch.lock` on the box (`flock`) for its whole life and writes into it who, from which machine,
the tag, the sha, what it rebuilds, the start and the expected end. The kernel frees the lock the moment the runner
ends or dies, so it never goes stale. The preflight's `box_lock` row stops (it cannot be waived) while another
launch holds it, and names that launch; the runner checks again when it starts and writes
`STOPPED: box busy: another launch holds it: <its line>`. Then wait for its expected end or ask whoever runs it;
**never stop another launch's tmux session or runner**. The `unfinished` row warns about a launch of the last 24 h
whose status has no `ALL_DONE` and no lock: it died mid-run; tell whoever ran it before you start.

The watcher checks the lock every minute: when the runner is gone with no `ALL_DONE` it prints `RUNNER_GONE`,
writes `STOPPED: runner gone without finishing ...` and `ALL_DONE`, sends the stopped note, and `finish` goes on to
pull and judge. When the box's HEAD moves off the launch's sha mid-run it prints `BOX_MOVED` and writes a `FINDING`.

### Exit codes (every subcommand)

| Code | Means | Do |
|---|---|---|
| 0 | ok | next step |
| 2 | the form, the call or the box config is wrong | read the message, fix the FORM or the config, rerun |
| 3 | the output exists | pick up where you were; `--force` only to redo your own step |
| 5 | a stop rule fired | stop and report the printed problems to the supervisor (`report --no-facts` from `examples/report-stopped.json`); never work around one |
| 6 | outside the time window | report the next allowed start; do not start |
| 7 | the one-connection rule refused the ssh | report; `--after-failure "<operator's words>"` only when the operator clears a retry |

### Per instance

| instance | Read |
|---|---|
| `dev` | `references/dev.md`, `references/runner.md` |
| `dev2` | as `dev` (a second dev box with a copy of dev's data; no public name), plus the tunnel below |
| `prod` | `references/prod.md`, `references/runner.md` |
| `local` | `references/local.md`: no rebuild, no CI, no stack; the brief script refuses one without a quoted ruling |

For every instance: `references/ci.md` (reading CI), `references/nessie-questions.md` (cases, re-pin, grading).

**A box with no public name** (reached over the VPN): `uv run $K/launch.py tunnel --instance <i>` forwards the
ports in its `tunnel` key (`references/boxes.md`), then the site is http://localhost:8000 (SEEK on :3000) until
Ctrl-C. Stop a local stack on those ports first. `--print` prints the ssh command only.

### Launch guard rails

- **Run exactly the brief's steps.** Anything else is a `proposals` row in the report, and runs
  only if `allowed_extras` names it.
- **Only `launch.py ssh` touches a box.** It builds the transport, holds one lock per launch, and
  shuts the door after a failed connection. On the box, one launch at a time ("One launch per box").
- **No secrets** anywhere you write or print: name `CI_WRITE_PASS`, `NEO4J_AUTH`,
  `MYSQL_ROOT_PASSWORD`, never their values.
- **Never, on any box:** `./startup.sh reset` (with or without `--drop-data`), `docker compose pull`, `docker compose up` without
  `--no-deps`, `--volumes` or a volume prune, `git stash/commit/revert/reset`, edits to `.env`,
  `docker/nextseek.env` or `dmac/local_settings.py`, a full graph sync, a DB write.
- **Red flags:** a refused script step is a report, not a manual retry (exit 5, 6, 7); never
  tweak a rendered runner (re-render from a corrected brief); a sha that moved by a commit is a
  stop, the supervisor decides what ships; grade every Nessie reply, the report refuses a
  question without a verdict and evidence; never start the local stack (it runs out of memory).

Run the launch tests with
`uv run --no-project --with pytest --with pydantic python -m pytest .claude/skills/deploy/tests -q -p no:cacheprovider`
(they read `boxes.example.json`, never your real config).
