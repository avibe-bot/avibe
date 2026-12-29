"""Focused tests for strict ``--grant-id`` binding across run, fetch, inject, and totp."""

from __future__ import annotations

import argparse
import base64
import json
import time
from unittest.mock import Mock

import pytest

from core.control_requests import ControlRequest
from core.handlers import vault_requests
from storage import vault_service
from storage.vault_crypto import Sealed
from storage.vault_service import vault_grants, vault_requests as vault_requests_table
from tests.vault_record_helpers import create_fixture_secret
from vibe import api, cli


def _sealed(label: str) -> Sealed:
    return Sealed(
        ciphertext=base64.b64encode(f"ct-{label}".encode()).decode(),
        nonce=base64.b64encode(b"0123456789ab").decode(),
        wrap_meta='{"v":1,"scheme":"machine-aesgcm-v1","wrapped_dek":"AA=="}',
    )


def _ns(**kwargs):
    defaults = {
        "env": None,
        "env_from": None,
        "tag": None,
        "skill": None,
        "keys": None,
        "out": None,
        "format": "dotenv",
        "reason": "test bound grant",
        "session_id": None,
        "approval_wait": None,
        "no_approval_wait": False,
        "provision_request_id": None,
        "grant_id": None,
        "command_argv": ["--", "true"],
        "ref": None,
        "min_ttl": None,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


@pytest.fixture
def vault_engine(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_bound_test")
    monkeypatch.setattr(cli, "_publish_cli_vaults_updated", lambda **_kw: None)
    monkeypatch.setattr(api, "avault_agent_release", lambda **_kw: None)
    engine = cli._open_vault_engine()
    return engine


def _seed_secret(
    engine,
    name: str,
    *,
    protection: str = "protected",
    always_ask: bool = False,
    allowed_hosts: list[str] | None = None,
    default_field: str = "value",
    field_types: dict[str, str] | None = None,
):
    policy = {}
    if always_ask:
        policy["always_ask"] = True
    if allowed_hosts:
        policy["allowed_hosts"] = list(allowed_hosts)
    with engine.begin() as conn:
        create_fixture_secret(
            conn,
            name=name,
            sealed=_sealed(name),
            protection=protection,
            policy=policy or None,
            default_field=default_field,
            field_types=field_types,
        )


def _seed_grant(
    engine,
    member_names: list[str],
    *,
    purpose: str = "run",
    session_id: str | None = "ses_bound_test",
    one_shot: bool = True,
    source_selector: dict | None = None,
) -> dict:
    with engine.begin() as conn:
        req = vault_service.create_access_request(
            conn,
            member_names[0] if len(member_names) == 1 else None,
            source_selector=source_selector or {"env": list(member_names)},
            purpose=purpose,
            requester={"source": "cli", "session_id": session_id} if session_id else {"source": "cli"},
            delivery={"mode": purpose, **({"session_id": session_id} if session_id else {})},
        )
        grant = vault_service.create_grant(
            conn,
            member_names=member_names,
            source_selector=source_selector or {"env": list(member_names)},
            purpose=purpose,
            session_id=session_id,
            request_id=req["id"],
            grant_duration="one-time" if one_shot else "15m",
            cache_ready=True,
        )
    return grant


def _pending_request_ids(engine) -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            vault_requests_table.select().where(vault_requests_table.c.status == "pending")
        ).mappings()
        return [str(row["id"]) for row in rows]


def _grant_status(engine, grant_id: str) -> str:
    with engine.connect() as conn:
        row = conn.execute(vault_grants.select().where(vault_grants.c.id == grant_id)).mappings().one()
        return str(row["status"])


def test_parser_accepts_grant_id_on_grant_resolving_subcommands_only():
    parser = cli.build_parser()
    assert parser.parse_args(["vault", "run", "--grant-id", "gr_1", "--env", "K", "--", "true"]).grant_id == "gr_1"
    assert (
        parser.parse_args(["vault", "fetch", "--grant-id", "gr_2", "--auth", "K", "--url", "https://example.com"]).grant_id
        == "gr_2"
    )
    assert (
        parser.parse_args(["vault", "inject", "--grant-id", "gr_3", "--env", "K", "--out", "out.env"]).grant_id == "gr_3"
    )
    assert parser.parse_args(["vault", "totp", "--grant-id", "gr_4", "K.totp"]).grant_id == "gr_4"
    # vault sign does not resolve vault_grants and intentionally omits --grant-id.
    with pytest.raises(SystemExit):
        parser.parse_args(["vault", "sign", "--grant-id", "gr_5", "K", "--digest", "0" * 64])


@pytest.mark.parametrize("bad_id", ["", "   ", "gr\nbad", "gr bad", "a" * 129])
def test_invalid_grant_id_fails_closed_without_creating_cards(vault_engine, bad_id, capfd):
    _seed_secret(vault_engine, "PROT_K", protection="protected")
    assert cli.cmd_vault_run(_ns(env=["PROT_K"], grant_id=bad_id)) == 1
    err = json.loads(capfd.readouterr().err)
    assert err["code"] == "invalid_grant_id"
    assert _pending_request_ids(vault_engine) == []


def test_vault_run_grant_id_bound_one_shot_mixed_no_fallback_and_no_new_card(vault_engine, monkeypatch, capfd):
    _seed_secret(vault_engine, "STD_PLAIN", protection="standard", always_ask=False)
    _seed_secret(vault_engine, "PROT_PROD", protection="protected")
    grant_a = _seed_grant(vault_engine, ["PROT_PROD"], purpose="run", one_shot=True)
    grant_b = _seed_grant(vault_engine, ["PROT_PROD"], purpose="run", one_shot=True)
    assert _pending_request_ids(vault_engine) == []

    deliver_calls: list[str] = []

    def _fake_agent_run(*, grant_id, secrets, context, command):
        deliver_calls.append(grant_id)
        return {"exit_code": 0}

    monkeypatch.setattr(api, "avault_agent_deliver_run", _fake_agent_run)

    # 1. Bound mixed run (Standard + Protected) succeeds once with grant_a.
    rc = cli.cmd_vault_run(_ns(env=["STD_PLAIN", "PROT_PROD"], grant_id=grant_a["id"]))
    assert rc == 0
    assert deliver_calls == [grant_a["id"]]
    assert _grant_status(vault_engine, grant_a["id"]) == "expired"
    assert _grant_status(vault_engine, grant_b["id"]) == "active"
    assert _pending_request_ids(vault_engine) == []

    # 2. Exact same command again with consumed grant_a fails closed with grant_unavailable,
    # NEVER falls back to active grant_b, and creates ZERO pending cards.
    rc2 = cli.cmd_vault_run(_ns(env=["STD_PLAIN", "PROT_PROD"], grant_id=grant_a["id"]))
    assert rc2 == 1
    err2 = json.loads(capfd.readouterr().err)
    assert err2["code"] == "grant_unavailable"
    assert err2["details"]["grant_id"] == grant_a["id"]
    assert deliver_calls == [grant_a["id"]]
    assert _grant_status(vault_engine, grant_b["id"]) == "active"
    assert _pending_request_ids(vault_engine) == []

    # 3. Wrong grant id fails the same way, leaving grant_b untouched and creating zero cards.
    rc3 = cli.cmd_vault_run(_ns(env=["PROT_PROD"], grant_id="gr_nonexistent"))
    assert rc3 == 1
    err3 = json.loads(capfd.readouterr().err)
    assert err3["code"] == "grant_unavailable"
    assert _grant_status(vault_engine, grant_b["id"]) == "active"
    assert _pending_request_ids(vault_engine) == []

    # 4. Wrong session fails closed (does not leak ownership, does not consume grant_b).
    rc4 = cli.cmd_vault_run(_ns(env=["PROT_PROD"], grant_id=grant_b["id"], session_id="ses_other"))
    assert rc4 == 1
    assert json.loads(capfd.readouterr().err)["code"] == "grant_unavailable"
    assert _grant_status(vault_engine, grant_b["id"]) == "active"
    assert _pending_request_ids(vault_engine) == []

    # 5. Wrong purpose (fetch grant passed to run) fails closed.
    fetch_grant = _seed_grant(vault_engine, ["PROT_PROD"], purpose="fetch", one_shot=True)
    rc5 = cli.cmd_vault_run(_ns(env=["PROT_PROD"], grant_id=fetch_grant["id"]))
    assert rc5 == 1
    assert json.loads(capfd.readouterr().err)["code"] == "grant_unavailable"
    assert _grant_status(vault_engine, fetch_grant["id"]) == "active"
    assert _pending_request_ids(vault_engine) == []

    # 6. Standard approval-free secret alone still enforces --grant-id (never silently ignored).
    rc6 = cli.cmd_vault_run(_ns(env=["STD_PLAIN"], grant_id="gr_bogus"))
    assert rc6 == 1
    assert json.loads(capfd.readouterr().err)["code"] == "grant_unavailable"
    assert _pending_request_ids(vault_engine) == []

    # 7. Resident agent missing grant on bound run expires the grant WITHOUT creating a replacement card.
    monkeypatch.setattr(
        api,
        "avault_agent_deliver_run",
        Mock(side_effect=api.AvaultPreHandoffError("grant is missing or expired")),
    )
    rc7 = cli.cmd_vault_run(_ns(env=["PROT_PROD"], grant_id=grant_b["id"]))
    assert rc7 == 1
    err7 = json.loads(capfd.readouterr().err)
    assert err7["code"] == "grant_unavailable"
    assert _grant_status(vault_engine, grant_b["id"]) == "expired"
    assert _pending_request_ids(vault_engine) == []


def test_vault_run_grant_id_standard_always_ask_one_shot(vault_engine, monkeypatch, capfd):
    _seed_secret(vault_engine, "STD_ASK", protection="standard", always_ask=True)
    grant = _seed_grant(vault_engine, ["STD_ASK"], purpose="run", one_shot=True)
    other = _seed_grant(vault_engine, ["STD_ASK"], purpose="run", one_shot=True)
    monkeypatch.setattr(api, "avault_deliver_run", lambda _secrets, _argv, *, spawn: 0)

    assert cli.cmd_vault_run(_ns(env=["STD_ASK"], grant_id=grant["id"])) == 0
    assert _grant_status(vault_engine, grant["id"]) == "expired"
    assert _grant_status(vault_engine, other["id"]) == "active"

    assert cli.cmd_vault_run(_ns(env=["STD_ASK"], grant_id=grant["id"])) == 1
    assert json.loads(capfd.readouterr().err)["code"] == "grant_unavailable"
    assert _grant_status(vault_engine, other["id"]) == "active"
    assert _pending_request_ids(vault_engine) == []


def test_vault_fetch_grant_id_succeeds_once_fails_closed_without_card(vault_engine, monkeypatch):
    _seed_secret(vault_engine, "API_PROD", protection="protected", allowed_hosts=["api.example.com"])
    _seed_secret(vault_engine, "API_STD", protection="standard", allowed_hosts=["api.example.com"])
    grant_a = _seed_grant(vault_engine, ["API_PROD"], purpose="fetch", one_shot=True)
    grant_b = _seed_grant(vault_engine, ["API_PROD"], purpose="fetch", one_shot=True)

    delivered: list[str] = []

    def _fake_agent_fetch(*, grant_id, name, sealed, request, context):
        delivered.append(grant_id)
        return {"status": 200, "headers": {}, "body": "ok"}

    monkeypatch.setattr(api, "avault_agent_deliver_fetch", _fake_agent_fetch)

    def _run_fetch(auth: str, grant_id: str | None) -> dict:
        req = ControlRequest(
            operation="vault.fetch",
            arguments={
                "auth": auth,
                "url": "https://api.example.com/v1/deploy",
                "method": "POST",
                "header": None,
                "body_b64": None,
                "input_error": None,
                "session_id": "ses_bound_test",
                "caller_pid": 12345,
                "approval_wait": None,
                "no_approval_wait": False,
                **({"grant_id": grant_id} if grant_id is not None else {}),
            },
            caller_env={},
            cwd=".",
            deadline=time.monotonic() + 30.0,
        )
        return vault_requests._fetch(vault_requests._arguments(req), vault_engine)

    # 1. Bound fetch succeeds once with grant_a.
    res1 = _run_fetch("API_PROD", grant_a["id"])
    assert res1["payload"]["kind"] == "vault_fetch"
    assert res1["exit_code"] == 0
    assert delivered == [grant_a["id"]]
    assert _grant_status(vault_engine, grant_a["id"]) == "expired"
    assert _grant_status(vault_engine, grant_b["id"]) == "active"
    assert _pending_request_ids(vault_engine) == []

    # 2. Replay with consumed grant_a fails closed, no approval continuation, no new card, grant_b untouched.
    res2 = _run_fetch("API_PROD", grant_a["id"])
    assert res2["execution"] == "not_executed"
    assert res2["payload"]["code"] == "grant_unavailable"
    assert res2.get("approval") is None
    assert _grant_status(vault_engine, grant_b["id"]) == "active"
    assert _pending_request_ids(vault_engine) == []

    # 3. Standard approval-free secret with wrong grant_id fails closed.
    res3 = _run_fetch("API_STD", "gr_wrong")
    assert res3["execution"] == "not_executed"
    assert res3["payload"]["code"] == "grant_unavailable"
    assert _pending_request_ids(vault_engine) == []

    # 4. Resident agent missing grant expires grant_b directly from reserved (never reopened to active)
    # without creating a replacement card.
    released_ids: list[str] = []
    real_release = vault_service.release_one_shot_reservation

    def _track_release(conn, gid, **kw):
        released_ids.append(gid)
        return real_release(conn, gid, **kw)

    monkeypatch.setattr(vault_service, "release_one_shot_reservation", _track_release)
    monkeypatch.setattr(
        api,
        "avault_agent_deliver_fetch",
        Mock(side_effect=api.AvaultPreHandoffError("grant is missing or expired")),
    )
    res4 = _run_fetch("API_PROD", grant_b["id"])
    assert res4["execution"] == "not_executed"
    assert res4["payload"]["code"] == "grant_unavailable"
    assert res4.get("approval") is None
    assert grant_b["id"] not in released_ids
    assert _grant_status(vault_engine, grant_b["id"]) == "expired"
    assert _pending_request_ids(vault_engine) == []

    # 5. Explicit grant_id: null at the IPC boundary must be rejected (never treated as unbound).
    null_req = ControlRequest(
        operation="vault.fetch",
        arguments={
            "auth": "API_PROD",
            "url": "https://api.example.com/v1/deploy",
            "method": "POST",
            "header": None,
            "body_b64": None,
            "input_error": None,
            "session_id": "ses_bound_test",
            "caller_pid": 12345,
            "approval_wait": None,
            "no_approval_wait": False,
            "grant_id": None,
        },
        caller_env={},
        cwd=".",
        deadline=time.monotonic() + 30.0,
    )
    with pytest.raises(ValueError, match="Invalid Vault fetch arguments"):
        vault_requests._arguments(null_req)


def test_vault_inject_grant_id_succeeds_once_and_fails_closed(vault_engine, tmp_path, monkeypatch, capfd):
    _seed_secret(vault_engine, "INJ_PROT", protection="protected")
    grant_a = _seed_grant(vault_engine, ["INJ_PROT"], purpose="inject", one_shot=True)
    grant_b = _seed_grant(vault_engine, ["INJ_PROT"], purpose="inject", one_shot=True)
    out_file = tmp_path / "secret.env"
    delivered: list[str] = []

    def _fake_agent_inject(*, grant_id, path, fmt, secrets):
        delivered.append(grant_id)

    monkeypatch.setattr(api, "avault_agent_deliver_inject", _fake_agent_inject)

    assert cli.cmd_vault_inject(_ns(env=["INJ_PROT"], out=str(out_file), grant_id=grant_a["id"])) == 0
    capfd.readouterr()
    assert delivered == [grant_a["id"]]
    assert _grant_status(vault_engine, grant_a["id"]) == "expired"
    assert _grant_status(vault_engine, grant_b["id"]) == "active"

    # Re-running with consumed grant_a fails closed without touching grant_b or creating a card.
    assert cli.cmd_vault_inject(_ns(env=["INJ_PROT"], out=str(out_file), grant_id=grant_a["id"])) == 1
    assert json.loads(capfd.readouterr().err)["code"] == "grant_unavailable"
    assert _grant_status(vault_engine, grant_b["id"]) == "active"
    assert _pending_request_ids(vault_engine) == []

    # Resident agent missing grant expires grant_b directly from reserved without creating replacement card.
    released_ids: list[str] = []
    real_release = vault_service.release_one_shot_reservation

    def _track_release(conn, gid, **kw):
        released_ids.append(gid)
        return real_release(conn, gid, **kw)

    monkeypatch.setattr(vault_service, "release_one_shot_reservation", _track_release)
    monkeypatch.setattr(
        api,
        "avault_agent_deliver_inject",
        Mock(side_effect=api.AvaultPreHandoffError("grant is missing or expired")),
    )
    assert cli.cmd_vault_inject(_ns(env=["INJ_PROT"], out=str(out_file), grant_id=grant_b["id"])) == 1
    assert json.loads(capfd.readouterr().err)["code"] == "grant_unavailable"
    assert grant_b["id"] not in released_ids
    assert _grant_status(vault_engine, grant_b["id"]) == "expired"
    assert _pending_request_ids(vault_engine) == []


def test_vault_totp_grant_id_succeeds_once_and_fails_closed(vault_engine, monkeypatch, capfd):
    _seed_secret(
        vault_engine,
        "LOGIN_2FA",
        protection="protected",
        default_field="totp",
        field_types={"totp": "totp"},
    )
    grant_a = _seed_grant(
        vault_engine,
        ["LOGIN_2FA"],
        purpose="totp",
        one_shot=True,
        source_selector={"env": ["LOGIN_2FA"]},
    )
    grant_b = _seed_grant(
        vault_engine,
        ["LOGIN_2FA"],
        purpose="totp",
        one_shot=True,
        source_selector={"env": ["LOGIN_2FA"]},
    )
    monkeypatch.setattr(api, "avault_supports_totp", lambda: True)
    delivered: list[str] = []

    def _fake_agent_totp(*, grant_id, name, tier, envelope, min_ttl_secs=None):
        delivered.append(grant_id)
        return {"code": "123456", "period": 30, "remaining_seconds": 20, "expires_at_unix": 4102444800}

    monkeypatch.setattr(api, "avault_agent_totp", _fake_agent_totp)

    assert cli.cmd_vault_totp(_ns(ref="LOGIN_2FA", grant_id=grant_a["id"])) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["code"] == "123456"
    assert delivered == [grant_a["id"]]
    assert _grant_status(vault_engine, grant_a["id"]) == "expired"
    assert _grant_status(vault_engine, grant_b["id"]) == "active"

    # Re-running with consumed grant_a fails closed with zero pending cards and grant_b untouched.
    assert cli.cmd_vault_totp(_ns(ref="LOGIN_2FA", grant_id=grant_a["id"])) == 1
    assert json.loads(capfd.readouterr().err)["code"] == "grant_unavailable"
    assert _grant_status(vault_engine, grant_b["id"]) == "active"
    assert _pending_request_ids(vault_engine) == []

    # Resident agent missing grant expires grant_b directly from reserved without creating replacement card.
    released_ids: list[str] = []
    real_release = vault_service.release_one_shot_reservation

    def _track_release(conn, gid, **kw):
        released_ids.append(gid)
        return real_release(conn, gid, **kw)

    monkeypatch.setattr(vault_service, "release_one_shot_reservation", _track_release)
    monkeypatch.setattr(
        api,
        "avault_agent_totp",
        Mock(side_effect=api.AvaultPreHandoffError("grant is missing or expired")),
    )
    assert cli.cmd_vault_totp(_ns(ref="LOGIN_2FA", grant_id=grant_b["id"])) == 1
    assert json.loads(capfd.readouterr().err)["code"] == "grant_unavailable"
    assert grant_b["id"] not in released_ids
    assert _grant_status(vault_engine, grant_b["id"]) == "expired"
    assert _pending_request_ids(vault_engine) == []


def test_bound_uncertain_avault_error_consumes_and_releases_agent_scopes_without_card(
    vault_engine, tmp_path, monkeypatch, capfd
):
    """A plain AvaultError containing missing-grant text (e.g. wrapped upstream error)
    must NOT take the pre-handoff shortcut: it must consume the one-shot grant and
    call release_vault_agent_scopes without creating a replacement approval card.
    """
    _seed_secret(vault_engine, "UNC_FETCH", protection="protected", allowed_hosts=["api.example.com"])
    _seed_secret(vault_engine, "UNC_INJ", protection="protected")
    _seed_secret(vault_engine, "UNC_RUN", protection="protected")
    _seed_secret(
        vault_engine,
        "UNC_TOTP",
        protection="protected",
        default_field="totp",
        field_types={"totp": "totp"},
    )
    g_fetch = _seed_grant(vault_engine, ["UNC_FETCH"], purpose="fetch", one_shot=True)
    g_inject = _seed_grant(vault_engine, ["UNC_INJ"], purpose="inject", one_shot=True)
    g_run = _seed_grant(vault_engine, ["UNC_RUN"], purpose="run", one_shot=True)
    g_totp = _seed_grant(
        vault_engine,
        ["UNC_TOTP"],
        purpose="totp",
        one_shot=True,
        source_selector={"env": ["UNC_TOTP"]},
    )

    released_agent_grant_ids: list[str] = []
    released_reservations: list[str] = []
    real_release_res = vault_service.release_one_shot_reservation

    def _spy_release_scopes(scopes, *, reason):
        for scope in scopes:
            gid = scope.get("grant_id") if isinstance(scope, dict) else scope
            if isinstance(gid, str):
                released_agent_grant_ids.append(gid)

    def _spy_release_res(conn, gid, **kw):
        released_reservations.append(gid)
        return real_release_res(conn, gid, **kw)

    monkeypatch.setattr(api, "release_vault_agent_scopes", _spy_release_scopes)
    monkeypatch.setattr(vault_service, "release_one_shot_reservation", _spy_release_res)
    monkeypatch.setattr(api, "avault_supports_totp", lambda: True)

    wrapped = api.AvaultError("upstream returned: grant does not cover secret")

    # 1. fetch
    monkeypatch.setattr(api, "avault_agent_deliver_fetch", Mock(side_effect=wrapped))
    req = ControlRequest(
        operation="vault.fetch",
        arguments={
            "auth": "UNC_FETCH",
            "url": "https://api.example.com/v1/deploy",
            "method": "POST",
            "header": None,
            "body_b64": None,
            "input_error": None,
            "session_id": "ses_bound_test",
            "caller_pid": 12345,
            "approval_wait": None,
            "no_approval_wait": False,
            "grant_id": g_fetch["id"],
        },
        caller_env={},
        cwd=".",
        deadline=time.monotonic() + 30.0,
    )
    res_fetch = vault_requests._fetch(vault_requests._arguments(req), vault_engine)
    assert res_fetch["execution"] == "execution_unknown"
    assert res_fetch["payload"]["code"] == "request_failed"
    assert res_fetch.get("approval") is None
    assert g_fetch["id"] in released_agent_grant_ids
    assert g_fetch["id"] not in released_reservations
    assert _grant_status(vault_engine, g_fetch["id"]) == "expired"
    assert _pending_request_ids(vault_engine) == []

    # 2. inject
    monkeypatch.setattr(api, "avault_agent_deliver_inject", Mock(side_effect=wrapped))
    out_file = tmp_path / "unc.env"
    assert cli.cmd_vault_inject(_ns(env=["UNC_INJ"], out=str(out_file), grant_id=g_inject["id"])) == 1
    assert json.loads(capfd.readouterr().err)["code"] == "avault_failed"
    assert g_inject["id"] in released_agent_grant_ids
    assert g_inject["id"] not in released_reservations
    assert _grant_status(vault_engine, g_inject["id"]) == "expired"
    assert _pending_request_ids(vault_engine) == []

    # 3. run
    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock(side_effect=wrapped))
    assert cli.cmd_vault_run(_ns(env=["UNC_RUN"], command=["echo", "hi"], grant_id=g_run["id"])) == 1
    assert json.loads(capfd.readouterr().err)["code"] == "avault_failed"
    assert g_run["id"] in released_agent_grant_ids
    assert g_run["id"] not in released_reservations
    assert _grant_status(vault_engine, g_run["id"]) == "expired"
    assert _pending_request_ids(vault_engine) == []

    # 4. totp
    monkeypatch.setattr(api, "avault_agent_totp", Mock(side_effect=wrapped))
    assert cli.cmd_vault_totp(_ns(ref="UNC_TOTP", grant_id=g_totp["id"])) == 1
    assert json.loads(capfd.readouterr().err)["code"] == "avault_error"
    assert g_totp["id"] in released_agent_grant_ids
    assert g_totp["id"] not in released_reservations
    assert _grant_status(vault_engine, g_totp["id"]) == "expired"
    assert _pending_request_ids(vault_engine) == []
