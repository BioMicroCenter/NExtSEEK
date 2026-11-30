"""Constraint pins (G-16): binding constraints get re-runnable oracles.
Update a pin ONLY with an enumerated commit-body note explaining why."""
import hashlib
import inspect

import pytest

from NessieAI import paths
from NessieAI.router import router as cc_router

_REPO = paths.REPO_ROOT

# NOTE: test_route_capabilities_unmodified (a sha256 pin on
# route_capabilities.json) was deleted here. Its premise — "the registry is
# unmodified" — has been deliberately false since Wave 6, it was already
# xfail(strict=False), and so it gated nothing while reading like a guard. The
# registry is *meant* to change; what must hold are its invariants.
#
# Replaced by behavioural coverage in
# NessieAI/tests/router/test_route_capabilities.py, notably
# test_every_user_facing_tool_has_a_task_family — the test that would have caught
# system_agent sitting in nextseek_query.tools with no family behind it.


def test_heuristic_untouched():                      # F-9
    src = inspect.getsource(cc_router._heuristic)
    # sha256 of the function source at dev@8f5479a, computed the same way:
    assert hashlib.sha256(src.encode()).hexdigest() == "5c40f85b6c4fb3d7abe4540ba879e0599bd899a537e19dcb420da17a81d11dc9"


def test_r03_log_block_untouched():                  # R-03
    p = paths.DMAC_ASSISTANT_DIR / "src" / "dmac_assistant" / "router" / "agent.py"
    src = p.read_text()
    assert "# R-03: never log reasoning text or user_query" in src
    # The router_decision log call must not carry reasoning text or the query.
    # Assert the quoted-KEY forms: the legitimate "reasoning_len" structural
    # fact stays allowed (R-03 permits length, forbids text — verified the
    # region contains "reasoning_len" on the pristine file).
    region = src[src.index('log.info('):src.index('return decision')]
    assert '"router_decision"' in region
    assert '"reasoning"' not in region and '"user_query"' not in region


def test_no_new_migrations():                        # Global Constraint
    dirs = sorted(str(p.relative_to(_REPO))
                  for p in _REPO.glob("nextseek_api/**/migrations/*.py"))
    # Pin updated V4-6: baseline 0a5b052a already carries V4-4/V4-5 ledger+generation migrations.
    assert dirs == [
        "nextseek_api/migrations/0001_initial.py",
        "nextseek_api/migrations/0002_querytask.py",
        "nextseek_api/migrations/0003_chatsession_title.py",
        "nextseek_api/migrations/0004_chatsession_extra_state_state_only.py",
        "nextseek_api/migrations/0005_chatsession_extra_state_column.py",
        "nextseek_api/migrations/0005_ensure_chatsession_extra_state_column.py",
        "nextseek_api/migrations/0006_merge_extra_state_guards.py",
        "nextseek_api/migrations/0007_ccsessiontranscript.py",
        "nextseek_api/migrations/0008_heal_cc_transcript_fk.py",
        "nextseek_api/migrations/0009_normalize_chat_log_turn_ids.py",
        "nextseek_api/migrations/0010_attribute_mutation_job.py",
        "nextseek_api/migrations/0010_turn_ledger.py",
        "nextseek_api/migrations/0011_attribute_async_orchestration.py",
        "nextseek_api/migrations/0011_turn_judgment.py",
        "nextseek_api/migrations/0012_posterior_generation.py",
        "nextseek_api/migrations/0013_family_posterior.py",
        "nextseek_api/migrations/0014_generation_activation_and_reservation.py",
        "nextseek_api/migrations/0015_v4_5_generation_audit_and_turn_pin.py",
        "nextseek_api/migrations/0016_paired_run_registry.py",
        "nextseek_api/migrations/0017_paid_run_state.py",
        "nextseek_api/migrations/0018_turn_ledger_attempted_provenance.py",
        "nextseek_api/migrations/0019_merge_attribute_async_turn_ledger.py",
        # Pin updated for the batch assay-registration endpoint: 0020 creates the
        # single AssayRegistrationJob table and its one declared index, nothing else.
        "nextseek_api/migrations/0020_assayregistrationjob.py",
        # Pin updated for graph_sync: 0021 creates the outbox and run tables, 0023 adds the outbox's failing_since
        # column; neither touches the router's tables.
        "nextseek_api/migrations/0021_graph_sync_outbox_and_run.py",
        # Pin updated for reingest: 0021 creates the PipelineRun table, 0022 the ReingestAttributeProposal table,
        # 0023 and 0031 are empty merges closing the forks beside graph_sync and dev; none touches a router table.
        "nextseek_api/migrations/0021_pipeline_run.py",
        "nextseek_api/migrations/0022_reingest_attribute_proposal.py",
        # Pin updated for the ledger's task link: 0022 adds one nullable TurnLedger -> QueryTask FK, nothing else.
        "nextseek_api/migrations/0022_turn_ledger_query_task.py",
        "nextseek_api/migrations/0023_graph_sync_outbox_failing_since.py",
        "nextseek_api/migrations/0023_merge_reingest_graph_sync.py",
        "nextseek_api/migrations/0024_sampleshare.py",
        # Pin updated for the Container-CC turn pass: 0025 creates the CCTurn table and its index and adds the
        # nullable QueryTask.parent_cc_turn FK; it touches no router table. _cc_turn_heal.py is its heal helper.
        "nextseek_api/migrations/0025_cc_turn.py",
        # Pin updated for plan 04's turn memory: 0026 adds two CCTurn columns, ops_cost_partial and
        # vocabulary_resolutions; it touches no router table.
        "nextseek_api/migrations/0026_ccturn_ops_cost_partial.py",
        # Pin updated for round 6: 0027 adds one CCTurn column, ops_cost_estimated; it touches no router table.
        "nextseek_api/migrations/0027_ccturn_ops_cost_estimated.py",
        # Pin updated for the SEEK person link: 0028 creates the one SeekPersonLink table and backfills it; no router table.
        "nextseek_api/migrations/0028_seekpersonlink.py",
        "nextseek_api/migrations/0029_uidsequence.py",
        "nextseek_api/migrations/0030_spill_json_fields.py",
        "nextseek_api/migrations/0031_merge_reingest_spill.py",
        "nextseek_api/migrations/0032_chat_search_entry.py",
        # Pin updated for SEC-H19: 0033 is data only (clears is_staff on non-superusers); no router table.
        "nextseek_api/migrations/0033_clear_staff_non_superusers.py",
        # Pin updated for #154: 0034 is database only (the chat question and title columns of
        # assistant_query_task and assistant_chat_session become utf8mb4 through _chat_text_utf8mb4.py,
        # its heal helper); no model state, no router table.
        "nextseek_api/migrations/0034_chat_text_utf8mb4.py",
        # Pin updated for the Definitions work: 0035 creates the sample_type_connections table; 0036 adds the
        # when_to_use and similar_types columns to sample_types_context and assay_context through
        # _definitions_guide_columns.py, its heal helper. Neither touches a router table.
        "nextseek_api/migrations/0035_sample_type_connections.py",
        "nextseek_api/migrations/0036_definitions_guide_columns.py",
        "nextseek_api/migrations/__init__.py",
        "nextseek_api/migrations/_cc_transcript_heal.py",
        "nextseek_api/migrations/_cc_turn_heal.py",
        "nextseek_api/migrations/_chat_log_normalize.py",
        "nextseek_api/migrations/_chat_text_utf8mb4.py",
        "nextseek_api/migrations/_definitions_guide_columns.py",
        "nextseek_api/migrations/_turn_ledger_heal.py",
    ]
