"""Tests for Vault approval card clarity: automatic display fields, --reason, and normalization."""
from __future__ import annotations

import argparse
from unittest.mock import patch

import pytest

from core.control_requests import new_request
from core.handlers import vault_requests as vr
from storage import vault_service
from storage.models import vault_requests
from tests.vault_record_helpers import create_fixture_secret
from vibe import api, cli


def _make_engine(tmp_path, monkeypatch):
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state

    monkeypatch.setattr("config.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: tmp_path / "vibe.sqlite")
    ensure_sqlite_state(primary_platform="slack")
    return get_cached_sqlite_engine(tmp_path / "vibe.sqlite")


def _seed_protected_secret(engine, name: str, *, allowed_hosts: list[str] | None = None):
    policy = {"allowed_hosts": allowed_hosts or ["api.supabase.com"], "auth": {"type": "bearer"}}
    sealed = vault_service.Sealed(ciphertext="ct", nonce="nc", wrap_meta='{"v":1,"copies":[]}')
    with engine.begin() as conn:
        create_fixture_secret(
            conn,
            name=name,
            sealed=sealed,
            protection="protected",
            policy=policy,
            default_field="value",
        )


def test_format_fetch_egress_omits_query_and_fragment():
    assert (
        vault_service.format_fetch_egress(
            "post",
            "https://api.supabase.com/v1/projects/dev-proj/api-keys?api_key=secret#frag",
        )
        == "POST api.supabase.com/v1/projects/dev-proj/api-keys"
    )
    assert vault_service.format_fetch_egress("GET", "https://api.github.com/") == "GET api.github.com"
    assert vault_service.format_fetch_egress("PUT", "api.example.com") == "PUT api.example.com"


def test_format_inject_command_includes_format_and_path():
    assert vault_service.format_inject_command("/tmp/app.env", "dotenv") == "inject (dotenv) -> /tmp/app.env"
    assert vault_service.format_inject_command("/tmp/app.json", None) == "inject -> /tmp/app.json"


def test_vault_fetch_automatic_card_fills_egress_and_reason(tmp_path, monkeypatch):
    engine = _make_engine(tmp_path, monkeypatch)
    _seed_protected_secret(engine, "SUPABASE_OPS_WRITE_TOKEN", allowed_hosts=["api.supabase.com"])

    req = new_request(
        "vault.fetch",
        {
            "auth": "SUPABASE_OPS_WRITE_TOKEN",
            "url": "https://api.supabase.com/v1/projects/dev123/api-keys?token=ignore_me",
            "method": "POST",
            "caller_pid": 12345,
            "no_approval_wait": True,
            "reason": "Create a temporary key in the Supabase dev project",
        },
    )
    args = vr._arguments(req)
    with patch("vibe.cli._publish_cli_vaults_updated"), patch("vibe.cli._publish_cli_vault_request_notification"):
        res = vr._fetch(args, engine)

    assert res["execution"] == "not_executed"
    assert res["payload"]["code"] == "approval_required"
    request_id = res["payload"]["details"]["request_id"]
    with engine.connect() as conn:
        stored = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_UI)

    card = stored["card"]
    assert card["egress"] == "POST api.supabase.com/v1/projects/dev123/api-keys"
    assert "ignore_me" not in card["egress"]
    assert card["reason"] == "Create a temporary key in the Supabase dev project"
    assert card["command"] is None

    # Passkey sandbox display context receives the exact same egress string.
    display = api._operation_context_display(stored, [{"name": "SUPABASE_OPS_WRITE_TOKEN", "kind": "static"}])
    assert display["egress"] == "POST api.supabase.com/v1/projects/dev123/api-keys"


def test_vault_fetch_without_reason_still_fills_egress(tmp_path, monkeypatch):
    engine = _make_engine(tmp_path, monkeypatch)
    _seed_protected_secret(engine, "SUPABASE_OPS_WRITE_TOKEN", allowed_hosts=["api.supabase.com"])

    req = new_request(
        "vault.fetch",
        {
            "auth": "SUPABASE_OPS_WRITE_TOKEN",
            "url": "https://api.supabase.com/v1/projects/dev123/api-keys",
            "method": "POST",
            "caller_pid": 12345,
            "no_approval_wait": True,
        },
    )
    args = vr._arguments(req)
    with patch("vibe.cli._publish_cli_vaults_updated"), patch("vibe.cli._publish_cli_vault_request_notification"):
        res = vr._fetch(args, engine)

    request_id = res["payload"]["details"]["request_id"]
    with engine.connect() as conn:
        stored = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_UI)
    assert stored["card"]["egress"] == "POST api.supabase.com/v1/projects/dev123/api-keys"
    assert stored["card"]["reason"] is None


def test_vault_run_automatic_card_normalizes_command_and_reason(tmp_path, monkeypatch):
    engine = _make_engine(tmp_path, monkeypatch)
    _seed_protected_secret(engine, "PROD_DEPLOY_KEY")

    args = argparse.Namespace(
        session_id=None,
        reason="Run database migration on staging",
        provision_request_id=None,
    )
    with patch("vibe.cli._publish_cli_vaults_updated"), patch("vibe.cli._publish_cli_vault_request_notification"):
        with pytest.raises(cli.TaskCliError) as exc_info:
            cli._resolve_vault_run_delivery(
                engine,
                {"PROD_DEPLOY_KEY": "PROD_DEPLOY_KEY"},
                ["python3", "migrate.py", "--env", "staging"],
                args=args,
                source_selector={"env": ["PROD_DEPLOY_KEY"]},
            )

    assert exc_info.value.code == "approval_required"
    request_id = exc_info.value.details["request_id"]
    with engine.connect() as conn:
        stored = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_UI)
    card = stored["card"]
    assert card["command"] == "python3 migrate.py --env staging"
    assert card["reason"] == "Run database migration on staging"
    display = api._operation_context_display(stored, [{"name": "PROD_DEPLOY_KEY", "kind": "static"}])
    assert display["command"] == "python3 migrate.py --env staging"


def test_vault_inject_automatic_card_fills_target_and_reason(tmp_path, monkeypatch):
    engine = _make_engine(tmp_path, monkeypatch)
    _seed_protected_secret(engine, "APP_CONFIG_SECRET")

    args = argparse.Namespace(
        session_id=None,
        reason="Write .env for local build tool",
    )
    with patch("vibe.cli._publish_cli_vaults_updated"), patch("vibe.cli._publish_cli_vault_request_notification"):
        with pytest.raises(cli.TaskCliError) as exc_info:
            cli._resolve_vault_inject_delivery(
                engine,
                {"APP_CONFIG_SECRET": "APP_CONFIG_SECRET"},
                path="/tmp/build/.env",
                fmt="dotenv",
                args=args,
                source_selector={"env": ["APP_CONFIG_SECRET"]},
            )

    assert exc_info.value.code == "approval_required"
    request_id = exc_info.value.details["request_id"]
    with engine.connect() as conn:
        stored = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_UI)
    assert stored["card"]["command"] == "inject (dotenv) -> /tmp/build/.env"
    assert stored["card"]["reason"] == "Write .env for local build tool"


def test_vault_access_api_accepts_optional_reason_and_preserves_legacy_callers(tmp_path, monkeypatch):
    engine = _make_engine(tmp_path, monkeypatch)
    _seed_protected_secret(engine, "LEGACY_SECRET")
    monkeypatch.setattr(api, "_vault_engine", lambda: engine)

    # With explicit reason
    with_reason = api.request_vault_access(
        {"name": "LEGACY_SECRET", "reason": "Verify billing webhook signature", "command": "pytest tests/webhook.py"}
    )
    assert with_reason["request"]["card"]["reason"] == "Verify billing webhook signature"
    assert with_reason["request"]["card"]["command"] == "pytest tests/webhook.py"

    # Legacy caller with neither reason nor command still succeeds (not mandatory)
    legacy = api.request_vault_access({"name": "LEGACY_SECRET"})
    assert legacy["request"]["card"]["reason"] is None
    assert legacy["request"]["card"]["command"] is None
    assert legacy["request"]["card"]["egress"] is None


def test_vault_cli_parsers_accept_reason_flag():
    parser = cli.build_parser()
    for argv in [
        ["vault", "fetch", "--auth", "TOK", "--url", "https://api.example.com/v1", "--reason", "Check status"],
        ["vault", "run", "--env", "TOK", "--reason", "Run sync", "--", "echo", "hi"],
        ["vault", "inject", "--env", "TOK", "--out", "/tmp/x.env", "--reason", "Render config"],
        ["vault", "access", "TOK", "--reason", "Manual pre-approval"],
        ["vault", "sign", "KEY", "--digest", "0" * 64, "--reason", "Sign deploy tx"],
        ["vault", "totp", "LOGIN.totp", "--reason", "Sign into GitHub"],
    ]:
        parsed = parser.parse_args(argv)
        assert parsed.reason


def test_normalize_card_command_preserves_full_length_and_newlines(tmp_path, monkeypatch):
    engine = _make_engine(tmp_path, monkeypatch)
    _seed_protected_secret(engine, "SCRIPT_SECRET")
    long_script = "echo start\n" + ("python -c 'print(" + "x" * 600 + ")'\n") + "echo tail-sentinel"
    with engine.begin() as conn:
        created = vault_service.create_access_request(
            conn,
            "SCRIPT_SECRET",
            requester={"session_id": "ses_long_cmd"},
            delivery={"mode": "run", "command": ["sh", "-c", long_script]},
        )
        stored = vault_service.get_request(conn, created["id"], audience=vault_service.REQUEST_AUDIENCE_UI)
    cmd = stored["card"]["command"]
    assert isinstance(cmd, str)
    assert len(cmd) > 600
    assert "\n" in cmd
    assert "tail-sentinel" in cmd
    assert not cmd.endswith("...")
