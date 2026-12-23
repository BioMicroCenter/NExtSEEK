"""NExtSEEK startup CLI."""
from __future__ import annotations

import datetime
import sys
import time
from pathlib import Path

import typer
from rich.markup import escape

from startup.lib import layout, ownership, ui
from startup.lib.docker_ops import volume_exists
from startup.lib.env import read_env, write_env
from startup.lib.instance import (
    InstanceState,
    resolve_instance_name,
    load_instance,
    save_instance,
)
from startup.lib.ports import allocate_ports
from startup.steps import prereqs, config, volumes, seed, seed_filestore, build, users, validate, schema_fixups, seed_cleanup, seek_settings, disk_preflight

app = typer.Typer(
    name="startup",
    help="Set up and manage local NExtSEEK Docker installs.",
    no_args_is_help=True,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_PORTS = {
    "nextseek": 8000,
    "seek": 3000,
    "neo4j_http": 7474,
    "neo4j_bolt": 7687,
    # db is published to the host too, so it must be allocated per instance like
    # the rest. Without it every instance hardcodes 3306 and the second one's db
    # container fails to bind, defeating --instance/--port-offset.
    "db": 3306,
}


# What --ci-profile accepts, mirroring ci.routes.PROFILES. Restated rather than
# imported: startup/ is its own uv project and never imports ci/, so that
# ./startup.sh stays bootstrappable on a host with none of the suite's
# dependencies. The two lists are three words long and both are pinned by tests.
CI_PROFILE_CHOICES = ("local", "dev", "prod")

# A box nobody has configured gets the most restrictive profile, never the least.
DEFAULT_CI_PROFILE = "prod"

# Present from the moment install loads the SEEK seed until the published demo and user passwords are
# changed (phase 8), so a run that dies in between is finished by the next one. Gitignored.
DEMO_LOGINS_PENDING = Path("startup") / ".demo-logins-pending"

# Where the post-rebuild drift check runs (the sync design, CI-4). Restated, like
# CI_PROFILE_CHOICES and NESSIE_PROFILES, because startup/ never imports ci/.
# Production is left out on purpose: it runs an older graph without the sync's
# own tables, so the command there reports a refusal on every single deploy.
GRAPH_DRIFT_PROFILES = ("local", "dev")


def _warn_if_proxy_token_empty(proxy_env_path: Path) -> None:
    if not read_env(proxy_env_path).get("AWS_BEARER_TOKEN_BEDROCK"):
        ui.warn(
            "AWS_BEARER_TOKEN_BEDROCK is EMPTY: CC model calls disabled until "
            f"{layout.PROXY_SECRET_ENV.as_posix()} is filled and bedrock-proxy recreated"
        )


def _nessie_env_preflight_or_exit() -> None:
    """Refuse to rebuild over a docker/nextseek.env that names pre-move paths.

    The file is gitignored and rebuild never re-renders it, so the NessieAI move
    reaches a box only through a hand edit. Rebuilding first would recreate
    nextseek on the stale values: CATALOG_FILE stops the site booting, and the
    two DMAC_* overrides silently cost every CC turn its model id and every
    turn its router. Runs before the disk review, the rollback tags and the
    build, so a refusal leaves the box exactly as it was.
    """
    result = validate.check_stale_nessie_env(REPO_ROOT)
    if not result.ok:
        ui.fail(f"stopped before building: {result.detail}")
        ui.remediation(
            "edit docker/nextseek.env as listed, confirm with "
            "grep -nE '/app/(chat_nextseek|dmac_assistant|nessie_tests)' "
            "docker/nextseek.env (expect no output), then re-run the rebuild"
        )
        raise typer.Exit(code=1)


def _disk_preflight_or_exit(
    *,
    ci_profile: str | None,
    compose_project_name: str,
    skip: bool,
    floor_override: int | None,
) -> None:
    """Measure disk before anything is built, and open the review if short.

    First because it is the only cheap moment. A build that runs out partway
    leaves a half-written image and a box with nothing left for MySQL, and the
    two commands here are the only things on these machines that consume disk in
    8 GB steps. The measurement always prints; the review only opens below the
    per-profile floor, and it never deletes anything without an answer.
    """
    result = disk_preflight.run_preflight(
        ci_profile=ci_profile,
        compose_project_name=compose_project_name,
        skip=skip,
        floor_override=floor_override,
        # A hooked or piped run has no terminal to answer a question, so the
        # review prints its plan and refuses rather than blocking forever.
        interactive=sys.stdin.isatty(),
    )
    if not result.proceed:
        ui.fail(f"stopped before building: {result.reason}")
        ui.remediation(
            "free space and re-run, or pass --no-disk-check to build anyway "
            "(the measurement still prints)"
        )
        raise typer.Exit(code=1)


def _app_preflight_or_exit(state: InstanceState) -> None:
    """Before any build: the dedicated app uid/gid is free on this host, NEXTSEEK_HOST_GID is sane, and
    local_settings.py plus the Luria key are group-readable (0640) by that gid."""
    env = state.compose_env()
    res = validate.check_app_ids(volumes.host_gid(REPO_ROOT, env))
    if not res.ok:
        ui.fail(f"{res.name}: {res.detail}")
        raise typer.Exit(code=1)
    problems = volumes.ensure_secret_group_read(REPO_ROOT, env)
    for p in problems:
        ui.fail(p)
    if problems:
        raise typer.Exit(code=1)


def _say_ownership(label: str, count: int | None, seconds: float) -> None:
    ui.info(f"{label}: {'fixed' if count is None else str(count) + ' not owned by the app uid'} ({seconds:.1f} s)")


def _check_app_ownership() -> None:
    """After an app recreate: anything not owned by the app uid (a `docker exec -u 0`, a root rollback) is fixed, loudly."""
    env = load_instance(REPO_ROOT).compose_env()
    try:
        counts = volumes.ensure_app_ownership(REPO_ROOT, env, check_only=True)
        bad = {k: v for k, v in counts.items() if v}
        if bad:
            ui.warn("OWNERSHIP: files not owned by the app uid found after the rebuild (" +
                    ", ".join(f"{k}: {v}" for k, v in bad.items()) + "). Running the fix now.")
            volumes.ensure_app_ownership(REPO_ROOT, env, check_only=False, say=_say_ownership)
        else:
            ui.ok("ownership: every app volume and bind is owned by the app uid")
    except Exception as exc:  # the rebuild itself succeeded; say the check did not run
        ui.warn(f"ownership check did not run: {exc}")


def _print_health_results(results: list[validate.HealthResult]) -> None:
    for r in results:
        printer = ui.warn if getattr(r, "warn", False) else (ui.ok if r.ok else ui.fail)
        # Escaped: a detail can carry an error text, and rich reads "[/x]" in one as a closing tag and raises.
        printer(escape(f"{r.name}: {r.detail}"))


def _reject_leaked_option_defaults(received: dict[str, object]) -> None:
    """Crash loudly if a direct Python call leaked a typer sentinel through.

    Calling an @app.command() function directly bypasses typer's CLI parsing,
    so any parameter the caller forgets arrives as its typer.Option(...)
    default -- a typer.models.OptionInfo instance, which is TRUTHY (it defines
    no __bool__/__len__ anywhere in its MRO). Exactly that leak once made
    reset()'s reinstall treat no_seed as set and silently skip every seed
    over freshly-wiped volumes. Raise at entry instead of misbehaving.
    """
    leaked = sorted(
        name for name, value in received.items()
        if isinstance(value, typer.models.OptionInfo)
    )
    if leaked:
        raise TypeError(
            "received raw typer OptionInfo sentinel(s) for: "
            + ", ".join(leaked)
            + " -- pass real values for every parameter (or invoke via the CLI)"
        )


def _install_impl(
    instance: str | None = None,
    port_offset: int | None = None,
    no_seed: bool = False,
    seek_public_url: str | None = None,
    ci_profile: str = DEFAULT_CI_PROFILE,
    yes: bool = False,
    no_disk_check: bool = False,
    disk_floor: int | None = None,
    keep_demo_passwords: bool = False,
    demo_passwords_are_public: bool = False,
) -> None:
    """Install body as plain Python with real defaults.

    The @app.command() install wrapper below is nothing but a delegate to this
    function; in-repo callers (reset's reinstall) and tests target it directly
    so no typer.Option sentinel can ever stand in for an unpassed argument.
    """
    _reject_leaked_option_defaults(dict(locals()))
    # Before the banner and before anything is written: an unusable value here
    # would otherwise be discovered only by the first CI run after the install,
    # as a pytest.exit(2) with no obvious connection to what was typed.
    if keep_demo_passwords:
        # install cannot tell which interfaces the compose ports bind, so it cannot prove
        # the box is loopback-only: the operator says so with a second flag (SEC-H21).
        ui.warn("--keep-demo-passwords: the demo and user logins stay at the PUBLISHED passwords. "
                "Anyone who can reach this box can sign in as an admin.")
        if not demo_passwords_are_public:
            ui.fail("add --demo-passwords-are-public to confirm, or drop --keep-demo-passwords.")
            raise typer.Exit(code=1)
    if ci_profile not in CI_PROFILE_CHOICES:
        ui.fail(
            f"unknown ci profile: {ci_profile!r}. "
            f"Allowed: {', '.join(CI_PROFILE_CHOICES)}."
        )
        raise typer.Exit(code=2)
    ui.banner("NExtSEEK Startup")
    total = 9

    # [1/9] Prereqs
    ui.step(1, total, "Checking prerequisites")
    failed = [r for r in prereqs.run_all() if not r.ok]
    if failed:
        for r in failed:
            ui.fail(f"{r.name}: {r.detail}")
            if r.remediation:
                ui.remediation(r.remediation)
        raise typer.Exit(code=1)
    ui.ok("docker, compose, uv, disk all OK")

    # prereqs' own disk check is the bootstrap floor (can this machine build at
    # all). This is the deploy floor, which is per-profile and much higher. They
    # answer different questions, so both run.
    _existing_for_disk = load_instance(REPO_ROOT)
    _disk_preflight_or_exit(
        ci_profile=ci_profile,
        compose_project_name=(
            _existing_for_disk.compose_project_name if _existing_for_disk else "nextseek"
        ),
        skip=no_disk_check,
        floor_override=disk_floor,
    )

    # [2/9] chat_nextseek present (it ships in-tree, under NessieAI/)
    chat_dir = layout.CHAT_NEXTSEEK_DIR.as_posix()
    ui.step(2, total, f"Verifying {chat_dir}/")
    if not (REPO_ROOT / layout.CHAT_NEXTSEEK_DIR / "pyproject.toml").exists():
        ui.fail(f"{chat_dir}/ is missing or empty")
        ui.remediation("This repo ships chat_nextseek in-tree under NessieAI/; re-clone NExtSEEK")
        raise typer.Exit(code=1)
    ui.ok(f"{chat_dir}/ present")

    # [3/9] Resolve instance + ports
    ui.step(3, total, "Configuring instance")
    name = resolve_instance_name(REPO_ROOT, instance)
    existing = load_instance(REPO_ROOT)
    if existing and not yes:
        ui.warn(f"Existing install detected (instance={existing.name}). Continuing will re-run install.")

    if port_offset is not None:
        desired = {k: v + port_offset for k, v in DEFAULT_PORTS.items()}
    else:
        desired = dict(DEFAULT_PORTS)
    ports = allocate_ports(desired)
    prefix = "" if name == REPO_ROOT.name else f"{name}-"
    # The browser-reachable SEEK URL is per-instance and must never be silently
    # reset by a re-run: resolution reads an operator's hand-set value back out of
    # the rendered env before falling back. One resolved value feeds both
    # docker/nextseek.env (Layer A) and SEEK's site_base_host (Layer B), so the
    # two cannot drift apart.
    try:
        resolved_seek_public_url = config.resolve_seek_public_url(
            REPO_ROOT,
            explicit=seek_public_url,
            instance_value=existing.seek_public_url if existing else None,
            seek_port=ports["seek"],
        )
    except config.InvalidSeekPublicUrl as exc:
        ui.fail(str(exc))
        raise typer.Exit(code=2)
    # Install keeps every value already on disk (#103). The credentials and host
    # keys are read back here, before anything is written, so one that compose
    # would read differently stops the install with nothing changed.
    try:
        kept = config.kept_values(REPO_ROOT)
    except config.UnsafeKeptValue as exc:
        ui.fail(str(exc))
        raise typer.Exit(code=2)

    # A database volume that already exists was made with some password: a new
    # one would not match it, so only a box with no data volume gets generated ones.
    fresh_db = not (volume_exists(f"{prefix}seek-mysql-db") or volume_exists(f"{prefix}neo4j-data"))
    if not fresh_db and not all(
        kept.get(k) for k in ("MYSQL_ROOT_PASSWORD", "MYSQL_PASSWORD", "NEXTSEEK_NEO4J_PASSWORD")
    ):
        ui.fail("a database data volume already exists but docker/db.env or docker/nextseek.env "
                "lacks a password. Restore the env files that went with the volume, then run install again.")
        raise typer.Exit(code=2)

    state = InstanceState(
        name=name,
        prefix=prefix,
        ports=ports,
        compose_project_name=f"nextseek{('-' + name) if prefix else ''}",
        created=datetime.datetime.now().astimezone().isoformat(),
        seek_public_url=resolved_seek_public_url,
        ci_profile=ci_profile,
    )

    # Show the install summary before any destructive action (config writes,
    # volume creation, seed import). The prompt accepts plain Y/n or one of a
    # few flag toggles so the user can adjust without aborting + re-running.
    # --yes skips the prompt but keeps the summary visible.
    def _print_summary() -> None:
        ui.console.print()
        ui.console.print("[bold]About to install with this configuration:[/bold]")
        ui.console.print(f"  Working directory   {REPO_ROOT}")
        ui.console.print(f"  Instance name       {name}")
        ui.console.print(f"  Volume prefix       {prefix or '(none)'}")
        ui.console.print(f"  Compose project     {state.compose_project_name}")
        ui.console.print("  Published ports:")
        ui.console.print(f"    NExtSEEK         http://localhost:{ports['nextseek']}")
        ui.console.print(f"    SEEK             http://localhost:{ports['seek']}")
        ui.console.print(f"    Neo4j HTTP       http://localhost:{ports['neo4j_http']}")
        ui.console.print(f"    Neo4j Bolt       [link=bolt://localhost:{ports['neo4j_bolt']}]bolt://localhost:{ports['neo4j_bolt']}[/link]")
        ui.console.print("  Credentials:")
        ui.console.print("    database passwords  generated, kept in docker/db.env and docker/nextseek.env"
                         if fresh_db else
                         "    database passwords  a data volume exists: the old defaults unless kept on disk")
        ui.console.print("    demo / user logins  random if this run loads the SEEK seed (shown once)"
                         if not keep_demo_passwords else
                         "    demo / user logins  the seed's published passwords (--keep-demo-passwords)")
        if kept:
            # Names only: these are the box's credentials.
            ui.console.print(f"  Kept from disk      {', '.join(kept)}")
        ui.console.print(f"  CI profile          {ci_profile}  (which routes ./startup.sh ci may call)")
        if no_seed:
            ui.console.print(f"  Seed import         [yellow]SKIPPED (--no-seed)[/yellow]")
        else:
            ui.console.print(f"  Seed import         startup/seed/*.gz (skipped per-db if already populated)")
        ui.console.print()

    while True:
        _print_summary()
        if yes:
            break
        response = typer.prompt(
            "Proceed? [Y/n]  (or --no-seed to toggle the seed-skip flag, then re-prompt)",
            default="y",
        ).strip()
        lower = response.lower()
        if lower in ("", "y", "yes"):
            break
        if lower in ("n", "no"):
            raise typer.Abort()
        if response == "--no-seed":
            no_seed = not no_seed
            ui.ok(f"toggled: --no-seed = {no_seed}")
            continue
        ui.fail(f"unrecognized response {response!r}. valid: y, n, --no-seed")

    save_instance(REPO_ROOT, state)
    ui.ok(f"instance={name} prefix={prefix or '(none)'} ports={ports}")

    # [4/9] Config templates
    ui.step(4, total, "Writing config templates")
    # The files on disk win over the templates (#103): the kept credentials and
    # host keys feed every file, and render_db_env/render_nextseek_env keep each
    # line already there, re-rendering only what config._render_keeping names.
    values = config.default_values(
        nextseek_port=ports["nextseek"],
        seek_port=ports["seek"],
        seek_public_url=state.seek_public_url,
        kept=kept,
        previous_ports=existing.ports if existing else None,
        generate_passwords=fresh_db,
    )
    changes = config.preview_changed_keys(REPO_ROOT, values)
    if changes["kept_differs_from_template"]:
        ui.info("kept from the files on disk (differs from a fresh install): "
                + ", ".join(changes["kept_differs_from_template"]))
    if changes["rerendered"]:
        ui.warn("re-rendered from the templates over the files on disk: "
                + ", ".join(changes["rerendered"]))
    config.render_db_env(REPO_ROOT, values)
    config.render_nextseek_env(REPO_ROOT, values)
    config.render_spawner_env(REPO_ROOT)
    if config.render_local_settings(REPO_ROOT, values).name == "local_settings.py.new":
        ui.warn("dmac/local_settings.py kept as it is; the template's version is in "
                "dmac/local_settings.py.new: diff the two and merge by hand")
    config.ensure_seek_nginx_conf(REPO_ROOT)

    compose_env = state.compose_env()
    # Install's own database steps log in with the passwords the files hold, not
    # the demo ones. The root .env still gets compose_env (its allowlist).
    db_env = {**compose_env, "MYSQL_ROOT_PASSWORD": values.mysql_root_password}
    proxy_env_path = config.render_proxy_secret_env(REPO_ROOT)
    _warn_if_proxy_token_empty(proxy_env_path)
    config.render_root_env(REPO_ROOT, compose_env, neo4j_password=values.neo4j_password)
    # The .env now holds NEXTSEEK_HOST_GID: the app uid/gid must be free and the secret files group-readable
    # (a re-install keeps an existing 0600 local_settings.py; this makes it 0640) before anything is built.
    _app_preflight_or_exit(state)
    ui.ok(
        "docker/db.env, docker/nextseek.env, docker/cc-spawner.env, "
        f"{layout.PROXY_SECRET_ENV.as_posix()}, docker/seek-nginx.conf, dmac/local_settings.py, .env"
    )

    # [5/9] Volumes
    ui.step(5, total, "Creating docker volumes")
    created = volumes.ensure_volumes(prefix)
    ui.ok(f"{len(created)} created, "
          f"{len(volumes.REQUIRED_VOLUMES) - len(created)} already existed")
    # G7-11 Task 13 (iter-1 M-1): bootstrap the `_staging` dir inside
    # dmac-cc-users ahead of Task 14's sidecar subpath mount -- no new
    # operator step, folded into the same install phase as the volumes above.
    volumes.ensure_cc_staging_dir(prefix)

    # [6/9] Seeds (gated on populated check, or skipped entirely with --no-seed)
    ui.step(6, total, "Importing seed databases")
    # The marker outlives a run that fails between the seed and phase 8: without it the re-run finds
    # SEEK populated, counts the seed as someone else's, and leaves the published passwords in place.
    demo_logins_pending = REPO_ROOT / DEMO_LOGINS_PENDING
    if no_seed:
        ui.warn("--no-seed: starting database containers only, no seed import")
        build.start_databases(REPO_ROOT, db_env)
        ui.ok("databases up (empty — populate them yourself or re-run without --no-seed)")
    else:
        missing = seed.seed_files_present(REPO_ROOT)
        if missing:
            ui.fail(f"missing seed files: {', '.join(missing)}")
            raise typer.Exit(code=1)
        build.start_databases(REPO_ROOT, db_env)
        if seed.mysql_db_is_populated("dmac", REPO_ROOT, db_env):
            ui.ok("dmac already populated; skipping")
        else:
            with ui.spinner("loading dmac.sql.gz"):
                seed.load_mysql_dump(REPO_ROOT / "startup" / "seed" / "dmac.sql.gz", "dmac", REPO_ROOT, db_env)
            ui.ok("dmac loaded")
        if seed.mysql_db_is_populated("seek_production", REPO_ROOT, db_env):
            ui.ok("seek_production already populated; skipping")
        else:
            with ui.spinner("loading seek_production.sql.gz"):
                # Before the load, so an install that dies anywhere after it still changes the logins next time.
                demo_logins_pending.touch()
                seed.load_mysql_dump(REPO_ROOT / "startup" / "seed" / "seek_production.sql.gz", "seek_production", REPO_ROOT, db_env)
            ui.ok("seek_production loaded")
        if seed.neo4j_is_populated(values.neo4j_password, REPO_ROOT, compose_env):
            ui.ok("neo4j already populated; skipping")
        else:
            ui.info("neo4j.cypher.gz — bulk-loaded via UNWIND batches (~1-2 min)")
            ui.info(f"watch progress in the Neo4j browser at http://localhost:{ports['neo4j_http']}/")
            # Never the password itself: once kept, it is the box's real one.
            ui.info("  log in as neo4j with NEXTSEEK_NEO4J_PASSWORD from docker/nextseek.env, "
                    "then run:  MATCH (n) RETURN count(n);")
            with ui.spinner("loading neo4j.cypher.gz via UNWIND batches"):
                seed.load_neo4j_dump(REPO_ROOT / "startup" / "seed" / "neo4j.cypher.gz", values.neo4j_password, REPO_ROOT, compose_env)
            ui.ok("neo4j loaded")

    # Schema fixups: applied whether or not seeds ran, so re-installs over an
    # existing populated DB also self-heal. apply_all is idempotent + skips
    # entries whose target table doesn't exist (e.g., post --no-seed on a
    # fresh volume — there's nothing to fix up yet).
    for fqn, status in schema_fixups.apply_all(REPO_ROOT, db_env):
        (ui.ok if status not in {"applied", "constraints reset"} else ui.warn)(
            f"schema fixup {fqn}: {status}"
        )

    # SEEK's public identity (its "SEEK ID", JSON-LD @id, and the sitemap it builds
    # at boot) comes from a DB-backed setting with no env-var lever, and the seed
    # carries no such row -- so without this a fresh install publishes SEEK's
    # shipped http://localhost:3000 default. Applied here, after the seed and
    # BEFORE seek's first boot ([7/9]), so the boot-time sitemap is already right
    # and no restart is ever needed. Set-if-absent: an existing row is an admin
    # decision and is reported, never overwritten.
    site_status = seek_settings.apply_site_base_host(
        REPO_ROOT, db_env, state.seek_public_url
    )
    (ui.warn if site_status.startswith("differs") else ui.ok)(
        f"SEEK site_base_host: {site_status}"
    )

    # [7/9] Build + start
    ui.step(7, total, "Building NExtSEEK image and starting the stack")
    with ui.spinner("building"):
        build.start_seek_side(REPO_ROOT, compose_env)
        build.build_and_start_nextseek(REPO_ROOT, compose_env)
        build.start_cc_stack(REPO_ROOT, compose_env)
    with ui.spinner(f"waiting for NExtSEEK to respond on :{ports['nextseek']} (gunicorn ~1-2 min to boot)"):
        build.wait_for_nextseek_http(ports["nextseek"])
    ui.ok("stack up")

    # Seed the SEEK filestore: the content blobs that seek_production.sql.gz's
    # metadata points at. Runs here (not in the [6/9] DB block) because it needs
    # the seek container up with its filestore dirs initialized — which happens
    # in start_seek_side() above. Gated like the DB seeds: skipped with
    # --no-seed, skipped if assets already exist. The ~215MB archive isn't in
    # git; if it's absent locally we download it from S3, and only warn-and-skip
    # if that download fails (so install still completes offline).
    if not no_seed:
        if seed_filestore.filestore_is_populated(REPO_ROOT, compose_env):
            ui.ok("SEEK filestore already populated; skipping")
        else:
            if not seed_filestore.archive_present(REPO_ROOT):
                try:
                    with ui.spinner("downloading filestore.tar.gz (~215MB) from S3"):
                        seed_filestore.download_archive(REPO_ROOT)
                    ui.ok("filestore.tar.gz downloaded")
                except Exception as exc:  # network/checksum — non-fatal, keep installing
                    ui.warn(f"could not download filestore archive ({exc}); skipping filestore seed")
            if seed_filestore.archive_present(REPO_ROOT):
                with ui.spinner("loading filestore.tar.gz into the seek volume"):
                    seed_filestore.load_filestore(REPO_ROOT, compose_env)
                ui.ok("SEEK filestore loaded")

    # Data cleanup: the dev seed brings along the dev user's chat history
    # which mostly shows up as untitled "New chat" placeholders. Clear those
    # so a fresh install presents an empty assistant sidebar.
    #
    # MUST run after phase 7. The 'title' column is added by Django migration
    # 0003_chatsession_title (real DDL AddField, not state-only) which runs
    # when the nextseek container starts — i.e., during phase 7. Running this
    # earlier hits MySQL error 1054 (Unknown column 'title') because the seed
    # dump's CREATE TABLE predates that migration.
    stale_chats = seed_cleanup.clear_stale_chat_sessions(REPO_ROOT, db_env)
    if stale_chats > 0:
        ui.ok(f"cleared {stale_chats} stale chat session(s) with no title")

    # [8/9] Users
    ui.step(8, total, "Verifying test users")
    missing_users = users.verify_users_present(REPO_ROOT, db_env)
    if missing_users:
        ui.warn(f"missing users: {', '.join(missing_users)} (seed dump should include them; investigate)")
    else:
        ui.ok("demo + user present")
    new_logins: dict[str, str] | None = None
    if keep_demo_passwords:
        demo_logins_pending.unlink(missing_ok=True)   # the operator's answer, for later runs too
    elif demo_logins_pending.exists():
        new_logins = users.set_random_passwords(REPO_ROOT, db_env, compose_env)
        if new_logins is None:
            ui.fail("demo and user still have the published passwords: password rotation failed. "
                    "Run install again to retry, and do not expose this box until it succeeds.")
            raise typer.Exit(code=1)
        else:
            demo_logins_pending.unlink(missing_ok=True)
            ui.ok("demo + user given random passwords (shown once, not saved):")
            # Shown here, before any step that can fail: a failed health check
            # later must not leave the changed passwords unseen.
            for login, pw in new_logins.items():
                ui.info(f"      {login} / {pw}")
            ui.info("  Change them again in SEEK: My Account")

    # [9/9] Validate
    ui.step(9, total, "Health checks")
    results = validate.run_all_health_checks(ports, REPO_ROOT, db_env)
    failed_checks = [r for r in results if not r.ok]
    _print_health_results(results)
    if failed_checks:
        raise typer.Exit(code=1)

    ui.banner(f"Ready — http://localhost:{ports['nextseek']}/")
    ui.info("")
    ui.info("Next steps before this install goes beyond a private localhost demo:")
    ui.info("  → Read NExtSTEPS.md (top of the repo)")
    ui.info(f"  → Log in: http://localhost:{ports['nextseek']}/")
    ui.info(f"  → Your own sample types and assays: http://localhost:{ports['nextseek']}/docs/your-own-data/ "
            "(themes/NextSeek/docs/your-own-data.md)")
    if not new_logins:
        ui.info("  → If this install loaded the seed with --keep-demo-passwords, rotate the "
                "published demo/user passwords via the SEEK admin UI")
    for line in _ci_next_step_lines(ci_profile):
        ui.info(line)


@app.command()
def install(
    instance: str | None = typer.Option(None, "--instance", help="Named instance for multi-install."),
    port_offset: int | None = typer.Option(None, "--port-offset", help="Add N to every default port."),
    no_seed: bool = typer.Option(False, "--no-seed", help="Skip seed import entirely (databases will start empty)."),
    seek_public_url: str | None = typer.Option(
        None,
        "--seek-public-url",
        help=(
            "Browser-reachable SEEK base URL for this instance, e.g. "
            "https://seek.your-domain.org (no path). Defaults to the value already "
            "in docker/nextseek.env, else this instance's stored value, else "
            "http://localhost:<seek port>. Feeds both NExtSEEK's SEEK_PUBLIC_URL "
            "and SEEK's own site_base_host."
        ),
    ),
    ci_profile: str = typer.Option(
        DEFAULT_CI_PROFILE,
        "--ci-profile",
        help=(
            "Which CI profile this box declares: local, dev or prod. It decides "
            "which routes the post-deploy smoke suite may call here. Defaults to "
            "prod, the most restrictive, so an unconfigured box is never widened "
            "by accident. Stored in startup/.instance.json."
        ),
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompts."),
    no_disk_check: bool = typer.Option(
        False,
        "--no-disk-check",
        help="Measure and print disk as usual, but never gate or offer a purge.",
    ),
    disk_floor: int | None = typer.Option(
        None,
        "--disk-floor",
        help="Override the per-profile free-space floor, in GB.",
    ),
    keep_demo_passwords: bool = typer.Option(
        False,
        "--keep-demo-passwords",
        help="Keep the seed's published demo/user passwords (a private laptop only). "
             "Needs --demo-passwords-are-public.",
    ),
    demo_passwords_are_public: bool = typer.Option(
        False,
        "--demo-passwords-are-public",
        help="Confirms --keep-demo-passwords: the logins are published, so the box must not be reachable by others.",
    ),
) -> None:
    """First-time install: prereqs, config, volumes, seeds, build, users, validate."""
    # Thin CLI shim: NO logic here. Anything beyond this delegate would run
    # with truthy OptionInfo defaults if install() were ever again called
    # directly as a Python function (test_install_command_body_is_only_the_
    # impl_delegate enforces this).
    _install_impl(
        instance=instance,
        port_offset=port_offset,
        no_seed=no_seed,
        seek_public_url=seek_public_url,
        ci_profile=ci_profile,
        yes=yes,
        no_disk_check=no_disk_check,
        disk_floor=disk_floor,
        keep_demo_passwords=keep_demo_passwords,
        demo_passwords_are_public=demo_passwords_are_public,
    )


@app.command(name="fix-ownership")
def fix_ownership(
    instance: str | None = typer.Option(None, "--instance"),
    check: bool = typer.Option(
        False, "--check", help="Count what is not owned by the app uid and change nothing (exit 1 if any)."),
) -> None:
    """Hand every writable volume and bind of web and nextseek to the dedicated app uid (10001).

    Before the switchover (a running web or nextseek, or the app image, not on 10001:10001) it skips
    dmac-cc-users and says so: the old-uid agents still own their 0600 files there, and the switchover
    rebuild fixes that volume with the app stopped. Everything else is safe to pre-chown while the old
    root containers run; the per-target seconds time the switchover window."""
    state = load_instance(REPO_ROOT)
    if state is None:
        ui.fail("no instance found — run 'startup install' first")
        raise typer.Exit(code=1)
    config.ensure_host_gid(REPO_ROOT)   # compose needs it for every verb
    t0 = time.monotonic()
    try:
        # Before the switchover the running agents still own their files in dmac-cc-users under the old
        # uid; a chown there would lock them out. Everything else is safe to pre-chown (root ignores owners).
        before = not check and volumes.before_switchover(REPO_ROOT, state.compose_env())
        if before:
            ui.warn("SKIPPING dmac-cc-users: a running web or nextseek, or the app image, is not on 10001:10001 "
                    "yet (the switchover rebuild fixes that volume with the app stopped); pre-chowning the "
                    "other volumes and binds")
        counts = volumes.ensure_app_ownership(REPO_ROOT, state.compose_env(), check_only=check,
                                              skip_cc_users=before, say=_say_ownership)
    except Exception as exc:
        ui.fail(f"ownership pass failed: {exc}")
        raise typer.Exit(code=1) from exc
    ui.info(f"total {time.monotonic() - t0:.1f} s")
    if check and any(counts.values()):
        raise typer.Exit(code=1)


@app.command()
def doctor(
    instance: str | None = typer.Option(None, "--instance"),
    scope: str = typer.Option(
        "full",
        "--scope",
        help="full (default) or app for a namespaced app-only deploy cohort",
    ),
) -> None:
    """Read-only diagnostic for an existing install."""
    from startup.steps.doctor import diagnose

    ui.banner("NExtSEEK Startup Doctor")
    try:
        results = diagnose(REPO_ROOT, scope=scope)
    except ValueError as exc:
        ui.fail(str(exc))
        raise typer.Exit(code=2) from exc
    any_failed = False
    for name, ok, detail in results:
        if ok and detail.startswith("warning: "):
            ui.warn(escape(f"{name}: {detail}"))
        elif ok:
            ui.ok(f"{name}: {detail}")
        else:
            ui.fail(f"{name}: {detail}")
            any_failed = True
    if any_failed:
        raise typer.Exit(code=1)


@app.command(name="key-check")
def key_check(
    notify: bool = typer.Option(False, "--notify", help="Email the team when the result changes, and daily near expiry."),
) -> None:
    """Free check of the Bedrock API key: AWS accepts it, the services that hold it run it, and its expiry."""
    _key_check_impl(notify=bool(notify))


def _key_check_impl(*, notify: bool) -> None:
    import socket

    from startup.lib import notify as mail
    from startup.lib.docker_ops import compose_exec
    from startup.steps import bedrock_key as bk

    state = load_instance(REPO_ROOT)
    env = state.compose_env() if state else {}
    report = bk.check(REPO_ROOT, running=lambda s: bk.running_sha8(
        s, lambda svc, cmd: compose_exec(svc, cmd, REPO_ROOT, env)))
    for line in report.lines():
        print(line)
    if notify:
        path = REPO_ROOT / "startup" / ".key-check-state.json"
        subject, new_state = bk.alert(bk.load_state(path), report, datetime.date.today(),
                                      host=socket.gethostname().split(".")[0])
        if subject:
            body = "\n".join(report.lines()) + (
                "\n\nTo replace the key: make a new Bedrock API key in AWS, then on this box run "
                "./startup.sh set-bedrock-key (DEPLOYMENT.md section 8).")
            sent, detail = mail.send(subject, body, mail.app_env(REPO_ROOT, None))
            print(f"email: {detail}")
            if sent:
                bk.save_state(path, new_state)
        else:
            bk.save_state(path, new_state)
        _mail_relay_refusals(path, env, mail, bk)
    if report.failures():
        raise typer.Exit(code=1)


def _mail_relay_refusals(state_path: Path, env: dict[str, str], mail, bk) -> None:
    """Mail the relay's refused calls since the last run (hardening item 6), so misuse is seen the same day."""
    import os
    import socket
    import subprocess

    state = bk.load_state(state_path)
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    since = state.get("relay_since") or "65m"
    try:
        out = subprocess.run(["docker", "compose", "logs", "--no-color", "--since", since, "bedrock-proxy"],
                             cwd=REPO_ROOT, env={**os.environ, **env}, capture_output=True,
                             text=True, timeout=60, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"relay log: could not read ({type(exc).__name__})")
        return
    lines = bk.relay_refusals(out)
    print(f"relay: {len(lines)} refused call(s) since {since}")
    if lines:
        host = socket.gethostname().split(".")[0]
        sent, detail = mail.send(
            f"NExtSEEK {host}: the Bedrock relay refused {len(lines)} call(s)",
            "The relay refused calls outside what a Container-CC turn makes (method and path only):\n"
            + "\n".join(lines[:50]) + "\n\nRead the relay log and the turns of the same minutes.",
            mail.app_env(REPO_ROOT, None))
        print(f"email: {detail}")
        if not sent:
            return
    state["relay_since"] = now
    bk.save_state(state_path, state)


@app.command(name="set-bedrock-key")
def set_bedrock_key(
    expires: str = typer.Option("", "--expires", help="The key's expiry, YYYY-MM-DD (default: 90 days from today)."),
) -> None:
    """Install a new Bedrock API key: read from stdin (never the command line), refused if AWS refuses it,
    written to the one key file, then nextseek, web and bedrock-proxy are recreated and checked."""
    _set_bedrock_key_impl(expires=str(expires or ""))


def _set_bedrock_key_impl(*, expires: str) -> None:
    import getpass

    from startup.lib.docker_ops import compose_exec, compose_up
    from startup.steps import bedrock_key as bk

    state = load_instance(REPO_ROOT)
    env = state.compose_env() if state else {}
    key = (getpass.getpass("New Bedrock API key (hidden): ") if sys.stdin.isatty() else sys.stdin.readline())
    from startup.lib import container_logs, web_swap
    from startup.lib.docker_ops import DockerOpsError

    def recreate(services) -> None:
        # The worker and the relay in place (a relay recreate cuts an agent turn that is streaming); web through
        # the same gap-free swap a rebuild uses: the old web finishes its chat turns while the new one starts.
        in_place = [s for s in services if s != "web"]
        ui.info(f"recreating {', '.join(in_place)}")
        container_logs.save_services(REPO_ROOT, env, in_place, warn=ui.warn)
        compose_up(in_place, REPO_ROOT, env, force_recreate=True, no_deps=True)
        ui.info("swapping web (the old container finishes its chat turns first; this can take minutes)")
        web_swap.swap(web_swap.make_runner(REPO_ROOT, env), REPO_ROOT, say=ui.info, warn=ui.warn)

    try:
        until = bk.set_key(
            REPO_ROOT, key, recreate=recreate,
            backup_dir=Path.home() / "backups", lock_path=Path.home() / "launch.lock",
            expires=datetime.date.fromisoformat(expires) if expires else None)
    except (ValueError, bk.KeyRefused, bk.BoxBusy) as exc:
        ui.fail(str(exc))
        raise typer.Exit(code=2) from exc
    except (DockerOpsError, web_swap.SwapError) as exc:
        ui.fail(f"the key file is written, but a service was not recreated: {exc}. Run "
                "./startup.sh set-bedrock-key again with the same key (it rewrites the file and recreates all "
                "three), then ./startup.sh key-check")
        raise typer.Exit(code=1) from exc
    ui.ok(f"key written to {bk.SECRET} (expires {until}); nextseek and bedrock-proxy recreated, web swapped")
    report = bk.Report(failures_=["not checked yet"])
    for _ in range(18):  # the recreated services need about a minute and a half
        time.sleep(10)
        report = bk.check(REPO_ROOT, running=lambda s: bk.running_sha8(
            s, lambda svc, cmd: compose_exec(svc, cmd, REPO_ROOT, env)))
        if not report.failures() and not any("not running" in w for w in report.warnings()):
            break
    for line in report.lines():
        print(line)
    if report.failures():
        raise typer.Exit(code=1)


@app.command()
def reset(
    instance: str | None = typer.Option(None, "--instance"),
    keep_config: bool = typer.Option(False, "--keep-config"),
    yes: bool = typer.Option(False, "--yes", "-y"),
    drop_data: bool = typer.Option(
        False, "--drop-data",
        help="Also delete the instance's data volumes (MySQL, Neo4j, SEEK files, Solr, CC users). "
             "Asks for the instance name even with --yes.",
    ),
) -> None:
    """Delete the config files and the queue volumes, then re-run install.

    The data volumes (MySQL, Neo4j, SEEK files, Solr, CC users) are kept; add
    --drop-data to delete them too.
    """
    from startup.lib.docker_ops import DockerOpsError, compose_down

    state = load_instance(REPO_ROOT)
    if state is None:
        ui.fail("no instance to reset — startup/.instance.json missing")
        raise typer.Exit(code=1)

    if keep_config:
        # The re-install would refuse it after the volumes are gone: refuse it now.
        try:
            config.kept_values(REPO_ROOT)
        except config.UnsafeKeptValue as exc:
            ui.fail(str(exc))
            raise typer.Exit(code=2)

    if not keep_config and (
        volume_exists(f"{state.prefix}seek-mysql-db") or volume_exists(f"{state.prefix}neo4j-data")
    ):
        # The data volumes survive the teardown and need these passwords back.
        env_now = {**read_env(REPO_ROOT / "docker" / "db.env"),
                   **read_env(REPO_ROOT / "docker" / "nextseek.env")}
        bad = [k for k in ("MYSQL_ROOT_PASSWORD", "MYSQL_PASSWORD", "NEXTSEEK_NEO4J_PASSWORD")
               if "$" in env_now.get(k, "")]
        if bad:
            ui.fail(f"{', '.join(bad)} holds a $, so reset cannot carry it to the data volumes "
                    "that survive. Nothing was changed. Run `reset --keep-config` or fix the value first.")
            raise typer.Exit(code=2)

    if drop_data:
        ui.warn(f"--drop-data DELETES the data volumes of instance '{state.name}' "
                "(MySQL, Neo4j, SEEK files, Solr, CC users), then re-seeds.")
    else:
        ui.info(
            f"Reset deletes the config files and the queue volumes (attribute broker, batch "
            f"upload state, Luria ssh) of instance '{state.name}' and re-runs install. "
            "Your data volumes (MySQL, Neo4j, SEEK files, Solr, CC users) are kept."
        )
    if not yes:
        typer.confirm("Continue?", abort=True)
    if drop_data:
        # Never skipped by --yes: this is the one step that cannot be undone.
        typed = typer.prompt(f"Type the instance name ({state.name}) to delete its data")
        if typed.strip() != state.name:
            ui.fail("name did not match; nothing was changed")
            raise typer.Exit(code=1)

    ui.step(1, 3, "Stopping containers and dropping the queue volumes")
    compose_down(project_dir=REPO_ROOT, env=state.compose_env(), volumes=True)
    ui.ok("stack down, queue volumes dropped")
    if drop_data:
        try:
            removed = volumes.remove_volumes(state.prefix)
        except DockerOpsError as exc:
            ui.fail(str(exc))
            raise typer.Exit(code=1) from exc
        ui.ok(f"data volumes removed: {', '.join(removed) or 'none present'}")

    if not keep_config:
        ui.step(2, 3, "Removing config files")
        # The two host keys go across the wipe like the SEEK URL below: the
        # re-install reads them back from a docker/nextseek.env holding only them.
        carried = {
            key: value
            for key in ("DJANGO_ALLOWED_HOSTS", "DJANGO_CSRF_TRUSTED_ORIGINS")
            if (value := config.read_rendered_value(REPO_ROOT, key))
        }
        # The data volumes are external: `compose down -v` keeps them, and with them
        # the database passwords the env files hold. Carry those across too, or the
        # re-install would fall back to the old defaults and be refused. A value
        # with a $ is left out (install refuses it; reset is the way out of that).
        db_kept = {}
        if volume_exists(f"{state.prefix}seek-mysql-db") or volume_exists(f"{state.prefix}neo4j-data"):
            db_env_now = read_env(REPO_ROOT / "docker" / "db.env")
            db_kept = {k: db_env_now[k] for k in ("MYSQL_ROOT_PASSWORD", "MYSQL_PASSWORD")
                       if db_env_now.get(k) and "$" not in db_env_now[k]}
            neo = config.read_rendered_value(REPO_ROOT, "NEXTSEEK_NEO4J_PASSWORD")
            if neo and "$" not in neo:
                carried["NEXTSEEK_NEO4J_PASSWORD"] = neo
        for p in [
            REPO_ROOT / "docker" / "db.env",
            REPO_ROOT / "docker" / "nextseek.env",
            REPO_ROOT / "docker" / "cc-spawner.env",
            layout.proxy_secret_env(REPO_ROOT),
            # A box that never moved its token still has it here. Reset claims
            # to remove config, so it must not leave the real token behind.
            layout.legacy_proxy_secret_env(REPO_ROOT),
            REPO_ROOT / "dmac" / "local_settings.py",
            REPO_ROOT / "dmac" / "local_settings.py.new",
            REPO_ROOT / ".env",
            REPO_ROOT / "startup" / ".instance.json",
        ]:
            if p.exists():
                p.unlink()
                ui.ok(f"removed {p.relative_to(REPO_ROOT)}")
        if db_kept:
            write_env(REPO_ROOT / "docker" / "db.env", db_kept)
            ui.ok(f"carried {', '.join(db_kept)} (the data volumes survive)")
        if carried:
            write_env(REPO_ROOT / "docker" / "nextseek.env", carried)
            ui.ok(f"carried {', '.join(carried)} into the re-install")
    else:
        ui.step(2, 3, "Keeping config files (--keep-config)")

    ui.step(3, 3, "Re-running install")
    # Carry the instance's SEEK public URL across the wipe: .instance.json (and,
    # without --keep-config, docker/nextseek.env) have just been deleted, so both
    # of the resolver's fallback sources are gone and reset would otherwise
    # silently regress a dev/prod instance to the localhost default.
    # Every install parameter is passed explicitly (parity enforced by
    # test_reset_call_passes_every_install_parameter): an omitted one would
    # arrive as its truthy typer.Option sentinel -- which once made this very
    # call skip every seed. no_seed=False is the point of reset: freshly
    # dropped volumes MUST be reseeded.
    install(
        instance=instance,
        port_offset=None,
        no_seed=False,
        seek_public_url=state.seek_public_url or None,
        # Carried across the wipe for the same reason as the SEEK URL: .instance.json
        # has just been deleted, so an omitted value would silently re-declare a dev
        # box as prod -- narrowing, not widening, but still a change nobody asked for.
        ci_profile=state.ci_profile or DEFAULT_CI_PROFILE,
        yes=True,
        no_disk_check=False,
        disk_floor=None,
        keep_demo_passwords=False,
        demo_passwords_are_public=False,
    )


@app.command()
def rebuild(
    instance: str | None = typer.Option(None, "--instance"),
    component: str = typer.Option(
        "app",
        "--component",
        "--service",
        help="app, cc-agent, nextseek-sidecar, bedrock-proxy, cc-spawner, or custom-stack",
    ),
    source_tree: Path | None = typer.Option(
        None,
        "--source-tree",
        help=(
            "Clean checkout at exact origin/dev used only as the image build context; "
            "runtime services retain this instance's existing bind-mount paths."
        ),
    ),
    builder: str | None = typer.Option(
        None,
        "--builder",
        help="Use an explicitly named Buildx builder (for isolated disposable cache).",
    ),
    restart: bool = typer.Option(
        True,
        "--restart/--no-restart",
        help="Restart component runtimes after building (default: enabled).",
    ),
    registry_push: bool = typer.Option(
        True,
        "--registry-push/--no-registry-push",
        help="Run the non-fatal off-box baseline push after building (default: enabled).",
    ),
    run_ci_after: bool = typer.Option(
        True,
        "--ci/--no-ci",
        help="Run the CI smoke suite after the rebuild (default: enabled).",
    ),
    no_disk_check: bool = typer.Option(
        False,
        "--no-disk-check",
        help="Measure and print disk as usual, but never gate or offer a purge.",
    ),
    disk_floor: int | None = typer.Option(
        None,
        "--disk-floor",
        help="Override the per-profile free-space floor, in GB.",
    ),
    nessie: bool = typer.Option(
        True, "--nessie/--no-nessie",
        help="Include the Nessie lane (three NS questions and one CC question, about "
             "$0.30) in the post-rebuild CI. App rebuilds on local and dev only.",
    ),
    stop_first: bool = typer.Option(
        False, "--stop-first",
        help="Stop and recreate the web server in place (a gap of about a minute) instead "
             "of swapping a new one in beside the old. A pending migration forces this.",
    ),
    recreate_nginx: bool = typer.Option(
        False, "--recreate-nginx",
        help="Recreate nextseek_nginx (and only it) so it serves the checkout's "
             "docker/nginx.conf, then check the app and SEEK. Never on by default.",
    ),
) -> None:
    """Safely rebuild a first-party component without touching volumes."""
    from startup.lib import container_logs, web_swap
    from startup.lib.docker_ops import compose_build, compose_up
    from startup.lib.deploy_source import DeploySourceError, resolve_verified_source
    from startup.lib.rebuild_policy import resolve_component
    from startup.steps import rollback_tags

    state = load_instance(REPO_ROOT)
    if state is None:
        ui.fail("no instance found — run 'startup install' first")
        raise typer.Exit(code=1)

    # Phase 4 compose interpolates ${NEXTSEEK_HOST_GID:?...}, so every compose verb fails until .env has it.
    config.ensure_host_gid(REPO_ROOT)
    try:
        policy = resolve_component(component, state.compose_project_name)
    except ValueError as exc:
        ui.fail(str(exc))
        raise typer.Exit(code=2) from exc

    # Before the disk review: a box that is going to be refused should not be
    # walked through a purge first.
    _nessie_env_preflight_or_exit()
    # A pin a killed swap left behind may name a container that is gone. Every way
    # this rebuild replaces web (swap, start, stop-first recreate) would then report
    # success while nginx answers 502, so refuse before building anything.
    if restart and "web" in policy.restart_services:
        try:
            web_swap.refuse_leftover_pin(REPO_ROOT)
        except web_swap.SwapError as exc:
            ui.fail(str(exc))
            raise typer.Exit(code=1) from exc
    # A box installed before the CC spawner existed has no token pair yet; write it
    # here (it only adds a key to docker/nextseek.env, never re-renders the file).
    if (REPO_ROOT / "docker" / "nextseek.env").exists():
        config.render_spawner_env(REPO_ROOT)
    if {"web", "nextseek"} & set(policy.restart_services):
        _app_preflight_or_exit(state)

    _disk_preflight_or_exit(
        ci_profile=state.ci_profile,
        compose_project_name=state.compose_project_name,
        skip=no_disk_check,
        floor_override=disk_floor,
    )

    build_root = REPO_ROOT
    if source_tree is not None:
        try:
            build_root = resolve_verified_source(REPO_ROOT, source_tree)
        except DeploySourceError as exc:
            ui.fail(str(exc))
            ui.remediation(
                "fetch origin/dev, fast-forward the runtime checkout, and use a clean "
                "detached worktree at that exact SHA"
            )
            raise typer.Exit(code=1) from exc

    ui.banner(f"Rebuilding {policy.name} for instance {state.name}")
    if build_root != REPO_ROOT:
        ui.info(f"clean deploy source: {build_root}")
    wanted_images = [image.local_image for image in policy.images]
    with ui.spinner("creating verified pre-rebuild rollback tags"):
        try:
            prepared = rollback_tags.create_verified(wanted_images, build_root)
        except rollback_tags.RollbackTagError as exc:
            # Reachable only when docker itself cannot answer. An image that is
            # simply absent is a first build, handled below.
            ui.fail(str(exc))
            ui.remediation(
                "docker could not be queried, so no rollback point can be proven: "
                "check the daemon (`docker info`) and retry"
            )
            raise typer.Exit(code=1) from exc
    for tag in prepared:
        ui.ok(f"rollback tag verified: {tag.tag} ({tag.image_id})")
    # Loud, because silence here is indistinguishable from "a rollback point
    # was made". These are the images that did not exist to tag.
    tagged = {tag.source for tag in prepared}
    for image in (i for i in wanted_images if i not in tagged):
        ui.warn(
            f"no existing image for {image} — FIRST BUILD, no rollback point "
            "will exist for this component"
        )

    with ui.spinner(f"building {policy.name}"):
        compose_build(
            services=policy.build_services,
            project_dir=build_root,
            env=state.compose_env(),
            builder=builder,
        )
    def keep_logs(*services: str) -> None:
        container_logs.save_services(REPO_ROOT, state.compose_env(), services, warn=ui.warn)

    if policy.restart_services and restart:
        # The web server is replaced without a gap unless the operator asked for
        # stop-first or the new image carries a migration (old code must not run on
        # a new schema). Everything else restarts in place, as it always did.
        swap_web = "web" in policy.restart_services and not stop_first
        app_services = bool({"web", "nextseek"} & set(policy.restart_services))
        # Switchover to the dedicated app uid: an old root web beside a new one leaves files the new one
        # cannot touch, and dmac-cc-users changes owner too, so stop web, nextseek AND the sidecar, fix
        # every volume and bind, start the sidecar, then the app.
        try:
            user_changed = app_services and volumes.app_user_change(REPO_ROOT, state.compose_env())
        except Exception as exc:  # unreadable: carry on as before; the CHECK after the recreate still runs
            user_changed = False
            ui.warn(f"could not compare the running and new app user ({exc}); not treating this as a switchover")
        switchover_sidecar = False
        if user_changed:
            # The agent and the sidecar share dmac-cc-users with the app: both must already be on the app uid.
            try:
                peers = volumes.peers_not_on_app_uid(REPO_ROOT, state.compose_env())
            except Exception as exc:
                peers = [f"could not check the cc-agent and sidecar images ({exc})"]
            if peers:
                ui.fail(f"switchover refused, nothing stopped: not on {ownership.APP_UID}: " + "; ".join(peers))
                ui.remediation("./startup.sh rebuild --component cc-agent, then ./startup.sh rebuild --component "
                               "nextseek-sidecar, then this rebuild again (the new app image is built; the old "
                               "containers keep running)")
                raise typer.Exit(code=1)
            swap_web = False
            ui.warn("the app containers change user (to 10001): no swap. Stopping web, nextseek and the "
                    "sidecar, fixing ownership of every volume and bind, then starting the sidecar and "
                    "the app; users see the restart page meanwhile.")
            keep_logs(*ownership.STOP_SERVICES)   # before the stop: a slow save must not lengthen it
            try:
                with ui.spinner("stopping web, nextseek and the sidecar"):
                    volumes.stop_app_services(REPO_ROOT, state.compose_env())
                volumes.ensure_app_ownership(REPO_ROOT, state.compose_env(), check_only=False,
                                             say=_say_ownership)
                compose_up(services=("nextseek-sidecar",), project_dir=REPO_ROOT, env=state.compose_env(),
                           force_recreate=True, no_deps=True)
            except Exception as exc:
                # web, nextseek and the sidecar may all be stopped now: say exactly how to bring them back.
                ui.fail(f"switchover failed part-way: {exc}")
                ui.remediation("web, nextseek and the sidecar may be stopped. From the repo: "
                               "`docker compose stop web nextseek nextseek-sidecar`, then "
                               "`./startup.sh fix-ownership`, then "
                               "`docker compose up -d nextseek-sidecar web nextseek`")
                raise typer.Exit(code=1) from exc
            switchover_sidecar = True
        if swap_web:
            run_docker = web_swap.make_runner(REPO_ROOT, state.compose_env())
            with ui.spinner("checking the new image for pending migrations"):
                pending, why = web_swap.migrations_pending(run_docker)
            if pending:
                swap_web = False
                ui.warn("this image has pending migrations (or the check could not run), so web is "
                        "stopped and recreated instead of swapped: users see the restart page for "
                        f"about a minute. {why}")
        in_place = tuple(s for s in policy.restart_services
                         if s != "web" and not (switchover_sidecar and s == "nextseek-sidecar"))
        # Every save before the first recreate: stop-first web is down until the worker is back. The swap saves web
        # itself, and the switchover has saved its three.
        keep_logs(*(s for s in policy.restart_services if not (s == "web" and swap_web)
                    and not (switchover_sidecar and s in ownership.STOP_SERVICES)))
        with ui.spinner(f"recreating {policy.name} runtimes"):
            if "web" in policy.restart_services and not swap_web:
                # Stop-first: web alone, before the worker. The old web drains and
                # stops before the worker is recreated and migrates, so old code never
                # serves on the new schema; the new web waits in the entrypoint until
                # the worker has migrated.
                compose_up(
                    services=("web",),
                    project_dir=REPO_ROOT,
                    env=state.compose_env(),
                    force_recreate=True,
                    no_deps=True,
                )
            compose_up(
                services=in_place,
                project_dir=REPO_ROOT,
                env=state.compose_env(),
                force_recreate=True,
                no_deps=True,
            )
        if swap_web:
            try:
                ui.info("swapping web (the old container finishes its chat turns first)")
                web_swap.swap(run_docker, REPO_ROOT, say=ui.info, warn=ui.warn)
            except web_swap.SwapError as exc:
                ui.fail(f"web swap failed: {exc}")
                raise typer.Exit(code=1) from exc
        ui.ok(f"{policy.name} rebuilt and restarted")
        if app_services:
            _check_app_ownership()
        # Start the front door if it is down, and do nothing else to it. A plain
        # `up` also recreates a RUNNING nginx whose service definition differs in
        # the checkout's compose file; on a pre-split box that served a conf naming
        # `web` before `web` existed (prod 502, 2026-10-26). `--no-recreate` makes
        # it a no-op on a running nginx (docker/nginx.conf re-resolves `web` per
        # request, so a web swap needs no restart); a changed definition waits for
        # --recreate-nginx, and the nginx config check below says so. --no-deps
        # keeps it from touching any other service. A stopped nginx used to
        # survive every rebuild, and the CI hook then spent its whole readiness
        # floor on a refused port.
        if not recreate_nginx:  # the recreate below starts it too
            compose_up(
                services=("nextseek_nginx",),
                project_dir=REPO_ROOT,
                env=state.compose_env(),
                no_deps=True,
                no_recreate=True,
            )
            ui.ok("front door (nextseek_nginx) running")
    elif not policy.restart_services:
        ui.ok(f"{policy.name} image rebuilt; no persistent container to restart")
    else:
        ui.ok(f"{policy.name} image rebuilt; runtime restart deferred by request")

    recreate_failed = False
    if recreate_nginx:
        # Its own step: nginx only (--no-deps), never SEEK, neo4j or anything else.
        ui.step(1, 1, "recreating the front door (nextseek_nginx) for docker/nginx.conf")
        seek_before = validate.seek_started_at(REPO_ROOT, state.compose_env())
        container_logs.save_services(REPO_ROOT, state.compose_env(), ("nextseek_nginx",), warn=ui.warn)
        compose_up(
            services=("nextseek_nginx",),
            project_dir=REPO_ROOT,
            env=state.compose_env(),
            force_recreate=True,
            no_deps=True,
        )
        checks = validate.check_after_nginx_recreate(
            state.ports, seek_before, validate.seek_started_at(REPO_ROOT, state.compose_env()))
        _print_health_results(list(checks))
        recreate_failed = not all(c.ok for c in checks)
    else:
        nginx_cfg = validate.check_nginx_config(REPO_ROOT, state.compose_env())
        if not nginx_cfg.ok or nginx_cfg.warn:
            ui.warn(nginx_cfg.detail)

    # Stack health, step 1 of CI. Every first-party image, not just this
    # component's: a bare `rebuild` builds only the app image, so the routine
    # deploy is exactly the one that can leave cc-agent's image absent for weeks,
    # or baking context files the app has moved past, and the smoke suite never
    # requests the Container-CC routes. That context is compared with the tree
    # this rebuild built from, not the runtime checkout. Reported here, at the
    # top of the output. A down app or front door stops the suite before it
    # starts; anything else is exited on at the end, so it never costs the run.
    health = validate.stack_health(REPO_ROOT, state.compose_env(),
                                   state.compose_project_name, checkout=build_root)
    _report_health(health)

    # Does the graph the site searches still equal MySQL (CI-4)? Advisory, like
    # the CC checks above: the suite still runs and its result still stands, and
    # a drifted graph is exited on at the end, where nothing is thrown away.
    graph_drift = _graph_drift(state, app_rebuild=_is_app_rebuild(policy),
                               stack_is_up=health.testable)
    if graph_drift is not None:
        _print_health_results([graph_drift])

    # How is the graph sync itself doing? Every profile, production included, where nothing else
    # checks it. Advisory, like drift: the suite still runs, and the rebuild exits red on it at the end.
    graph_sync_health = _graph_sync_health(state, stack_is_up=health.testable)
    if graph_sync_health is not None:
        _print_health_results([graph_sync_health])

    # Off-box rollback baselines (DEPLOYMENT.md §5.2). Non-fatal by contract,
    # and belt-and-braces guarded: the deploy is never hostage to the registry.
    if registry_push:
        try:
            from startup.steps import registry_push as registry_push_step

            for outcome in registry_push_step.push_baselines(
                REPO_ROOT,
                compose_project_name=state.compose_project_name,
                images=policy.images,
                git_root=build_root,
            ):
                registry_push_step.render_outcome(outcome)
        except Exception as exc:
            ui.warn(f"off-box baseline push step crashed ({exc}) — deploy unaffected")

    if run_ci_after:
        if policy.restart_services and not restart:
            # The suite tests the RUNNING stack over HTTP. With the restart
            # deferred those containers still carry the previous image, so a
            # green run would be a statement about the old code and a red one
            # would blame the new. Neither is worth the minutes it costs.
            ui.warn("CI skipped: runtime restart was deferred, so the running "
                    "containers do not carry the new image")
        elif not health.testable:
            # Every smoke test enters through nginx to the app; with either down
            # they all fail the same way, after the whole readiness floor.
            ui.fail("CI not run: the stack it tests is down (see the ✗ above). The "
                    "rebuild itself succeeded; start what is down, then run "
                    "`./startup.sh ci`.")
        else:
            from startup.ci import runner

            # The Nessie lane pays for model turns, so it rides app rebuilds only,
            # on a box that allows writes and spend (spec decision 2).
            nessie_on = _nessie_active(state, nessie) and _is_app_rebuild(policy)
            if nessie_on:
                _nessie_prerequisites_or_exit(state, after_rebuild=True)
            ui.info("running CI after rebuild (--no-ci to skip)")
            _ci_banner(state, runner.build_command(REPO_ROOT, state, wait_ready=True,
                                                   nessie=nessie_on),
                       wait_ready=True)
            rc = runner.run_ci(REPO_ROOT, state, wait_ready=True, nessie=nessie_on)
            outcome = _ci_outcome(rc)
            # One markdown record per run, named for the rollback tag this deploy
            # created, so a CI result can be tied back to the exact deploy that
            # produced it after the next run has overwritten the junit slot.
            image_ref, image_id = runner.running_image()
            record = runner.write_report(
                REPO_ROOT,
                label=prepared[0].tag if prepared else None,
                image_ref=image_ref, image_id=image_id,
                profile=state.ci_profile,
                health=_health_rows(health) + _result_rows(graph_sync_health),
                graph_drift=_graph_drift_row(graph_drift),
                # nessie_ran as well as the summary: a lane that died before its
                # summary still left evidence for the record to file.
                nessie_ran=nessie_on,
                nessie_summary=runner.read_nessie_summary(REPO_ROOT) if nessie_on else None,
            )
            if record is not None:
                ui.info(f"CI record: {record}")
            if rc != 0:
                # The rebuild already happened and CI does not undo it. Report and
                # exit non-zero; never auto-roll-back, which is a larger and more
                # dangerous action than the one it would be reacting to.
                ui.fail(f"CI failed after rebuild: {outcome}. The rebuild itself "
                        f"succeeded and is running; --no-ci skips this step. See "
                        f"DEPLOYMENT.md for the rollback procedure if the failures "
                        f"are regressions.")
                if runner.junit_path(REPO_ROOT).is_file():
                    ui.info(f"report: {runner.junit_path(REPO_ROOT)}")
                raise typer.Exit(code=rc)
            ui.ok(f"CI passed: {outcome}")

    if (not health.ok or recreate_failed or (graph_drift is not None and not graph_drift.ok)
            or (graph_sync_health is not None and not graph_sync_health.ok)):
        # The build itself succeeded; the box is nonetheless short an image, a
        # service, or the front door, which only a user would otherwise report,
        # or its graph no longer matches MySQL, which nobody would report at all,
        # or its graph sync is failing, which on production nothing else would report.
        # Said last, after the suite's green line, so a terminal ends on the reason for the exit.
        red = [name for name, bad in (
            ("stack health", not health.ok),
            ("nginx recreate checks", recreate_failed),
            ("graph drift", graph_drift is not None and not graph_drift.ok),
            ("graph sync health", graph_sync_health is not None and not graph_sync_health.ok),
        ) if bad]
        if health.testable:
            ending = ("No rollback is needed: the build and restart succeeded, only the health "
                      "judgement is red.")
        else:
            # The app or the front door is not up: a rollback may be what is needed.
            ending = "The app or front door is not up; see DEPLOYMENT.md section 5 (Rollback)."
        ui.fail(f"Rebuild finished but is red: {', '.join(red)}. {ending}")
        raise typer.Exit(code=1)


def _report_health(health: "validate.StackHealth") -> None:
    # A check that compared nothing (warn) must not print as a green tick.
    _print_health_results(list(health.results))


def _health_rows(health: "validate.StackHealth") -> list[tuple[str, bool, str]]:
    """The health step as the plain tuples the CI record takes."""
    return [(r.name, r.ok, r.detail) for r in health.results]


def _graph_drift(state: InstanceState, *, app_rebuild: bool = True,
                 stack_is_up: bool = True) -> "validate.HealthResult | None":
    """Ask the app container whether the graph still equals MySQL (CI-4), or None.

    None means the question was not asked, and then nothing is printed or
    recorded: a box outside GRAPH_DRIFT_PROFILES, a component whose image says
    nothing about the graph, or a stack whose app container is down, which the
    health report has already said in its own words.

    When it is asked, the app container first rewrites the graph's small tables
    from SEEK (``validate.refresh_graph_small_tables``, printed, never red by
    itself), so an edit made in SEEK's own UI since the nightly does not fail
    the rebuild as drift.
    """
    if not app_rebuild or not stack_is_up:
        return None
    if (state.ci_profile or DEFAULT_CI_PROFILE) not in GRAPH_DRIFT_PROFILES:
        return None
    _print_health_results([validate.refresh_graph_small_tables(REPO_ROOT, state.compose_env())])
    return validate.check_graph_drift(REPO_ROOT, state.compose_env())


def _graph_drift_row(result) -> tuple[str, bool, str] | None:
    """The drift check as the plain tuple the CI record takes."""
    return None if result is None else (result.name, result.ok, result.detail)


def _graph_sync_health(state: InstanceState, *, stack_is_up: bool = True) -> "validate.HealthResult | None":
    """Ask the app container how the graph sync is doing, or None.

    None only when the app container is down, which the health report has already said. Every profile and every
    component: it reads two tables through manage.py, needs no login, and on production is the only check of the sync.
    """
    if not stack_is_up:
        return None
    return validate.check_graph_sync_health(REPO_ROOT, state.compose_env())


def _result_rows(result) -> list[tuple[str, bool, str]]:
    """A health line as rows of the CI record's stack health: none when it was not asked."""
    return [] if result is None else [(result.name, result.ok, result.detail)]


# The profiles the Nessie lane may run under. It writes (a chat) and pays for model
# turns, and prod allows neither. Restated, like CI_PROFILE_CHOICES, because
# startup/ never imports ci/.
NESSIE_PROFILES = ("local", "dev")


def _nessie_active(state: InstanceState, requested: bool, *,
                   profile: str | None = None) -> bool:
    """The Nessie lane runs only where writes and model spend are allowed.

    The box's declared profile decides, failing closed to prod when it is absent.
    A run narrowed with --profile to prod gets prod's rule as well: the suite would
    skip the lane there by its profiles marker, so its prerequisites must not stop
    the run.
    """
    return (requested
            and (state.ci_profile or DEFAULT_CI_PROFILE) in NESSIE_PROFILES
            and (profile is None or profile in NESSIE_PROFILES))


def _is_app_rebuild(policy) -> bool:
    """A bare rebuild, `--component app`, or its alias `nextseek`.

    Every other component skips the lane, custom-stack included: the lane rides
    the app component only (spec decision 2), so that a run of component rebuilds
    does not pay for the same four questions again and again. After a custom-stack
    rebuild, `./startup.sh ci` runs it.
    """
    return policy.name == "app"


def _nessie_prerequisites_or_exit(state: InstanceState, *, after_rebuild: bool) -> None:
    """Fail before the suite starts when the Nessie lane cannot pass: a CC turn
    needs the proxy token, the cc-agent image and the two CC services. Named, so
    the operator fixes the box rather than reading four red tests (decision 6)."""
    results = validate.nessie_prerequisites(REPO_ROOT, state.compose_env(),
                                            state.compose_project_name)
    failing = [r for r in results if not r.ok]
    for r in results:
        (ui.ok if r.ok else ui.fail)(f"nessie prerequisite, {r.name}: {r.detail}")
    if failing:
        prefix = "The rebuild itself succeeded, but the " if after_rebuild else "The "
        ui.fail(f"{prefix}Nessie lane cannot run: "
                + "; ".join(f"{r.name}: {r.detail}" for r in failing)
                + ". Fix it, or pass --no-nessie.")
        raise typer.Exit(code=1)


def _tilde(path: Path) -> str:
    """A home-relative path written with `~`.

    Operator-facing output only. An absolute /home/<user> path is noise, and on
    a shared box it is somebody else's username.
    """
    shown = str(path)
    home = str(Path.home())
    return "~" + shown[len(home):] if shown.startswith(home + "/") else shown


def _ci_next_step_lines(ci_profile: str) -> list[str]:
    """How to run the smoke suite on a box that has just been installed.

    Install deliberately does NOT run it. The suite needs a credential file this
    box does not have yet, holding accounts that must each have logged in
    through /login/ at least once, so an unconditional hook here would fail
    every first install on its own prerequisites. It says what is missing
    instead, once, while the operator is still reading; `./startup.sh rebuild`
    runs the suite automatically from then on.
    """
    from startup.steps.doctor import ci_env_path

    creds = ci_env_path()
    lines = [
        f"  → CI: this box declares profile '{ci_profile}', which decides the routes "
        f"the smoke suite may call",
    ]
    if creds.is_file():
        lines.append(
            f"     credentials are in place ({_tilde(creds)}) — run `./startup.sh ci` "
            f"once to confirm this install"
        )
    else:
        lines.append(
            f"     first write {_tilde(creds)} with CI_SMOKE_USER/CI_SMOKE_PASS "
            f"(a NON-superuser) and CI_WRITE_USER/CI_WRITE_PASS,"
        )
        lines.append(
            "     and log both accounts in through /login/ once, or the suite cannot "
            "authenticate; then run `./startup.sh ci`"
        )
    lines.append(
        "     `./startup.sh rebuild` runs it for you from then on (--no-ci skips)"
    )
    return lines


def _ci_banner(state: InstanceState, cmd: list[str], *, wait_ready: bool) -> None:
    """What is about to run, before it runs: profile and where it came from, the
    stack, which credential file is in play (path only, never a value), and the
    exact command, so a wrong box or a wrong profile is visible before the
    readiness floor starts counting."""
    from startup.steps.doctor import ci_env_path

    profile = state.ci_profile or "prod"
    source = ("startup/.instance.json" if state.ci_profile
              else "absent from startup/.instance.json, so prod")
    ui.info(f"CI profile: {profile} ({source})")
    ui.info(f"stack: {cmd[cmd.index('--base-url') + 1]}")
    creds = ci_env_path()
    ui.info(f"credentials: {_tilde(creds)} ({'present' if creds.is_file() else 'MISSING'})")
    if wait_ready:
        ui.info("readiness gate on: the suite prints its floor countdown and every "
                "probe before the first test runs")
    ui.info("command: " + " ".join(cmd))


def _ci_outcome(rc: int) -> str:
    """One line of counts from the suite's junit report, or the bare exit code
    when the run ended before a report was written (a refused profile, a
    readiness failure)."""
    from startup.ci import runner

    summary = runner.summarize_junit(runner.junit_path(REPO_ROOT))
    if summary is None:
        return f"exit {rc}, no report written"
    return runner.format_summary(summary)


@app.command()
def ci(
    instance: str | None = typer.Option(None, "--instance"),
    wait_ready: bool = typer.Option(False, "--wait-ready",
                                    help="Apply the readiness floor first. Use after a rebuild."),
    profile: str | None = typer.Option(None, "--profile",
                                       help="Narrow the profile. Cannot widen."),
    force_profile: str | None = typer.Option(None, "--force-profile",
                                             help="Widen past what the box declares. Deliberate only."),
    nessie: bool = typer.Option(True, "--nessie/--no-nessie",
                                help="Include the Nessie lane (local and dev only)."),
) -> None:
    """Run the CI smoke suite against this instance's running stack."""
    from startup.ci import runner

    state = load_instance(REPO_ROOT)
    if state is None:
        ui.fail("no instance found — run 'startup install' first")
        raise typer.Exit(code=1)

    box_profile = state.ci_profile or "prod"
    confirm_force = False
    if force_profile:
        # Widening is the one thing the box's own declaration cannot authorise, so
        # a human does it in person. The suite refuses a forced profile without
        # CI_FORCE_PROFILE_CONFIRM=yes; only this answered prompt sets it, and only
        # for that one subprocess. Nothing is written back to .instance.json.
        if not typer.confirm(
            f"Widen the CI profile to {force_profile!r} on a box declaring "
            f"{box_profile!r}? Writes may follow.",
            default=False,
        ):
            ui.fail("profile widening declined — nothing run")
            raise typer.Exit(code=1)
        confirm_force = True

    # Step 1: stack health. Only a down app or front door stops the run; the
    # rest is printed and recorded; only the graph sync line (Step 1c) also fails `ci`.
    health = validate.stack_health(REPO_ROOT, state.compose_env(),
                                   state.compose_project_name)
    _report_health(health)
    if not health.testable:
        ui.fail("CI not run: the stack it tests is down (see the ✗ above). Start "
                "what is down, then run this again.")
        raise typer.Exit(code=1)

    # Step 1b: does the graph still equal MySQL (CI-4)? Printed and recorded here
    # and no more than that: this line itself never fails `ci`. `rebuild` is the command that exits red on it.
    # But on local and dev this run records itself as the latest drift run, and the graph sync health line
    # below (step 1c) fails `ci` on a latest drift run that found drift.
    graph_drift = _graph_drift(state)
    if graph_drift is not None:
        _print_health_results([graph_drift])

    # Step 1c: how is the graph sync itself doing? Unlike drift above this one is part of the
    # answer: a red line fails `ci` after the suite, even a suite that passed, since on production nothing else
    # checks the sync.
    graph_sync_health = _graph_sync_health(state, stack_is_up=health.testable)
    if graph_sync_health is not None:
        _print_health_results([graph_sync_health])

    # Step 2, with the Nessie lane on: its own prerequisites, which unlike the
    # advisory CC checks above do stop the run (spec decision 6).
    nessie_on = _nessie_active(state, nessie, profile=profile)
    if nessie_on:
        _nessie_prerequisites_or_exit(state, after_rebuild=False)

    cmd = runner.build_command(REPO_ROOT, state, wait_ready=wait_ready,
                               profile=profile, force_profile=force_profile,
                               nessie=nessie_on)
    _ci_banner(state, cmd, wait_ready=wait_ready)
    rc = runner.run_ci(REPO_ROOT, state, wait_ready=wait_ready,
                       profile=profile, force_profile=force_profile,
                       confirm_force=confirm_force, nessie=nessie_on)
    outcome = _ci_outcome(rc)
    # No rollback tag here: this command does not build anything, so the record
    # is keyed on the image actually under test plus the time it was tested.
    image_ref, image_id = runner.running_image()
    record = runner.write_report(REPO_ROOT, image_ref=image_ref, image_id=image_id,
                                 profile=state.ci_profile, command=cmd,
                                 health=_health_rows(health) + _result_rows(graph_sync_health),
                                 graph_drift=_graph_drift_row(graph_drift),
                                 nessie_ran=nessie_on,
                                 nessie_summary=(runner.read_nessie_summary(REPO_ROOT)
                                                 if nessie_on else None))
    if record is not None:
        ui.info(f"CI record: {record}")
    if rc != 0:
        ui.fail(f"CI failed: {outcome}. See DEPLOYMENT.md for the rollback procedure.")
        if runner.junit_path(REPO_ROOT).is_file():
            ui.info(f"report: {runner.junit_path(REPO_ROOT)}")
        raise typer.Exit(code=rc)
    if graph_sync_health is not None and not graph_sync_health.ok:
        ui.fail(f"CI failed: the suite passed ({outcome}), but the graph sync health line failed "
                "(see the ✗ above).")
        raise typer.Exit(code=1)
    ui.ok(f"CI passed: {outcome}")


@app.command(name="seed-filestore")
def seed_filestore_cmd(
    instance: str | None = typer.Option(None, "--instance"),
    force: bool = typer.Option(False, "--force", help="Re-seed even if the filestore already has assets."),
) -> None:
    """Load startup/seed/filestore.tar.gz into the running seek container's filestore volume.

    Standalone counterpart to the filestore seeding that `install` does in phase
    7 — use it to (re)seed an already-running stack without a full reinstall.
    Downloads the archive from S3 if it isn't already present locally.
    """
    state = load_instance(REPO_ROOT)
    if state is None:
        ui.fail("no instance found — run 'startup install' first")
        raise typer.Exit(code=1)
    compose_env = state.compose_env()

    ui.banner("Seeding SEEK filestore")
    if not seed_filestore.archive_present(REPO_ROOT):
        try:
            with ui.spinner("downloading filestore.tar.gz (~215MB) from S3"):
                seed_filestore.download_archive(REPO_ROOT)
            ui.ok("filestore.tar.gz downloaded")
        except Exception as exc:
            ui.fail(f"could not download {seed_filestore.FILESTORE_ARCHIVE}: {exc}")
            ui.remediation(f"Fetch it manually:  curl -o {seed_filestore.FILESTORE_ARCHIVE} {seed_filestore.FILESTORE_URL}")
            raise typer.Exit(code=1)
    if not force and seed_filestore.filestore_is_populated(REPO_ROOT, compose_env):
        ui.ok("filestore already populated; nothing to do (pass --force to re-seed)")
        return
    with ui.spinner("loading filestore.tar.gz into the seek volume"):
        seed_filestore.load_filestore(REPO_ROOT, compose_env)
    ui.ok("SEEK filestore loaded")


@app.command(name="dump-db")
def dump_db(
    source: str = typer.Option("dev", "--source"),
) -> None:
    """Maintainer-only: regenerate seed dumps from a source DB."""
    import subprocess

    regen_dir = REPO_ROOT / "startup" / "seed" / "regenerate"
    env_file = regen_dir / "dump-source.env"
    if not env_file.exists():
        ui.fail(f"{env_file.relative_to(REPO_ROOT)} missing")
        ui.remediation("This command is maintainer-only. Copy dump-source.env.example and fill in real credentials.")
        raise typer.Exit(code=2)

    ui.banner(f"Regenerating seed dumps from {source}")

    ui.step(1, 2, "MySQL (dmac + seek_production)")
    subprocess.run([str(regen_dir / "dump_mysql.sh")], check=True)
    ui.ok("MySQL dumps written")

    ui.step(2, 2, "Neo4j")
    subprocess.run(
        ["uv", "run", "--project", "startup", "--group", "maintainer", "python", str(regen_dir / "dump_neo4j.py")],
        check=True,
        cwd=REPO_ROOT,
    )
    ui.ok("Neo4j dump written")


if __name__ == "__main__":
    app()
