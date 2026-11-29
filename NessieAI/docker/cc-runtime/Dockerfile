# syntax=docker/dockerfile:1.7
#
# Container-CC (CC) agent image -- canonical, NExtSEEK-tracked build target.
# Step 7 (compose-native deploy) Task 3: ported, same relative layout, from the
# dmac-assistant working clone's root Dockerfile at commit a429f1372a075e5db586a1b6efc8c3b1663e211a.
# Two COPYs have changed since: the BAML sources, and the plugin context files that
# have a canonical chat_nextseek twin, now come from named contexts.
# See docker/cc-runtime/PORT-EVIDENCE.json for the full port record.
#
# This is the full production-capable agent image (node + uv + baked
# `nextseek` plugin + BAML-generated router client). It supersedes
# docker/cc-runner/ as the compose build target (docker/cc-runner/ remains a
# deliberately separate, non-production lean proof image -- see its own
# Dockerfile header -- and is never wired into this build).
#
# Auth + model are injected per-container at run time (CLAUDE_CODE_USE_BEDROCK=1,
# AWS_BEARER_TOKEN_BEDROCK, AWS_REGION, --model <bedrock-id>), never baked.

FROM --platform=linux/amd64 node:22-bookworm-slim AS base

RUN apt-get update && apt-get install -y --no-install-recommends \
      jq \
      ca-certificates \
      curl \
      git \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.12.8 /uv /uvx /usr/local/bin/
# 2.1.282 declares node >= 22, so the base is node:22. The RUN claude --version after the install fails the build, not a turn, when the CLI cannot start.
# OI-5: >= 2.1.158 required for CLAUDE_CODE_ENABLE_AUTO_MODE on Bedrock. The CC 503 fallback needs >= 2.1.282 (why: NessieAI/tests/cc/test_cc_runtime_claude_code_pin.py).
RUN npm install -g @anthropic-ai/claude-code@2.1.294
RUN claude --version
# Pin uv-managed CPython 3.14 BEFORE any downstream dependency-install or run
# step. Two well-known symlinks make `python` and `python3.14` resolve to the
# managed interpreter via PATH; $DMAC_PYTHON is exposed for callers that
# prefer an explicit absolute path.
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python
RUN mkdir -p /opt/uv-python \
    && uv python install 3.14 \
    && ln -sfn "$(uv python find 3.14)" /usr/local/bin/python3.14 \
    && ln -sfn /usr/local/bin/python3.14 /usr/local/bin/python \
    && ln -sfn /usr/local/bin/python3.14 /usr/bin/python \
    && chmod -R a+rX /opt/uv-python
ENV DMAC_PYTHON=/usr/local/bin/python3.14

RUN useradd -m -u 10001 -U -s /bin/sh user

# Ship only the `nextseek` plugin in the image (the legacy `nextseek-api`
# plugin tree is not part of this port; see PORT-EVIDENCE.json).
# BEGIN PLAN005-GEN:plugin-copy
COPY build_context/plugins/nextseek/ /app/plugins/nextseek/
# END PLAN005-GEN:plugin-copy
# The plugin context files that have a canonical twin in chat_nextseek come from
# the Compose named context chat_nextseek, the one copy, to the same in-image paths.
# BEGIN PLAN005-GEN:capabilities-copy
COPY --from=chat_nextseek src/chat_nextseek/context/capabilities.md /app/plugins/nextseek/context/capabilities.md
COPY --from=chat_nextseek src/chat_nextseek/context/min_api_endpoints.json /app/plugins/nextseek/context/min_api_endpoints.json
COPY --from=chat_nextseek src/chat_nextseek/context/min_api_endpoints_enriched.json /app/plugins/nextseek/context/min_api_endpoints_enriched.json
COPY --from=chat_nextseek src/chat_nextseek/context/min_sampletypes_db.json /app/plugins/nextseek/context/min_sampletypes_db.json
COPY --from=chat_nextseek src/chat_nextseek/context/projects_db.json /app/plugins/nextseek/context/projects_db.json
COPY --from=chat_nextseek src/chat_nextseek/context/ONTOLOGIES.json /app/plugins/nextseek/context/ONTOLOGIES.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_species.json /app/plugins/nextseek/context/ontology_species.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_sex.json /app/plugins/nextseek/context/ontology_sex.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_organ.json /app/plugins/nextseek/context/ontology_organ.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_disease.json /app/plugins/nextseek/context/ontology_disease.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_units.json /app/plugins/nextseek/context/ontology_units.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_mouse_genotype.json /app/plugins/nextseek/context/ontology_mouse_genotype.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_mouse_strain.json /app/plugins/nextseek/context/ontology_mouse_strain.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_library_strategy.json /app/plugins/nextseek/context/ontology_library_strategy.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_library_source.json /app/plugins/nextseek/context/ontology_library_source.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_library_selection.json /app/plugins/nextseek/context/ontology_library_selection.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_library_layout.json /app/plugins/nextseek/context/ontology_library_layout.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_extracted_molecule.json /app/plugins/nextseek/context/ontology_extracted_molecule.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_instrument_model.json /app/plugins/nextseek/context/ontology_instrument_model.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_file_format.json /app/plugins/nextseek/context/ontology_file_format.json
COPY --from=chat_nextseek src/chat_nextseek/context/ontology_genome_assembly.json /app/plugins/nextseek/context/ontology_genome_assembly.json
# END PLAN005-GEN:capabilities-copy

# Fail the build if catalog files weren't snapshotted before `docker build`.
# Without this, an image can ship with an empty /app/plugins/nextseek/context/
# and degrade silently at runtime.
RUN test -n "$(ls /app/plugins/nextseek/context/min_*.json 2>/dev/null)" || \
    (echo "ERROR: no min_*.json catalog files in /app/plugins/nextseek/context/; see NessieAI/docker/cc-runtime/PORT-EVIDENCE.json for the generation attempt/fallback record" >&2 && exit 1)
COPY build_context/docs/nextseek-api/ /app/docs/nextseek-api/
COPY docs/nextseek/ /app/docs/nextseek/
COPY container/CLAUDE.md /app/CLAUDE.md
COPY container/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh
# Every command and hook Claude Code runs for the agent starts in the command fence: TCP only to
# the API and sidecar ports, writes only under /tmp and the turn's folders (container/fence.py).
# Root-owned, so the agent cannot change it; the entrypoint's start check runs it first.
COPY container/fence.py /usr/local/libexec/nextseek/fence.py
RUN chmod 0755 /usr/local/libexec/nextseek/fence.py
ENV CLAUDE_CODE_SHELL_PREFIX=/usr/local/libexec/nextseek/fence.py
# The files the entrypoint installs into ~/.claude at every start (it deletes what a turn left there), and
# the baked copy of the allow list and hooks every start must end with: the baked settings.json, then
# setup.sh, then the entity hook, exactly as the entrypoint installs them. The entrypoint refuses to start
# when what it installed differs.
COPY container/claude-home/ /app/claude-home/
RUN cp /app/claude-home/settings.json /app/claude-home/expected-settings.json \
 && SETTINGS_FILE=/app/claude-home/expected-settings.json sh /app/plugins/nextseek/scripts/setup.sh \
 && jq --arg cmd /app/plugins/nextseek/hooks/entity_preamble.sh -f /app/claude-home/entity-hook.jq \
      /app/claude-home/expected-settings.json > /tmp/expected-settings.json \
 && mv /tmp/expected-settings.json /app/claude-home/expected-settings.json \
 && chmod -R a+rX /app/claude-home
COPY container/runner_ns.py /opt/dmac/runner_ns.py
RUN chmod 0755 /opt/dmac/runner_ns.py
# runner_ns.py is a thin client of the sidecar/viewset; its sibling helper
# modules must sit next to it at /opt/dmac/ (the plugin bin copies of the
# same files ride along in the broad plugin COPY above for the shims).
COPY build_context/plugins/nextseek/bin/_ws_contract.py /opt/dmac/_ws_contract.py
COPY build_context/plugins/nextseek/bin/_assistant_models.py /opt/dmac/_assistant_models.py
COPY build_context/plugins/nextseek/bin/_assistant_client.py /opt/dmac/_assistant_client.py
COPY build_context/plugins/nextseek/bin/_sidecar_client.py /opt/dmac/_sidecar_client.py
COPY build_context/plugins/nextseek/bin/_turn_deadline.py /opt/dmac/_turn_deadline.py
COPY build_context/plugins/nextseek/bin/_turn_pass.py /opt/dmac/_turn_pass.py

# claude-code discovers CLAUDE.md from cwd / project tree, not /app/. Symlink
# the image-baked spec into the WORKDIR so the in-container Claude Code sees
# the plugin guidance.
RUN ln -sfn /app/CLAUDE.md /home/user/CLAUDE.md \
    && chown -h user:user /home/user/CLAUDE.md

ENV UV_CACHE_DIR=/opt/uv-cache
RUN mkdir -p /opt/uv-cache

# Canonical uv-in-Docker pattern: materialize the project venv at
# /opt/dmac-venv and prepend its bin/ to PATH so plain `python`, `uv pip
# install`, and plugin-shim invocations all resolve to the venv interpreter
# without `uv run` wrappers.
ENV UV_PROJECT_ENVIRONMENT=/opt/dmac-venv \
    VIRTUAL_ENV=/opt/dmac-venv \
    PATH="/opt/dmac-venv/bin:$PATH"

# Install bridge dependencies from pyproject.toml + uv.lock into the venv.
# --locked asserts lockfile-up-to-date (loud failure on drift). --no-install-project
# because the bridge source code lives on the host, not in this image.
COPY pyproject.toml uv.lock /tmp/dmac-deps/
RUN cd /tmp/dmac-deps \
    && uv sync --locked --no-install-project --extra container \
    && echo "uv sync done; deps installed into /opt/dmac-venv"

# chat_nextseek + torch are NOT installed in the agent image. The plugin
# runner is a thin WS/viewset client (_nextseek_runner.py) whose deps
# (websockets, httpx) arrive via `uv sync --locked` above.
RUN chmod -R a+rX /opt/uv-cache /opt/dmac-venv

# Bake the JudgeUITranscript BAML client into the image. The .baml files come from
# the Compose named context dmac_assistant_baml, the one canonical tree, to the same
# /app/baml_src/ as before. COPY before RUN, or baml-cli (from the baml-py wheel
# `uv sync` installed, on PATH at /opt/dmac-venv/bin) fails "directory not found".
COPY tools/__init__.py /app/tools/__init__.py
COPY tools/e2e/__init__.py /app/tools/e2e/__init__.py
COPY --from=dmac_assistant_baml . /app/baml_src/
COPY tools/e2e/judge_runner.py /app/tools/e2e/judge_runner.py
RUN mkdir -p /app/src/dmac_assistant/router/ \
    && baml-cli generate --from /app/baml_src --no-version-check \
    && test -d /app/tools/e2e/baml_client \
    && chmod -R a+rX /app/tools /app/src

# Make `python -m tools.e2e.judge_runner` and `from tools.e2e import ...`
# resolve from any WORKDIR (image is invoked with WORKDIR /home/user; without
# this PYTHONPATH the in-image `tools` package would not be discoverable).
ENV PYTHONPATH="/app"

# Put the plugin's bin/ on PATH so Claude can invoke `nextseek-call` etc.
# without spelling the full path. Placed AFTER the expensive uv pre-warm so a
# PATH tweak does not invalidate the pre-warm cache layer.
# BEGIN PLAN005-GEN:plugin-path
ENV PATH="/app/plugins/nextseek/bin:${PATH}"
# END PLAN005-GEN:plugin-path
# matplotlib keeps its cache in the turn's /tmp: the command fence makes ~ unwritable to commands.
ENV MPLCONFIGDIR=/tmp/matplotlib

USER user
WORKDIR /home/user

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
# NOTE: cosmetic for a routed turn -- NessieAI/cc/cc_engine.py starts one fresh
# container per turn (containers.run with attached stdin) and passes its own
# command, so this CMD only runs on a bare `docker run`.
CMD ["claude", "--print", "--output-format", "stream-json", "--verbose", "--permission-mode", "auto"]
