"""Tests for Vault TOTP 2FA field types, API live code generation, delivery transforms, and CLI totp verb."""

from __future__ import annotations

import base64
import json

import pytest

from storage import vault_service as vs
from storage.db import create_sqlite_engine
from storage.models import metadata
from storage.vault_crypto import Sealed
from vibe import api, cli


def _sealed(tag: str = "x") -> Sealed:
    return Sealed(
        ciphertext=base64.b64encode(f"ct-{tag}".encode()).decode(),
        nonce=base64.b64encode(b"0123456789ab").decode(),
        wrap_meta='{"v":1,"scheme":"machine-aesgcm-v1","wrapped_dek":"AA=="}',
    )


@pytest.fixture
def vault_engine(tmp_path, monkeypatch):
    engine = create_sqlite_engine(tmp_path / "totp.sqlite")
    metadata.create_all(engine)
    monkeypatch.setattr(api, "_vault_engine", lambda: engine)
    monkeypatch.setattr(cli, "_open_vault_engine", lambda: engine)
    monkeypatch.setattr(cli, "_publish_cli_vaults_updated", lambda **kwargs: None)
    yield engine
    engine.dispose()


def test_field_types_lifecycle_create_rename_update_and_remove(vault_engine):
    with vault_engine.begin() as conn:
        meta = vs.create_secret(
            conn,
            name="GITHUB_LOGIN",
            sealed=_sealed("pass"),
            default_field="password",
            fields=[
                {"name": "username", "sealed": _sealed("user")},
                {"name": "totp", "sealed": _sealed("seed")},
            ],
            field_types={"totp": "totp", "username": "secret"},
        )
        # Only non-default 'totp' entries are persisted and surfaced.
        assert meta["field_types"] == {"totp": "totp"}

        # Unknown field or invalid type fails closed.
        with pytest.raises(vs.FieldNotFoundError):
            vs.create_secret(
                conn,
                name="BAD_FIELD_TYPE",
                sealed=_sealed("a"),
                field_types={"missing": "totp"},
            )
        with pytest.raises(vs.InvalidRequestError):
            vs.create_secret(
                conn,
                name="BAD_TYPE_VAL",
                sealed=_sealed("a"),
                field_types={"value": "hotp"},
            )
        with pytest.raises(vs.FieldsNotSupportedError):
            vs.create_secret(
                conn,
                name="KEYPAIR_TOTP",
                sealed=_sealed("k"),
                kind="keypair",
                field_types={"value": "totp"},
            )

        # Updating fields can toggle field_types and removing a field prunes its field_type.
        updated = vs.update_secret_fields(
            conn,
            "GITHUB_LOGIN",
            expected_updated_at=meta["updated_at"],
            default_field="pass_code",
            field_types={"pass_code": "totp"},
            remove=["totp"],
        )
        assert updated["default_field"] == "pass_code"
        assert updated["field_types"] == {"pass_code": "totp"}

        # Renaming default field carries its 'totp' type over to the new name.
        renamed = vs.update_secret_fields(
            conn,
            "GITHUB_LOGIN",
            expected_updated_at=updated["updated_at"],
            default_field="otp_default",
        )
        assert renamed["field_types"] == {"otp_default": "totp"}


def test_resolve_totp_record_ref_fails_closed_on_non_totp_and_ambiguous(vault_engine):
    with vault_engine.begin() as conn:
        vs.create_secret(
            conn,
            name="GITHUB_LOGIN",
            sealed=_sealed("pass"),
            default_field="password",
            fields=[
                {"name": "username", "sealed": _sealed("user")},
                {"name": "totp", "sealed": _sealed("seed")},
            ],
            field_types={"totp": "totp"},
        )
        vs.create_secret(
            conn,
            name="PLAIN_SECRET",
            sealed=_sealed("plain"),
        )
        vs.create_secret(
            conn,
            name="MULTI_TOTP",
            sealed=_sealed("t1"),
            default_field="primary_totp",
            fields=[{"name": "backup_totp", "sealed": _sealed("t2")}],
            field_types={"primary_totp": "totp", "backup_totp": "totp"},
        )

        # Bare name auto-selects the sole TOTP field.
        row, entry = vs.resolve_totp_record_ref(conn, "GITHUB_LOGIN")
        assert row["name"] == "GITHUB_LOGIN"
        assert entry["field"] == "totp"
        assert entry["name"] == "GITHUB_LOGIN.totp"

        # Explicit non-TOTP field fails closed (never decrypts ordinary passwords as TOTP).
        with pytest.raises(vs.InvalidRequestError, match="not configured as a TOTP field"):
            vs.resolve_totp_record_ref(conn, "GITHUB_LOGIN.password")

        # Secret with no TOTP field fails closed.
        with pytest.raises(vs.InvalidRequestError, match="has no TOTP field"):
            vs.resolve_totp_record_ref(conn, "PLAIN_SECRET")

        # Secret with multiple TOTP fields requires explicit NAME.field.
        with pytest.raises(vs.InvalidRequestError, match="multiple TOTP fields"):
            vs.resolve_totp_record_ref(conn, "MULTI_TOTP")
        _row2, entry2 = vs.resolve_totp_record_ref(conn, "MULTI_TOTP.backup_totp")
        assert entry2["name"] == "MULTI_TOTP.backup_totp"


def test_run_and_inject_attach_totp_transform_only_for_totp_fields(vault_engine):
    with vault_engine.begin() as conn:
        vs.create_secret(
            conn,
            name="GITHUB_LOGIN",
            sealed=_sealed("pass"),
            default_field="password",
            fields=[
                {"name": "username", "sealed": _sealed("user")},
                {"name": "totp", "sealed": _sealed("seed")},
            ],
            field_types={"totp": "totp"},
        )

    parser = cli.build_parser()
    run_args = parser.parse_args(["vault", "run", "--env-from", "GITHUB_LOGIN", "--", "env"])
    mapping, selector = cli._resolve_vault_run_selectors(vault_engine, run_args)
    _grant, _one_shots, secrets, _ids = cli._resolve_vault_run_delivery(
        vault_engine, mapping, ["env"], args=run_args, source_selector=selector
    )
    by_env = {item["env"]: item for item in secrets}
    assert by_env["TOTP"].get("totp") is True
    assert "totp" not in by_env["PASSWORD"]
    assert "totp" not in by_env["USERNAME"]


def test_generate_vault_totp_code_api_standard_only_and_value_free_audit(vault_engine, monkeypatch):
    with vault_engine.begin() as conn:
        vs.create_secret(
            conn,
            name="GITHUB_LOGIN",
            sealed=_sealed("pass"),
            default_field="password",
            fields=[{"name": "totp", "sealed": _sealed("seed")}],
            field_types={"totp": "totp"},
        )
        vs.create_secret(
            conn,
            name="AWS_ROOT",
            sealed=_sealed("p"),
            protection="protected",
            default_field="password",
            fields=[{"name": "totp", "sealed": _sealed("pseed")}],
            field_types={"totp": "totp"},
        )

    calls: list[tuple[str, int | None]] = []

    def fake_avault_totp(name: str, sealed, *, min_ttl_secs: int | None = None):
        calls.append((name, min_ttl_secs))
        return {"code": "482910", "period": 30, "remaining_seconds": 23, "expires_at_unix": 1700000030}

    monkeypatch.setattr(api, "avault_totp", fake_avault_totp)

    res = api.generate_vault_totp_code("GITHUB_LOGIN", {"min_ttl_secs": 5})
    assert res["ok"] is True
    assert res["field"] == "totp"
    assert res["code"] == "482910"
    assert calls == [("GITHUB_LOGIN.totp", 5)]

    # Verify audit event is value-free (never logs the OTP code).
    with vault_engine.connect() as conn:
        events = vs.list_audit(conn, limit=5)
    totp_events = [e for e in events if e["event"] == "totp_code_issued"]
    assert len(totp_events) == 1
    assert "482910" not in json.dumps(totp_events[0])

    # Protected secret fails closed with protected_requires_sandbox.
    with pytest.raises(api.VaultApiError) as exc:
        api.generate_vault_totp_code("AWS_ROOT", {"field": "totp"})
    assert exc.value.code == "protected_requires_sandbox"
    assert exc.value.status == 409

    # Reveal context surfaces field_type='totp' for Protected TOTP fields.
    ctx = api.create_vault_reveal_context("AWS_ROOT", {"field": "totp"})
    assert ctx["ok"] is True
    assert ctx["field_type"] == "totp"
    ctx_pass = api.create_vault_reveal_context("AWS_ROOT", {"field": "password"})
    assert ctx_pass["field_type"] == "secret"


def test_cli_vault_totp_standard_and_protected_one_time_default(vault_engine, monkeypatch, capsys):
    with vault_engine.begin() as conn:
        vs.create_secret(
            conn,
            name="GITHUB_LOGIN",
            sealed=_sealed("pass"),
            default_field="password",
            fields=[{"name": "totp", "sealed": _sealed("seed")}],
            field_types={"totp": "totp"},
        )
        vs.create_secret(
            conn,
            name="AWS_ROOT",
            sealed=_sealed("p"),
            protection="protected",
            default_field="password",
            fields=[{"name": "totp", "sealed": _sealed("pseed")}],
            field_types={"totp": "totp"},
        )

    monkeypatch.setattr(
        api,
        "avault_totp",
        lambda name, sealed, *, min_ttl_secs=None: {
            "code": "482910",
            "period": 30,
            "remaining_seconds": 21,
            "expires_at_unix": 1700000030,
        },
    )
    agent_calls: list[dict] = []

    def fake_agent_totp(**kwargs):
        agent_calls.append(kwargs)
        return {"code": "719304", "period": 30, "remaining_seconds": 19, "expires_at_unix": 1700000030}

    monkeypatch.setattr(api, "avault_agent_totp", fake_agent_totp)

    parser = cli.build_parser()
    # 1. Standard TOTP succeeds immediately.
    args_std = parser.parse_args(["vault", "totp", "GITHUB_LOGIN", "--min-ttl", "5"])
    assert cli.cmd_vault_totp(args_std) == 0
    out_std = json.loads(capsys.readouterr().out)
    assert out_std["code"] == "482910"
    assert out_std["field"] == "totp"

    # 2. Protected TOTP requests approval with purpose='totp' and default_grant_duration='one-time'.
    args_prot = parser.parse_args(
        ["vault", "totp", "AWS_ROOT.totp", "--reason", "Sign into AWS console", "--no-approval-wait"]
    )
    assert cli.cmd_vault_totp(args_prot) == 1
    err_prot = json.loads(capsys.readouterr().err)
    assert err_prot["code"] == "approval_required"
    req_id = err_prot["details"]["request_id"]
    with vault_engine.begin() as conn:
        req = vs.get_request(conn, req_id)
        card = req["delivery"]["card"]
        assert card["purpose"] == "totp"
        assert card["grant_options"][0]["default_grant_duration"] == "one-time"
        vs.create_grant(
            conn,
            member_names=["AWS_ROOT"],
            source_selector=req["delivery"]["source_selector"],
            purpose="totp",
            request_id=req_id,
        )

    # 3. After approving with default one-time duration, CLI fetches live code via resident agent and consumes grant.
    assert cli.cmd_vault_totp(args_prot) == 0
    out_prot = json.loads(capsys.readouterr().out)
    assert out_prot["code"] == "719304"
    assert len(agent_calls) == 1
    assert agent_calls[0]["name"] == "AWS_ROOT.totp"
    assert agent_calls[0]["tier"] == "protected"
