"""Shared fixtures for the chat_nextseek tests."""
import pytest


@pytest.fixture
def params_already_chosen(monkeypatch):
    """configure_run as if choose_params had already run and chosen nothing, for tests whose
    subject is another check (contrasts, controls, pairing, the schema, the launch gate).
    The parameter-choice gate itself is tested in test_param_choice.py."""
    from chat_nextseek.pipeline import agent_tools
    monkeypatch.setattr(agent_tools, "_apply_param_choice", lambda state, key, sheet, params: ({}, [], None))
