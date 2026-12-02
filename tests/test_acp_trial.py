"""Trial evidence is a property of a real ACP exchange, not a reachable executable."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from modules.agents.acp.trial import TrialProgress, try_command
from tests.helpers.fake_acp_server import fake_acp_server_command


@pytest.mark.parametrize(("caps", "can_resume"), [
    ({}, False), ({"sessionCapabilities": {"resume": {}}}, True), ({"loadSession": True}, True),
])
@pytest.mark.parametrize("menu", ["config", "legacy", "none"])
async def test_trial_reports_independent_capabilities(tmp_path: Path, caps: dict, can_resume: bool, menu: str):
    config = {"agentCapabilities": caps, "legacyModels": menu == "legacy"}
    if menu != "config":
        config["configOptions"] = []
    progress = []
    result = await try_command(fake_acp_server_command(config=config), cwd=str(tmp_path), env=os.environ,
                               message="request_permission", progress=progress.append)
    assert progress == [TrialProgress(can_resume, None), TrialProgress(can_resume, menu != "none")]
    assert result.error is None and result.can_converse and result.sign_in == "usable"
    assert result.reply == "permission:allow_once" and result.duration_ms >= 0
    assert result.can_resume is can_resume and result.offers_models is (menu != "none")


@pytest.mark.parametrize(("config", "message", "error", "sign_in", "resume", "models"), [
    ({"protocolVersion": 2}, "unused", "unsupported_protocol", "unknown", None, None),
    ({"requireAuth": True}, "unused", "needs_sign_in", "needs_sign_in", True, None),
    ({}, "say:", "empty_response", "unknown", True, True),
    ({}, "stop_reason:refusal", "incomplete_response", "unknown", True, True),
    ({}, "crash_mid_prompt", "connection_failed", "unknown", True, True),
])
async def test_trial_never_turns_handshake_or_partial_reply_into_success(
    tmp_path: Path, config: dict[str, Any], message: str, error: str, sign_in: str,
    resume: bool | None, models: bool | None,
):
    result = await try_command(fake_acp_server_command(config=config), cwd=str(tmp_path), env=os.environ, message=message)
    assert not result.can_converse and result.reply is None and result.command_name is None
    assert (result.error, result.sign_in, result.can_resume, result.offers_models) == (error, sign_in, resume, models)


async def test_trial_missing_command_reports_only_lookup_name(tmp_path: Path):
    result = await try_command(["absent-test-acp-command", "private-argument"], cwd=str(tmp_path),
                               env={**os.environ, "PATH": str(tmp_path)}, message="unused")
    assert result.error == "command_not_found" and result.command_name == "absent-test-acp-command"
    assert not result.can_converse and result.can_resume is result.offers_models is None
    assert result.sign_in == "unknown" and "private-argument" not in repr(result)
