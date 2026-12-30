"""The Desktop-only launcher bridge never resolves a remote or represented caller."""
from __future__ import annotations

import sys
from unittest.mock import Mock

import pytest

from vibe import authorization, cli, desktop_runtime, internal_client

RUNTIME_ID = "a" * 64
TOKEN = "da1ca40a-4214-420d-b1d8-58a2d00f1470"


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.setenv("AVIBE_DESKTOP_SHELL", "1")
    monkeypatch.setattr(authorization, "current_invocation_authority", lambda: None)
    monkeypatch.setattr(cli, "_cli_invocation_authority", lambda: None)
    monkeypatch.setattr(desktop_runtime, "desktop_caller_provenance", lambda: frozenset({RUNTIME_ID}))
    helper = Mock(return_value=True)
    monkeypatch.setattr(internal_client, "managed_restart_drain_sync", helper, raising=False)
    return helper


@pytest.mark.parametrize("operation", ["prepare", "abort"])
@pytest.mark.parametrize("result,code", [(True, 0), (False, 3), (None, 4)])
def test_bridge_preserves_exact_operation_token_runtime_and_tristate(bridge, operation, result, code):
    bridge.return_value = result
    assert cli._desktop_update_drain([operation, TOKEN, RUNTIME_ID]) == code
    bridge.assert_called_once_with(operation, TOKEN, expected_runtime_id=RUNTIME_ID)


@pytest.mark.parametrize("boundary", ["ambient", "represented", "not_shell", "foreign", "missing", "invalid_token", "invalid_op"])
def test_only_local_owned_launcher_can_reach_ipc(bridge, monkeypatch, boundary):
    args = ["prepare", TOKEN, RUNTIME_ID]
    if boundary == "ambient":
        monkeypatch.setattr(authorization, "current_invocation_authority", lambda: object())
    elif boundary == "represented":
        monkeypatch.setattr(cli, "_cli_invocation_authority", lambda: object())
    elif boundary == "not_shell":
        monkeypatch.delenv("AVIBE_DESKTOP_SHELL")
    elif boundary == "foreign":
        monkeypatch.setattr(desktop_runtime, "desktop_caller_provenance", lambda: frozenset({"b" * 64}))
    elif boundary == "missing":
        args.pop()
    elif boundary == "invalid_token":
        args[1] = "not-a-token"
    else:
        args[0] = "stop"
    assert cli._desktop_update_drain(args) == 3
    bridge.assert_not_called()


def test_dispatch_uncertainty_is_refused_and_only_missing_support_is_unsupported(bridge, monkeypatch):
    bridge.side_effect = TimeoutError("possibly dispatched")
    assert cli._desktop_update_drain(["prepare", TOKEN, RUNTIME_ID]) == 3
    monkeypatch.delattr(internal_client, "managed_restart_drain_sync")
    assert cli._desktop_update_drain(["prepare", TOKEN, RUNTIME_ID]) == 4


def test_actual_private_dispatch_never_builds_public_parser_or_runs_activation(bridge, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["vibe", "__desktop-update-drain", "prepare", TOKEN, RUNTIME_ID])
    monkeypatch.setattr(cli, "build_parser", Mock(side_effect=AssertionError("public parser")))
    monkeypatch.setattr(cli, "cache_running_vibe_path", Mock(side_effect=AssertionError("activation")))
    with pytest.raises(SystemExit) as exit_info:
        cli._main()
    assert exit_info.value.code == 0
    bridge.assert_called_once_with("prepare", TOKEN, expected_runtime_id=RUNTIME_ID)
    assert capsys.readouterr() == ("", "")
