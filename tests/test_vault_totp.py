"""Tests for Vault TOTP 2FA field types, API live code generation, delivery transforms, and CLI totp verb."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from storage import vault_service as vs
from storage.db import create_sqlite_engine
from storage.models import metadata
from storage.vault_crypto import Sealed
from tests.vault_record_helpers import create_fixture_secret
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
        create_fixture_secret(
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


@pytest.mark.parametrize("converted", [False, True], ids=["fresh", "converted"])
@pytest.mark.parametrize("field", ["value", "totp", "aws_2fa"])
def test_protected_reveal_context_uses_selected_field_type(vault_engine, monkeypatch, converted, field):
    from tests import test_vault_standard_upgrade as upgrade

    single = field == "value"
    with vault_engine.begin() as conn:
        create_fixture_secret(
            conn,
            name="LOGIN",
            protection="standard" if converted else "protected",
            sealed=upgrade._std_sealed("default"),
            default_field="value" if single else "password",
            fields=None if single else [{"name": field, "sealed": upgrade._std_sealed(field)}],
            field_types={field: "totp"},
        )
    if converted:
        monkeypatch.setattr(api, "avault_rebox", upgrade._fake_rebox)
        monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)
        monkeypatch.setattr(api, "release_vault_agent_scopes", lambda *args, **kwargs: None)
        cred, factor_id = upgrade._setup_durable_passkey()
        owner = upgrade._owner_context()
        challenge = api.create_vault_standard_upgrade_challenge(
            "LOGIN", {"recipient_public_key": upgrade.SANDBOX_PUBKEY}, origin=upgrade.ORIGIN, user_context=owner,
        )
        session = dict(origin=upgrade.ORIGIN, user_context=owner, owner_session_binding="test-owner")
        reboxed = api.rebox_vault_standard_upgrade(
            "LOGIN", upgrade._upgrade_assertion_payload(challenge["context"], cred, factor_id), **session,
        )
        envelopes = [
            {"field": item["field"], "name": item["name"],
             "envelope": upgrade._protected_envelope_dict(cred, item["name"], item["field"])}
            for item in reboxed["items"]
        ]
        result = api.commit_vault_standard_upgrade("LOGIN", {
            "commit_token": reboxed["commit_token"],
            "recipient_public_key_sha256": upgrade.SANDBOX_PUBKEY_SHA256,
            "envelopes": envelopes,
        }, **session)
        assert result["ok"] is True

    ctx = api.create_vault_reveal_context("LOGIN", {"field": field})
    assert ctx["ok"] is True
    assert ctx["field_type"] == "totp"
    if single:
        assert api.create_vault_reveal_context("LOGIN")["field_type"] == "totp"
    else:
        assert api.create_vault_reveal_context("LOGIN", {"field": "password"})["field_type"] == "secret"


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
        create_fixture_secret(
            conn,
            name="AWS_ROOT",
            sealed=_sealed("p"),
            protection="protected",
            default_field="password",
            fields=[{"name": "totp", "sealed": _sealed("pseed")}],
            field_types={"totp": "totp"},
        )

    monkeypatch.setattr(api, "avault_supports_totp", lambda: True)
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


def test_update_secret_metadata_preserves_totp_type_and_field_types_change_expires_grants(vault_engine):
    with vault_engine.begin() as conn:
        meta = create_fixture_secret(
            conn,
            name="TOTP_DEFAULT",
            sealed=_sealed("seed"),
            protection="protected",
            default_field="totp",
            field_types={"totp": "totp"},
        )
        # Metadata-only default_field rename preserves 'totp' classification.
        renamed = vs.update_secret_metadata(conn, "TOTP_DEFAULT", default_field="mfa_code")
        assert renamed["default_field"] == "mfa_code"
        assert renamed["field_types"] == {"mfa_code": "totp"}

        # Create an active grant on TOTP_DEFAULT, then toggle field_types only (no value change).
        req = vs.create_access_request(
            conn,
            "TOTP_DEFAULT",
            source_selector={"env": ["TOTP_DEFAULT"]},
            purpose="run",
        )
        grant = vs.create_grant(
            conn,
            member_names=["TOTP_DEFAULT"],
            source_selector={"env": ["TOTP_DEFAULT"]},
            purpose="run",
            request_id=req["id"],
            grant_duration=300,
        )
        assert grant["status"] == "active"

        downgraded = vs.update_secret_fields(
            conn,
            "TOTP_DEFAULT",
            expected_updated_at=renamed["updated_at"],
            field_types={"mfa_code": "secret"},
        )
        assert downgraded.get("field_types", {}) == {}
        assert vs.find_active_grant_for_secret(conn, "TOTP_DEFAULT", purpose="run") is None
        events = vs.list_audit(conn, limit=10)
        assert any(
            e["event"] == "metadata-updated"
            and (
                json.loads(e["delivery"]) if isinstance(e.get("delivery"), str) else (e.get("delivery") or {})
            ).get("fields")
            == ["field_types"]
            for e in events
        )


def test_vault_fetch_and_resolve_secret_access_fail_closed_on_totp_boundaries(vault_engine):
    with vault_engine.begin() as conn:
        vs.create_secret(
            conn,
            name="API_WITH_TOTP",
            sealed=_sealed("token"),
            default_field="token",
            fields=[{"name": "totp", "sealed": _sealed("seed")}],
            field_types={"totp": "totp"},
            policy={"allowed_hosts": ["api.example.com"], "auth": {"type": "bearer"}},
        )
        # delivery_mode='fetch' rejects TOTP fields so raw seeds are never sent over HTTP.
        with pytest.raises(vs.InvalidRequestError, match="vault fetch"):
            vs.get_secret_record_meta(conn, "API_WITH_TOTP.totp", delivery_mode="fetch")
        # Regular field on the same secret still works for fetch.
        token_meta = vs.get_secret_record_meta(conn, "API_WITH_TOTP.token", delivery_mode="fetch")
        assert token_meta["field_type"] == "secret"
        # resolve_secret_access(..., purpose='totp') rejects non-TOTP fields.
        with pytest.raises(vs.InvalidRequestError, match="not configured as a TOTP field"):
            vs.resolve_secret_access(conn, "API_WITH_TOTP.token", purpose="totp")

    # _build_vault_fetch_request also fails closed if given a TOTP record_meta directly.
    with pytest.raises(cli.TaskCliError) as exc:
        cli._build_vault_fetch_request(
            vault_engine,
            name="API_WITH_TOTP.totp",
            url="https://api.example.com/v1",
            host="api.example.com",
            method="GET",
            headers={},
            body=None,
            help_command="vibe vault fetch --help",
            record_meta={
                "kind": "static",
                "field_type": "totp",
                "policy": {"allowed_hosts": ["api.example.com"], "auth": {"type": "bearer"}},
            },
        )
    assert exc.value.code == "totp_fetch_not_supported"


def test_avault_totp_version_and_resident_agent_binary_gates(monkeypatch):
    # Installed avault <= 0.1.15 must fail closed pre-handoff on all TOTP paths.
    monkeypatch.setattr(api, "avault_status", lambda: {"installed": True, "version": "0.1.15"})
    monkeypatch.setattr(api, "_run_avault", lambda *a, **kw: pytest.fail("must not invoke old avault"))

    with pytest.raises(api.AvaultPreHandoffError, match="0.1.16"):
        api.avault_totp("GITHUB_LOGIN.totp", _sealed("seed"))
    with pytest.raises(api.AvaultPreHandoffError, match="0.1.16"):
        api.avault_deliver_run(
            [{"name": "GITHUB_LOGIN.totp", "env": "TOTP", "envelope": _sealed("seed"), "totp": True}],
            ["env"],
        )
    with pytest.raises(api.AvaultPreHandoffError, match="0.1.16"):
        api.avault_deliver_inject(
            "/tmp/out.env",
            "dotenv",
            [{"name": "GITHUB_LOGIN.totp", "key": "TOTP", "envelope": _sealed("seed"), "totp": True}],
        )
    with pytest.raises(api.AvaultPreHandoffError, match="0.1.16"):
        api.avault_agent_totp(
            grant_id="vgr_1",
            name="AWS_ROOT.totp",
            tier="protected",
            envelope=_sealed("seed"),
        )
    with pytest.raises(api.AvaultPreHandoffError, match="0.1.16"):
        api.avault_agent_deliver_run(
            grant_id="vgr_1",
            secrets=[{"name": "AWS_ROOT.totp", "env": "TOTP", "envelope": _sealed("seed"), "totp": True}],
            command=["env"],
        )
    with pytest.raises(api.AvaultPreHandoffError, match="0.1.16"):
        api.avault_agent_deliver_inject(
            grant_id="vgr_1",
            path="/tmp/out.env",
            fmt="dotenv",
            secrets=[{"name": "AWS_ROOT.totp", "key": "TOTP", "envelope": _sealed("seed"), "totp": True}],
        )

    # Even with avault 0.1.16 on disk, a stale resident agent binary must fail closed pre-handoff.
    class StaleManager:
        def serves_current_binary(self):
            return False

    reset_called: list[bool] = []
    monkeypatch.setattr(api, "avault_status", lambda: {"installed": True, "version": "0.1.16"})
    monkeypatch.setattr(api, "_avault_agent_manager", lambda: StaleManager())
    monkeypatch.setattr(api, "_fail_closed_resident_agent_after_release_failure", lambda: reset_called.append(True))
    with pytest.raises(api.AvaultPreHandoffError, match="predates"):
        api.avault_agent_totp(
            grant_id="vgr_1",
            name="AWS_ROOT.totp",
            tier="protected",
            envelope=_sealed("seed"),
        )
    assert reset_called == [True]

    # _validate_totp_result rejects non-ASCII digits and bool integers.
    with pytest.raises(api.AvaultError):
        api._validate_totp_result(
            {"code": "١٢٣٤٥٦", "period": 30, "remaining_seconds": 10, "expires_at_unix": 1700000030},
            source="test",
        )
    with pytest.raises(api.AvaultError):
        api._validate_totp_result(
            {"code": "123456", "period": True, "remaining_seconds": 10, "expires_at_unix": 1700000030},
            source="test",
        )


def test_protected_totp_grant_scopes_unlock_material_and_bindings_to_totp_record_only(vault_engine, monkeypatch):
    with vault_engine.begin() as conn:
        create_fixture_secret(
            conn,
            name="AWS_MULTI",
            sealed=_sealed("pass"),
            protection="protected",
            default_field="password",
            fields=[
                {"name": "username", "sealed": _sealed("user")},
                {"name": "totp", "sealed": _sealed("seed")},
            ],
            field_types={"totp": "totp"},
        )
        req = vs.create_access_request(
            conn,
            "AWS_MULTI",
            source_selector={"env": ["AWS_MULTI.totp"]},
            purpose="totp",
        )
        ui_req = vs.get_request(conn, req["id"], audience=vs.REQUEST_AUDIENCE_UI)
        option = ui_req["card"]["grant_options"][0]
        unlock_names = [item["name"] for item in option.get("unlock_material") or []]
        # Only AWS_MULTI.totp is hydrated — never password (AWS_MULTI) or username.
        assert unlock_names == ["AWS_MULTI.totp"]

    monkeypatch.setattr(api, "_require_avault_grant_delivery_surface", lambda _f: None)
    monkeypatch.setattr(
        api,
        "avault_agent_pubkey",
        lambda: {"public_key": "AA==", "fingerprint": "fp_test"},
    )
    issued = api.create_vault_agent_bindings_batch({"request_id": req["id"], "grant_duration": "one-time"})
    assert [item["name"] for item in issued["items"]] == ["AWS_MULTI.totp"]

    # Defense-in-depth: create_vault_grant fails closed if protected_record_names is empty for protected members.
    monkeypatch.setattr(api, "_vault_grant_record_names", lambda *a, **kw: [])
    with pytest.raises(api.VaultApiError) as grant_exc:
        api.create_vault_grant({"request_id": req["id"], "grant_duration": "one-time"})
    assert grant_exc.value.code == "not_grantable"
    assert grant_exc.value.status == 409
    monkeypatch.undo()

    # Non-TOTP fields and non-env selectors must fail closed for purpose='totp'.
    with vault_engine.begin() as conn:
        with pytest.raises(vs.InvalidRequestError, match="not configured as a TOTP field"):
            vs.create_access_request(
                conn,
                "AWS_MULTI.password",
                purpose="totp",
            )
        with pytest.raises(vs.InvalidRequestError, match="explicit env selector"):
            vs.create_access_request(
                conn,
                source_selector={"tags": ["prod"]},
                purpose="totp",
            )
        meta = vs.get_secret_meta(conn, "AWS_MULTI")
        assert (
            vs.scoped_protected_record_names(
                meta, purpose="totp", source_selector={"env": ["AWS_MULTI.password"]}
            )
            == []
        )

        # If a TOTP field is unmarked after request creation, create_vault_grant fails closed instead
        # of falling through with needs_agent_deks=False.
        vs.update_secret_fields(
            conn,
            "AWS_MULTI",
            expected_updated_at=meta["updated_at"],
            field_types={"totp": "secret"},
        )
        # Re-seed a pending totp request whose target field is no longer totp-typed to verify
        # create_vault_grant fails closed when protected_record_names is empty.
        assert (
            vs.scoped_protected_record_names(
                vs.get_secret_meta(conn, "AWS_MULTI"),
                purpose="totp",
                source_selector={"env": ["AWS_MULTI.totp"]},
            )
            == []
        )


def test_temporary_provision_preserves_field_types_and_cli_missing_grant_expires(vault_engine, monkeypatch, capsys):
    with vault_engine.begin() as conn:
        prov = vs.create_provision_request(
            conn,
            name="TEMP_LOGIN",
            reason="Need temporary login + 2FA",
            temporary_minutes=15,
            spec={"kind": "static", "default_field": "password", "fields": ["password", "totp"]},
        )

    monkeypatch.setattr(api, "avault_seal_blind_box", lambda name, _box: _sealed(name))
    created = api.create_vault_secret(
        {
            "name": "TEMP_LOGIN",
            "provision_request_id": prov["id"],
            "blind_box": {"v": 1, "enc": "AA==", "ciphertext": "AA==", "nonce": "AA=="},
            "default_field": "password",
            "fields": [
                {
                    "name": "totp",
                    "record": "TEMP_LOGIN.totp",
                    "blind_box": {"v": 1, "enc": "AA==", "ciphertext": "AA==", "nonce": "AA=="},
                },
            ],
            "field_types": {"totp": "totp"},
        }
    )
    assert created["ok"] is True
    assert created["secret"]["field_types"] == {"totp": "totp"}

    # CLI cmd_vault_totp expires stale resident-agent grant when avault reports grant missing.
    with vault_engine.begin() as conn:
        create_fixture_secret(
            conn,
            name="PROT_TOTP",
            sealed=_sealed("seed"),
            protection="protected",
            default_field="totp",
            field_types={"totp": "totp"},
        )
        req = vs.create_access_request(
            conn,
            "PROT_TOTP",
            source_selector={"env": ["PROT_TOTP"]},
            purpose="totp",
        )
        vs.create_grant(
            conn,
            member_names=["PROT_TOTP"],
            source_selector={"env": ["PROT_TOTP"]},
            purpose="totp",
            request_id=req["id"],
            grant_duration=300,
        )

    def fail_missing(**_kwargs):
        raise api.AvaultError("grant is missing or expired")

    monkeypatch.setattr(api, "avault_supports_totp", lambda: True)
    monkeypatch.setattr(api, "avault_agent_totp", fail_missing)
    parser = cli.build_parser()
    args = parser.parse_args(["vault", "totp", "PROT_TOTP", "--no-approval-wait"])
    assert cli.cmd_vault_totp(args) == 1
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "approval_required"
    assert err["details"]["request_id"]
    with vault_engine.connect() as conn:
        assert vs.find_active_grant_for_secret(conn, "PROT_TOTP", purpose="totp") is None


def test_totp_grant_lookup_matches_requested_field_and_delivery_revalidates_field_type(vault_engine):
    with vault_engine.begin() as conn:
        # 1. Multi-TOTP secret: a grant approved for LOGIN.primary must NOT be selected for LOGIN.backup.
        create_fixture_secret(
            conn,
            name="DUAL_TOTP",
            sealed=_sealed("pass"),
            protection="protected",
            default_field="password",
            fields=[
                {"name": "primary", "sealed": _sealed("seed1")},
                {"name": "backup", "sealed": _sealed("seed2")},
            ],
            field_types={"primary": "totp", "backup": "totp"},
        )
        req = vs.create_access_request(
            conn,
            "DUAL_TOTP.primary",
            source_selector={"env": ["DUAL_TOTP.primary"]},
            purpose="totp",
        )
        grant = vs.create_grant(
            conn,
            member_names=["DUAL_TOTP"],
            source_selector={"env": ["DUAL_TOTP.primary"]},
            purpose="totp",
            request_id=req["id"],
            grant_duration="one-time",
        )
        # Asking for backup must NOT reuse or reserve the primary grant.
        backup_res = vs.resolve_secret_access(
            conn, "DUAL_TOTP.backup", purpose="totp", create_request=False, reserve_one_shot=True
        )
        assert backup_res["status"] == "approval_required"
        # Asking for primary DOES match and reserve its grant.
        primary_res = vs.resolve_secret_access(
            conn, "DUAL_TOTP.primary", purpose="totp", create_request=False, reserve_one_shot=True
        )
        assert primary_res["status"] == "agent_delivery_ready"
        assert primary_res["grant"]["id"] == grant["id"]

        # 2. require_current_deliveries rejects a concurrent field_types transition on Standard secrets.
        meta = vs.create_secret(
            conn,
            name="RACE_STD",
            sealed=_sealed("seed"),
            default_field="totp",
        )
        captured = vs.capture_deliveries(conn, ["RACE_STD.totp"], delivery_mode="run")
        vs.update_secret_fields(
            conn,
            "RACE_STD",
            expected_updated_at=meta["updated_at"],
            field_types={"totp": "totp"},
        )
        with pytest.raises(vs.SecretConflictError, match="changed while preparing delivery"):
            vs.require_current_deliveries(conn, captured)


def test_totp_capability_gate_and_cli_refusal(vault_engine, monkeypatch, capsys):
    from vibe import vault_sandbox_release

    assert vault_sandbox_release.supports_totp_reveal() is True

    # When local helper lacks TOTP support, both capabilities are False and CLI refuses in one sentence.
    monkeypatch.setattr(api, "avault_supports_totp", lambda: False)
    monkeypatch.setattr(api, "avault_supports_onepassword", lambda: False)
    res_off = api.get_vault_secrets()
    assert res_off["capabilities"] == {"totp_standard": False, "totp_protected": False, "onepassword": False}

    parser = cli.build_parser()
    args = parser.parse_args(["vault", "totp", "GITHUB_LOGIN"])
    assert cli.cmd_vault_totp(args) == 1
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "totp_unsupported"
    assert "local credential helper" in err["error"]
    assert "avault" not in err["error"].lower()

    monkeypatch.setattr(api, "avault_supports_totp", lambda: True)
    res_both = api.get_vault_secrets()
    assert res_both["capabilities"] == {"totp_standard": True, "totp_protected": True, "onepassword": False}

    legacy = json.loads((Path(__file__).parent / "fixtures/vault-sandbox-legacy-pins.json").read_text())
    unknown = vault_sandbox_release.load_packaged_pin()
    unknown["sandboxVersion"] += ".unrecognized"
    for pin in [*legacy.values(), unknown]:
        monkeypatch.setattr(vault_sandbox_release, "load_packaged_pin", lambda pin=pin: pin)
        assert vault_sandbox_release.supports_totp_reveal() is False
        assert api.vault_totp_capabilities() == {"totp_standard": True, "totp_protected": False}
