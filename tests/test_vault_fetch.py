"""CLI tests for ``vibe vault fetch`` around avault delivery.

Avibe validates policy and passes an envelope/request to avault. It never receives the
secret value.
"""

from __future__ import annotations

import argparse
import json
import shutil
import socket
import threading
import time
from pathlib import Path

import pytest

from storage import vault_service
from storage.vault_crypto import Sealed
from vibe import cli

pytestmark = pytest.mark.usefixtures("in_process_cli_control")


def test_fetch_keeps_stale_login_recovery_hint_after_uncertain_handoff(monkeypatch, capfd):
    from vibe import api

    _create_standard_secret("STALE_KEY", allow_host=["api.example.com"])

    def fail(*args):
        raise api.AvaultStaleLoginSessionError("synthetic stale login")

    monkeypatch.setattr(api, "avault_deliver_fetch", fail)
    assert cli.cmd_vault_fetch(_ns(auth="STALE_KEY", url="https://api.example.com")) == 1
    error = json.loads(capfd.readouterr().err)
    assert error["code"] == "stale_login_session"
    assert error["execution"] == "execution_unknown"
    assert "restart" in error["hint"].lower()
    assert "desktop" in error["hint"].lower()


def _ns(**kw):
    base = dict(
        name=None,
        stdin=False,
        from_file=None,
        group=None,
        tag=None,
        description=None,
        allow_host=None,
        auth_header=None,
        auth_query=None,
        auth=None,
        url=None,
        method="GET",
        header=None,
        data=None,
        data_file=None,
        output=None,
        approval_wait=0,
        no_approval_wait=False,
        json=False,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def _sealed(suffix: str = "1") -> Sealed:
    return Sealed(ciphertext=f"ct-{suffix}", nonce=f"n-{suffix}", wrap_meta=f"wm-{suffix}")


def _create_standard_secret(
    name: str,
    *,
    allow_host: list[str] | None = None,
    auth_header: str | None = None,
    auth_query: str | None = None,
    sealed: Sealed | None = None,
    default_field: str | None = None,
    fields: list[dict] | None = None,
) -> None:
    policy: dict = {}
    if allow_host:
        policy["allowed_hosts"] = allow_host
    if auth_header:
        policy["auth"] = {"type": "header", "name": auth_header}
    elif auth_query:
        policy["auth"] = {"type": "query", "name": auth_query}
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name=name,
            sealed=sealed or _sealed(name.lower()),
            policy=policy or None,
            default_field=default_field,
            fields=fields,
        )


def _grant_from_request(conn, request: dict, *, session_id: str | None = None) -> dict:
    option = request["card"]["grant_options"][0]
    return vault_service.create_grant(
        conn,
        member_names=option["member_snapshot"],
        source_selector=option["source_selector"],
        purpose=option["purpose"],
        session_id=session_id,
        request_id=request["id"],
    )


def _set_protected_grant(name: str, *, allow_host: list[str], session_id: str | None = None) -> dict:
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name=name,
            protection="protected",
            sealed=_sealed(name.lower()),
            policy={"allowed_hosts": allow_host},
        )
        req = vault_service.create_access_request(
            conn,
            name,
            purpose="fetch",
            requester={"source": "cli", "session_id": session_id} if session_id else {"source": "cli"},
            delivery={"session_id": session_id, "mode": "fetch"} if session_id else {"mode": "fetch"},
        )
        return _grant_from_request(conn, req, session_id=session_id)


APPROVAL_POLL_TIMEOUT = 30.0


def _approve_next_pending_access_request(*, session_id: str | None = None) -> dict:
    # Generous: the loop returns as soon as the request appears, so the only
    # thing this bounds is how long a genuinely broken run hangs. A tight
    # budget raced the CLI's own approval wait and flaked on loaded runners.
    deadline = time.monotonic() + APPROVAL_POLL_TIMEOUT
    while time.monotonic() < deadline:
        with cli._open_vault_engine().begin() as conn:
            requests = []
            for request in vault_service.list_requests(conn, status="pending"):
                card = request.get("card") or {}
                if request.get("request_type") == "access" and card.get("grant_options"):
                    requests.append(request)
            if requests:
                request = requests[0]
                grant = _grant_from_request(conn, request, session_id=session_id)
                return {"request": request, "grant": grant}
        time.sleep(0.01)
    raise AssertionError("pending access request was not created")


def _set_always_ask_grant(name: str, *, allow_host: list[str]) -> dict:
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name=name,
            sealed=_sealed(name.lower()),
            policy={"always_ask": True, "allowed_hosts": allow_host},
        )
        req = vault_service.create_access_request(
            conn,
            name,
            purpose="fetch",
            requester={"source": "cli"},
            delivery={"mode": "fetch"},
        )
        return _grant_from_request(conn, req)


def test_fetch_passes_bearer_request_to_avault_and_writes_stdout(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("GH_PAT", allow_host=["api.github.com"])
    fetch = Mock(return_value={"status": 200, "headers": {"content-type": "application/json"}, "body": '{"ok":true}'})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    code = cli.cmd_vault_fetch(_ns(auth="GH_PAT", url="https://api.github.com/repos/o/r"))
    captured = capfd.readouterr()

    assert code == 0
    assert captured.out == '{"ok":true}'
    assert "ghp-never-returned" not in captured.out
    assert "ghp-never-returned" not in captured.err
    fetch.assert_called_once()
    name, sealed, request = fetch.call_args.args
    assert name == "GH_PAT"
    assert sealed == _sealed("gh_pat")
    assert request["allowed_hosts"] == ["api.github.com"]
    assert request["inject"] == {"type": "bearer"}
    assert request["method"] == "GET"
    assert request["url"] == "https://api.github.com/repos/o/r"
    with cli._open_vault_engine().connect() as conn:
        assert vault_service.get_secret_meta(conn, "GH_PAT")["use_count"] == 1


@pytest.mark.parametrize(
    ("auth", "expected_name", "expected_sealed", "expected_field"),
    [
        ("GH_LOGIN.password", "GH_LOGIN", _sealed("password"), "password"),
        ("GH_LOGIN.username", "GH_LOGIN.username", _sealed("username"), "username"),
    ],
)
def test_fetch_canonicalizes_record_name_and_uses_secret_policy(
    capfd,
    monkeypatch,
    auth,
    expected_name,
    expected_sealed,
    expected_field,
):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret(
        "GH_LOGIN",
        allow_host=["api.github.com"],
        sealed=_sealed("password"),
        default_field="password",
        fields=[{"name": "username", "sealed": _sealed("username")}],
    )
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    assert cli.cmd_vault_fetch(_ns(auth=auth, url="https://api.github.com/user")) == 0
    capfd.readouterr()

    name, sealed, request = fetch.call_args.args
    assert name == expected_name
    assert sealed == expected_sealed
    assert request["allowed_hosts"] == ["api.github.com"]
    with cli._open_vault_engine().connect() as conn:
        assert vault_service.get_secret_meta(conn, "GH_LOGIN")["use_count"] == 1
        audit_rows = vault_service.list_audit(conn, secret_name="GH_LOGIN")
    proxied = [row for row in audit_rows if row["event"] == "proxied"]
    assert json.loads(proxied[-1]["delivery"])["field"] == expected_field


def test_fetch_rejects_keypair_before_avault_delivery(capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="ETH_KEY",
            sealed=_sealed("eth"),
            kind="keypair",
            signer_kind="local",
        )
    fetch = Mock()
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    code = cli.cmd_vault_fetch(_ns(auth="ETH_KEY", url="https://api.example.com/v1/thing"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "keypair_not_value_deliverable"
    fetch.assert_not_called()


def test_fetch_uses_agent_delivery_for_protected_grant(capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    grant = _set_protected_grant("GH_PAT", allow_host=["api.github.com"])
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": '{"ok":true}'})
    monkeypatch.setattr(api, "avault_agent_deliver_fetch", fetch)
    monkeypatch.setattr(api, "avault_deliver_fetch", Mock())

    code = cli.cmd_vault_fetch(_ns(auth="GH_PAT", url="https://api.github.com/repos/o/r"))
    captured = capfd.readouterr()

    assert code == 0
    assert captured.out == '{"ok":true}'
    fetch.assert_called_once()
    assert fetch.call_args.kwargs["grant_id"] == grant["id"]
    assert fetch.call_args.kwargs["sealed"] == _sealed("gh_pat")
    assert "value" not in repr(fetch.call_args.kwargs)


def test_fetch_persists_protected_approval_request_without_grant(capfd):
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="GH_PAT",
            protection="protected",
            sealed=_sealed("gh_pat"),
            policy={"allowed_hosts": ["api.github.com"]},
        )

    code = cli.cmd_vault_fetch(_ns(auth="GH_PAT", url="https://api.github.com/repos/o/r"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    with cli._open_vault_engine().connect() as conn:
        requests = vault_service.list_requests(conn, status="pending")
    assert len(requests) == 1
    assert requests[0]["secret_name"] == "GH_PAT"
    assert requests[0]["delivery"]["mode"] == "fetch"
    assert requests[0]["delivery"]["host"] == "api.github.com"


def test_fetch_waits_for_protected_approval_then_delivers(capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="GH_PAT",
            protection="protected",
            sealed=_sealed("gh_pat"),
            policy={"allowed_hosts": ["api.github.com"]},
        )
    approved: dict = {}

    def approve_request():
        approved.update(_approve_next_pending_access_request(session_id="ses_cli"))

    approver = threading.Thread(target=approve_request)
    approver.start()
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": '{"ok":true}'})
    monkeypatch.setattr(api, "avault_agent_deliver_fetch", fetch)
    monkeypatch.setattr(api, "avault_deliver_fetch", Mock())

    code = cli.cmd_vault_fetch(
        _ns(auth="GH_PAT", url="https://api.github.com/repos/o/r", session_id="ses_cli", approval_wait=APPROVAL_POLL_TIMEOUT)
    )
    approver.join(timeout=APPROVAL_POLL_TIMEOUT)
    captured = capfd.readouterr()

    assert code == 0
    assert captured.out == '{"ok":true}'
    assert "Waiting for Vault approval in the browser for vault fetch" in captured.err
    assert not approver.is_alive()
    fetch.assert_called_once()
    assert fetch.call_args.kwargs["grant_id"] == approved["grant"]["id"]


def test_fetch_revalidates_policy_after_approval_wait(capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="GH_PAT",
            protection="protected",
            sealed=_sealed("gh_pat"),
            policy={"allowed_hosts": ["api.github.com"]},
        )

    def approve_and_change_policy(args, approval):
        request_id = approval["request_id"]
        with cli._open_vault_engine().begin() as conn:
            request = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_AGENT)
            _grant_from_request(conn, request, session_id="ses_cli")
            conn.execute(
                vault_service.vault_secrets.update()
                .where(vault_service.vault_secrets.c.name == "GH_PAT")
                .values(policy=json.dumps({"allowed_hosts": ["api.example.com"]}))
            )
        from core.control_requests import result
        return result({"ok": True, "kind": "vault_fetch_approved"}, execution="not_executed")

    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    monkeypatch.setattr(cli, "_wait_for_vault_fetch_approval", approve_and_change_policy)
    monkeypatch.setattr(api, "avault_agent_deliver_fetch", fetch)
    monkeypatch.setattr(api, "avault_deliver_fetch", Mock())

    code = cli.cmd_vault_fetch(
        _ns(auth="GH_PAT", url="https://api.github.com/repos/o/r", session_id="ses_cli", approval_wait=2)
    )
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "host_not_allowed"
    fetch.assert_not_called()


def test_fetch_revalidates_output_after_approval_wait(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    out = tmp_path / "response.json"
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="GH_PAT",
            protection="protected",
            sealed=_sealed("gh_pat"),
            policy={"allowed_hosts": ["api.github.com"]},
        )

    def approve_and_block_output(args, approval):
        request_id = approval["request_id"]
        with cli._open_vault_engine().begin() as conn:
            request = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_AGENT)
            _grant_from_request(conn, request, session_id="ses_cli")
        out.mkdir()
        from core.control_requests import result
        return result({"ok": True, "kind": "vault_fetch_approved"}, execution="not_executed")

    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    monkeypatch.setattr(cli, "_wait_for_vault_fetch_approval", approve_and_block_output)
    monkeypatch.setattr(api, "avault_agent_deliver_fetch", fetch)
    monkeypatch.setattr(api, "avault_deliver_fetch", Mock())

    code = cli.cmd_vault_fetch(
        _ns(
            auth="GH_PAT",
            url="https://api.github.com/repos/o/r",
            session_id="ses_cli",
            approval_wait=2,
            output=str(out),
        )
    )
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "output_unwritable"
    fetch.assert_not_called()


def test_fetch_header_auth_request_shape(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("SVC_KEY", allow_host=["api.example.com"], auth_header="X-Api-Key")
    fetch = Mock(return_value={"status": 204, "headers": {}, "body": ""})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    assert cli.cmd_vault_fetch(_ns(auth="SVC_KEY", url="https://api.example.com/v1/thing")) == 0
    request = fetch.call_args.args[2]
    assert request["inject"] == {"type": "header", "name": "X-Api-Key"}


def test_fetch_query_auth_request_shape(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("QUERY_KEY", allow_host=["api.example.com"], auth_query="api_key")
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    assert cli.cmd_vault_fetch(_ns(auth="QUERY_KEY", url="https://api.example.com/v1/thing")) == 0
    request = fetch.call_args.args[2]
    assert request["inject"] == {"type": "query", "name": "api_key"}


def test_fetch_post_body_and_headers_pass_to_avault(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("POST_KEY", allow_host=["api.example.com"])
    fetch = Mock(return_value={"status": 201, "headers": {}, "body": "created"})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    assert cli.cmd_vault_fetch(
        _ns(
            auth="POST_KEY",
            url="https://api.example.com/create",
            method="POST",
            header=["X-Trace: 123"],
            data='{"x":1}',
        )
    ) == 0
    request = fetch.call_args.args[2]
    assert request["method"] == "POST"
    assert request["headers"] == {"X-Trace": "123"}
    assert request["body"] == '{"x":1}'


def test_fetch_writes_mocked_response_to_output_file(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("OUT_KEY", allow_host=["api.example.com"])
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "file body"})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)
    out = tmp_path / "resp.txt"

    assert cli.cmd_vault_fetch(_ns(auth="OUT_KEY", url="https://api.example.com/x", output=str(out))) == 0
    assert capfd.readouterr().out == ""
    assert out.read_text() == "file body"


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("https://evil.example.com/x", "host_not_allowed"),
        ("http://api.example.com/x", "insecure_transport"),
    ],
)
def test_fetch_preflights_reject_before_avault(tmp_path, capfd, monkeypatch, url, code):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("BOUND_KEY", allow_host=["api.example.com"])
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    result = cli.cmd_vault_fetch(_ns(auth="BOUND_KEY", url=url))
    captured = capfd.readouterr()

    assert result == 1
    assert json.loads(captured.err)["code"] == code
    fetch.assert_not_called()


def test_fetch_refuses_unbound_secret_before_avault(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("UNBOUND_KEY")
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    code = cli.cmd_vault_fetch(_ns(auth="UNBOUND_KEY", url="https://api.example.com/x"))
    captured = capfd.readouterr()
    assert code == 1
    assert json.loads(captured.err)["code"] == "proxy_unbound"
    fetch.assert_not_called()


def test_fetch_rejects_trace_method_before_avault(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("GH_PAT", allow_host=["api.example.com"])
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    code = cli.cmd_vault_fetch(_ns(auth="GH_PAT", url="https://api.example.com/x", method="TRACE"))
    captured = capfd.readouterr()
    assert code == 1
    assert json.loads(captured.err)["code"] == "method_not_allowed"
    fetch.assert_not_called()


def test_fetch_rejects_host_header_override_before_avault(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("GH_PAT", allow_host=["api.example.com"])
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    code = cli.cmd_vault_fetch(_ns(auth="GH_PAT", url="https://api.example.com/x", header=["Host: evil.example.com"]))
    captured = capfd.readouterr()
    assert code == 1
    assert json.loads(captured.err)["code"] == "forbidden_header"
    fetch.assert_not_called()


def test_fetch_rejects_stored_host_auth_policy_before_avault(capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("HOST_AUTH_KEY", allow_host=["api.example.com"], auth_header="Host")
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    code = cli.cmd_vault_fetch(_ns(auth="HOST_AUTH_KEY", url="https://api.example.com/x"))
    captured = capfd.readouterr()
    assert code == 1
    assert json.loads(captured.err)["code"] == "forbidden_header"
    fetch.assert_not_called()


def test_fetch_output_unwritable_is_preflighted_before_avault(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("GH_PAT", allow_host=["api.example.com"])
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    bad_out = tmp_path / "no_such_dir" / "resp.json"
    code = cli.cmd_vault_fetch(_ns(auth="GH_PAT", url="https://api.example.com/x", method="POST", output=str(bad_out)))
    captured = capfd.readouterr()
    assert code == 1
    assert json.loads(captured.err)["code"] == "output_unwritable"
    fetch.assert_not_called()


def test_fetch_returns_response_even_if_audit_fails(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("GH_PAT", allow_host=["api.example.com"])
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    def _boom(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(vault_service, "record_proxy_use", _boom)
    code = cli.cmd_vault_fetch(_ns(auth="GH_PAT", url="https://api.example.com/x"))
    captured = capfd.readouterr()
    assert code == 0
    assert captured.out == "ok"
    fetch.assert_called_once()


def test_fetch_returns_response_even_if_one_shot_cleanup_fails(capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _set_always_ask_grant("ASK_KEY", allow_host=["api.example.com"])
    fetch = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    cleanup = Mock(side_effect=RuntimeError("db locked"))
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)
    monkeypatch.setattr(api, "consume_one_shot_grants", cleanup)

    code = cli.cmd_vault_fetch(_ns(auth="ASK_KEY", url="https://api.example.com/x", method="POST"))
    captured = capfd.readouterr()

    assert code == 0
    assert captured.out == "ok"
    fetch.assert_called_once()
    cleanup.assert_called_once()


def test_fetch_consumes_one_shot_grant_when_avault_errors_after_possible_egress(capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    grant = _set_always_ask_grant("ASK_KEY", allow_host=["api.example.com"])
    fetch = Mock(side_effect=api.AvaultError("timed out after sending request"))
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    code = cli.cmd_vault_fetch(_ns(auth="ASK_KEY", url="https://api.example.com/x", method="POST"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "request_failed"
    fetch.assert_called_once()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(
            vault_service.vault_grants.select().where(vault_service.vault_grants.c.id == grant["id"])
        ).mappings().one()["status"]
    assert status == "expired"


def test_fetch_releases_one_shot_grant_when_avault_fails_before_handoff(capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    grant = _set_always_ask_grant("ASK_KEY", allow_host=["api.example.com"])
    fetch = Mock(side_effect=api.AvaultPreHandoffError("avault is required for vault fetch"))
    monkeypatch.setattr(api, "avault_deliver_fetch", fetch)

    code = cli.cmd_vault_fetch(_ns(auth="ASK_KEY", url="https://api.example.com/x", method="POST"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "request_failed"
    fetch.assert_called_once()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(
            vault_service.vault_grants.select().where(vault_service.vault_grants.c.id == grant["id"])
        ).mappings().one()["status"]
    assert status == "active"


def test_host_allowed_is_case_insensitive():
    assert cli._host_allowed("api.github.com", ["API.GITHUB.COM"]) is True
    assert cli._host_allowed("api.github.com", [".GitHub.com"]) is True
    assert cli._host_allowed("API.GITHUB.COM", ["api.github.com"]) is True


class _StatefulResidentAgentServer:
    """Minimal real Unix-socket avault agent enforcing cached grant presence."""

    def __init__(self, socket_path: Path, *, generation: str) -> None:
        self.socket_path = socket_path
        self.generation = generation
        self.public_key = f"pk-{generation}"
        self.fingerprint = f"fp-{generation}"
        self.grants: set[str] = set()
        self.deliveries: list[dict] = []
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._listener: socket.socket | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> "_StatefulResidentAgentServer":
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(self.socket_path))
        self._listener.listen(16)
        self._listener.settimeout(0.05)
        self._thread.start()
        assert self._ready.wait(2.0)
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
        self._thread.join(2.0)

    def _serve(self) -> None:
        self._ready.set()
        assert self._listener is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                header = conn.recv(4)
                if len(header) < 4:
                    continue
                length = int.from_bytes(header, "big")
                data = b""
                while len(data) < length:
                    chunk = conn.recv(length - len(data))
                    if not chunk:
                        break
                    data += chunk
                frame = json.loads(data.decode("utf-8"))
                response = self._handle(frame)
                body = json.dumps(response).encode("utf-8")
                conn.sendall(len(body).to_bytes(4, "big") + body)

    def _handle(self, frame: dict) -> dict:
        kind = frame.get("type")
        if kind == "pubkey":
            return {"ok": True, "result": {"public_key": self.public_key, "fingerprint": self.fingerprint}}
        if kind == "grant":
            self.grants.add(str(frame["grant_id"]))
            return {"ok": True, "result": {"granted": len(frame.get("deks") or []), "ttl_secs": frame["ttl_secs"]}}
        if kind == "release":
            self.grants.discard(str(frame["grant_id"]))
            return {"ok": True, "result": {"released": True}}
        if kind == "deliver.fetch":
            grant_id = str(frame.get("grant_id") or "")
            if grant_id not in self.grants:
                return {"ok": False, "error": "grant is missing or expired"}
            self.deliveries.append({"generation": self.generation, "grant_id": grant_id, "request": frame["request"]})
            return {"ok": True, "result": {"status": 200, "headers": {}, "body": json.dumps({"gen": self.generation})}}
        return {"ok": False, "error": f"unsupported frame {kind!r}"}


def _wire_fake_resident_agent_manager(
    tmp_path: Path,
    monkeypatch,
    *,
    binary: Path,
    store_args: list[str],
    servers: list[_StatefulResidentAgentServer],
):
    import hashlib
    import os
    import tempfile

    from core.avault_verification import VerifiedAvaultLaunch, clear_agent_launch_receipt
    from vibe import api
    from vibe.avault_agent import AvaultAgentManager

    home = tmp_path / "avibe-home-fetch"
    home.mkdir(parents=True, exist_ok=True)
    socket_path = Path(tempfile.mkdtemp(prefix="avault-fetch-", dir="/tmp")) / "avault.sock"

    def _current_launch() -> VerifiedAvaultLaunch:
        data = binary.read_bytes()
        return VerifiedAvaultLaunch(
            exec_path=str(binary),
            exec_dir=str(binary.parent),
            source_path=str(binary),
            resolved_source_path=str(binary),
            version="0.1.16",
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data),
            target="macos-arm64",
        )

    manager = AvaultAgentManager(
        socket_path=socket_path,
        home_dir=lambda: home,
        launch_preparer=_current_launch,
        current_digest_resolver=lambda: hashlib.sha256(binary.read_bytes()).hexdigest() if binary.exists() else None,
        version_lookup=lambda _t, _d: "0.1.16",
        staged_verifier=lambda p, d, _t: Path(p).exists() and hashlib.sha256(Path(p).read_bytes()).hexdigest() == d,
        store_args=lambda: list(store_args),
    )

    class _ServerProc:
        def __init__(self, server: _StatefulResidentAgentServer) -> None:
            self.server = server
            self._alive = True
            self.pid = os.getpid()

        def poll(self):
            return None if self._alive else 0

    def _spawn_locked() -> None:
        clear_agent_launch_receipt(home_dir=home, socket_path=socket_path)
        manager.binary_identity_path.unlink(missing_ok=True)
        manager._spawned_launch = manager._prepare_launch()
        manager._spawned_store_args = manager._store_args()
        manager._spawned_fingerprint = None
        gen = f"{binary.read_text(encoding='utf-8')}-{len(servers)}"
        server = _StatefulResidentAgentServer(socket_path, generation=gen).start()
        servers.append(server)
        manager._process = _ServerProc(server)

    def _terminate_locked() -> None:
        proc = manager._process
        manager._process = None
        if proc is not None and hasattr(proc, "server"):
            proc._alive = False
            proc.server.stop()

    monkeypatch.setattr(manager, "_spawn_locked", _spawn_locked)
    monkeypatch.setattr(manager, "_terminate_process_locked", _terminate_locked)
    monkeypatch.setattr(api, "_avault_agent_manager", lambda: manager)
    monkeypatch.setattr(api, "_require_avault_p2_surface", lambda _feature: None)
    monkeypatch.setattr(api, "_require_avault_grant_delivery_surface", lambda _feature: None)
    monkeypatch.setattr(api, "_require_avault_fetch_surface", lambda _feature, floor=None: None)
    return manager


def _approve_pending_fetch_through_resident_agent(
    *, session_id: str, seen_request_ids: set[str], secret_name: str = "PROTECTED_WRITE_TOKEN"
) -> dict:
    from vibe import api

    deadline = time.monotonic() + APPROVAL_POLL_TIMEOUT
    while time.monotonic() < deadline:
        with cli._open_vault_engine().connect() as conn:
            pending = [
                req
                for req in vault_service.list_requests(conn, status="pending")
                if req.get("request_type") == "access"
                and (req.get("card") or {}).get("grant_options")
                and req["id"] not in seen_request_ids
            ]
        if pending:
            req = pending[0]
            seen_request_ids.add(req["id"])
            pubkey = api.avault_agent_pubkey()
            option = req["card"]["grant_options"][0]
            with cli._open_vault_engine().begin() as conn:
                # Mirror production create_vault_grant: create pending-cache grant first,
                # relay DEKs into the verified resident agent, then publish readiness.
                grant = vault_service.create_grant(
                    conn,
                    member_names=option["member_snapshot"],
                    source_selector=option["source_selector"],
                    purpose=option["purpose"],
                    session_id=session_id,
                    request_id=req["id"],
                    cache_ready=False,
                )
            api.avault_agent_grant(
                grant_id=grant["id"],
                purpose="fetch",
                ttl_secs=300,
                deks=[
                    {
                        "name": secret_name,
                        "dek_blindbox": {"scheme": "hpke-x25519-hkdfsha256-aes256gcm-v1", "enc": "e", "ct": "c"},
                        "approval": {"nonce": "bm9uY2UtMTIzNDU2", "expires_at_unix": 4102444800},
                    }
                ],
                expected_pubkey=pubkey,
            )
            with cli._open_vault_engine().begin() as conn:
                vault_service.mark_grant_agent_ready(conn, grant["id"])
            return {"request": req, "grant": grant, "pubkey": pubkey}
        time.sleep(0.01)
    raise AssertionError("pending protected fetch access request was not created")


def test_stale_resident_agent_after_upgrade_rotates_before_approval_and_delivers_fetch_once(
    tmp_path, capfd, monkeypatch
):
    """Exact 11:18 reproduction: stale pre-rc11 resident agent on socket -> approve once -> POST delivered."""
    binary = tmp_path / "avault"
    binary.write_text("avault-0.1.15", encoding="utf-8")
    servers: list[_StatefulResidentAgentServer] = []
    manager = _wire_fake_resident_agent_manager(tmp_path, monkeypatch, binary=binary, store_args=[], servers=servers)

    # Seed a stale pre-rc11 resident agent (legacy binary.json lacking an OS-runtime receipt)
    # still listening on avault.sock, matching the pre-rc11 -> rc11 upgrade state on macOS.
    stale_server = _StatefulResidentAgentServer(manager.socket_path, generation="stale-pre-rc11").start()
    servers.append(stale_server)
    manager.binary_identity_path.write_text(json.dumps({"binary": str(binary)}), encoding="utf-8")
    assert manager.serves_current_binary() is False

    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="PROTECTED_WRITE_TOKEN",
            protection="protected",
            sealed=_sealed("protected_write"),
            policy={"allowed_hosts": ["api.example.com"]},
        )

    approved: dict = {}
    seen_ids: set[str] = set()

    def approve_once():
        approved.update(_approve_pending_fetch_through_resident_agent(session_id="ses_ops", seen_request_ids=seen_ids))

    approver = threading.Thread(target=approve_once)
    approver.start()
    try:
        code = cli.cmd_vault_fetch(
            _ns(
                auth="PROTECTED_WRITE_TOKEN",
                url="https://api.example.com/v1/projects/x/keys",
                method="POST",
                session_id="ses_ops",
                approval_wait=APPROVAL_POLL_TIMEOUT,
            )
        )
        approver.join(timeout=APPROVAL_POLL_TIMEOUT)
    finally:
        for srv in servers:
            srv.stop()
        shutil.rmtree(manager.socket_path.parent, ignore_errors=True)

    captured = capfd.readouterr()
    assert code == 0, captured.err
    assert not approver.is_alive()
    assert json.loads(captured.out)["gen"].startswith("avault-0.1.15-")
    assert approved["pubkey"]["fingerprint"] != stale_server.fingerprint
    assert stale_server.grants == set()
    assert stale_server.deliveries == []
    fresh_server = servers[-1]
    assert len(fresh_server.deliveries) == 1
    with cli._open_vault_engine().connect() as conn:
        all_requests = vault_service.list_requests(conn, status=None)
    assert len(all_requests) == 1, "should succeed on the first approval with zero replacement cards"
    assert all_requests[0]["status"] == "approved"


def test_binary_upgrade_between_two_fetches_rotates_and_waits_for_replacement_approval(
    tmp_path, capfd, monkeypatch
):
    """Binary upgrade (0.1.15 -> 0.1.16) between two fetches: old grant resets pre-handoff,
    replacement card opens, caller waits for it and delivers once inside the new 0.1.16 grant."""
    binary = tmp_path / "avault"
    binary.write_text("avault-0.1.15", encoding="utf-8")
    servers: list[_StatefulResidentAgentServer] = []
    manager = _wire_fake_resident_agent_manager(tmp_path, monkeypatch, binary=binary, store_args=[], servers=servers)

    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="PROTECTED_WRITE_TOKEN",
            protection="protected",
            sealed=_sealed("protected_write"),
            policy={"allowed_hosts": ["api.example.com"]},
        )

    seen_ids: set[str] = set()
    approvals: list[dict] = []

    try:
        # Fetch #1 on avault 0.1.15: approve once, succeeds on 0.1.15 agent.
        t1 = threading.Thread(
            target=lambda: approvals.append(
                _approve_pending_fetch_through_resident_agent(session_id="ses_ops", seen_request_ids=seen_ids)
            )
        )
        t1.start()
        code1 = cli.cmd_vault_fetch(
            _ns(
                auth="PROTECTED_WRITE_TOKEN",
                url="https://api.example.com/v1/projects/x/keys",
                method="POST",
                session_id="ses_ops",
                approval_wait=APPROVAL_POLL_TIMEOUT,
            )
        )
        t1.join(timeout=APPROVAL_POLL_TIMEOUT)
        out1 = capfd.readouterr()
        assert code1 == 0, out1.err
        assert json.loads(out1.out)["gen"].startswith("avault-0.1.15-")
        assert manager.serves_current_binary() is True

        # Upgrade binary on disk 0.1.15 -> 0.1.16 while 0.1.15 agent and DB grant are still alive.
        binary.write_text("avault-0.1.16-upgraded", encoding="utf-8")
        assert manager.serves_current_binary() is False

        # Fetch #2: delivery detects mismatch pre-handoff, opens replacement card, caller waits & retries once.
        t2 = threading.Thread(
            target=lambda: approvals.append(
                _approve_pending_fetch_through_resident_agent(session_id="ses_ops", seen_request_ids=seen_ids)
            )
        )
        t2.start()
        code2 = cli.cmd_vault_fetch(
            _ns(
                auth="PROTECTED_WRITE_TOKEN",
                url="https://api.example.com/v1/projects/x/keys",
                method="POST",
                session_id="ses_ops",
                approval_wait=APPROVAL_POLL_TIMEOUT,
            )
        )
        t2.join(timeout=APPROVAL_POLL_TIMEOUT)
        out2 = capfd.readouterr()
    finally:
        for srv in servers:
            srv.stop()
        shutil.rmtree(manager.socket_path.parent, ignore_errors=True)

    assert code2 == 0, out2.err
    assert not t2.is_alive()
    assert json.loads(out2.out)["gen"].startswith("avault-0.1.16-upgraded-")
    assert len(approvals) == 2
    assert approvals[0]["request"]["id"] != approvals[1]["request"]["id"]
    assert approvals[0]["pubkey"]["fingerprint"] != approvals[1]["pubkey"]["fingerprint"]
    assert len(servers[0].deliveries) == 1
    assert len(servers[1].deliveries) == 1


def test_fetch_waits_for_replacement_card_after_midflight_pre_handoff_reset_and_caps_at_one(capfd, monkeypatch):
    """If the resident agent drops a grant between approval #1 and delivery #1 (pre-handoff),
    cmd_vault_fetch waits for the replacement card and retries once; a second missing-grant does not loop."""
    from vibe import api

    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="GH_PAT",
            protection="protected",
            sealed=_sealed("gh_pat"),
            policy={"allowed_hosts": ["api.github.com"]},
        )

    seen_ids: set[str] = set()
    approved_grants: list[str] = []

    def approve_two():
        for _ in range(2):
            deadline = time.monotonic() + APPROVAL_POLL_TIMEOUT
            while time.monotonic() < deadline:
                with cli._open_vault_engine().begin() as conn:
                    pending = [
                        req
                        for req in vault_service.list_requests(conn, status="pending")
                        if req.get("request_type") == "access"
                        and (req.get("card") or {}).get("grant_options")
                        and req["id"] not in seen_ids
                    ]
                    if pending:
                        req = pending[0]
                        seen_ids.add(req["id"])
                        grant = _grant_from_request(conn, req, session_id="ses_mid")
                        approved_grants.append(grant["id"])
                        break
                time.sleep(0.01)

    attempts = {"count": 0}

    def deliver_fetch(**kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise api.AvaultPreHandoffError("grant is missing or expired")
        return {"status": 200, "headers": {}, "body": '{"recovered":true}'}

    monkeypatch.setattr(api, "avault_agent_deliver_fetch", deliver_fetch)
    approver = threading.Thread(target=approve_two)
    approver.start()
    code = cli.cmd_vault_fetch(
        _ns(auth="GH_PAT", url="https://api.github.com/repos/o/r", session_id="ses_mid", approval_wait=APPROVAL_POLL_TIMEOUT)
    )
    approver.join(timeout=APPROVAL_POLL_TIMEOUT)
    captured = capfd.readouterr()

    assert code == 0, captured.err
    assert captured.out == '{"recovered":true}'
    assert attempts["count"] == 2
    assert len(approved_grants) == 2

    # If execution is uncertain (plain AvaultError, NOT AvaultPreHandoffError), never wait or retry.
    _set_protected_grant("GH_PAT_UNCERTAIN", allow_host=["api.github.com"], session_id="ses_uncertain")
    uncertain_calls = {"count": 0}

    def uncertain_deliver(**kwargs):
        uncertain_calls["count"] += 1
        raise api.AvaultError("grant is missing or expired")

    monkeypatch.setattr(api, "avault_agent_deliver_fetch", uncertain_deliver)
    code_uncertain = cli.cmd_vault_fetch(
        _ns(
            auth="GH_PAT_UNCERTAIN",
            url="https://api.github.com/repos/o/r",
            session_id="ses_uncertain",
            approval_wait=APPROVAL_POLL_TIMEOUT,
        )
    )
    err_uncertain = json.loads(capfd.readouterr().err)
    assert code_uncertain == 1
    assert uncertain_calls["count"] == 1
    assert err_uncertain["execution"] == "execution_unknown"
    assert err_uncertain["details"]["request_id"].startswith("vrq_")

    # Verify the replacement-wait cap: if even the post-replacement delivery fails pre-handoff,
    # cmd_vault_fetch exits with the new request_id instead of looping indefinitely.
    _set_protected_grant("GH_PAT_CAP", allow_host=["api.github.com"], session_id="ses_cap")
    cap_seen: set[str] = set()

    def approve_once_for_cap():
        deadline = time.monotonic() + APPROVAL_POLL_TIMEOUT
        while time.monotonic() < deadline:
            with cli._open_vault_engine().begin() as conn:
                pending = [
                    req
                    for req in vault_service.list_requests(conn, status="pending")
                    if req.get("request_type") == "access"
                    and req.get("secret_name") == "GH_PAT_CAP"
                    and req["id"] not in cap_seen
                ]
                if pending:
                    req = pending[0]
                    cap_seen.add(req["id"])
                    _grant_from_request(conn, req, session_id="ses_cap")
                    return
            time.sleep(0.01)

    cap_calls = {"count": 0}

    def always_missing(**kwargs):
        cap_calls["count"] += 1
        raise api.AvaultPreHandoffError("grant is missing or expired")

    monkeypatch.setattr(api, "avault_agent_deliver_fetch", always_missing)
    cap_approver = threading.Thread(target=approve_once_for_cap)
    cap_approver.start()
    code_cap = cli.cmd_vault_fetch(
        _ns(
            auth="GH_PAT_CAP",
            url="https://api.github.com/repos/o/r",
            session_id="ses_cap",
            approval_wait=APPROVAL_POLL_TIMEOUT,
        )
    )
    cap_approver.join(timeout=APPROVAL_POLL_TIMEOUT)
    cap_stderr = capfd.readouterr().err
    assert "Waiting for Vault approval in the browser for vault fetch" in cap_stderr
    err_cap = json.loads(cap_stderr[cap_stderr.index("{"):])
    assert code_cap == 1
    assert cap_calls["count"] == 2
    assert err_cap["code"] == "approval_required"
    assert err_cap["details"]["request_id"].startswith("vrq_")


def test_fetch_recovers_when_another_request_resets_cache_before_retry_resolves_grant(capfd, monkeypatch):
    """If another request expires this caller's approved grant in DB via grant-expired-agent-cache-reset
    after the first await succeeds and before the retry resolves its grant, the successor card is marked
    as a replacement and cmd_vault_fetch waits once and delivers."""
    from vibe import api

    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="GH_PAT_RACE",
            protection="protected",
            sealed=_sealed("gh_pat_race"),
            policy={"allowed_hosts": ["api.example.com"]},
        )

    seen_ids: set[str] = set()
    real_wait = cli._wait_for_vault_fetch_approval
    wait_count = {"n": 0}

    def wait_and_simulate_other_request_reset(args, approval):
        wait_count["n"] += 1
        res = real_wait(args, approval)
        if wait_count["n"] == 1:
            # Another concurrent request resets the resident agent cache before our retry runs.
            with cli._open_vault_engine().begin() as conn:
                vault_service.expire_active_grants(
                    conn,
                    reason="grant-expired-agent-cache-reset",
                    resident_agent_only=True,
                )
        return res

    def approve_two():
        for _ in range(2):
            deadline = time.monotonic() + APPROVAL_POLL_TIMEOUT
            while time.monotonic() < deadline:
                with cli._open_vault_engine().begin() as conn:
                    pending = [
                        req
                        for req in vault_service.list_requests(conn, status="pending")
                        if req.get("request_type") == "access"
                        and req.get("secret_name") == "GH_PAT_RACE"
                        and req["id"] not in seen_ids
                    ]
                    if pending:
                        req = pending[0]
                        seen_ids.add(req["id"])
                        _grant_from_request(conn, req, session_id="ses_race")
                        break
                time.sleep(0.01)

    delivered: list[str] = []

    def deliver_fetch(**kwargs):
        delivered.append(kwargs["grant_id"])
        return {"status": 200, "headers": {}, "body": '{"race_recovered":true}'}

    monkeypatch.setattr(cli, "_wait_for_vault_fetch_approval", wait_and_simulate_other_request_reset)
    monkeypatch.setattr(api, "avault_agent_deliver_fetch", deliver_fetch)

    approver = threading.Thread(target=approve_two)
    approver.start()
    code = cli.cmd_vault_fetch(
        _ns(
            auth="GH_PAT_RACE",
            url="https://api.example.com/v1/items",
            method="POST",
            session_id="ses_race",
            approval_wait=APPROVAL_POLL_TIMEOUT,
        )
    )
    approver.join(timeout=APPROVAL_POLL_TIMEOUT)
    captured = capfd.readouterr()

    assert code == 0, captured.err
    assert captured.out == '{"race_recovered":true}'
    assert wait_count["n"] == 2
    assert len(delivered) == 1


def test_fetch_omits_prior_approval_request_id_for_older_controller(capfd, monkeypatch):
    """A newer CLI talking to an older controller (which does not advertise
    supports_prior_approval_request_id and rejects unknown keys) omits the key."""
    from core.control_requests import result

    seen_calls: list[tuple[str, dict]] = []
    legacy_allowed_keys = {
        "auth", "url", "method", "header", "body_b64", "input_error", "session_id",
        "caller_pid", "approval_wait", "no_approval_wait", "provision_request_id",
    }

    def fake_control_request(operation: str, arguments: dict, *, timeout: float) -> dict:
        seen_calls.append((operation, dict(arguments)))
        if operation == "vault.fetch" and len(seen_calls) == 1:
            resp = result(
                {"ok": False, "kind": "error", "code": "approval_required", "error": "approve", "details": {"request_id": "vrq_legacy"}},
                execution="not_executed",
            )
            resp["approval"] = {"auth": "LEGACY_KEY", "request_id": "vrq_legacy", "timeout": 30}
            return resp
        if operation == "vault.fetch.await":
            return result({"schema_version": 1, "ok": True, "kind": "vault_fetch_approved"}, execution="not_executed")
        assert set(arguments).issubset(legacy_allowed_keys), f"older controller would reject {set(arguments) - legacy_allowed_keys}"
        return result({"schema_version": 1, "ok": True, "kind": "vault_fetch", "status": 200, "headers": {}, "body": "ok"})

    monkeypatch.setattr(cli, "_vault_control_request", fake_control_request)
    code = cli.cmd_vault_fetch(
        _ns(auth="LEGACY_KEY", url="https://api.example.com/v1/ok", method="POST", session_id="ses_old", approval_wait=30)
    )
    captured = capfd.readouterr()

    assert code == 0, captured.err
    assert captured.out == "ok"
    assert [op for op, _ in seen_calls] == ["vault.fetch", "vault.fetch.await", "vault.fetch"]
    assert "prior_approval_request_id" not in seen_calls[2][1]


def test_fetch_successor_handles_nondefault_field_sibling_grant_and_reset_during_poll(capfd, monkeypatch):
    """Covers three successor-classification edge cases:
    1) non-default qualified protected field (ACCOUNT.token) after cache reset,
    2) sibling request approved by another request's covering grant that resets before retry,
    3) grant reset occurring while vault.fetch.await is still polling before observing readiness."""
    from vibe import api

    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="ACCOUNT",
            protection="protected",
            sealed=_sealed("acct_pw"),
            default_field="password",
            fields=[{"name": "token", "sealed": _sealed("acct_tok")}],
            policy={"allowed_hosts": ["api.example.com"]},
        )

    # --- Case 1 + Case 3: non-default field ACCOUNT.token + reset while await is polling ---
    seen_ids: set[str] = set()
    delivered: list[dict] = []

    def approve_then_reset_during_poll():
        # Round 1: approve ACCOUNT.token as cache_ready=False, then immediately expire via
        # grant-expired-agent-cache-reset BEFORE the waiter ever sees delivery_ready=True!
        deadline = time.monotonic() + APPROVAL_POLL_TIMEOUT
        while time.monotonic() < deadline:
            with cli._open_vault_engine().begin() as conn:
                pending = [
                    req
                    for req in vault_service.list_requests(conn, status="pending")
                    if req.get("request_type") == "access" and req["id"] not in seen_ids
                ]
                if pending:
                    req = pending[0]
                    seen_ids.add(req["id"])
                    option = req["card"]["grant_options"][0]
                    vault_service.create_grant(
                        conn,
                        member_names=option["member_snapshot"],
                        source_selector=option["source_selector"],
                        purpose=option["purpose"],
                        session_id="ses_field",
                        request_id=req["id"],
                        cache_ready=False,
                    )
                    vault_service.expire_active_grants(
                        conn,
                        reason="grant-expired-agent-cache-reset",
                        resident_agent_only=True,
                    )
                    break
            time.sleep(0.01)

        # Round 2: approve the successor card normally and mark ready.
        deadline = time.monotonic() + APPROVAL_POLL_TIMEOUT
        while time.monotonic() < deadline:
            with cli._open_vault_engine().begin() as conn:
                pending = [
                    req
                    for req in vault_service.list_requests(conn, status="pending")
                    if req.get("request_type") == "access" and req["id"] not in seen_ids
                ]
                if pending:
                    req = pending[0]
                    seen_ids.add(req["id"])
                    _grant_from_request(conn, req, session_id="ses_field")
                    return
            time.sleep(0.01)

    monkeypatch.setattr(
        api,
        "avault_agent_deliver_fetch",
        lambda **kw: (delivered.append(kw) or {"status": 200, "headers": {}, "body": '{"field_ok":true}'}),
    )

    t_field = threading.Thread(target=approve_then_reset_during_poll)
    t_field.start()
    code_field = cli.cmd_vault_fetch(
        _ns(
            auth="ACCOUNT.token",
            url="https://api.example.com/v1/field",
            method="POST",
            session_id="ses_field",
            approval_wait=APPROVAL_POLL_TIMEOUT,
        )
    )
    t_field.join(timeout=APPROVAL_POLL_TIMEOUT)
    out_field = capfd.readouterr()

    assert code_field == 0, out_field.err
    assert out_field.out == '{"field_ok":true}'
    assert len(delivered) == 1
    assert delivered[0]["name"] == "ACCOUNT.token"

    # --- Case 2: qualified non-default field (ACCOUNT.token) approved as a SIBLING grant that resets ---
    with cli._open_vault_engine().begin() as conn:
        owner_req = vault_service.create_access_request(
            conn,
            "ACCOUNT",
            source_selector={"env": ["ACCOUNT.token"]},
            purpose="fetch",
            requester={"source": "cli", "session_id": "ses_sib"},
            delivery={"mode": "fetch", "host": "api.example.com", "method": "POST", "session_id": "ses_sib"},
        )

    sib_seen: set[str] = {owner_req["id"]}
    sib_delivered: list[dict] = []

    def approve_via_owner_grant_then_reset():
        # Wait for sibling request created by cmd_vault_fetch for ACCOUNT.token, approve via
        # owner_req's covering grant (vault_grants.request_id == owner_req["id"], NOT sibling_req["id"]),
        # then reset cache so the sibling's grant is traced via request-approved-by-grant audit grant_id!
        deadline = time.monotonic() + APPROVAL_POLL_TIMEOUT
        while time.monotonic() < deadline:
            with cli._open_vault_engine().begin() as conn:
                pending = [
                    req
                    for req in vault_service.list_requests(conn, status="pending")
                    if req.get("request_type") == "access"
                    and req.get("secret_name") == "ACCOUNT"
                    and req["id"] not in sib_seen
                ]
                if pending:
                    sib_seen.add(pending[0]["id"])
                    _grant_from_request(conn, owner_req, session_id="ses_sib")
                    vault_service.expire_active_grants(
                        conn,
                        reason="grant-expired-agent-cache-reset",
                        resident_agent_only=True,
                    )
                    break
            time.sleep(0.01)

        # Approve the sibling's replacement card.
        deadline = time.monotonic() + APPROVAL_POLL_TIMEOUT
        while time.monotonic() < deadline:
            with cli._open_vault_engine().begin() as conn:
                pending = [
                    req
                    for req in vault_service.list_requests(conn, status="pending")
                    if req.get("request_type") == "access"
                    and req.get("secret_name") == "ACCOUNT"
                    and req["id"] not in sib_seen
                ]
                if pending:
                    sib_seen.add(pending[0]["id"])
                    _grant_from_request(conn, pending[0], session_id="ses_sib")
                    return
            time.sleep(0.01)

    monkeypatch.setattr(
        api,
        "avault_agent_deliver_fetch",
        lambda **kw: (sib_delivered.append(kw) or {"status": 200, "headers": {}, "body": '{"sibling_ok":true}'}),
    )

    t_sib = threading.Thread(target=approve_via_owner_grant_then_reset)
    t_sib.start()
    code_sib = cli.cmd_vault_fetch(
        _ns(
            auth="ACCOUNT.token",
            url="https://api.example.com/v1/sib",
            method="POST",
            session_id="ses_sib",
            approval_wait=APPROVAL_POLL_TIMEOUT,
        )
    )
    t_sib.join(timeout=APPROVAL_POLL_TIMEOUT)
    out_sib = capfd.readouterr()

    assert code_sib == 0, out_sib.err
    assert out_sib.out == '{"sibling_ok":true}'
    assert len(sib_delivered) == 1
    assert sib_delivered[0]["name"] == "ACCOUNT.token"

    # --- Negative case: unrelated overlapping one-shot grant resets while caller's own grant is still hydrating ---
    from core.handlers.vault_requests import _request_has_cache_reset_grant

    with cli._open_vault_engine().begin() as conn:
        other_req = vault_service.create_access_request(
            conn,
            "ACCOUNT",
            source_selector={"env": ["ACCOUNT.token"]},
            purpose="fetch",
            requester={"source": "cli", "session_id": "ses_overlap"},
            delivery={"mode": "fetch", "host": "api.example.com", "method": "POST", "session_id": "ses_overlap"},
        )
        other_grant = vault_service.create_grant(
            conn,
            member_names=["ACCOUNT"],
            source_selector={"env": ["ACCOUNT.token"]},
            purpose="fetch",
            session_id="ses_overlap",
            request_id=other_req["id"],
            grant_duration="one-time",
            cache_ready=False,
        )
        vault_service.expire_grant(conn, other_grant["id"], reason="grant-expired-agent-cache-reset")

        live_req = vault_service.create_access_request(
            conn,
            "ACCOUNT",
            source_selector={"env": ["ACCOUNT.token"]},
            purpose="fetch",
            requester={"source": "cli", "session_id": "ses_overlap"},
            delivery={"mode": "fetch", "host": "api.example.com", "method": "POST", "session_id": "ses_overlap"},
        )
        vault_service.create_grant(
            conn,
            member_names=["ACCOUNT"],
            source_selector={"env": ["ACCOUNT.token"]},
            purpose="fetch",
            session_id="ses_overlap",
            request_id=live_req["id"],
            cache_ready=False,
        )
        live_req_row = vault_service.get_request(conn, live_req["id"], audience=vault_service.REQUEST_AUDIENCE_AGENT)
        assert _request_has_cache_reset_grant(conn, live_req_row) is False
