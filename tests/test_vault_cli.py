"""CLI tests for ``vibe vault`` orchestration around the avault client.

These tests mock avault: Avibe stores and routes envelopes, but never decrypts values.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, Mock

import pytest
from sqlalchemy import select

from storage import resource_access_service, vault_service
from storage.models import agent_sessions, vault_audit, vault_grants, vault_requests
from storage.vault_crypto import Sealed
from tests.vault_record_helpers import create_fixture_secret, protected_envelope
from vibe import cli

pytestmark = pytest.mark.usefixtures("in_process_cli_control")


def _ns(**kw):
    base = dict(
        name=None,
        stdin=False,
        from_file=None,
        tag=None,
        skill=None,
        description=None,
        allow_host=None,
        auth_header=None,
        auth_query=None,
        env=None,
        command_argv=None,
        reason=None,
        spec=None,
        spec_json=None,
        wait=None,
        no_wait=False,
        approval_wait=0,
        no_approval_wait=False,
        json=False,
        out=None,
        file=None,
        force=False,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def _sealed(suffix: str = "1") -> Sealed:
    return Sealed(ciphertext=f"ct-{suffix}", nonce=f"n-{suffix}", wrap_meta=f"wm-{suffix}")


PROTECTED_SIGNING_PUBLIC_META = {
    "signing_public_key": {
        "curve": "secp256k1",
        "public_key": "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
    }
}


def _signing_context_json(digest: str) -> str:
    return json.dumps(
        {
            "kind": "avault-agent-operation",
            "canonicalPreimage": f"avault-agent-operation:v1\nvault-sign-test:{digest}",
            "digestAlgorithm": "avault-operation-hash-v1",
            "digest": digest,
        }
    )


def _assert_cli_sign_operation_context(request: dict, *, name: str) -> None:
    signed_context = request["delivery"]["operation_context"]
    assert request["card"]["operation_context"] == signed_context
    assert signed_context["purpose"] == "sign"
    assert signed_context["requestId"] == request["id"]
    assert signed_context["display"]["secrets"] == [{"name": name, "kind": "keypair"}]
    assert signed_context["signature"]["alg"] == "ed25519"


def _create_standard_secret(name: str, *, sealed: Sealed | None = None, **kwargs):
    with cli._open_vault_engine().begin() as conn:
        return create_fixture_secret(conn, name=name, sealed=sealed or _sealed(), **kwargs)


def _secret_meta(name: str) -> dict:
    with cli._open_vault_engine().connect() as conn:
        return vault_service.get_secret_meta(conn, name)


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


def _set_protected_grant(name: str, *, session_id: str | None = None, purpose: str = "run") -> dict:
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name=name, protection="protected", sealed=_sealed("protected"))
        req = vault_service.create_access_request(
            conn,
            name,
            purpose=purpose,
            requester={"source": "cli", "session_id": session_id} if session_id else {"source": "cli"},
            delivery={"session_id": session_id, "mode": purpose} if session_id else {"mode": purpose},
        )
        return _grant_from_request(conn, req, session_id=session_id)


APPROVAL_POLL_TIMEOUT = 30.0


def _approve_next_pending_access_request(*, session_id: str | None = None, purpose: str = "run") -> dict:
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
                assert grant["purpose"] == purpose
                return {"request": request, "grant": grant}
        time.sleep(0.01)
    raise AssertionError("pending access request was not created")


def _set_protected_always_ask_grant(name: str, *, session_id: str | None = None, purpose: str = "run") -> dict:
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(
            conn,
            name=name,
            protection="protected",
            sealed=_sealed("protected"),
            policy={"always_ask": True},
        )
        req = vault_service.create_access_request(
            conn,
            name,
            purpose=purpose,
            requester={"source": "cli", "session_id": session_id} if session_id else {"source": "cli"},
            delivery={"session_id": session_id, "mode": purpose} if session_id else {"mode": purpose},
        )
        return _grant_from_request(conn, req, session_id=session_id)


def _set_tag_grant(
    names: list[str],
    *,
    tag: str = "crypto",
    session_id: str | None = None,
    fields: list[dict] | None = None,
) -> dict:
    with cli._open_vault_engine().begin() as conn:
        for name in names:
            create_fixture_secret(
                conn, name=name, protection="protected", tags=[tag], sealed=_sealed(name.lower()), fields=fields
            )
        req = vault_service.create_access_request(
            conn,
            source_selector={"tags": [tag]},
            requester={"source": "cli", "session_id": session_id} if session_id else {"source": "cli"},
            delivery={"session_id": session_id, "mode": "run"} if session_id else {"mode": "run"},
        )
        return _grant_from_request(conn, req, session_id=session_id)


def _set_always_ask_standard_grant(name: str, *, session_id: str | None = None, purpose: str = "run") -> dict:
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name=name,
            protection="standard",
            sealed=_sealed(name.lower()),
            policy={"always_ask": True},
        )
        req = vault_service.create_access_request(
            conn,
            name,
            purpose=purpose,
            requester={"source": "cli", "session_id": session_id} if session_id else {"source": "cli"},
            delivery={"session_id": session_id, "mode": purpose} if session_id else {"mode": purpose},
        )
        return _grant_from_request(conn, req, session_id=session_id)


def _set_always_ask_standard_tag_grant(
    names: list[str],
    *,
    tag: str = "batch",
    session_id: str | None = None,
    purpose: str = "run",
) -> dict:
    with cli._open_vault_engine().begin() as conn:
        for name in names:
            vault_service.create_secret(
                conn,
                name=name,
                protection="standard",
                sealed=_sealed(name.lower()),
                tags=[tag],
                policy={"always_ask": True},
            )
        req = vault_service.create_access_request(
            conn,
            source_selector={"tags": [tag]},
            purpose=purpose,
            requester={"source": "cli", "session_id": session_id} if session_id else {"source": "cli"},
            delivery={"session_id": session_id, "mode": purpose} if session_id else {"mode": purpose},
        )
        return _grant_from_request(conn, req, session_id=session_id)


@pytest.mark.parametrize(
    "specs,expected",
    [
        (["OPENAI_API_KEY"], {"OPENAI_API_KEY": "OPENAI_API_KEY"}),
        (["LOCAL=VAULT_NAME"], {"LOCAL": "VAULT_NAME"}),
        (["A,B"], {"A": "A", "B": "B"}),
        (["A", "B=C"], {"A": "A", "B": "C"}),
    ],
)
def test_parse_env_specs(specs, expected):
    assert cli._parse_env_specs(specs) == expected


def test_parse_env_specs_rejects_duplicate_secret_alias():
    with pytest.raises(cli.TaskCliError) as exc:
        cli._parse_env_specs(["A=ASK_KEY", "B=ASK_KEY"])

    assert exc.value.code == "conflicting_env_alias"


def test_parse_env_specs_uppercases_only_field_name():
    assert cli._parse_env_specs(["lowerSecret.username"]) == {
        "lowerSecret_USERNAME": "lowerSecret.username"
    }


def test_vault_skill_cli_examples_are_parser_backed():
    skill_path = Path(__file__).parents[1] / "skills" / "use-avibe-vault" / "SKILL.md"
    examples = [
        shlex.split(line.strip()[1:-1])
        for line in skill_path.read_text(encoding="utf-8").splitlines()
        if line.startswith("`vibe ") and line.rstrip().endswith("`")
    ]

    assert examples
    parser = cli.build_parser()
    for example in examples:
        assert example[0] == "vibe"
        parsed = parser.parse_args(example[1:])
        assert parsed.command == "vault"


PROTECTED_BITCOIN_FORMS = {
    "p2tr": "Taproot key-path",
    "p2pkh": "Legacy (with the parent transaction)",
    "p2wpkh": "Native SegWit (with the BIP143 amount)",
}


@pytest.mark.parametrize(
    "protection,pin,types",
    [
        ("standard", "current", ["p2pkh", "p2wpkh", "p2tr"]),
        ("protected", "current", ["p2pkh", "p2wpkh", "p2tr"]),
        ("protected", "7f320bc014c0a2ee7d65f9c48c8b91b7e0c0fcc0effbfb3a36d3a3c30fa7c08b", ["p2tr"]),
        ("protected", "9f1264cb022625f1d3880c16019cc4ddcf515fce252193ad482714fe30ad046a", ["p2tr"]),
        ("protected", "unknown", []),
    ],
)
@pytest.mark.parametrize("command", [cli.cmd_vault_list, cli.cmd_vault_find])
def test_keypair_listing_warns_about_bitcoin_signing_capability(capfd, monkeypatch, protection, pin, types, command):
    from vibe import vault_sandbox_release

    if pin == "unknown":
        monkeypatch.setattr(vault_sandbox_release, "CAPABILITIES_BY_PIN_ID", {})
    elif pin != "current":
        legacy_pins = json.loads((Path(__file__).parent / "fixtures" / "vault-sandbox-legacy-pins.json").read_text())
        monkeypatch.setattr(vault_sandbox_release, "load_packaged_pin", lambda: legacy_pins[pin])
    _create_standard_secret("BTC_KEY", kind="keypair", protection=protection, public_meta=PROTECTED_SIGNING_PUBLIC_META)
    assert command(_ns()) == 0
    secret = json.loads(capfd.readouterr().out)["secrets"][0]
    assert secret.get("bitcoin_address_types", []) == types
    assert "solana_signing_note" not in secret
    warning = secret["bitcoin_signing_warning"]
    if protection == "standard":
        assert secret["signing_addresses"]["btc_taproot"].startswith("bc1p")
        assert "schnorr-secp256k1-bip341-keypath" in warning
        assert "raw BIP340 cannot spend" in warning
        return
    assert "unsupported" not in warning
    for address_type, form in PROTECTED_BITCOIN_FORMS.items():
        assert (form in warning) == (address_type in types)
    if types:
        assert "typed, bounded" in warning
        assert "fresh browser approval" in warning
        assert "requester-selected label" in warning
        assert "does not broadcast" in warning
    else:
        assert "do not request Bitcoin signatures" in warning


def test_vault_parser_does_not_expose_plaintext_set_command():
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["vault", "set", "OPENAI_API_KEY", "--stdin"])


def test_vault_access_command_flag_does_not_shadow_root_command():
    args = cli.build_parser().parse_args(
        ["vault", "access", "OPENAI_API_KEY", "--command", "deploy sync"],
    )

    assert args.command == "vault"
    assert args.vault_command == "access"
    assert args.operation_command == "deploy sync"
    assert cli._vault_cli_delivery(args)["command"] == "deploy sync"


def test_vault_sign_help_names_the_accepted_protected_contexts_and_hd_only_type(capfd):
    """Agents copy context kinds, schemes and flags from `vault sign --help`; each must be one the signer accepts."""
    from storage import vault_bitcoin, vault_solana

    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(["vault", "sign", "--help"])
    assert exc.value.code == 0
    help_text = " ".join(capfd.readouterr().out.split())
    for kind in (vault_solana.CONTEXT_KIND, *vault_bitcoin.ECDSA_CONTEXT_TYPES):
        assert kind in help_text
    taproot = f"{vault_bitcoin.BITCOIN_CONTEXT_KIND} with {vault_bitcoin.BITCOIN_SCHEME}"
    ecdsa = f"bitcoin-p2wpkh-v1/bitcoin-p2pkh-v1 with {vault_bitcoin.ECDSA_SCHEME}"
    assert taproot in help_text and ecdsa in help_text
    assert "--signing-context-file" in help_text
    assert "--address-type {p2pkh,p2wpkh,p2tr} HD (default p2tr), or --as bip322|bip137" in help_text


def test_vault_sign_command_flag_does_not_shadow_root_command():
    args = cli.build_parser().parse_args(
        [
            "vault",
            "sign",
            "ETH_KEY",
            "--digest",
            "00" * 32,
            "--command",
            "wallet sign",
        ],
    )

    assert args.command == "vault"
    assert args.vault_command == "sign"
    assert args.operation_command == "wallet sign"
    assert cli._vault_cli_delivery(args)["command"] == "wallet sign"


def test_edit_updates_value_free_metadata(capfd):
    _create_standard_secret(
        "EDIT_ME",
        tags=["old"],
        description="old description",
        policy={"allowed_hosts": ["old.example.com"], "auth": {"type": "bearer"}, "always_ask": True},
    )

    code = cli.cmd_vault_edit(
        _ns(
            name="EDIT_ME",
            description="new description",
            tag=["prod,deploy"],
            skill=["github-review"],
            allow_host=["https://api.github.com/repos"],
            fetch_auth="header",
            auth_name="X-GitHub-Token",
        )
    )

    assert code == 0
    payload = json.loads(capfd.readouterr().out)
    secret = payload["secret"]
    assert secret["description"] == "new description"
    assert secret["tags"] == ["prod", "deploy", "skill:github-review"]
    assert secret["policy"] == {
        "always_ask": True,
        "allowed_hosts": ["api.github.com"],
        "auth": {"type": "header", "name": "X-GitHub-Token"},
    }


def test_edit_preserves_untouched_tag_classes(capfd):
    _create_standard_secret("EDIT_TAG_CLASSES", tags=["old", "skill:legacy"])

    code = cli.cmd_vault_edit(_ns(name="EDIT_TAG_CLASSES", tag=["prod"]))

    assert code == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["secret"]["tags"] == ["prod", "skill:legacy"]

    code = cli.cmd_vault_edit(_ns(name="EDIT_TAG_CLASSES", skill=["github-review"]))

    assert code == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["secret"]["tags"] == ["prod", "skill:github-review"]


def test_edit_policy_releases_resident_grant(capfd, monkeypatch):
    from vibe import api

    agent_release = Mock(return_value={"released": True})
    monkeypatch.setattr(api, "avault_agent_release", agent_release)
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(
            conn,
            name="EDIT_POLICY_GRANT",
            protection="protected",
            sealed=_sealed("edit-policy-grant"),
            policy={"allowed_hosts": ["old.example.com"], "auth": {"type": "bearer"}},
        )
        req = vault_service.create_access_request(
            conn,
            "EDIT_POLICY_GRANT",
            purpose="fetch",
            requester={"session_id": "ses_1"},
            delivery={"session_id": "ses_1", "mode": "fetch"},
        )
        grant = _grant_from_request(conn, req, session_id="ses_1")

    code = cli.cmd_vault_edit(_ns(name="EDIT_POLICY_GRANT", allow_host=["api.github.com"], fetch_auth="bearer"))

    assert code == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["secret"]["policy"] == {"allowed_hosts": ["api.github.com"], "auth": {"type": "bearer"}}
    agent_release.assert_called_once_with(grant_id=grant["id"])
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(select(vault_service.vault_grants.c.status).where(vault_service.vault_grants.c.id == grant["id"])).scalar_one()
    assert status == "expired"


def test_edit_cas_conflict_preserves_machine_readable_code(capfd, monkeypatch):
    _create_standard_secret("EDIT_CONFLICT")
    monkeypatch.setattr(vault_service, "update_secret_metadata", Mock(side_effect=vault_service.SecretConflictError("changed")))
    assert cli.cmd_vault_edit(_ns(name="EDIT_CONFLICT", description="new")) == 1
    assert json.loads(capfd.readouterr().err)["code"] == "secret_conflict"


def test_edit_metadata_json_rejects_secret_material(capfd):
    _create_standard_secret("EDIT_SAFE")

    code = cli.cmd_vault_edit(_ns(name="EDIT_SAFE", metadata_json='{"tags":["prod"],"value":"plaintext"}'))

    assert code == 1
    payload = json.loads(capfd.readouterr().err)
    assert payload["code"] == "secret_material_rejected"


@pytest.mark.parametrize(
    ("metadata", "field_hint"),
    [
        ({"name": "LOGIN", "kind": "static", "default_field": "value", "fields": ["value"]}, False),
        ({"name": "LOGIN", "kind": "static", "default_field": "password", "fields": ["password"]}, True),
        ({"name": "LOGIN", "kind": "static", "default_field": "password", "fields": ["password", "username"]}, True),
        ({"name": "LOGIN", "kind": "static", "default_field": "value", "fields": ["value"], "fields_state": "corrupt"}, True),
        ({"name": "SIGNING", "kind": "keypair", "default_field": "value", "fields": ["value"]}, False),
    ],
)
def test_provision_field_hint_predicate_is_shared_across_callback_and_sync(metadata, field_hint, monkeypatch):
    from vibe import cli

    assert vault_service.has_named_field_shape(metadata) is field_hint
    row = {
        "id": "vrq_hint",
        "request_type": "provision",
        "status": "fulfilled",
        "secret_name": metadata["name"],
        "requester": json.dumps({}),
        "delivery": json.dumps({}),
        "provision_secret": metadata,
    }
    callback = vault_service._build_request_callback_message(row)
    engine = MagicMock()
    monkeypatch.setattr(vault_service, "get_secret_meta", lambda conn, name: metadata)
    sync = cli._vault_provision_success_usage(engine, metadata["name"])
    if field_hint:
        assert "Current fields:" in callback and f"{metadata['name']}.{metadata['default_field']}" in callback
        assert "Current fields:" in sync and f"{metadata['name']}.{metadata['default_field']}" in sync
    else:
        assert f"--env {metadata['name']} --" in callback and ".value" not in callback
        assert f"--env {metadata['name']} --" in sync and ".value" not in sync


@pytest.mark.parametrize("command", ["list", "find"])
def test_list_and_find_print_the_same_value_free_row(capfd, command):
    _create_standard_secret("STANDARD_KEY")
    _create_standard_secret(
        "LOGIN",
        default_field="password",
        fields=[{"name": "username", "sealed": _sealed("user")}],
        tags=["github"],
        description="GitHub login",
        policy={"allowed_hosts": ["github.com"], "auth": {"type": "bearer"}},
    )
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="ETH_KEY", kind="keypair", signer_kind="local", sealed=_sealed("key"))
        create_fixture_secret(
            conn,
            name="PROTECTED_ETH_KEY",
            protection="protected",
            kind="keypair",
            signer_kind="local",
            sealed=_sealed("protected-key"),
            public_meta=PROTECTED_SIGNING_PUBLIC_META,
        )
        vault_service.create_secret(
            conn, name="REMOTE_ETH_KEY", kind="keypair", signer_kind="remote", sealed=_sealed("remote-key")
        )

    assert getattr(cli, f"cmd_vault_{command}")(_ns()) == 0
    payload = json.loads(capfd.readouterr().out)

    secrets = {item["name"]: item for item in payload["secrets"]}
    # Unset and false fields are absent; usage counters, timestamps, and signer
    # internals are not row fields.
    assert secrets["STANDARD_KEY"] == {
        "name": "STANDARD_KEY",
        "kind": "static",
        "protection": "standard",
        "fields": ["value"],
    }
    assert secrets["LOGIN"] == {
        "name": "LOGIN",
        "kind": "static",
        "protection": "standard",
        "fields": ["password", "username"],
        "default_field": "password",
        "tags": ["github"],
        "description": "GitHub login",
        "policy": {"allowed_hosts": ["github.com"], "auth": {"type": "bearer"}},
    }
    # A keypair exposes whether the Agent can sign separately from ask-before-signing.
    assert secrets["ETH_KEY"] == {
        "name": "ETH_KEY", "kind": "keypair", "protection": "standard",
        "agent_signable": True,
    }
    assert secrets["REMOTE_ETH_KEY"] == {"name": "REMOTE_ETH_KEY", "kind": "keypair", "protection": "standard"}
    assert secrets["PROTECTED_ETH_KEY"]["agent_signable"] is True
    assert "ct-" not in json.dumps(payload)


def test_vault_rows_refresh_ask_before_signing_after_policy_toggle(capfd):
    _create_standard_secret("TOGGLE_KEY", kind="keypair", signer_kind="local", sealed=_sealed("toggle"))

    with cli._open_vault_engine().begin() as conn:
        conn.execute(
            vault_service.vault_secrets.update()
            .where(vault_service.vault_secrets.c.name == "TOGGLE_KEY")
            .values(policy=json.dumps({"always_ask": True}))
        )
    assert cli.cmd_vault_find(_ns(query="TOGGLE_KEY")) == 0
    enabled = json.loads(capfd.readouterr().out)["secrets"][0]
    assert enabled["agent_signable"] is True
    assert enabled["always_ask"] is True

    # This test owns projection, so model the already-authorized policy downgrade
    # directly; enforcement remains covered by the policy authorization tests.
    with cli._open_vault_engine().begin() as conn:
        conn.execute(
            vault_service.vault_secrets.update()
            .where(vault_service.vault_secrets.c.name == "TOGGLE_KEY")
            .values(policy=json.dumps({"always_ask": False}))
        )
    assert cli.cmd_vault_find(_ns(query="TOGGLE_KEY")) == 0
    disabled = json.loads(capfd.readouterr().out)["secrets"][0]
    assert disabled["agent_signable"] is True
    assert disabled["always_ask"] is False


def test_list_paginates_through_next_command_alone(capfd):
    for index in range(25):
        _create_standard_secret(f"KEY_{index:02d}")

    assert cli.cmd_vault_list(_ns()) == 0
    payload = json.loads(capfd.readouterr().out)

    assert payload["kind"] == "vault_secrets"
    assert len(payload["secrets"]) == 20
    assert payload["secrets"][0]["name"] == "KEY_00"
    assert payload["pagination"]["has_more"] is True
    assert payload["pagination"]["next_command"] == "vibe vault list --page 2 --limit 20"
    # next_command is the continuation; no fixed prose or next_steps repeat it.
    assert set(payload) == {"schema_version", "ok", "kind", "secrets", "pagination"}


def test_find_filters_by_query_and_multiple_tags(capfd):
    _create_standard_secret("OPENAI_PROD_KEY", tags=["openai", "prod"], description="OpenAI production token")
    _create_standard_secret("OPENAI_DEV_KEY", tags=["openai", "dev"], description="OpenAI dev token")
    _create_standard_secret("GITHUB_PROD_KEY", tags=["github", "prod"], description="GitHub production token")

    assert cli.cmd_vault_find(_ns(query="openai", tag=["prod"], kind="static")) == 0
    payload = json.loads(capfd.readouterr().out)

    assert [secret["name"] for secret in payload["secrets"]] == ["OPENAI_PROD_KEY"]
    assert payload["pagination"]["has_more"] is False


@pytest.mark.parametrize("command", ["find", "list"])
@pytest.mark.parametrize("query,expected_names", [
    ("password", ["LOGIN"]), ("username", ["LOGIN"]),
    ("LOGIN.password", ["LOGIN"]), ("LOGIN.username", ["LOGIN"]),
    ("hidden_ciphertext", []),
])
def test_value_free_search_matches_field_labels(capfd, command, query, expected_names):
    _create_standard_secret(
        "LOGIN", default_field="password",
        fields=[{"name": "username", "sealed": _sealed("hidden_ciphertext")}],
    )
    _create_standard_secret("UNRELATED")
    assert getattr(cli, f"cmd_vault_{command}")(_ns(query_filter=query)) == 0
    payload = json.loads(capfd.readouterr().out)
    assert [secret["name"] for secret in payload["secrets"]] == expected_names
    assert "hidden_ciphertext" not in json.dumps(payload["secrets"])


@pytest.mark.parametrize("command", ["run", "inject"])
@pytest.mark.parametrize("selector", [{"tag": ["deploy"]}, {"skill": ["deploy"]}])
def test_corrupt_fields_are_visible_and_selector_delivery_fails_closed(tmp_path, capfd, monkeypatch, command, selector):
    from vibe import api

    _create_standard_secret("CORRUPT", tags=["deploy", "skill:deploy"])
    with cli._open_vault_engine().begin() as conn:
        conn.execute(vault_service.vault_secrets.update().where(vault_service.vault_secrets.c.name == "CORRUPT").values(fields='[{"name":"username"}]'))
    for lookup in (cli.cmd_vault_find, cli.cmd_vault_list):
        assert lookup(_ns()) == 0
        payload = json.loads(capfd.readouterr().out)
        assert payload["secrets"][0]["fields_state"] == "corrupt"
        assert payload["secrets"][0]["fields"] == ["value"]
    deliver = Mock()
    for mode in ("run", "inject"):
        monkeypatch.setattr(api, f"avault_deliver_{mode}", deliver)
    args = _ns(command_argv=["python3", "-c", "pass"], out=str(tmp_path / "unused.env"), format="dotenv", **selector)
    assert getattr(cli, f"cmd_vault_{command}")(args) == 1
    assert json.loads(capfd.readouterr().err)["code"] == "fields_corrupt"
    deliver.assert_not_called()


def test_tags_lists_normal_and_skill_tags(capfd):
    _create_standard_secret("OPENAI_PROD_KEY", tags=["openai", "prod", "skill:model-work"])
    _create_standard_secret("OPENAI_DEV_KEY", tags=["openai", "dev", "skill:model-work"])

    assert cli.cmd_vault_tags(_ns()) == 0
    payload = json.loads(capfd.readouterr().out)

    tags = {item["tag"]: item for item in payload["tags"]}
    assert tags["openai"] == {"tag": "openai", "secret_count": 2}
    assert tags["skill:model-work"] == {"tag": "skill:model-work", "secret_count": 2}


def test_tags_filters_skill_tags_by_query(capfd):
    _create_standard_secret("OPENAI_KEY", tags=["skill:model-work", "skill:billing"])

    assert cli.cmd_vault_tags(_ns(query="model", type="skill")) == 0
    payload = json.loads(capfd.readouterr().out)

    assert [item["tag"] for item in payload["tags"]] == ["skill:model-work"]


def test_rm_requests_deletion_for_protected_secret_and_leaves_it(capfd):
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="PROTECTED_RM", protection="protected", sealed=_sealed("protected-rm"))

    code = cli.cmd_vault_remove(_ns(name="PROTECTED_RM"))
    captured = capfd.readouterr()

    assert code == 0
    payload = json.loads(captured.out)
    assert payload["kind"] == "vault_delete_request"
    assert payload["request"]["request_type"] == "delete"
    assert payload["request"]["secret_name"] == "PROTECTED_RM"
    assert "Waiting for the user to approve deleting PROTECTED_RM in Avibe." in payload["message"]
    assert "do not rerun rm" in payload["message"]
    with cli._open_vault_engine().connect() as conn:
        assert vault_service.get_secret_meta(conn, "PROTECTED_RM")["protection"] == "protected"


def test_rm_requests_deletion_for_standard_secret_and_leaves_it(capfd):
    _create_standard_secret("STANDARD_RM")

    code = cli.cmd_vault_remove(_ns(name="STANDARD_RM"))
    captured = capfd.readouterr()

    assert code == 0
    payload = json.loads(captured.out)
    assert payload["kind"] == "vault_delete_request"
    assert payload["request"]["request_type"] == "delete"
    assert payload["request"]["secret_name"] == "STANDARD_RM"
    with cli._open_vault_engine().connect() as conn:
        assert vault_service.get_secret_meta(conn, "STANDARD_RM")["name"] == "STANDARD_RM"


def test_rm_no_callback_points_to_await(capfd):
    _create_standard_secret("NO_CALLBACK_RM")

    code = cli.cmd_vault_remove(_ns(name="NO_CALLBACK_RM", no_callback=True))
    payload = json.loads(capfd.readouterr().out)

    assert code == 0
    assert "vibe vault await" in payload["message"]
    assert "resumes this Session" not in payload["message"]


def test_rm_reuses_pending_request_without_repeating_notification(capfd, monkeypatch):
    _create_standard_secret("REUSED_RM")
    published: list[dict] = []
    monkeypatch.setattr(cli, "_publish_cli_vaults_updated", lambda **kwargs: published.append(kwargs))

    assert cli.cmd_vault_remove(_ns(name="REUSED_RM")) == 0
    first = json.loads(capfd.readouterr().out)
    assert cli.cmd_vault_remove(_ns(name="REUSED_RM")) == 0
    second = json.loads(capfd.readouterr().out)

    assert first["request_id"] == second["request_id"]
    assert [item.get("notify_request", True) for item in published] == [True, False]


def test_rm_reused_callback_enabled_request_keeps_auto_resume_guidance(capfd, monkeypatch):
    _create_standard_secret("CALLBACK_REUSE_RM")
    now = "2026-10-14T00:00:00+00:00"
    with cli._open_vault_engine().begin() as conn:
        conn.execute(
            agent_sessions.insert().values(
                id="ses_rm_callback",
                scope_id=None,
                agent_id=None,
                agent_name="codex",
                agent_backend="codex",
                agent_variant="codex",
                model=None,
                reasoning_effort=None,
                session_anchor="ses_rm_callback",
                workdir="/tmp",
                native_session_id="native-rm",
                title=None,
                status="active",
                visibility="foreground",
                agent_status="idle",
                composer_draft_text=None,
                composer_draft_updated_at=None,
                pinned=0,
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
    monkeypatch.setattr(cli, "_publish_cli_vaults_updated", lambda **kwargs: None)

    assert cli.cmd_vault_remove(_ns(name="CALLBACK_REUSE_RM", session_id="ses_rm_callback")) == 0
    first = json.loads(capfd.readouterr().out)
    assert cli.cmd_vault_remove(_ns(name="CALLBACK_REUSE_RM", session_id="ses_rm_callback", no_callback=True)) == 0
    second = json.loads(capfd.readouterr().out)

    assert first["request_id"] == second["request_id"]
    assert "Avibe resumes this Session" in second["message"]
    assert "vibe vault await" not in second["message"]


def test_rm_passes_remote_authority_for_acl_and_request_snapshot(capfd, monkeypatch):
    editor = resource_access_service.ResourceUserContext(
        subject="remote-editor",
        email="remote-editor@example.com",
        organization_id="org-1",
        organization_member_id="member-editor",
        organization_role="member",
        group_ids=frozenset(),
        instance_role="viewer",
        instance_access_source="organization_group",
        is_remote=True,
    )
    owner = resource_access_service.ResourceUserContext(
        subject="remote-owner",
        email="remote-owner@example.com",
        organization_id="org-1",
        organization_member_id="member-owner",
        organization_role="owner",
        group_ids=frozenset({"group-allowed"}),
        instance_role="owner",
        instance_access_source="owner",
        is_remote=True,
    )
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="PRIVATE_REMOTE_RM", sealed=_sealed("private-remote-rm"))
        private_id = conn.execute(
            select(vault_service.vault_secrets.c.id).where(vault_service.vault_secrets.c.name == "PRIVATE_REMOTE_RM")
        ).scalar_one()
        resource_access_service.ensure_resource_policy(
            conn,
            resource_kind="vault_secret",
            resource_id=str(private_id),
            organization_id="org-1",
            owner_user_id="remote-owner",
            access_level="scope",
            group_ids=["group-allowed"],
        )
        vault_service.create_secret(conn, name="ALLOWED_REMOTE_RM", sealed=_sealed("allowed-remote-rm"))
    caller = SimpleNamespace(is_remote=True, to_metadata=lambda: {"session_id": "ses_remote_rm"})
    monkeypatch.setattr(cli, "caller_context_from_env", lambda: caller)
    monkeypatch.setattr(cli, "caller_resource_user_context", lambda _context: editor)
    monkeypatch.setattr(cli, "_publish_cli_vaults_updated", lambda **kwargs: None)

    assert cli.cmd_vault_remove(_ns(name="PRIVATE_REMOTE_RM", session_id="ses_remote_rm")) == 1
    assert "vault_access_forbidden" in capfd.readouterr().err
    with cli._open_vault_engine().connect() as conn:
        assert conn.execute(select(vault_requests.c.id).where(vault_requests.c.secret_name == "PRIVATE_REMOTE_RM")).first() is None

    monkeypatch.setattr(cli, "caller_resource_user_context", lambda _context: owner)
    assert cli.cmd_vault_remove(_ns(name="ALLOWED_REMOTE_RM", session_id="ses_remote_rm")) == 0
    capfd.readouterr()
    with cli._open_vault_engine().connect() as conn:
        row = conn.execute(select(vault_requests).where(vault_requests.c.secret_name == "ALLOWED_REMOTE_RM")).mappings().one()
    assert resource_access_service.RESOURCE_USER_CONTEXT_METADATA_KEY in json.loads(row["requester"])


def test_rm_rejects_single_field_delete(capfd):
    code = cli.cmd_vault_remove(_ns(name="LOGIN.password"))
    payload = json.loads(capfd.readouterr().err)

    assert code == 1
    assert payload["code"] == "vault_field_delete_forbidden"
    assert payload["error"] == "vibe vault remove deletes whole secrets; remove single fields in the Vaults page."


def test_rm_missing_secret_still_reports_not_found(capfd):
    code = cli.cmd_vault_remove(_ns(name="MISSING_RM"))
    captured = capfd.readouterr()

    assert code == 1
    payload = json.loads(captured.err)
    assert payload["code"] == "secret_not_found"
    assert payload["help_command"] == "vibe vault remove --help"


def test_access_request_cli_uses_caller_session(tmp_path, capfd, monkeypatch):
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="PROTECTED_KEY", protection="protected", sealed=_sealed("protected"))
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_cli")

    assert cli.cmd_vault_access(_ns(name="PROTECTED_KEY", command="python sync.py", skill="deploy")) == 0
    payload = json.loads(capfd.readouterr().out)

    assert payload["kind"] == "vault_access_request"
    assert payload["request"]["requester"]["session_id"] == "ses_cli"
    assert payload["request"]["requester"]["skill"] == "deploy"
    assert payload["request"]["delivery"]["command"] == "python sync.py"
    assert payload["request"]["delivery"]["skill"] == "deploy"
    assert payload["request"]["card"]["skill"] == "deploy"
    assert payload["request"]["status"] == "pending"


@pytest.mark.parametrize("tier", ["protected", "standard"])
def test_an_agent_withdraws_only_its_own_pending_request(tier, capfd, monkeypatch):
    """3.2.8: an Agent withdraws a pending request of its own Session, in either tier; another Session
    cannot, a request no longer pending stays, and an approval pressed after the withdrawal fails closed."""
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="OOPS_KEY", protection=tier, sealed=_sealed(tier))
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_cli")
    assert cli.cmd_vault_remove(cli.build_parser().parse_args(["vault", "remove", "OOPS_KEY"])) == 0
    request_id = json.loads(capfd.readouterr().out)["request"]["id"]

    def withdraw(session_id):
        monkeypatch.setenv("AVIBE_SESSION_ID", session_id)
        return cli.cmd_vault_withdraw(cli.build_parser().parse_args(["vault", "withdraw", request_id]))

    assert withdraw("ses_other") == 1
    assert json.loads(capfd.readouterr().err)["code"] == "request_not_yours"

    assert withdraw("ses_cli") == 0
    assert json.loads(capfd.readouterr().out)["status"] == "expired"
    with cli._open_vault_engine().begin() as conn:
        row = conn.execute(
            vault_service.vault_requests.select().where(vault_service.vault_requests.c.id == request_id)
        ).mappings().one()
        assert (row["status"], row["callback_status"]) == ("expired", "skipped")
        assert vault_service.list_requests(conn, status="pending") == []
        # The user's Approve a moment later is refused, and nothing is deleted.
        with pytest.raises(vault_service.InvalidRequestError):
            vault_service.approve_delete_request(conn, request_id)
        assert vault_service.get_secret_meta(conn, "OOPS_KEY")["name"] == "OOPS_KEY"

    assert withdraw("ses_cli") == 1
    assert json.loads(capfd.readouterr().err)["code"] == "request_not_pending"


def test_a_request_made_for_another_session_is_that_sessions_to_withdraw(capfd, monkeypatch):
    """A request made with --session-id belongs to that Session (its card and outcome are there); the
    Session that typed the command and every other one is refused, as is a request with no Session."""
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="PROTECTED_KEY", protection="protected", sealed=_sealed("p"))
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_cli")
    args = cli.build_parser().parse_args(["vault", "access", "PROTECTED_KEY", "--session-id", "ses_target", "--no-callback"])
    assert cli.cmd_vault_access(args) == 0
    request_id = json.loads(capfd.readouterr().out)["request"]["id"]

    def withdraw(session_id):
        if session_id is None:
            monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
        else:
            monkeypatch.setenv("AVIBE_SESSION_ID", session_id)
        return cli.cmd_vault_withdraw(cli.build_parser().parse_args(["vault", "withdraw", request_id]))

    for other in ("ses_cli", "ses_other", None):
        assert withdraw(other) == 1
        assert json.loads(capfd.readouterr().err)["code"] == "request_not_yours"
    assert withdraw("ses_target") == 0
    assert json.loads(capfd.readouterr().out)["status"] == "expired"


def test_withdraw_reads_the_session_as_the_card_and_callback_do_and_commits_an_overdue_expiry(capfd, monkeypatch):
    """A request the Web intake recorded only in its delivery belongs to that Session too; one already past its
    deadline is not withdrawn, but its expiry is committed as any overdue request's is."""
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="PROTECTED_KEY", protection="protected", sealed=_sealed("p"))
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_web")
    ids = []
    for _ in range(2):
        assert cli.cmd_vault_access(cli.build_parser().parse_args(["vault", "access", "PROTECTED_KEY", "--no-callback"])) == 0
        ids.append(json.loads(capfd.readouterr().out)["request"]["id"])
    delivery_only, overdue = ids
    table = vault_service.vault_requests
    with cli._open_vault_engine().begin() as conn:
        # The shape the Web intake writes when only ``delivery.session_id`` is given.
        # A legacy empty container where the Session would be reads as none, as the card and callback read it.
        conn.execute(table.update().where(table.c.id == delivery_only).values(
            requester=json.dumps({"source": "web", "session_id": []})))
        conn.execute(table.update().where(table.c.id == overdue).values(expires_at="2000-01-01T00:00:00+00:00"))

    withdraw = lambda request_id: cli.cmd_vault_withdraw(cli.build_parser().parse_args(["vault", "withdraw", request_id]))  # noqa: E731
    assert withdraw(delivery_only) == 0
    capfd.readouterr()

    assert withdraw(overdue) == 1
    assert json.loads(capfd.readouterr().err)["code"] == "request_not_pending"
    with cli._open_vault_engine().connect() as conn:
        row = conn.execute(table.select().where(table.c.id == overdue)).mappings().one()
        assert (row["status"], row["callback_status"]) == ("expired", "pending")


def test_access_non_requestable_standard_secret_keeps_not_grantable_code(capfd):
    _create_standard_secret("STANDARD_KEY")
    assert cli.cmd_vault_access(_ns(name="STANDARD_KEY")) == 1
    assert json.loads(capfd.readouterr().err)["code"] == "not_grantable"
    with cli._open_vault_engine().connect() as conn:
        assert vault_service.list_requests(conn) == []


def test_access_request_cli_accepts_protected_static_request(capfd):
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="PROTECTED_KEY", protection="protected", sealed=_sealed("protected"))

    assert cli.cmd_vault_access(_ns(name="PROTECTED_KEY")) == 0
    payload = json.loads(capfd.readouterr().out)

    assert payload["kind"] == "vault_access_request"
    assert payload["request"]["secret_name"] == "PROTECTED_KEY"
    assert payload["request"]["card"]["protection"] == "protected"


@pytest.mark.parametrize(
    ("ref", "record"),
    [("LOGIN.password", "LOGIN"), ("LOGIN.username", "LOGIN.username")],
)
def test_access_record_ref_uses_value_free_record_metadata(capfd, monkeypatch, ref, record):
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(
            conn,
            name="LOGIN",
            protection="protected",
            sealed=_sealed("password"),
            default_field="password",
            fields=[{"name": "username", "sealed": _sealed("username")}],
        )
    metadata = Mock(wraps=vault_service.get_secret_record_meta)
    monkeypatch.setattr(vault_service, "get_secret_record_meta", metadata)
    for getter in ("get_envelope", "get_protected_envelope"):
        monkeypatch.setattr(
            vault_service,
            getter,
            Mock(side_effect=AssertionError("access validation must not load an envelope")),
        )

    assert cli.cmd_vault_access(_ns(name=ref)) == 0
    payload = json.loads(capfd.readouterr().out)

    metadata.assert_called_once()
    assert metadata.call_args.args[1] == ref
    assert payload["request"]["secret_name"] == "LOGIN"
    assert payload["request"]["delivery"]["record"] == record


@pytest.mark.parametrize("command", ["run", "fetch", "inject", "access"])
@pytest.mark.parametrize(
    ("ref", "expected_code"),
    [
        ("LOGIN.missing", "field_not_found"),
        ("LOGIN.UPPER", "invalid_field_name"),
        ("LOGIN.bad-name", "invalid_field_name"),
        ("SIGNING.value", "fields_not_supported"),
    ],
)
def test_record_ref_errors_are_structured_before_delivery(
    tmp_path, capfd, monkeypatch, command, ref, expected_code
):
    from vibe import api

    _create_standard_secret(
        "LOGIN",
        default_field="password",
        fields=[{"name": "username", "sealed": _sealed("username")}],
    )
    _create_standard_secret("SIGNING", kind="keypair", signer_kind="local")
    deliver = Mock()
    for operation in ("run", "fetch", "inject"):
        monkeypatch.setattr(api, f"avault_deliver_{operation}", deliver)
        monkeypatch.setattr(api, f"avault_agent_deliver_{operation}", deliver)
    args = _ns(
        name=ref,
        auth=ref,
        env=[ref],
        command_argv=["python3", "-c", "pass"],
        url="https://api.github.com/user",
        out=str(tmp_path / "login.env"),
        format="dotenv",
    )

    assert getattr(cli, f"cmd_vault_{command}")(args) == 1
    payload = json.loads(capfd.readouterr().err)

    assert payload["code"] == expected_code
    assert payload["help_command"] == f"vibe vault {command} --help"
    if expected_code == "field_not_found":
        assert "password, username" in payload["error"]
    deliver.assert_not_called()
    with cli._open_vault_engine().connect() as conn:
        assert vault_service.list_requests(conn) == []


def test_sign_cli_standard_key_returns_inline_signature_without_request(capfd, monkeypatch):
    from vibe import api

    signature = {"signature": "01" * 64, "recovery_id": 0}
    sign = Mock(return_value=signature)
    monkeypatch.setattr(api, "avault_sign", sign)
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="ETH_KEY",
            kind="keypair",
            signer_kind="local",
            sealed=_sealed("key"),
        )

    assert cli.cmd_vault_sign(_ns(name="ETH_KEY", digest="00" * 32, scheme="ecdsa-secp256k1-recoverable")) == 0
    payload = json.loads(capfd.readouterr().out)

    assert payload["kind"] == "vault_signature"
    assert payload["name"] == "ETH_KEY"
    assert payload["scheme"] == "ecdsa-secp256k1-recoverable"
    assert payload["digest"] == "00" * 32
    assert payload["signature"] == signature
    sign.assert_called_once_with(_sealed("key"), "00" * 32, "ecdsa-secp256k1-recoverable", name="ETH_KEY")
    with cli._open_vault_engine().connect() as conn:
        assert list(conn.execute(vault_requests.select()).mappings()) == []


def test_sign_cli_takes_everything_the_command_offers_for_the_card_when_no_card_is_needed(capfd, monkeypatch):
    """Every Agent is told to give a reason; a Standard key that asks nobody must sign with it all the same."""
    from vibe import api

    signature = {"signature": "01" * 64, "recovery_id": 0}
    monkeypatch.setattr(api, "avault_sign", Mock(return_value=signature))
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="ETH_KEY", kind="keypair", signer_kind="local", sealed=_sealed("key"))

    args = cli.build_parser().parse_args([
        "vault", "sign", "ETH_KEY", "--digest", "00" * 32, "--scheme", "ecdsa-secp256k1-recoverable",
        "--reason", "Sign the test order", "--skill", "trade", "--command", "send order", "--egress", "example.com",
        "--session-id", "ses_sign_reason",
    ])
    assert cli.cmd_vault_sign(args) == 0
    assert json.loads(capfd.readouterr().out)["signature"] == signature


@pytest.mark.parametrize("place", ["delivery", "payload"])
def test_sign_api_keeps_the_reason_when_asking_was_switched_on_in_between(place):
    from vibe import api

    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn, name="ETH_KEY", kind="keypair", signer_kind="local", sealed=_sealed("key"), policy={"always_ask": True},
        )
    payload = {"name": "ETH_KEY", "digest": "00" * 32, "scheme": "ecdsa-secp256k1-recoverable"}
    reason = {"reason": "Sign the test order"}
    result = api.vault_sign({**payload, **(reason if place == "payload" else {"delivery": {"mode": "sign", **reason}})})
    assert result["code"] == "approval_required"
    assert result["request"]["delivery"]["card"]["reason"] == "Sign the test order"


def test_sign_request_and_await_cli_reads_approved_signature_for_always_ask_standard_key(capfd, monkeypatch):
    from vibe import api

    monkeypatch.setattr(api, "avault_sign", Mock(return_value={"signature": "01" * 64, "recovery_id": 0}))
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="ETH_KEY",
            kind="keypair",
            signer_kind="local",
            sealed=_sealed("key"),
            policy={"always_ask": True},
        )

    assert cli.cmd_vault_sign(_ns(name="ETH_KEY", digest="00" * 32, scheme="ecdsa-secp256k1-recoverable")) == 0
    request_payload = json.loads(capfd.readouterr().out)
    assert request_payload["kind"] == "vault_sign_request"
    assert "signature" not in request_payload
    _assert_cli_sign_operation_context(request_payload["request"], name="ETH_KEY")
    request_id = request_payload["request_id"]
    with cli._open_vault_engine().connect() as conn:
        row = conn.execute(vault_requests.select().where(vault_requests.c.id == request_id)).mappings().one()
        assert row["status"] == "pending"
        assert row["callback_status"] is None

    api.vault_sign(
        {
            "name": "ETH_KEY",
            "digest": "00" * 32,
            "scheme": "ecdsa-secp256k1-recoverable",
            "request_id": request_id,
        }
    )

    assert cli.cmd_vault_await(_ns(request_id=request_id)) == 0
    payload = json.loads(capfd.readouterr().out)

    assert payload["kind"] == "vault_request_result"
    assert payload["status"] == "approved"
    assert payload["result"] == {"type": "signature", "signature": {"signature": "01" * 64, "recovery_id": 0}}


def test_sign_request_cli_requires_context_for_protected_keypair(capfd):
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(
            conn,
            name="PROTECTED_ETH_KEY",
            protection="protected",
            kind="keypair",
            signer_kind="local",
            sealed=_sealed("protected-key"),
            public_meta=PROTECTED_SIGNING_PUBLIC_META,
        )

    assert cli.cmd_vault_sign(_ns(name="PROTECTED_ETH_KEY", digest="00" * 32, scheme="ecdsa-secp256k1-recoverable")) == 1
    error = json.loads(capfd.readouterr().err)
    assert error["code"] == "missing_signing_context"

    assert (
        cli.cmd_vault_sign(
            _ns(
                name="PROTECTED_ETH_KEY",
                digest="00" * 32,
                scheme="ecdsa-secp256k1-recoverable",
                signing_context_json=_signing_context_json("00" * 32),
            )
        )
        == 0
    )
    payload = json.loads(capfd.readouterr().out)

    assert payload["kind"] == "vault_sign_request"
    assert payload["request"]["secret_name"] == "PROTECTED_ETH_KEY"
    assert payload["request"]["card"]["protection"] == "protected"
    assert payload["request"]["card"]["grant_options"] == []
    assert payload["request"]["delivery"]["signing_context"] == json.loads(_signing_context_json("00" * 32))
    _assert_cli_sign_operation_context(payload["request"], name="PROTECTED_ETH_KEY")


def test_vault_await_wait_treats_failed_request_as_terminal(capfd):
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="ETH_KEY",
            kind="keypair",
            signer_kind="local",
            sealed=_sealed("key"),
        )
        req = vault_service.create_sign_request(
            conn,
            "ETH_KEY",
            digest="00" * 32,
            scheme="ecdsa-secp256k1-recoverable",
        )
        vault_service.claim_sign_request(
            conn,
            req["id"],
            name="ETH_KEY",
            digest="00" * 32,
            scheme="ecdsa-secp256k1-recoverable",
        )
        vault_service.fail_sign_request(conn, req["id"], reason="avault_failed")

    assert cli.cmd_vault_await(_ns(request_id=req["id"], wait=5)) == 1
    payload = json.loads(capfd.readouterr().err)

    assert payload["code"] == "request_failed"
    assert payload["details"] == {"request_id": req["id"]}


def test_vault_await_wait_keeps_waiting_from_signing_status(capfd, monkeypatch):
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="ETH_KEY",
            kind="keypair",
            signer_kind="local",
            sealed=_sealed("key"),
        )
        req = vault_service.create_sign_request(
            conn,
            "ETH_KEY",
            digest="00" * 32,
            scheme="ecdsa-secp256k1-recoverable",
        )
        vault_service.claim_sign_request(
            conn,
            req["id"],
            name="ETH_KEY",
            digest="00" * 32,
            scheme="ecdsa-secp256k1-recoverable",
        )

    wait_mock = Mock(
        return_value={
            "request": {"id": req["id"], "status": "approved"},
            "result": {"type": "signature", "signature": {"signature": "01" * 64, "recovery_id": 0}},
        }
    )
    monkeypatch.setattr(cli, "_wait_for_vault_request", wait_mock)

    assert cli.cmd_vault_await(_ns(request_id=req["id"], wait=5)) == 0
    payload = json.loads(capfd.readouterr().out)

    wait_mock.assert_called_once_with(req["id"], timeout=5.0)
    assert payload["status"] == "approved"
    assert payload["result"] == {"type": "signature", "signature": {"signature": "01" * 64, "recovery_id": 0}}


# As much of `avault deliver run` as decides who gets which input: with --request-pipe the request
# comes by that pipe and the command has stdin; without it the request is on stdin, the command has none.
_AVAULT_RUN = r"""
import json, os, subprocess, sys
options = sys.argv[sys.argv.index("run") + 1:sys.argv.index("--")]
command = sys.argv[sys.argv.index("--") + 1:]
if options:
    number = int(options[1])
    if os.name == "nt":
        import msvcrt
        number = msvcrt.open_osfhandle(number, os.O_RDONLY)
    request = os.fdopen(number, "rb").read()
else:
    request = sys.stdin.buffer.read()
env = dict(os.environ, **{secret["env"]: "made-up" for secret in json.loads(request)})
sys.exit(subprocess.run(command, env=env, stdin=None if options else subprocess.DEVNULL).returncode)
"""


def _run_for_real(tmp_path, monkeypatch, *, version, given, sealed):
    """`vibe vault run` with real processes; returns what its command read from stdin."""
    from core.avault_verification import VerifiedAvaultLaunch
    from vibe import api

    script, source, seen = tmp_path / "avault.py", tmp_path / "input", tmp_path / "seen"
    script.write_text(_AVAULT_RUN)
    source.write_bytes(given)
    monkeypatch.setattr(api, "_prepare_verified_avault_launch", lambda **_: VerifiedAvaultLaunch(
        exec_path=sys.executable, exec_dir="", source_path=sys.executable, resolved_source_path=sys.executable,
        version=version, sha256="a" * 64, size=1, target="linux-x64"))
    monkeypatch.setattr(api, "_avault_args", lambda args: [str(script), *args])
    _create_standard_secret("SRC_KEY", sealed=sealed)
    command = [sys.executable, "-c", "import os, sys; assert os.environ['TOKEN'] == 'made-up'; "
               "open(sys.argv[1], 'wb').write(sys.stdin.buffer.read()); sys.exit(17)", str(seen)]
    kept = os.dup(0)
    with source.open("rb") as stdin:
        os.dup2(stdin.fileno(), 0)
        try:
            assert cli.cmd_vault_run(_ns(env=["TOKEN=SRC_KEY"], command_argv=command)) == 17
        finally:
            os.dup2(kept, 0)
            os.close(kept)
    return seen.read_bytes()


@pytest.mark.parametrize("version,input_arrives", [("0.1.24", True), ("0.1.23", False)])
@pytest.mark.parametrize("given", [b"", b'[{"env": "OTHER"}]\n\x00\x1a\xff', b"x" * 300_000])
def test_run_leaves_the_commands_input_to_it(tmp_path, monkeypatch, version, input_arrives, given):
    """What is piped into `vibe vault run` reaches the command, whatever it holds."""
    seen = _run_for_real(tmp_path, monkeypatch, version=version, given=given, sealed=_sealed("run"))
    assert seen == (given if input_arrives else b"")


@pytest.mark.parametrize("version", ["0.1.24", "0.1.23"])
def test_run_hands_over_a_request_longer_than_a_pipe_holds(tmp_path, monkeypatch, version):
    sealed = replace(_sealed("run"), ciphertext="c" * 400_000)
    given = b"x" * 300_000
    seen = _run_for_real(tmp_path, monkeypatch, version=version, given=given, sealed=sealed)
    assert seen == (given if version == "0.1.24" else b"")


def test_run_without_standard_streams_sends_the_request_as_before(monkeypatch):
    """Started with its stdin closed there is no input to keep, and a new pipe could get its number."""
    from vibe import api

    kept = os.dup(0)
    os.close(0)
    try:
        assert not api._standard_streams_open()
    finally:
        os.dup2(kept, 0)
        os.close(kept)
    assert api._standard_streams_open()


def test_run_calls_avault_with_env_mapping_and_records_delivery(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("SRC_KEY", sealed=_sealed("run"))
    deliver = Mock(return_value=0)
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(env=["LOCAL_NAME=SRC_KEY"], command_argv=["python3", "-c", "pass"]))
    assert code == 0
    deliver.assert_called_once_with(
        [{"name": "SRC_KEY", "env": "LOCAL_NAME", "envelope": _sealed("run"), "tier": "standard"}],
        ["python3", "-c", "pass"],
        spawn=ANY,
    )
    secret = _secret_meta("SRC_KEY")
    assert secret["use_count"] == 1
    assert secret["last_used_at"] is not None


def test_run_canonicalizes_default_alias_and_delivers_extra_field(tmp_path, capfd, monkeypatch):
    from vibe import api

    _create_standard_secret(
        "GITHUB_LOGIN",
        sealed=_sealed("password"),
        default_field="password",
        fields=[{"name": "username", "sealed": _sealed("username")}],
    )
    deliver = Mock(return_value=0)
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    assert cli.cmd_vault_run(
        _ns(
            env=["GITHUB_LOGIN.password", "GITHUB_LOGIN.username"],
            command_argv=["python3", "-c", "pass"],
        )
    ) == 0

    assert deliver.call_args.args[0] == [
        {
            "name": "GITHUB_LOGIN",
            "env": "GITHUB_LOGIN_PASSWORD",
            "envelope": _sealed("password"),
            "tier": "standard",
        },
        {
            "name": "GITHUB_LOGIN.username",
            "env": "GITHUB_LOGIN_USERNAME",
            "envelope": _sealed("username"),
            "tier": "standard",
        },
    ]


def test_completed_run_audits_snapshot_fields_removed_or_renamed_during_child(capfd, monkeypatch):
    from vibe import api

    _create_standard_secret("LOGIN", default_field="password", fields=[{"name": "username", "sealed": _sealed("user")}])
    _create_standard_secret("OTHER", fields=[{"name": "token", "sealed": _sealed("token")}])

    def finish_run(secrets, command, *, spawn):
        assert {entry["name"] for entry in secrets} == {"LOGIN", "LOGIN.username", "OTHER.token"}
        with cli._open_vault_engine().begin() as conn:
            vault_service.remove_secret_field(conn, "LOGIN", "username")
            vault_service.update_secret_metadata(conn, "LOGIN", default_field="credential")
        return {"exit_code": 0, "delivered": True}

    monkeypatch.setattr(api, "avault_deliver_run", finish_run)
    assert cli.cmd_vault_run(_ns(env=["LOGIN", "LOGIN.username", "OTHER.token"], command_argv=["python3", "-c", "pass"])) == 0
    with cli._open_vault_engine().connect() as conn:
        assert vault_service.get_secret_meta(conn, "LOGIN")["use_count"] == 1
        assert vault_service.get_secret_meta(conn, "OTHER")["use_count"] == 1
        delivered = {
            event["secret_name"]: json.loads(event["delivery"])["fields"]
            for event in vault_service.list_audit(conn)
            if event["event"] == "delivered"
        }
        assert delivered == {"LOGIN": ["password", "username"], "OTHER": ["token"]}


def test_run_rejects_alias_collision_after_record_canonicalization(capfd, monkeypatch):
    from vibe import api

    _create_standard_secret(
        "GITHUB_LOGIN",
        default_field="password",
        fields=[{"name": "username", "sealed": _sealed("username")}],
    )
    deliver = Mock()
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(
        _ns(
            env=["PASSWORD=GITHUB_LOGIN", "EXPLICIT=GITHUB_LOGIN.password"],
            command_argv=["python3", "-c", "pass"],
        )
    )
    payload = json.loads(capfd.readouterr().err)

    assert code == 1
    assert payload["code"] == "conflicting_env_alias"
    deliver.assert_not_called()


def test_run_dedupes_default_refs_with_the_same_env_alias(capfd, monkeypatch):
    from vibe import api

    _create_standard_secret("LOGIN", default_field="password")
    deliver = Mock(return_value=0)
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    assert cli.cmd_vault_run(
        _ns(
            env=["PASSWORD=LOGIN,PASSWORD=LOGIN.password"],
            command_argv=["python3", "-c", "pass"],
        )
    ) == 0
    assert deliver.call_args.args[0] == [
        {"name": "LOGIN", "env": "PASSWORD", "envelope": _sealed(), "tier": "standard"}
    ]


def test_run_expands_tags_and_skill_tags_as_union(capfd, monkeypatch):
    from vibe import api

    _create_standard_secret("A_KEY", sealed=_sealed("a"), tags=["deploy"])
    _create_standard_secret("B_KEY", sealed=_sealed("b"), tags=["skill:deploy"])
    _create_standard_secret("C_KEY", sealed=_sealed("c"), tags=["deploy", "skill:deploy"])
    deliver = Mock(return_value=0)
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(tag=["deploy"], skill=["deploy"], command_argv=["python3", "-c", "pass"]))

    assert code == 0
    delivered = {item["name"]: item["env"] for item in deliver.call_args.args[0]}
    assert delivered == {"A_KEY": "A_KEY", "B_KEY": "B_KEY", "C_KEY": "C_KEY"}


@pytest.mark.parametrize("selector", [{"tag": ["deploy"]}, {"skill": ["release"]}])
def test_run_tag_and_skill_select_every_field(capfd, monkeypatch, selector):
    from vibe import api

    _create_standard_secret(
        "DEPLOY_LOGIN",
        sealed=_sealed("password"),
        default_field="password",
        fields=[{"name": "username", "sealed": _sealed("username")}],
        tags=["deploy", "skill:release"],
    )
    deliver = Mock(return_value=0)
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    assert cli.cmd_vault_run(
        _ns(**selector, command_argv=["python3", "-c", "pass"])
    ) == 0

    assert deliver.call_args.args[0] == [
        {
            "name": "DEPLOY_LOGIN",
            "env": "DEPLOY_LOGIN",
            "envelope": _sealed("password"),
            "tier": "standard",
        },
        {
            "name": "DEPLOY_LOGIN.username",
            "env": "DEPLOY_LOGIN_USERNAME",
            "envelope": _sealed("username"),
            "tier": "standard",
        },
    ]


def test_run_skill_selects_skill_link_mirror_tag(monkeypatch):
    from vibe import api

    _create_standard_secret("LINKED_KEY", sealed=_sealed("linked"))
    with cli._open_vault_engine().begin() as conn:
        vault_service.link_secret_to_skills(conn, "LINKED_KEY", ["deploy"])
    deliver = Mock(return_value=0)
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(skill=["deploy"], command_argv=["python3", "-c", "pass"]))

    assert code == 0
    assert deliver.call_args.args[0] == [
        {"name": "LINKED_KEY", "env": "LINKED_KEY", "envelope": _sealed("linked"), "tier": "standard"}
    ]


@pytest.mark.parametrize("selector", [{"tag": ["missing"]}, {"skill": ["missing"]}])
def test_run_reports_empty_tag_or_skill_selector(capfd, selector):
    code = cli.cmd_vault_run(_ns(**selector, command_argv=["python3", "-c", "pass"]))
    payload = json.loads(capfd.readouterr().err)

    assert code == 1
    assert payload["code"] == "no_matching_secrets"
    assert payload["help_command"] == "vibe vault run --help"


def test_run_rejects_conflicting_alias_from_tag_selection(capfd, monkeypatch):
    from vibe import api

    _create_standard_secret("DEPLOY_KEY", tags=["deploy"])
    deliver = Mock()
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(env=["LOCAL=DEPLOY_KEY"], tag=["deploy"], command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "conflicting_env_alias"
    deliver.assert_not_called()


def test_run_rejects_keypair_before_avault_delivery(capfd, monkeypatch):
    from vibe import api

    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="ETH_KEY", sealed=_sealed("eth"), kind="keypair", signer_kind="local")
    deliver = Mock()
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(env=["ETH_KEY"], command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "keypair_not_value_deliverable"
    deliver.assert_not_called()


def test_run_rejects_tag_selected_keypair_with_sign_hint(capfd, monkeypatch):
    from vibe import api

    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="ETH_KEY",
            sealed=_sealed("eth"),
            kind="keypair",
            signer_kind="local",
            tags=["deploy"],
        )
    deliver = Mock()
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(tag=["deploy"], command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()
    payload = json.loads(captured.err)

    assert code == 1
    assert payload["code"] == "keypair_not_value_deliverable"
    assert "vibe vault sign" in payload["hint"]
    deliver.assert_not_called()


def test_run_delivers_protected_secret_under_agent_grant(tmp_path, capfd, monkeypatch):
    from vibe import api

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", "caller-pythonpath")
    monkeypatch.setenv("AWS_PROFILE", "caller-profile")
    monkeypatch.setenv("LOCAL_NAME", "stale-caller-secret")
    monkeypatch.setattr(cli.sys, "stdin", type("FakeStdin", (), {"buffer": io.BytesIO(b"caller stdin\n")})())
    grant = _set_protected_grant("PROTECTED_KEY")

    def _deliver(**kwargs):
        command = kwargs["command"]
        stdout_path = command[6]
        stderr_path = command[7]
        stdin_path = command[8]
        env_path = command[9]
        keep_env_path = command[10]
        env_payload = json.loads(Path(env_path).read_text(encoding="utf-8"))
        assert env_payload["v"] == 1
        assert env_payload["env"]["PYTHONPATH"] == "caller-pythonpath"
        assert env_payload["env"]["AWS_PROFILE"] == "caller-profile"
        assert "LOCAL_NAME" not in env_payload["env"]
        assert Path(keep_env_path).read_text() == "LOCAL_NAME\n"
        assert Path(stdin_path).read_bytes() == b"caller stdin\n"
        with open(stdout_path, "wb", buffering=0) as stdout:
            stdout.write(b"protected out\n")
        with open(stderr_path, "wb", buffering=0) as stderr:
            stderr.write(b"protected err\n")
        return {"exit_code": 0}

    deliver = Mock(side_effect=_deliver)
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(env=["LOCAL_NAME=PROTECTED_KEY"], command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()

    assert code == 0
    assert "protected out\n" in captured.out
    assert "protected err\n" in captured.err
    deliver.assert_called_once()
    assert deliver.call_args.kwargs["grant_id"] == grant["id"]
    assert deliver.call_args.kwargs["context"] == {"session_id": grant.get("session_id"), "purpose": "run"}
    assert deliver.call_args.kwargs["secrets"] == [
        {"name": "PROTECTED_KEY", "env": "LOCAL_NAME", "envelope": protected_envelope(_sealed("protected")), "tier": "protected"}
    ]
    command = deliver.call_args.kwargs["command"]
    assert command[:5] == [cli._trampoline_python_executable(), "-I", "-S", "-B", "-c"]
    assert "eval(" not in command[5]
    assert "os.execvpe(" in command[5]
    assert command[11:] == [
        str(tmp_path),
        shutil.which("python3") or "python3",
        "-c",
        "pass",
    ]
    assert "value" not in repr(deliver.call_args.kwargs)
    with cli._open_vault_engine().connect() as conn:
        assert vault_service.get_secret_meta(conn, "PROTECTED_KEY")["use_count"] == 1


def test_run_reports_fifo_bridge_errors(capfd, monkeypatch):
    from vibe import api

    _set_protected_grant("PROTECTED_KEY")
    monkeypatch.setattr(
        cli,
        "_AgentRunOutputBridge",
        Mock(side_effect=cli.TaskCliError("protected run FIFOs are unsupported", code="unsupported_platform")),
    )
    deliver = Mock()
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(env=["PROTECTED_KEY"], command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "unsupported_platform"
    deliver.assert_not_called()


def test_run_allows_tty_stdio_for_protected_delivery(tmp_path, monkeypatch):
    from vibe import api

    monkeypatch.chdir(tmp_path)

    class TtyBytes(io.BytesIO):
        def isatty(self):
            return True

    fake_stdin = type("FakeStdin", (), {"buffer": TtyBytes(), "isatty": lambda self: True})()
    fake_stdout = type("FakeStdout", (), {"buffer": TtyBytes(), "isatty": lambda self: True})()
    fake_stderr = type("FakeStderr", (), {"buffer": TtyBytes(), "isatty": lambda self: True})()
    monkeypatch.setattr(cli.sys, "stdin", fake_stdin)
    monkeypatch.setattr(cli.sys, "stdout", fake_stdout)
    monkeypatch.setattr(cli.sys, "stderr", fake_stderr)
    _set_protected_grant("PROTECTED_KEY")
    deliver = Mock(return_value={"exit_code": 0})
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_agent_release", Mock(return_value={"released": True}))
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    assert cli.cmd_vault_run(_ns(env=["PROTECTED_KEY"], command_argv=["python3", "-c", "pass"])) == 0
    deliver.assert_called_once()


def test_agent_run_trampoline_clears_agent_environment(tmp_path):
    env_file = tmp_path / "env.json"
    stdout = tmp_path / "stdout"
    stderr = tmp_path / "stderr"
    stdin = tmp_path / "stdin"
    keep_env = tmp_path / "keep-env"
    keep_env.write_text("SECRET\n")
    command = cli._agent_run_command(
        ["python3", "-c", "pass"],
        stdout_path=str(stdout),
        stderr_path=str(stderr),
        stdin_path=str(stdin),
        env_path=str(env_file),
        keep_env_path=str(keep_env),
    )

    assert command[:5] == [cli._trampoline_python_executable(), "-I", "-S", "-B", "-c"]
    assert "eval(" not in command[5]
    assert "stat.S_ISFIFO" in command[5]
    assert "O_NOFOLLOW" in command[5]
    assert "SIGPIPE" in command[5]
    assert "os.execvpe(" in command[5]


def test_agent_run_stdin_polling_uses_stdlib_select(monkeypatch):
    source = type("FdSource", (), {"fileno": lambda self: 10})()
    called = Mock(return_value=([10], [], []))
    monkeypatch.setattr(cli.select_module, "select", called)
    read = Mock(return_value=b"stdin chunk")
    monkeypatch.setattr(cli.os, "read", read)

    chunk = cli._AgentRunOutputBridge._read_stdin_chunk(source, threading.Event())

    assert chunk == b"stdin chunk"
    called.assert_called_once()
    read.assert_called_once_with(10, 8192)


def test_bridge_env_payload_filters_invalid_and_excluded_entries():
    payload = json.loads(
        cli._bridge_env_payload(
            {"KEEP": "ok", "BAD-NAME": "no", "SECRET": "old", "NUL_VAL": "a\x00b", "OPTIND": "MANIFEST=42"},
            exclude={"SECRET"},
        ).decode("utf-8")
    )

    assert payload == {"v": 1, "env": {"KEEP": "ok", "OPTIND": "MANIFEST=42"}}


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Unix FIFO bridge test")
def test_agent_run_output_bridge_preserves_caller_env_and_injected_secret_over_fifo(tmp_path, monkeypatch):
    """End-to-end offline proof through the real FIFO bridge and isolated Python trampoline.

    Regresses the macOS /bin/sh (bash 3.2) bug where `. "$env_file"` on a FIFO
    read 0 bytes and silently dropped AVIBE_SESSION_ID, PATH, and HOME, and
    proves immunity to PATH-shadowed shell utilities, reserved alias collisions,
    and Bash special-variable assignments (OPTIND/GROUPS/UID).
    """
    child_dir = tmp_path / "workdir"
    child_dir.mkdir()
    marker_file = tmp_path / "must-not-exist"

    # Put shadowed fake sh/cat/env/grep/sed ahead of system PATH to prove the
    # bridge never executes caller PATH utilities before the child runs.
    shadow_bin = tmp_path / "shadow-bin"
    shadow_bin.mkdir()
    for tool in ("sh", "cat", "env", "grep", "sed"):
        fake = shadow_bin / tool
        fake.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker_file))}\nexit 99\n", encoding="utf-8")
        fake.chmod(0o755)
    # Plant shadowed Python stdlib/site modules in PYTHONPATH; -I -S -B must ignore both.
    (shadow_bin / "json.py").write_text(
        f"open({str(marker_file)!r}, 'a', encoding='utf-8').write('json\\n')\nraise RuntimeError('shadowed json')\n",
        encoding="utf-8",
    )
    (shadow_bin / "sitecustomize.py").write_text(
        f"open({str(marker_file)!r}, 'a', encoding='utf-8').write('sitecustomize\\n')\n",
        encoding="utf-8",
    )
    shadowed_path = f"{shadow_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"
    monkeypatch.setenv("PATH", shadowed_path)

    special_val = f"a'b \"c\" $(touch {marker_file}) `touch {marker_file}` line1\nline2\n"
    large_val = "z" * 80_000
    caller_env = {
        "AVIBE_SESSION_ID": "ses_caller_fake_01",
        "PATH": shadowed_path,
        "HOME": str(tmp_path / "fake-home"),
        "SPECIAL_CHARS": special_val,
        "LARGE_VALUE": large_val,
        "UID": "501",
        "PPID": "1234",
        "GROUPS": "staff",
        "OPTIND": "MANIFEST=42",
        "MANIFEST": "stale-caller-manifest",
        "__avibe_vr_script": "stale-caller-reserved",
    }
    child_code = (
        "import json, os, sys; "
        "data = sys.stdin.read(); "
        "print(json.dumps({"
        "'session_id': os.environ.get('AVIBE_SESSION_ID'), "
        "'manifest': os.environ.get('MANIFEST'), "
        "'reserved_alias': os.environ.get('__avibe_vr_script'), "
        "'optind': os.environ.get('OPTIND'), "
        "'groups': os.environ.get('GROUPS'), "
        "'uid': os.environ.get('UID'), "
        "'home': os.environ.get('HOME'), "
        "'special': os.environ.get('SPECIAL_CHARS'), "
        "'large_len': len(os.environ.get('LARGE_VALUE', '')), "
        "'stale_agent': os.environ.get('STALE_AGENT_ONLY'), "
        "'cwd': os.getcwd(), "
        "'stdin': data"
        "}))"
    )
    out_buf = io.BytesIO()
    err_buf = io.BytesIO()
    in_buf = io.BytesIO(b"hello-from-caller-stdin")

    with cli._AgentRunOutputBridge(
        out_buf,
        err_buf,
        stdin=in_buf,
        env_exclude={"MANIFEST", "__avibe_vr_script"},
        env=caller_env,
    ) as bridge:
        cmd = cli._agent_run_command(
            [sys.executable, "-c", child_code],
            cwd=str(child_dir),
            stdout_path=str(bridge.stdout_path),
            stderr_path=str(bridge.stderr_path),
            stdin_path=str(bridge.stdin_path),
            env_path=str(bridge.env_path),
            keep_env_path=str(bridge.keep_env_path),
        )
        # Simulate the resident agent spawning the trampoline with only its own
        # stale env + the injected secrets (and hostile PYTHONPATH ignored by -I).
        proc = subprocess.run(
            cmd,
            env={
                "MANIFEST": "injected-manifest-value",
                "__avibe_vr_script": "injected-reserved-value",
                "STALE_AGENT_ONLY": "drop-me",
                "PYTHONPATH": str(shadow_bin),
            },
            capture_output=True,
            timeout=15,
            check=False,
        )

    assert proc.returncode == 0, (out_buf.getvalue(), err_buf.getvalue(), proc.stderr)
    assert err_buf.getvalue() == b""
    assert not marker_file.exists()
    payload = json.loads(out_buf.getvalue().decode("utf-8"))
    assert payload["session_id"] == "ses_caller_fake_01"
    assert payload["manifest"] == "injected-manifest-value"
    assert payload["reserved_alias"] == "injected-reserved-value"
    assert payload["optind"] == "MANIFEST=42"
    assert payload["groups"] == "staff"
    assert payload["uid"] == "501"
    assert payload["home"] == str(tmp_path / "fake-home")
    assert payload["special"] == special_val
    assert payload["large_len"] == 80_000
    assert payload["stale_agent"] is None
    assert Path(payload["cwd"]).resolve() == child_dir.resolve()
    assert payload["stdin"] == "hello-from-caller-stdin"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Unix FIFO bridge test")
def test_agent_run_output_bridge_empty_env_and_fail_closed_controls(tmp_path):
    out_buf = io.BytesIO()
    err_buf = io.BytesIO()
    with cli._AgentRunOutputBridge(
        out_buf,
        err_buf,
        stdin=io.BytesIO(b""),
        env_exclude={"FAKE_SECRET"},
        env={},
    ) as bridge:
        cmd = cli._agent_run_command(
            [sys.executable, "-c", "import os; print(os.environ.get('FAKE_SECRET', ''))"],
            cwd=str(tmp_path),
            stdout_path=str(bridge.stdout_path),
            stderr_path=str(bridge.stderr_path),
            stdin_path=str(bridge.stdin_path),
            env_path=str(bridge.env_path),
            keep_env_path=str(bridge.keep_env_path),
        )
        proc = subprocess.run(cmd, env={"FAKE_SECRET": "only-secret"}, capture_output=True, timeout=10, check=False)

    assert proc.returncode == 0, err_buf.getvalue()
    assert out_buf.getvalue().decode("utf-8").strip() == "only-secret"

    # 1. Ordinary file as env_path fails closed with exit 125.
    plain_env_file = tmp_path / "plain-env.json"
    plain_env_file.write_text('{"v":1,"env":{"EVIL":"1"}}', encoding="utf-8")
    with cli._AgentRunOutputBridge(io.BytesIO(), io.BytesIO(), stdin=io.BytesIO(b""), env_exclude={"FAKE_SECRET"}, env={}) as bridge:
        cmd = cli._agent_run_command(
            [sys.executable, "-c", "pass"],
            cwd=str(tmp_path),
            stdout_path=str(bridge.stdout_path),
            stderr_path=str(bridge.stderr_path),
            stdin_path=str(bridge.stdin_path),
            env_path=str(plain_env_file),
            keep_env_path=str(bridge.keep_env_path),
        )
        assert subprocess.run(cmd, env={"FAKE_SECRET": "x"}, capture_output=True, timeout=10, check=False).returncode == 125

    # 2. Symlink to a real FIFO as env_path fails closed with exit 125 (O_NOFOLLOW).
    with cli._AgentRunOutputBridge(io.BytesIO(), io.BytesIO(), stdin=io.BytesIO(b""), env_exclude={"FAKE_SECRET"}, env={}) as bridge:
        env_link = tmp_path / "env-symlink.json"
        env_link.symlink_to(bridge.env_path)
        cmd = cli._agent_run_command(
            [sys.executable, "-c", "pass"],
            cwd=str(tmp_path),
            stdout_path=str(bridge.stdout_path),
            stderr_path=str(bridge.stderr_path),
            stdin_path=str(bridge.stdin_path),
            env_path=str(env_link),
            keep_env_path=str(bridge.keep_env_path),
        )
        assert subprocess.run(cmd, env={"FAKE_SECRET": "x"}, capture_output=True, timeout=10, check=False).returncode == 125

    # 3. Truncated JSON payload over a real FIFO fails closed with exit 125.
    truncated_fifo = tmp_path / "truncated-env.json"
    os.mkfifo(truncated_fifo, 0o600)
    def _write_truncated():
        fd = os.open(truncated_fifo, os.O_WRONLY)
        os.write(fd, b'{"v":1,"env":{"A":"unterminated')
        os.close(fd)
    writer = threading.Thread(target=_write_truncated, daemon=True)
    writer.start()
    with cli._AgentRunOutputBridge(io.BytesIO(), io.BytesIO(), stdin=io.BytesIO(b""), env_exclude={"FAKE_SECRET"}, env={}) as bridge:
        cmd = cli._agent_run_command(
            [sys.executable, "-c", "pass"],
            cwd=str(tmp_path),
            stdout_path=str(bridge.stdout_path),
            stderr_path=str(bridge.stderr_path),
            stdin_path=str(bridge.stdin_path),
            env_path=str(truncated_fifo),
            keep_env_path=str(bridge.keep_env_path),
        )
        assert subprocess.run(cmd, env={"FAKE_SECRET": "x"}, capture_output=True, timeout=10, check=False).returncode == 125
    writer.join(timeout=2)

    # 4. Missing expected kept secret in resident-agent env fails closed with exit 125 (child never runs).
    marker = tmp_path / "missing-secret-ran"
    with cli._AgentRunOutputBridge(io.BytesIO(), io.BytesIO(), stdin=io.BytesIO(b""), env_exclude={"FAKE_SECRET"}, env={}) as bridge:
        cmd = cli._agent_run_command(
            [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"],
            cwd=str(tmp_path),
            stdout_path=str(bridge.stdout_path),
            stderr_path=str(bridge.stderr_path),
            stdin_path=str(bridge.stdin_path),
            env_path=str(bridge.env_path),
            keep_env_path=str(bridge.keep_env_path),
        )
        assert subprocess.run(cmd, env={}, capture_output=True, timeout=10, check=False).returncode == 125
    assert not marker.exists()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Unix FIFO bridge test")
def test_trampoline_interpreter_ignores_pythonexecutable_override(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONEXECUTABLE", "/usr/bin/true")
    monkeypatch.setattr(cli.sys, "executable", "/usr/bin/true")
    resolved = cli._trampoline_python_executable()
    assert resolved != "/usr/bin/true"
    assert Path(resolved).is_file()
    cmd = cli._agent_run_command(["/bin/sh", "-c", "true"], cwd=str(tmp_path))
    assert cmd[:5] == [resolved, "-I", "-S", "-B", "-c"]

    # Non-darwin/non-linux fallback rejects PYTHONEXECUTABLE explicitly.
    monkeypatch.setattr(cli.sys, "platform", "freebsd14")
    with pytest.raises(cli.TaskCliError) as exc_info:
        cli._trampoline_python_executable()
    assert exc_info.value.code == "vault_bridge_error"


@pytest.mark.parametrize(
    "bad_alias",
    [
        "__PYVENV_LAUNCHER__",
        "LC_CTYPE",
        "__CF_USER_TEXT_ENCODING",
        "LC_ALL",
        "LANG",
        "PYTHONHOME",
        "PYTHONEXECUTABLE",
        "DYLD_INSERT_LIBRARIES",
        "LD_PRELOAD",
    ],
)
def test_run_rejects_interpreter_sensitive_protected_env_aliases(bad_alias, capfd, monkeypatch):
    from vibe import api

    _set_protected_grant("PROTECTED_KEY")
    deliver = Mock()
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(env=[f"{bad_alias}=PROTECTED_KEY"], command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "unsupported_env_alias"
    deliver.assert_not_called()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Unix FIFO bridge test")
def test_agent_run_trampoline_restores_default_sigpipe_for_child(tmp_path):
    if not Path("/bin/sh").is_file():
        pytest.skip("requires /bin/sh")
    out_buf = io.BytesIO()
    err_buf = io.BytesIO()
    # Use a nested /bin/sh write to a closed pipe (portable across macOS bash and Linux dash;
    # avoids uutils/rust-coreutils printf). With SIG_DFL restored, the nested shell dies on
    # SIGPIPE (status 141 = 128 + 13) instead of receiving EPIPE (status 1) under SIG_IGN.
    script = '( sleep 0.05; /bin/sh -c "echo x"; echo "STATUS:$?" >&2 ) | true'
    with cli._AgentRunOutputBridge(
        out_buf,
        err_buf,
        stdin=io.BytesIO(b""),
        env_exclude={"FAKE_SECRET"},
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    ) as bridge:
        cmd = cli._agent_run_command(
            ["/bin/sh", "-c", script],
            cwd=str(tmp_path),
            stdout_path=str(bridge.stdout_path),
            stderr_path=str(bridge.stderr_path),
            stdin_path=str(bridge.stdin_path),
            env_path=str(bridge.env_path),
            keep_env_path=str(bridge.keep_env_path),
        )
        proc = subprocess.run(cmd, env={"FAKE_SECRET": "x"}, capture_output=True, timeout=15, check=False)

    assert proc.returncode == 0
    # 128 + 13 (SIGPIPE) = 141, matching direct execution rather than Python's SIG_IGN (status 0).
    assert err_buf.getvalue().decode("utf-8").strip() == "STATUS:141"


def _set_protected_one_shot_grant(name: str, *, session_id: str = "ses_int_01") -> dict:
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name=name, protection="protected", sealed=_sealed("protected"))
        req = vault_service.create_access_request(
            conn,
            name,
            purpose="run",
            requester={"source": "cli", "session_id": session_id},
            delivery={"session_id": session_id, "mode": "run"},
        )
        option = req["card"]["grant_options"][0]
        return vault_service.create_grant(
            conn,
            member_names=option["member_snapshot"],
            source_selector=option["source_selector"],
            purpose=option["purpose"],
            session_id=session_id,
            request_id=req["id"],
            grant_duration=vault_service.GRANT_DURATION_ONE_TIME,
        )


@pytest.mark.parametrize(
    ("trigger", "expected_code"),
    [
        ("sigint", 130),
        ("sigterm", 143),
    ],
)
def test_run_consumes_protected_one_shot_grant_when_interrupted_after_handoff(
    trigger, expected_code, tmp_path, monkeypatch
):
    import signal as signal_module
    from vibe import api

    if trigger == "sigterm" and not hasattr(signal_module, "SIGTERM"):
        pytest.skip("SIGTERM unavailable")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_int_01")
    grant = _set_protected_one_shot_grant("PROTECTED_INT_AFTER")
    release_mock = Mock(return_value={"released": True})
    monkeypatch.setattr(api, "avault_agent_release", release_mock)
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    def _interrupt_during_handoff(**_kwargs):
        if trigger == "sigint":
            raise KeyboardInterrupt
        signal_module.raise_signal(signal_module.SIGTERM)
        return {"exit_code": 0}

    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock(side_effect=_interrupt_during_handoff))
    prev_term = signal_module.getsignal(signal_module.SIGTERM) if hasattr(signal_module, "SIGTERM") else None

    code = cli.cmd_vault_run(_ns(env=["PROTECTED_INT_AFTER"], command_argv=["python3", "-c", "pass"]))

    assert code == expected_code
    if hasattr(signal_module, "SIGTERM"):
        assert signal_module.getsignal(signal_module.SIGTERM) == prev_term
    with cli._open_vault_engine().connect() as conn:
        active = vault_service.list_grants(conn, status="active", session_id="ses_int_01")
        assert all(row["id"] != grant["id"] for row in active)
        expired = vault_service.list_grants(conn, status="expired", session_id="ses_int_01")
        assert any(row["id"] == grant["id"] for row in expired)


@pytest.mark.parametrize(
    ("trigger", "expected_code"),
    [
        ("sigint", 130),
        ("sigterm", 143),
    ],
)
def test_run_releases_protected_one_shot_grant_when_interrupted_before_handoff(
    trigger, expected_code, tmp_path, monkeypatch
):
    import signal as signal_module
    from vibe import api

    if trigger == "sigterm" and not hasattr(signal_module, "SIGTERM"):
        pytest.skip("SIGTERM unavailable")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_int_01")
    grant = _set_protected_one_shot_grant("PROTECTED_INT_BEFORE")
    deliver = Mock(return_value={"exit_code": 0})
    release_mock = Mock(return_value={"released": True})
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_agent_release", release_mock)
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    def _interrupt_before_handoff(*_args, **_kwargs):
        if trigger == "sigint":
            raise KeyboardInterrupt
        signal_module.raise_signal(signal_module.SIGTERM)

    monkeypatch.setattr(cli, "_check_vault_temporary_handoff", _interrupt_before_handoff)

    code = cli.cmd_vault_run(_ns(env=["PROTECTED_INT_BEFORE"], command_argv=["python3", "-c", "pass"]))

    assert code == expected_code
    deliver.assert_not_called()
    release_mock.assert_not_called()
    with cli._open_vault_engine().connect() as conn:
        active = vault_service.list_grants(conn, status="active", session_id="ses_int_01")
        matched = [row for row in active if row["id"] == grant["id"]]
        assert len(matched) == 1
        assert matched[0]["status"] == "active"


def test_run_releases_unused_one_shot_grant_when_trampoline_interpreter_fails(tmp_path, capfd, monkeypatch):
    from vibe import api

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_int_01")
    grant = _set_protected_one_shot_grant("PROTECTED_BRIDGE_ERR")
    deliver = Mock()
    release_mock = Mock()
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_agent_release", release_mock)
    monkeypatch.setattr(api, "avault_deliver_run", Mock())
    monkeypatch.setattr(
        cli,
        "_trampoline_python_executable",
        Mock(side_effect=cli.TaskCliError("no interpreter", code="vault_bridge_error")),
    )

    code = cli.cmd_vault_run(_ns(env=["PROTECTED_BRIDGE_ERR"], command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "vault_bridge_error"
    deliver.assert_not_called()
    release_mock.assert_not_called()
    with cli._open_vault_engine().connect() as conn:
        active = vault_service.list_grants(conn, status="active", session_id="ses_int_01")
        matched = [row for row in active if row["id"] == grant["id"]]
        assert len(matched) == 1
        assert matched[0]["status"] == "active"


def test_run_rollback_does_not_release_concurrent_callers_one_shot_reservation(tmp_path, monkeypatch):
    import contextlib
    from vibe import api

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_int_01")
    grant = _set_protected_one_shot_grant("PROTECTED_ROLLBACK")
    _create_standard_secret("STD_FAIL")
    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock())
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    original_tx = cli._vault_delivery_transaction

    @contextlib.contextmanager
    def _tx_with_concurrent_caller_b(engine, captures):
        try:
            with original_tx(engine, captures) as conn:
                yield conn
        except BaseException:
            # Transaction rolled back; simulate caller B immediately reserving the now-active grant.
            with engine.begin() as conn_b:
                reserved_b = vault_service.find_active_grant_for_secrets(
                    conn_b,
                    ["PROTECTED_ROLLBACK"],
                    session_id="ses_int_01",
                    purpose="run",
                    reserve_one_shot=True,
                )
                assert reserved_b is not None and reserved_b["id"] == grant["id"]
            raise

    monkeypatch.setattr(cli, "_vault_delivery_transaction", _tx_with_concurrent_caller_b)
    monkeypatch.setattr(
        vault_service,
        "resolve_secret_access",
        Mock(side_effect=RuntimeError("boom inside transaction")),
    )

    code = cli.cmd_vault_run(_ns(env=["PROTECTED_ROLLBACK", "STD_FAIL"], command_argv=["python3", "-c", "pass"]))

    assert code == 1
    with cli._open_vault_engine().connect() as conn:
        row = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()
    # Caller A's rollback handler must NOT release caller B's committed reservation.
    assert row["status"] == "reserved"


def test_run_mixed_approval_releases_one_shot_before_notification_and_sigterm(tmp_path, monkeypatch):
    import signal as signal_module
    from vibe import api

    if not hasattr(signal_module, "SIGTERM"):
        pytest.skip("SIGTERM unavailable")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_int_01")
    grant = _set_protected_one_shot_grant("PROTECTED_MIXED_INT")
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="STD_ALWAYS_ASK_INT",
            protection="standard",
            sealed=_sealed("std"),
            policy={"always_ask": True},
        )
    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock())
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    observed_status_during_notify: list[str] = []

    def _notify_and_sigterm(**_kwargs):
        with cli._open_vault_engine().connect() as conn:
            row = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()
            observed_status_during_notify.append(row["status"])
        signal_module.raise_signal(signal_module.SIGTERM)

    monkeypatch.setattr(cli, "_publish_cli_vaults_updated", _notify_and_sigterm)

    code = cli.cmd_vault_run(
        _ns(env=["PROTECTED_MIXED_INT", "STD_ALWAYS_ASK_INT"], command_argv=["python3", "-c", "pass"])
    )

    assert code == 143
    assert observed_status_during_notify == ["active"]
    with cli._open_vault_engine().connect() as conn:
        row = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()
    assert row["status"] == "active"


def test_run_suppresses_second_signal_through_teardown_and_finalization(tmp_path, monkeypatch):
    import signal as signal_module
    from vibe import api

    if not hasattr(signal_module, "SIGTERM"):
        pytest.skip("SIGTERM unavailable")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_int_01")
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    # Subcase A: rapid second SIGTERM during bridge close and during grant consume must not abort cleanup.
    grant_a = _set_protected_one_shot_grant("PROTECTED_DOUBLE_TERM")
    monkeypatch.setattr(api, "avault_agent_release", Mock(return_value={"released": True}))
    orig_close = cli._AgentRunOutputBridge.close
    orig_consume = api.consume_one_shot_grants
    second_signals_sent: list[str] = []

    def _close_with_second_term(self, *, fast: bool = False):
        if fast:
            second_signals_sent.append("bridge_close")
            signal_module.raise_signal(signal_module.SIGTERM)
        return orig_close(self, fast=fast)

    def _consume_with_second_term(*args, **kwargs):
        second_signals_sent.append("consume")
        signal_module.raise_signal(signal_module.SIGTERM)
        return orig_consume(*args, **kwargs)

    monkeypatch.setattr(cli._AgentRunOutputBridge, "close", _close_with_second_term)
    monkeypatch.setattr(api, "consume_one_shot_grants", _consume_with_second_term)
    monkeypatch.setattr(
        api,
        "avault_agent_deliver_run",
        Mock(side_effect=lambda **_kw: signal_module.raise_signal(signal_module.SIGTERM)),
    )

    code_a = cli.cmd_vault_run(_ns(env=["PROTECTED_DOUBLE_TERM"], command_argv=["python3", "-c", "pass"]))
    assert code_a == 143
    assert second_signals_sent == ["bridge_close", "consume"]
    with cli._open_vault_engine().connect() as conn:
        row_a = conn.execute(vault_grants.select().where(vault_grants.c.id == grant_a["id"])).mappings().one()
    assert row_a["status"] == "expired"

    # Subcase B: late SIGTERM during normal post-delivery finalization must still complete consume and return child code.
    grant_b = _set_protected_one_shot_grant("PROTECTED_LATE_TERM")
    late_signal_sent: list[bool] = []

    def _consume_with_late_term(*args, **kwargs):
        late_signal_sent.append(True)
        signal_module.raise_signal(signal_module.SIGTERM)
        return orig_consume(*args, **kwargs)

    monkeypatch.setattr(cli._AgentRunOutputBridge, "close", orig_close)
    monkeypatch.setattr(api, "consume_one_shot_grants", _consume_with_late_term)
    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock(return_value={"exit_code": 7}))
    prev_term = signal_module.getsignal(signal_module.SIGTERM)

    code_b = cli.cmd_vault_run(_ns(env=["PROTECTED_LATE_TERM"], command_argv=["python3", "-c", "pass"]))

    assert code_b == 7
    assert late_signal_sent == [True]
    assert signal_module.getsignal(signal_module.SIGTERM) == prev_term
    with cli._open_vault_engine().connect() as conn:
        row_b = conn.execute(vault_grants.select().where(vault_grants.c.id == grant_b["id"])).mappings().one()
    assert row_b["status"] == "expired"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Unix FIFOs required")
def test_output_bridge_fast_close_with_backpressured_pipe_exits_cleanly():
    import subprocess

    repo_root = str(Path(__file__).resolve().parents[1])
    probe = (
        "import os, sys, threading, time\n"
        "from vibe.cli import _AgentRunOutputBridge\n"
        "bridge = _AgentRunOutputBridge(sys.stdout.buffer, sys.stderr.buffer)\n"
        "def writer():\n"
        "    try:\n"
        "        with open(bridge.stdout_path, 'wb', buffering=0) as f:\n"
        "            chunk = b'A' * 4096\n"
        "            for _ in range(128):\n"
        "                f.write(chunk)\n"
        "    except OSError:\n"
        "        pass\n"
        "t = threading.Thread(target=writer, daemon=True)\n"
        "t.start()\n"
        "time.sleep(0.15)\n"
        "bridge.close(fast=True)\n"
        "sys.exit(130)\n"
    )
    env = dict(os.environ, PYTHONPATH=repo_root)
    # Intentionally do NOT drain proc.stdout while the child runs so stdout pipe fills completely.
    proc = subprocess.Popen(
        [sys.executable, "-c", probe],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        returncode = proc.wait(timeout=10)
        stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
    assert returncode == 130, f"expected clean exit 130 without SIGABRT, got {returncode}, stderr={stderr!r}"
    assert "_enter_buffered_busy" not in stderr


@pytest.mark.parametrize("failure_mode", ["pre_handoff_cli_error", "avault_pre_handoff_error"])
def test_run_sigterm_during_error_reporting_does_not_touch_subsequent_reservation(
    failure_mode, tmp_path, monkeypatch
):
    import signal as signal_module
    from vibe import api

    if not hasattr(signal_module, "SIGTERM"):
        pytest.skip("SIGTERM unavailable")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_int_01")
    grant = _set_protected_one_shot_grant(f"PROTECTED_RETIRE_{failure_mode.upper()}")
    monkeypatch.setattr(api, "avault_deliver_run", Mock())
    monkeypatch.setattr(api, "avault_agent_release", Mock(return_value={"released": True}))

    if failure_mode == "pre_handoff_cli_error":
        monkeypatch.setattr(api, "avault_agent_deliver_run", Mock())
        monkeypatch.setattr(
            cli,
            "_trampoline_python_executable",
            Mock(side_effect=cli.TaskCliError("no interpreter", code="vault_bridge_error")),
        )
    else:
        monkeypatch.setattr(
            api,
            "avault_agent_deliver_run",
            Mock(side_effect=api.AvaultPreHandoffError("resident agent deliver run requires avault >= 0.1.18")),
        )

    def _print_error_with_caller_b_and_sigterm(*_args, **_kwargs):
        # Caller A already released the grant; caller B now reserves it right before SIGTERM hits A.
        with cli._open_vault_engine().begin() as conn_b:
            reserved_b = vault_service.find_active_grant_for_secrets(
                conn_b,
                [f"PROTECTED_RETIRE_{failure_mode.upper()}"],
                session_id="ses_int_01",
                purpose="run",
                reserve_one_shot=True,
            )
            assert reserved_b is not None and reserved_b["id"] == grant["id"]
        signal_module.raise_signal(signal_module.SIGTERM)

    monkeypatch.setattr(cli, "_print_task_error", _print_error_with_caller_b_and_sigterm)

    code = cli.cmd_vault_run(
        _ns(env=[f"PROTECTED_RETIRE_{failure_mode.upper()}"], command_argv=["python3", "-c", "pass"])
    )

    assert code == 143
    with cli._open_vault_engine().connect() as conn:
        row = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()
    # Caller A retired ownership inside its critical block, so caller B's reservation stays intact.
    assert row["status"] == "reserved"


def test_run_prefers_common_grant_for_protected_batch(tmp_path, capfd, monkeypatch):
    from vibe import api

    monkeypatch.chdir(tmp_path)
    tag_grant = _set_tag_grant(["A_KEY", "B_KEY"])
    with cli._open_vault_engine().begin() as conn:
        req = vault_service.create_access_request(
            conn,
            "A_KEY",
            requester={"source": "cli"},
            delivery={"mode": "run"},
        )
        _grant_from_request(conn, req)
    deliver = Mock(return_value={"exit_code": 0, "stdout": b"", "stderr": b""})
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(env=["A_KEY", "B_KEY"], command_argv=["python3", "-c", "pass"]))

    assert code == 0
    deliver.assert_called_once()
    assert deliver.call_args.kwargs["grant_id"] == tag_grant["id"]
    assert [secret["name"] for secret in deliver.call_args.kwargs["secrets"]] == ["A_KEY", "B_KEY"]


def test_run_uses_session_bound_protected_grant(tmp_path, capfd, monkeypatch):
    from vibe import api

    monkeypatch.chdir(tmp_path)
    _set_protected_grant("PROTECTED_KEY", session_id="ses_cli")
    deliver = Mock(return_value={"exit_code": 0, "stdout": b"", "stderr": b""})
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(env=["PROTECTED_KEY"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))

    assert code == 0
    deliver.assert_called_once()
    assert deliver.call_args.kwargs["secrets"][0]["name"] == "PROTECTED_KEY"
    assert deliver.call_args.kwargs["grant_id"]


def test_run_waits_for_protected_approval_then_delivers(tmp_path, capfd, monkeypatch):
    from vibe import api

    monkeypatch.chdir(tmp_path)
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="PROTECTED_KEY", protection="protected", sealed=_sealed("protected"))
    approved: dict = {}

    def approve_request():
        approved.update(_approve_next_pending_access_request(session_id="ses_cli", purpose="run"))

    approver = threading.Thread(target=approve_request)
    approver.start()
    deliver = Mock(return_value={"exit_code": 0})
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(
        _ns(env=["PROTECTED_KEY"], command_argv=["python3", "-c", "pass"], session_id="ses_cli", approval_wait=APPROVAL_POLL_TIMEOUT)
    )
    approver.join(timeout=APPROVAL_POLL_TIMEOUT)
    captured = capfd.readouterr()

    assert code == 0
    assert not approver.is_alive()
    assert "Waiting for Vault approval in the browser for vault run" in captured.err
    deliver.assert_called_once()
    assert deliver.call_args.kwargs["grant_id"] == approved["grant"]["id"]
    with cli._open_vault_engine().connect() as conn:
        row = conn.execute(vault_requests.select().where(vault_requests.c.id == approved["request"]["id"])).mappings().one()
    assert row["callback_status"] == "pending"
    waiter = json.loads(row["delivery"])["waiter"]
    assert waiter["status"] == "completed"
    assert waiter["liveness"] == vault_service.WAITER_LIVENESS_LOCK
    lock_path = vault_service.request_waiter_lock_path(cli._open_vault_engine().url.database, waiter["id"])
    assert not lock_path.exists() or sys.platform == "win32"


@pytest.mark.parametrize("operation", ["run", "fetch"])
@pytest.mark.parametrize("lose_at", ["arm", "complete"])
def test_waiter_that_loses_the_approval_to_its_callback_does_not_deliver(tmp_path, capfd, monkeypatch, operation, lose_at):
    from vibe import api

    monkeypatch.chdir(tmp_path)
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(
            conn,
            name="PROTECTED_KEY",
            protection="protected",
            sealed=_sealed("protected"),
            policy={"allowed_hosts": ["api.example.com"]},
        )

    def callback_claims(request_id: str) -> None:
        with cli._open_vault_engine().begin() as conn:
            if lose_at == "arm":
                request = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_AGENT)
                _grant_from_request(conn, request, session_id="ses_cli")
            claim = vault_service.claim_request_callback(conn, request_id)
        assert claim.action == "deliver"

    approver = None
    if lose_at == "arm":
        # Approval and a daemon pass land between the request's creation and the waiter's arm.
        real_arm = vault_service.arm_request_waiter

        def arm_after_claim(conn, request_id, **kwargs):
            callback_claims(request_id)
            return real_arm(conn, request_id, **kwargs)

        monkeypatch.setattr(vault_service, "arm_request_waiter", arm_after_claim)
    else:
        # Take over after the ready poll but before completion reserves SQLite's
        # writer. A second writer inside complete_request_waiter is now impossible.
        real_ready = cli._vault_access_delivery_ready

        def ready_after_takeover(request, result):
            ready = real_ready(request, result)
            if ready:
                with monkeypatch.context() as misjudged:
                    misjudged.setattr(vault_service, "_waiter_lock_state", lambda *_: "free")
                    callback_claims(request["id"])
            return ready

        monkeypatch.setattr(cli, "_vault_access_delivery_ready", ready_after_takeover)
        approver = threading.Thread(target=_approve_next_pending_access_request, kwargs={"session_id": "ses_cli", "purpose": operation})
        approver.start()
    deliver = Mock(return_value={"exit_code": 0, "status": 200, "headers": {}, "body": "{}"})
    for name in ("avault_agent_deliver_run", "avault_deliver_run", "avault_agent_deliver_fetch", "avault_deliver_fetch"):
        monkeypatch.setattr(api, name, deliver)

    if operation == "run":
        code = cli.cmd_vault_run(
            _ns(env=["PROTECTED_KEY"], command_argv=["python3", "-c", "pass"], session_id="ses_cli", approval_wait=APPROVAL_POLL_TIMEOUT)
        )
    else:
        code = cli.cmd_vault_fetch(
            _ns(
                auth="PROTECTED_KEY",
                url="https://api.example.com/v1",
                method="GET",
                header=None,
                data=None,
                data_file=None,
                output=None,
                group=None,
                session_id="ses_cli",
                approval_wait=APPROVAL_POLL_TIMEOUT,
            )
        )
    if approver is not None:
        approver.join(timeout=APPROVAL_POLL_TIMEOUT)
        assert not approver.is_alive()
    captured = capfd.readouterr()
    payload = json.loads(captured.err[captured.err.index("{") :])

    assert code == 1
    assert payload["code"] == "approval_handed_off"
    deliver.assert_not_called()
    with cli._open_vault_engine().connect() as conn:
        row = conn.execute(vault_requests.select().where(vault_requests.c.id == payload["details"]["request_id"])).mappings().one()
    delivery = json.loads(row["delivery"])
    assert delivery["continuation"]["owner"] == "callback"
    assert delivery.get("waiter", {}).get("status") in (None, "abandoned")


def test_run_approval_wait_timeout_keeps_callback_armed_for_later_resolution(capfd):
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="PROTECTED_KEY", protection="protected", sealed=_sealed("protected"))

    code = cli.cmd_vault_run(
        _ns(env=["PROTECTED_KEY"], command_argv=["python3", "-c", "pass"], session_id="ses_cli", approval_wait=0.01)
    )
    captured = capfd.readouterr()
    payload = json.loads(captured.err[captured.err.index("{") :])

    assert code == 1
    assert payload["code"] == "approval_wait_timeout"
    assert payload["details"]["callback_expected"] is True
    request_id = payload["details"]["request_id"]
    with cli._open_vault_engine().begin() as conn:
        row = conn.execute(vault_requests.select().where(vault_requests.c.id == request_id)).mappings().one()
        assert row["status"] == "pending"
        assert row["callback_status"] is None
        assert json.loads(row["delivery"])["waiter"]["status"] == "timed_out"
        request = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_AGENT)
        _grant_from_request(conn, request, session_id="ses_cli")
        resolved = dict(conn.execute(vault_requests.select().where(vault_requests.c.id == request_id)).mappings().one())
        assert resolved["callback_status"] == "pending"
        assert vault_service.request_callback_ready(conn, resolved) is True


def test_fetch_uses_session_bound_protected_grant(capfd, monkeypatch):
    from vibe import api

    grant = _set_protected_grant("PROTECTED_KEY", session_id="ses_cli", purpose="fetch")
    with cli._open_vault_engine().begin() as conn:
        row = conn.execute(vault_service.vault_secrets.select().where(vault_service.vault_secrets.c.name == "PROTECTED_KEY")).mappings().one()
        conn.execute(
            vault_service.vault_secrets.update()
            .where(vault_service.vault_secrets.c.name == "PROTECTED_KEY")
            .values(policy=json.dumps({"allowed_hosts": ["example.com"], "auth": {"type": "bearer"}}))
        )
    assert row["name"] == "PROTECTED_KEY"
    deliver = Mock(return_value={"status": 200, "headers": {}, "body": "ok"})
    monkeypatch.setattr(api, "avault_agent_deliver_fetch", deliver)

    code = cli.cmd_vault_fetch(_ns(auth="PROTECTED_KEY", url="https://example.com/api", method="GET", output=None, session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 0
    assert captured.out == "ok"
    deliver.assert_called_once()
    assert deliver.call_args.kwargs["grant_id"] == grant["id"]
    assert deliver.call_args.kwargs["sealed"] == protected_envelope(_sealed("protected"))


def test_inject_resolver_uses_session_bound_protected_grant(tmp_path):
    grant = _set_protected_grant("PROTECTED_KEY", session_id="ses_cli", purpose="inject")
    engine = cli._open_vault_engine()

    resolved_grant, one_shot_grants, secrets, _identities = cli._resolve_vault_inject_delivery(
        engine,
        {"PROTECTED_KEY": "PROTECTED_KEY"},
        path=str(tmp_path / "out.env"),
        fmt="dotenv",
        args=_ns(session_id="ses_cli"),
    )

    assert resolved_grant["id"] == grant["id"]
    assert one_shot_grants == []
    assert secrets == [
        {"name": "PROTECTED_KEY", "key": "PROTECTED_KEY", "envelope": protected_envelope(_sealed("protected")), "tier": "protected"}
    ]


def test_run_fast_path_reserves_protected_always_ask_grant(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_protected_always_ask_grant("PROTECTED_ASK", session_id="ses_cli")
    deliver = Mock(return_value={"exit_code": 0})
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(env=["PROTECTED_ASK"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))

    assert code == 0
    deliver.assert_called_once()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "expired"


def test_run_fast_path_does_not_reuse_reserved_protected_always_ask_grant(tmp_path, capfd, monkeypatch):
    from vibe import api

    reserved_grant = _set_protected_always_ask_grant("PROTECTED_ASK", session_id="ses_cli")
    engine = cli._open_vault_engine()
    with engine.begin() as conn:
        reserved = vault_service.find_active_grant_for_secret(
            conn,
            "PROTECTED_ASK",
            session_id="ses_cli",
            reserve_one_shot=True,
        )
        req = vault_service.create_access_request(
            conn,
            "PROTECTED_ASK",
            requester={"source": "cli", "session_id": "ses_cli"},
            delivery={"session_id": "ses_cli", "mode": "run"},
        )
        active_grant = _grant_from_request(conn, req, session_id="ses_cli")
    deliver = Mock(return_value={"exit_code": 0})
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_agent_release", Mock(return_value={"released": True}))
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(env=["PROTECTED_ASK"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))

    assert reserved["id"] == reserved_grant["id"]
    assert code == 0
    deliver.assert_called_once()
    with engine.connect() as conn:
        statuses = {
            row["id"]: row["status"]
            for row in conn.execute(vault_grants.select().where(vault_grants.c.id.in_([reserved_grant["id"], active_grant["id"]]))).mappings()
        }
    assert statuses == {reserved_grant["id"]: "reserved", active_grant["id"]: "expired"}


def test_inject_fast_path_reserves_protected_always_ask_grant(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_protected_always_ask_grant("PROTECTED_ASK", session_id="ses_cli", purpose="inject")
    deliver = Mock()
    monkeypatch.setattr(api, "avault_agent_deliver_inject", deliver)
    monkeypatch.setattr(api, "avault_deliver_inject", Mock())
    out = tmp_path / "out.env"

    code = cli.cmd_vault_inject(_ns(keys="PROTECTED_ASK", out=str(out), format="dotenv", session_id="ses_cli"))

    assert code == 0
    deliver.assert_called_once()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "expired"


def test_run_mixed_grants_releases_reserved_always_ask_grants_before_delivery(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant_a = _set_protected_always_ask_grant("A_ASK", session_id="ses_cli")
    grant_b = _set_protected_always_ask_grant("B_ASK", session_id="ses_cli")
    deliver = Mock()
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(env=["A_ASK", "B_ASK"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "always_ask_selector_set"
    deliver.assert_not_called()
    with cli._open_vault_engine().connect() as conn:
        statuses = {
            row["id"]: row["status"]
            for row in conn.execute(
                vault_grants.select().where(vault_grants.c.id.in_([grant_a["id"], grant_b["id"]]))
            ).mappings()
        }
    assert statuses == {grant_a["id"]: "active", grant_b["id"]: "active"}


def test_inject_mixed_grants_releases_reserved_always_ask_grants_before_delivery(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant_a = _set_protected_always_ask_grant("A_ASK", session_id="ses_cli", purpose="inject")
    grant_b = _set_protected_always_ask_grant("B_ASK", session_id="ses_cli", purpose="inject")
    deliver = Mock()
    monkeypatch.setattr(api, "avault_agent_deliver_inject", deliver)
    monkeypatch.setattr(api, "avault_deliver_inject", Mock())

    code = cli.cmd_vault_inject(_ns(keys="A_ASK,B_ASK", out=str(tmp_path / "out.env"), format="dotenv", session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "mixed_grants"
    deliver.assert_not_called()
    with cli._open_vault_engine().connect() as conn:
        statuses = {
            row["id"]: row["status"]
            for row in conn.execute(
                vault_grants.select().where(vault_grants.c.id.in_([grant_a["id"], grant_b["id"]]))
            ).mappings()
        }
    assert statuses == {grant_a["id"]: "active", grant_b["id"]: "active"}


def test_run_rejects_duplicate_env_alias_for_always_ask_secret(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli")
    deliver = Mock()
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(
        _ns(
            env=["A=ASK_KEY", "B=ASK_KEY"],
            command_argv=["python3", "-c", "pass"],
            session_id="ses_cli",
        )
    )
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "conflicting_env_alias"
    deliver.assert_not_called()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "active"


def test_run_reuses_multi_secret_standard_one_shot_grant(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_tag_grant(["ASK_A", "ASK_B"], session_id="ses_cli")
    deliver = Mock(return_value={"exit_code": 0, "delivered": True})
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(
        _ns(
            env=["A=ASK_A", "B=ASK_B"],
            command_argv=["python3", "-c", "pass"],
            session_id="ses_cli",
        )
    )

    assert code == 0
    deliver.assert_called_once_with(
        [
            {"name": "ASK_A", "env": "A", "envelope": _sealed("ask_a"), "tier": "standard"},
            {"name": "ASK_B", "env": "B", "envelope": _sealed("ask_b"), "tier": "standard"},
        ],
        ["python3", "-c", "pass"],
        spawn=ANY,
    )
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "expired"


def test_run_tag_standard_always_ask_request_offers_batch_one_shot_grant(capfd, monkeypatch):
    from vibe import api

    _create_standard_secret(
        "ASK_A",
        protection="standard",
        sealed=_sealed("ask_a"),
        tags=["deploy"],
        policy={"always_ask": True},
    )
    _create_standard_secret(
        "ASK_B",
        protection="standard",
        sealed=_sealed("ask_b"),
        tags=["deploy"],
        policy={"always_ask": True},
    )
    _create_standard_secret("NORMAL_DEPLOY", protection="standard", sealed=_sealed("normal"), tags=["deploy"])
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(tag=["deploy"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    with cli._open_vault_engine().connect() as conn:
        requests = vault_service.list_requests(conn, status="pending")
    assert len(requests) == 1
    assert requests[0]["secret_name"] is None
    assert requests[0]["delivery"]["source_selector"] == {"tags": ["deploy"]}
    assert requests[0]["card"]["one_shot"] is True
    option = requests[0]["card"]["grant_options"][0]
    assert option["source_selector"] == {"tags": ["deploy"]}
    assert option["one_shot"] is True
    assert option["member_snapshot"] == ["ASK_A", "ASK_B"]
    created = api.create_vault_grant({"request_id": requests[0]["id"], "session_id": "ses_cli"})
    assert created["grant"]["member_snapshot"] == ["ASK_A", "ASK_B"]
    assert created["grant"]["one_shot"] is True
    assert created["grant"]["delivery_status"] == "standard_ready"


def test_run_tag_reuses_standard_one_shot_subset_with_normal_secrets(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_tag_grant(["ASK_A", "ASK_B"], tag="deploy", session_id="ses_cli")
    _create_standard_secret("NORMAL_DEPLOY", protection="standard", sealed=_sealed("normal"), tags=["deploy"])
    deliver = Mock(return_value={"exit_code": 0, "delivered": True})
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(tag=["deploy"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))

    assert code == 0
    deliver.assert_called_once_with(
        [
            {"name": "ASK_A", "env": "ASK_A", "envelope": _sealed("ask_a"), "tier": "standard"},
            {"name": "ASK_B", "env": "ASK_B", "envelope": _sealed("ask_b"), "tier": "standard"},
            {"name": "NORMAL_DEPLOY", "env": "NORMAL_DEPLOY", "envelope": _sealed("normal"), "tier": "standard"},
        ],
        ["python3", "-c", "pass"],
        spawn=ANY,
    )
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "expired"


def test_inject_reuses_multi_secret_standard_one_shot_grant(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_tag_grant(["ASK_A", "ASK_B"], session_id="ses_cli", purpose="inject")
    deliver = Mock(return_value=None)
    monkeypatch.setattr(api, "avault_deliver_inject", deliver)
    out = tmp_path / "out.env"

    code = cli.cmd_vault_inject(_ns(keys="ASK_A,ASK_B", out=str(out), format="dotenv", session_id="ses_cli"))

    assert code == 0
    deliver.assert_called_once_with(
        str(out),
        "dotenv",
        [
            {"name": "ASK_A", "key": "ASK_A", "envelope": _sealed("ask_a"), "tier": "standard"},
            {"name": "ASK_B", "key": "ASK_B", "envelope": _sealed("ask_b"), "tier": "standard"},
        ],
    )
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "expired"


def test_run_does_not_consume_always_ask_grant_when_later_secret_needs_approval(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli")
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="OTHER_ASK", protection="standard", sealed=_sealed("other"), policy={"always_ask": True})
    deliver = Mock(return_value=0)
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(
        _ns(
            env=["ASK_KEY", "OTHER_ASK"],
            command_argv=["python3", "-c", "pass"],
            session_id="ses_cli",
        )
    )
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    deliver.assert_not_called()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "active"


def test_run_consumes_standard_always_ask_grant_after_delivery(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli")
    deliver = Mock(return_value=0)
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(env=["ASK_KEY"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))

    assert code == 0
    deliver.assert_called_once_with(
        [{"name": "ASK_KEY", "env": "ASK_KEY", "envelope": _sealed("ask_key"), "tier": "standard"}],
        ["python3", "-c", "pass"],
        spawn=ANY,
    )
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "expired"


def test_run_consumes_standard_always_ask_grant_when_child_exits_70(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli")
    deliver = Mock(return_value={"exit_code": 70, "delivered": True})
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(env=["ASK_KEY"], command_argv=["python3", "-c", "raise SystemExit(70)"], session_id="ses_cli"))

    assert code == 70
    deliver.assert_called_once_with(
        [{"name": "ASK_KEY", "env": "ASK_KEY", "envelope": _sealed("ask_key"), "tier": "standard"}],
        ["python3", "-c", "raise SystemExit(70)"],
        spawn=ANY,
    )
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "expired"


def test_run_consumes_standard_always_ask_grant_when_avault_errors_after_handoff(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli")
    deliver = Mock(side_effect=api.AvaultError("timed out after possible handoff"))
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(env=["ASK_KEY"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "avault_failed"
    deliver.assert_called_once()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "expired"


def test_run_releases_standard_always_ask_grant_when_avault_fails_before_handoff(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli")
    deliver = Mock(side_effect=api.AvaultPreHandoffError("avault is required for vault run"))
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(env=["ASK_KEY"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "avault_failed"
    deliver.assert_called_once()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "active"


@pytest.mark.parametrize(
    ("command", "error", "code", "grant_status"),
    [
        # One-shot deliver run cannot prove its child never ran: the grant stays fail-closed.
        ("run", "AvaultAuthorizationRequiredError", "avault_authorization_required", "expired"),
        ("inject", "AvaultAuthorizationRequiredBeforeHandoffError", "avault_authorization_required", "active"),
        # Outside the desktop session the same Keychain refusal needs a restart, not an authorization.
        ("run", "AvaultOutsideGuiSessionError", "outside_gui_session", "expired"),
        ("inject", "AvaultOutsideGuiSessionBeforeHandoffError", "outside_gui_session", "active"),
    ],
)
def test_delivery_hands_a_keychain_refusal_to_the_user(tmp_path, capfd, monkeypatch, command, error, code, grant_status):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli", purpose=command)
    deliver = Mock(side_effect=getattr(api, error)("run `avault key authorize` in a logged-in session"))
    if command == "run":
        monkeypatch.setattr(api, "avault_deliver_run", deliver)
        exit_code = cli.cmd_vault_run(_ns(env=["ASK_KEY"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))
    else:
        monkeypatch.setattr(api, "avault_deliver_inject", deliver)
        exit_code = cli.cmd_vault_inject(_ns(keys="ASK_KEY", out=str(tmp_path / "out.env"), format="dotenv", session_id="ses_cli"))
    error = json.loads(capfd.readouterr().err)

    assert exit_code == 1
    assert error["code"] == code
    # The Agent is told to hand the step to the user, not to retry or run avault itself.
    if code == "outside_gui_session":
        assert error["hint"].startswith("Do not retry, and do not ask for an avault authorization.")
        assert "vibe restart" in error["hint"]
    else:
        assert "Do not retry and do not run avault yourself" in error["hint"]
        assert "Authorize avault" in error["hint"]
    assert "avault key authorize" not in error["error"]
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == grant_status


def test_inline_sign_reports_avault_authorization_like_delivery(capfd, monkeypatch):
    from vibe import api

    monkeypatch.setattr(api, "avault_sign", Mock(side_effect=api.AvaultAuthorizationRequiredBeforeHandoffError("authorize avault")))
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="ETH_KEY", kind="keypair", signer_kind="local", sealed=_sealed("key"))

    assert cli.cmd_vault_sign(_ns(name="ETH_KEY", digest="00" * 32, scheme="ecdsa-secp256k1-recoverable")) == 1
    error = json.loads(capfd.readouterr().err)

    assert error["code"] == "avault_authorization_required"
    assert "Authorize avault" in error["hint"]


def test_run_releases_one_shot_grant_when_later_resolution_aborts_before_handoff(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli")
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="ETH_KEY", sealed=_sealed("eth"), kind="keypair", signer_kind="local")
    deliver = Mock()
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(env=["ASK_KEY", "ETH_KEY"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "keypair_not_value_deliverable"
    deliver.assert_not_called()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "active"


def test_inject_consumes_standard_always_ask_grant_when_avault_errors_after_handoff(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli", purpose="inject")
    deliver = Mock(side_effect=api.AvaultError("write failed after possible handoff"))
    monkeypatch.setattr(api, "avault_deliver_inject", deliver)

    code = cli.cmd_vault_inject(_ns(keys="ASK_KEY", out=str(tmp_path / "out.env"), format="dotenv", session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "avault_failed"
    deliver.assert_called_once()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "expired"


def test_inject_releases_standard_always_ask_grant_when_avault_fails_before_handoff(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli", purpose="inject")
    deliver = Mock(side_effect=api.AvaultPreHandoffError("avault is required for vault inject"))
    monkeypatch.setattr(api, "avault_deliver_inject", deliver)

    code = cli.cmd_vault_inject(_ns(keys="ASK_KEY", out=str(tmp_path / "out.env"), format="dotenv", session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "avault_failed"
    deliver.assert_called_once()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "active"


def test_inject_uses_resolved_output_path_for_standard_always_ask_delivery(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli", purpose="inject")
    deliver = Mock(return_value=None)
    monkeypatch.setattr(api, "avault_deliver_inject", deliver)
    monkeypatch.setenv("HOME", str(tmp_path))
    expected = str((tmp_path / "out.env").resolve(strict=False))

    code = cli.cmd_vault_inject(_ns(keys="ASK_KEY", out="~/out.env", format="dotenv", session_id="ses_cli"))
    payload = json.loads(capfd.readouterr().out)

    assert code == 0
    assert payload["path"] == expected
    deliver.assert_called_once_with(
        expected,
        "dotenv",
        [{"name": "ASK_KEY", "key": "ASK_KEY", "envelope": _sealed("ask_key"), "tier": "standard"}],
    )
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "expired"


def test_inject_rejects_unwritable_output_before_reserving_one_shot_grant(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli", purpose="inject")
    deliver = Mock()
    monkeypatch.setattr(api, "avault_deliver_inject", deliver)

    code = cli.cmd_vault_inject(
        _ns(keys="ASK_KEY", out=str(tmp_path / "missing" / "out.env"), format="dotenv", session_id="ses_cli")
    )
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "output_unwritable"
    deliver.assert_not_called()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "active"


def test_inject_rejects_existing_directory_output_before_reserving_one_shot_grant(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli", purpose="inject")
    deliver = Mock()
    monkeypatch.setattr(api, "avault_deliver_inject", deliver)
    out = tmp_path / "out.env"
    out.mkdir()

    code = cli.cmd_vault_inject(_ns(keys="ASK_KEY", out=str(out), format="dotenv", session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "output_unwritable"
    deliver.assert_not_called()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "active"


def test_inject_releases_one_shot_grant_when_later_resolution_aborts_before_handoff(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli", purpose="inject")
    with cli._open_vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="ETH_KEY", sealed=_sealed("eth"), kind="keypair", signer_kind="local")
    deliver = Mock()
    monkeypatch.setattr(api, "avault_deliver_inject", deliver)

    code = cli.cmd_vault_inject(_ns(keys="ASK_KEY,ETH_KEY", out=str(tmp_path / "out.env"), format="dotenv", session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "keypair_not_value_deliverable"
    deliver.assert_not_called()
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "active"


def test_expire_agent_grant_after_missing_does_not_reserve_replacement_grant(tmp_path, capfd, monkeypatch):
    engine = cli._open_vault_engine()
    first = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli")
    with engine.begin() as conn:
        req = vault_service.create_access_request(
            conn,
            "ASK_KEY",
            requester={"source": "cli", "session_id": "ses_cli"},
            delivery={"mode": "run", "session_id": "ses_cli"},
        )
        replacement = _grant_from_request(conn, req, session_id="ses_cli")

    cli._expire_agent_grant_after_missing(
        engine,
        first["id"],
        ["ASK_KEY"],
        requester={"source": "cli", "session_id": "ses_cli"},
        delivery={"mode": "run", "session_id": "ses_cli"},
    )

    with engine.connect() as conn:
        statuses = {
            row["id"]: row["status"]
            for row in conn.execute(vault_grants.select().where(vault_grants.c.id.in_([first["id"], replacement["id"]]))).mappings()
        }
    assert statuses == {first["id"]: "expired", replacement["id"]: "active"}


def test_run_mixed_tiers_without_grant_creates_one_protected_approval(tmp_path, capfd, monkeypatch):
    _create_standard_secret("STANDARD_KEY")
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="PROTECTED_KEY", protection="protected", sealed=_sealed("protected"))

    code = cli.cmd_vault_run(_ns(env=["STANDARD_KEY", "PROTECTED_KEY"], command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    with cli._open_vault_engine().connect() as conn:
        requests = vault_service.list_requests(conn, status="pending")
    assert len(requests) == 1
    assert requests[0]["secret_name"] == "PROTECTED_KEY"
    assert requests[0]["card"]["protected_secret_names"] == ["PROTECTED_KEY"]
    assert requests[0]["card"]["grant_options"][0]["member_snapshot"] == ["PROTECTED_KEY"]


def test_run_mixed_tiers_delivers_once_through_resident_agent(tmp_path, capfd, monkeypatch):
    from vibe import api

    _create_standard_secret("STANDARD_KEY", sealed=_sealed("standard"))
    grant = _set_protected_grant("PROTECTED_KEY")
    deliver = Mock(return_value={"exit_code": 0})
    legacy_deliver = Mock()
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_deliver_run", legacy_deliver)

    code = cli.cmd_vault_run(_ns(env=["STANDARD_KEY", "PROTECTED_KEY"], command_argv=["python3", "-c", "pass"]))

    assert code == 0
    legacy_deliver.assert_not_called()
    deliver.assert_called_once()
    assert deliver.call_args.kwargs["grant_id"] == grant["id"]
    assert deliver.call_args.kwargs["context"] == {"session_id": grant.get("session_id"), "purpose": "run"}
    assert deliver.call_args.kwargs["secrets"] == [
        {"name": "STANDARD_KEY", "env": "STANDARD_KEY", "envelope": _sealed("standard"), "tier": "standard"},
        {"name": "PROTECTED_KEY", "env": "PROTECTED_KEY", "envelope": protected_envelope(_sealed("protected")), "tier": "protected"},
    ]


def test_run_mixed_tiers_reserves_standard_one_shot_batch(tmp_path, capfd, monkeypatch):
    from vibe import api

    standard_grant = _set_always_ask_standard_tag_grant(["ASK_A", "ASK_B"], session_id="ses_cli")
    protected_grant = _set_protected_grant("PROTECTED_KEY", session_id="ses_cli")
    deliver = Mock(return_value={"exit_code": 0})
    legacy_deliver = Mock()
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)
    monkeypatch.setattr(api, "avault_deliver_run", legacy_deliver)

    code = cli.cmd_vault_run(
        _ns(
            env=["A=ASK_A", "B=ASK_B", "PROTECTED_KEY"],
            command_argv=["python3", "-c", "pass"],
            session_id="ses_cli",
        )
    )

    assert code == 0
    legacy_deliver.assert_not_called()
    deliver.assert_called_once()
    assert deliver.call_args.kwargs["grant_id"] == protected_grant["id"]
    assert deliver.call_args.kwargs["secrets"] == [
        {"name": "ASK_A", "env": "A", "envelope": _sealed("ask_a"), "tier": "standard"},
        {"name": "ASK_B", "env": "B", "envelope": _sealed("ask_b"), "tier": "standard"},
        {"name": "PROTECTED_KEY", "env": "PROTECTED_KEY", "envelope": protected_envelope(_sealed("protected")), "tier": "protected"},
    ]
    with cli._open_vault_engine().connect() as conn:
        standard_status = conn.execute(vault_grants.select().where(vault_grants.c.id == standard_grant["id"])).mappings().one()["status"]
        protected_status = conn.execute(vault_grants.select().where(vault_grants.c.id == protected_grant["id"])).mappings().one()["status"]
    assert standard_status == "expired"
    assert protected_status == "active"


def test_run_mixed_tiers_releases_standard_one_shot_when_protected_cache_missing(capfd, monkeypatch):
    from vibe import api

    standard_grant = _set_always_ask_standard_tag_grant(["ASK_A", "ASK_B"], session_id="ses_cli")
    protected_grant = _set_protected_grant("PROTECTED_KEY", session_id="ses_cli")
    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock(side_effect=api.AvaultError("grant is missing or expired")))
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(
        _ns(
            env=["A=ASK_A", "B=ASK_B", "PROTECTED_KEY"],
            command_argv=["python3", "-c", "pass"],
            session_id="ses_cli",
        )
    )
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    with cli._open_vault_engine().connect() as conn:
        standard_status = conn.execute(vault_grants.select().where(vault_grants.c.id == standard_grant["id"])).mappings().one()["status"]
        protected_status = conn.execute(vault_grants.select().where(vault_grants.c.id == protected_grant["id"])).mappings().one()["status"]
        requests = vault_service.list_requests(conn, status="pending")
    assert standard_status == "active"
    assert protected_status == "expired"
    assert len(requests) == 1
    assert requests[0]["secret_name"] == "PROTECTED_KEY"
    assert requests[0]["card"]["grant_options"][0]["member_snapshot"] == ["PROTECTED_KEY"]


def test_run_tag_request_offers_fixed_protected_set_grant(capfd, monkeypatch):
    from vibe import api

    _create_standard_secret("A_DEPLOY", protection="protected", tags=["deploy"], sealed=_sealed("a"))
    _create_standard_secret("B_DEPLOY", protection="protected", tags=["deploy"], sealed=_sealed("b"))
    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock())
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(tag=["deploy"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    with cli._open_vault_engine().connect() as conn:
        requests = vault_service.list_requests(conn, status="pending")
    assert len(requests) == 1
    assert requests[0]["secret_name"] is None
    assert requests[0]["delivery"]["source_selector"] == {"tags": ["deploy"]}
    assert requests[0]["card"]["protected_secret_names"] == ["A_DEPLOY", "B_DEPLOY"]
    option = requests[0]["card"]["grant_options"][0]
    assert option["source_selector"] == {"tags": ["deploy"]}
    assert option["member_snapshot"] == ["A_DEPLOY", "B_DEPLOY"]


def test_run_comma_env_request_offers_normalized_protected_set_grant(capfd, monkeypatch):
    from vibe import api

    _create_standard_secret("A_DEPLOY", protection="protected", sealed=_sealed("a"))
    _create_standard_secret("B_DEPLOY", protection="protected", sealed=_sealed("b"))
    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock())
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(env=["A_DEPLOY,api_key=B_DEPLOY"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    with cli._open_vault_engine().connect() as conn:
        requests = vault_service.list_requests(conn, status="pending")
    assert len(requests) == 1
    assert requests[0]["delivery"]["source_selector"] == {"env": ["A_DEPLOY", "api_key=B_DEPLOY"]}
    option = requests[0]["card"]["grant_options"][0]
    assert option["source_selector"] == {"env": ["A_DEPLOY", "api_key=B_DEPLOY"]}
    assert option["member_snapshot"] == ["A_DEPLOY", "B_DEPLOY"]


def test_run_tag_request_rejects_standard_always_ask_in_protected_set(capfd, monkeypatch):
    from vibe import api

    _create_standard_secret("PROTECTED_DEPLOY", protection="protected", tags=["deploy"], sealed=_sealed("protected"))
    _create_standard_secret(
        "ASK_DEPLOY",
        protection="standard",
        tags=["deploy"],
        sealed=_sealed("ask"),
        policy={"always_ask": True},
    )
    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock())
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(tag=["deploy"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    payload = json.loads(captured.err)
    assert payload["code"] == "always_ask_selector_set"
    assert payload["details"]["protected_secret_names"] == ["PROTECTED_DEPLOY"]
    assert payload["details"]["standard_always_ask_secret_names"] == ["ASK_DEPLOY"]
    with cli._open_vault_engine().connect() as conn:
        assert vault_service.list_requests(conn, status="pending") == []


def test_run_tag_protected_request_allows_preapproved_standard_always_ask(capfd, monkeypatch):
    from vibe import api

    _create_standard_secret("PROTECTED_DEPLOY", protection="protected", tags=["deploy"], sealed=_sealed("protected"))
    _create_standard_secret("NORMAL_DEPLOY", protection="standard", tags=["deploy"], sealed=_sealed("normal"))
    _create_standard_secret(
        "ASK_DEPLOY",
        protection="standard",
        tags=["deploy"],
        sealed=_sealed("ask"),
        policy={"always_ask": True},
    )
    with cli._open_vault_engine().begin() as conn:
        standard_req = vault_service.create_access_request(
            conn,
            "ASK_DEPLOY",
            requester={"source": "cli", "session_id": "ses_cli"},
            delivery={"session_id": "ses_cli", "mode": "run"},
        )
        standard_grant = _grant_from_request(conn, standard_req, session_id="ses_cli")
    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock())
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(tag=["deploy"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    with cli._open_vault_engine().connect() as conn:
        requests = vault_service.list_requests(conn, status="pending")
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == standard_grant["id"])).mappings().one()["status"]
    assert status == "active"
    assert len(requests) == 1
    assert requests[0]["secret_name"] == "PROTECTED_DEPLOY"
    assert requests[0]["delivery"]["source_selector"] == {"tags": ["deploy"]}
    assert requests[0]["card"]["protected_secret_names"] == ["PROTECTED_DEPLOY"]
    assert requests[0]["card"]["grant_options"][0]["member_snapshot"] == ["PROTECTED_DEPLOY"]


def test_run_rejects_missing_later_secret_before_creating_approval(capfd):
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="PROTECTED_KEY", protection="protected", sealed=_sealed("protected"))

    code = cli.cmd_vault_run(_ns(env=["PROTECTED_KEY", "MISSING_KEY"], command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "secret_not_found"
    with cli._open_vault_engine().connect() as conn:
        assert vault_service.list_requests(conn, status="pending") == []


def test_run_expires_grant_when_agent_cache_is_missing(capfd, monkeypatch):
    from vibe import api

    grant = _set_protected_grant("PROTECTED_KEY", session_id="ses_cli")
    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock(side_effect=api.AvaultError("grant is missing or expired")))

    code = cli.cmd_vault_run(_ns(env=["PROTECTED_KEY"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
        requests = vault_service.list_requests(conn, status="pending")
    assert status == "expired"
    assert requests[0]["secret_name"] == "PROTECTED_KEY"
    assert requests[0]["requester"]["session_id"] == "ses_cli"
    assert requests[0]["delivery"]["session_id"] == "ses_cli"
    assert requests[0]["card"]["grant_options"][0]["purpose"] == "run"


@pytest.mark.parametrize("field_refs", [False, True])
def test_run_reopens_one_selector_set_when_agent_cache_is_missing(capfd, monkeypatch, field_refs):
    from vibe import api

    grant = _set_tag_grant(
        ["A_KEY", "B_KEY"],
        fields=[{"name": "username", "sealed": _sealed("username")}] if field_refs else None,
    )
    refs = ["A_KEY.username", "B_KEY.username"] if field_refs else ["A_KEY", "B_KEY"]
    deliver = Mock(side_effect=api.AvaultError("grant is missing or expired"))
    monkeypatch.setattr(api, "avault_agent_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(env=refs, command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    assert [item["name"] for item in deliver.call_args.kwargs["secrets"]] == refs
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
        requests = vault_service.list_requests(conn, status="pending")
    assert status == "expired"
    assert len(requests) == 1
    assert requests[0]["secret_name"] is None
    assert requests[0]["delivery"]["protected_secret_names"] == ["A_KEY", "B_KEY"]
    expected_selector = {
        "env": ["A_KEY_USERNAME=A_KEY.username", "B_KEY_USERNAME=B_KEY.username"] if field_refs else refs
    }
    assert requests[0]["delivery"]["source_selector"] == expected_selector
    option = requests[0]["card"]["grant_options"][0]
    assert option["source_selector"] == expected_selector
    assert option["member_snapshot"] == ["A_KEY", "B_KEY"]


def test_run_releases_standard_one_shot_when_protected_cache_is_missing(capfd, monkeypatch):
    from vibe import api

    standard_grant = _set_always_ask_standard_tag_grant(["ASK_DEPLOY"], tag="deploy", session_id="ses_cli")
    protected_grant = _set_tag_grant(["PROTECTED_DEPLOY"], tag="deploy", session_id="ses_cli")
    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock(side_effect=api.AvaultError("grant is missing or expired")))
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    code = cli.cmd_vault_run(_ns(tag=["deploy"], command_argv=["python3", "-c", "pass"], session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    with cli._open_vault_engine().connect() as conn:
        statuses = {
            row["id"]: row["status"]
            for row in conn.execute(
                vault_grants.select().where(vault_grants.c.id.in_([standard_grant["id"], protected_grant["id"]]))
            ).mappings()
        }
        requests = vault_service.list_requests(conn, status="pending")
    assert statuses == {standard_grant["id"]: "active", protected_grant["id"]: "expired"}
    assert len(requests) == 1
    assert requests[0]["secret_name"] == "PROTECTED_DEPLOY"
    assert requests[0]["delivery"]["source_selector"] == {"tags": ["deploy"]}
    assert requests[0]["delivery"]["protected_secret_names"] == ["PROTECTED_DEPLOY"]
    assert requests[0]["card"]["grant_options"][0]["member_snapshot"] == ["PROTECTED_DEPLOY"]


def test_fetch_reopens_session_bound_approval_when_agent_cache_is_missing(capfd, monkeypatch):
    from vibe import api

    grant = _set_protected_grant("PROTECTED_KEY", session_id="ses_cli", purpose="fetch")
    with cli._open_vault_engine().begin() as conn:
        conn.execute(
            vault_service.vault_secrets.update()
            .where(vault_service.vault_secrets.c.name == "PROTECTED_KEY")
            .values(policy=json.dumps({"allowed_hosts": ["example.com"], "auth": {"type": "bearer"}}))
        )
    monkeypatch.setattr(api, "avault_agent_deliver_fetch", Mock(side_effect=api.AvaultError("grant is missing or expired")))

    code = cli.cmd_vault_fetch(_ns(auth="PROTECTED_KEY", url="https://example.com/api", method="GET", output=None, session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
        requests = vault_service.list_requests(conn, status="pending")
    assert status == "expired"
    assert requests[0]["secret_name"] == "PROTECTED_KEY"
    assert requests[0]["requester"]["session_id"] == "ses_cli"
    assert requests[0]["delivery"]["session_id"] == "ses_cli"
    assert requests[0]["card"]["grant_options"][0]["purpose"] == "fetch"


def test_inject_reopens_session_bound_approval_when_agent_cache_is_missing(tmp_path, capfd, monkeypatch):
    from vibe import api

    grant = _set_protected_grant("PROTECTED_KEY", session_id="ses_cli", purpose="inject")
    monkeypatch.setattr(api, "avault_agent_deliver_inject", Mock(side_effect=api.AvaultError("grant is missing or expired")))
    out = tmp_path / "out.env"

    code = cli.cmd_vault_inject(_ns(keys="PROTECTED_KEY", out=str(out), format="dotenv", session_id="ses_cli"))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
        requests = vault_service.list_requests(conn, status="pending")
    assert status == "expired"
    assert requests[0]["secret_name"] == "PROTECTED_KEY"
    assert requests[0]["requester"]["session_id"] == "ses_cli"
    assert requests[0]["delivery"]["session_id"] == "ses_cli"
    assert requests[0]["card"]["grant_options"][0]["purpose"] == "inject"


def test_fetch_resolver_publishes_pending_request_when_approval_required(monkeypatch):
    published = []
    monkeypatch.setattr(cli, "_publish_cli_vaults_updated", lambda **kwargs: published.append(kwargs))
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="PROTECTED_KEY", protection="protected", sealed=_sealed("protected"))

    with pytest.raises(cli.TaskCliError) as exc_info:
        cli._resolve_single_vault_delivery(
            cli._open_vault_engine(),
            "PROTECTED_KEY",
            requester={"source": "cli", "session_id": "ses_cli"},
            delivery={"session_id": "ses_cli", "mode": "fetch"},
            purpose="fetch",
        )

    assert exc_info.value.code == "approval_required"
    assert len(published) == 1
    request = published[0]["request"]
    assert published[0]["scope"] == "request"
    assert request["status"] == "pending"
    assert request["secret_name"] == "PROTECTED_KEY"
    assert request["delivery"]["session_id"] == "ses_cli"
    assert request["card"]["grant_options"][0]["purpose"] == "fetch"


def test_inject_resolver_publishes_pending_request_when_approval_required(tmp_path, monkeypatch):
    published = []
    monkeypatch.setattr(cli, "_publish_cli_vaults_updated", lambda **kwargs: published.append(kwargs))
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="PROTECTED_KEY", protection="protected", sealed=_sealed("protected"))

    with pytest.raises(cli.TaskCliError) as exc_info:
        cli._resolve_vault_inject_delivery(
            cli._open_vault_engine(),
            {"PROTECTED_KEY": "PROTECTED_KEY"},
            path=str(tmp_path / "out.env"),
            fmt="dotenv",
            args=_ns(session_id="ses_cli"),
        )

    assert exc_info.value.code == "approval_required"
    assert len(published) == 1
    request = published[0]["request"]
    assert published[0]["scope"] == "request"
    assert request["status"] == "pending"
    assert request["secret_name"] == "PROTECTED_KEY"
    assert request["delivery"]["session_id"] == "ses_cli"
    assert request["card"]["grant_options"][0]["purpose"] == "inject"


def test_run_persists_protected_approval_request_without_grant(capfd):
    with cli._open_vault_engine().begin() as conn:
        create_fixture_secret(conn, name="PROTECTED_KEY", protection="protected", sealed=_sealed("protected"))

    code = cli.cmd_vault_run(_ns(env=["PROTECTED_KEY"], command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()

    assert code == 1
    assert json.loads(captured.err)["code"] == "approval_required"
    with cli._open_vault_engine().connect() as conn:
        requests = vault_service.list_requests(conn, status="pending")
    assert len(requests) == 1
    assert requests[0]["secret_name"] == "PROTECTED_KEY"
    assert requests[0]["delivery"]["mode"] == "run"


def test_run_records_protected_delivery_when_child_exits_70(capfd, monkeypatch):
    from vibe import api

    _set_protected_grant("PROTECTED_KEY")
    monkeypatch.setattr(api, "avault_agent_deliver_run", Mock(return_value={"exit_code": 70}))
    monkeypatch.setattr(api, "avault_deliver_run", Mock())

    assert cli.cmd_vault_run(_ns(env=["PROTECTED_KEY"], command_argv=["python3", "-c", "pass"])) == 70
    assert _secret_meta("PROTECTED_KEY")["use_count"] == 1


def test_run_records_delivery_when_legacy_avault_returns_70(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("NODELIVER_KEY")
    monkeypatch.setattr(api, "avault_deliver_run", Mock(return_value=70))

    assert cli.cmd_vault_run(_ns(env=["NODELIVER_KEY"], command_argv=["python3", "-c", "pass"])) == 70
    assert _secret_meta("NODELIVER_KEY")["use_count"] == 1


def test_run_releases_standard_always_ask_grant_on_explicit_pre_handoff_failure(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli")
    monkeypatch.setattr(api, "avault_deliver_run", Mock(return_value={"exit_code": 70, "delivered": False}))

    assert cli.cmd_vault_run(_ns(env=["ASK_KEY"], command_argv=["python3", "-c", "pass"], session_id="ses_cli")) == 70
    assert _secret_meta("ASK_KEY")["use_count"] == 0
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant["id"])).mappings().one()["status"]
    assert status == "active"


def test_run_bad_command_does_not_call_avault_or_deliver(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    _create_standard_secret("NODELIVER_KEY")
    deliver = Mock(return_value=0)
    monkeypatch.setattr(api, "avault_deliver_run", deliver)

    code = cli.cmd_vault_run(_ns(env=["NODELIVER_KEY"], command_argv=["definitely-not-a-real-binary-xyz123"]))
    captured = capfd.readouterr()
    assert code == 1
    assert json.loads(captured.err)["code"] == "command_not_found"
    deliver.assert_not_called()
    assert _secret_meta("NODELIVER_KEY")["use_count"] == 0


def test_run_missing_secret_is_clean_error(capfd):
    code = cli.cmd_vault_run(_ns(env=["NOPE"], command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()
    assert code == 1
    payload = json.loads(captured.err)
    assert payload["ok"] is False
    assert payload["code"] == "secret_not_found"


def test_run_rejects_bad_env_name(capfd):
    code = cli.cmd_vault_run(_ns(env=["BAD-NAME=KEY"], command_argv=["python3", "-c", "pass"]))
    captured = capfd.readouterr()
    assert code == 1
    assert json.loads(captured.err)["code"] == "invalid_env_name"


def test_export_is_deprecated_and_does_not_touch_db(capfd):
    code = cli.cmd_vault_export(_ns(env=["OPENAI_API_KEY"]))
    captured = capfd.readouterr()
    assert code == 1
    assert json.loads(captured.err)["code"] == "export_deprecated"
    with cli._open_vault_engine().connect() as conn:
        assert vault_service.list_secrets(conn) == []


@pytest.mark.parametrize("word", ["list", "ls", "requests", "pending", "status", "LIST", "Pending"])
def test_request_refuses_listing_words_without_creating_card(capfd, word):
    from sqlalchemy import select
    from storage.models import vault_requests

    code = cli.cmd_vault_request(_ns(name=word))
    captured = capfd.readouterr()
    assert code == 1
    assert captured.out == ""
    payload = json.loads(captured.err)
    assert payload["code"] == "invalid_name"
    assert "does not list requests" in payload["error"]
    assert "vibe data query" in payload["hint"]
    assert "vibe vault await" in payload["hint"]
    assert "vibe vault list" in payload["hint"]
    assert "vault_requests" in payload["example"]
    with cli._open_vault_engine().connect() as conn:
        assert conn.execute(select(vault_requests)).all() == []


def test_request_creates_pending(capfd, monkeypatch):
    monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
    code = cli.cmd_vault_request(_ns(name="WANTED_KEY", reason="need it"))
    captured = capfd.readouterr()
    assert code == 0
    payload = json.loads(captured.out)
    assert payload["secret_name"] == "WANTED_KEY"
    assert payload["status"] == "pending"
    assert payload["request_id"].startswith("vrq_")
    assert "vibe vault await" in payload["message"]


def test_request_accepts_spec_path(tmp_path, capfd):
    spec_path = tmp_path / "request-spec.json"
    spec_path.write_text(
        json.dumps(
            {
                "tags": ["github"],
                "protection": "protected",
                "policy": {"allowed_hosts": ["api.github.com"], "auth": {"type": "bearer"}},
                "links": {"skills": ["github-pr-review"]},
            }
        ),
        encoding="utf-8",
    )

    code = cli.cmd_vault_request(
        _ns(name="GITHUB_TOKEN", reason="need PR status", spec=str(spec_path), session_id="ses_cli")
    )
    payload = json.loads(capfd.readouterr().out)

    assert code == 0
    assert payload["request"]["card"]["spec"]["tags"] == ["github", "skill:github-pr-review"]
    assert payload["request"]["card"]["spec"]["policy"]["allowed_hosts"] == ["api.github.com"]
    assert payload["request"]["card"]["spec"]["links"] == {"skills": ["github-pr-review"]}
    # Default (callback) mode: the agent is auto-resumed on resolution rather than told to poll a
    # request id; the id stays in payload["request_id"]. The message still names the affordance.
    assert "resumes automatically" in payload["message"]
    assert "Provide secret" in payload["message"]
    assert "Add secret" not in payload["message"]


def test_request_rejects_spec_with_plaintext_value(capfd):
    code = cli.cmd_vault_request(_ns(name="BAD_KEY", spec_json='{"policy":{"value":"secret"}}'))
    payload = json.loads(capfd.readouterr().err)

    assert code == 1
    assert payload["code"] == "invalid_spec"


def test_request_case_conflict_uses_name_conflict_code(capfd):
    _create_standard_secret("openAiKey")

    code = cli.cmd_vault_request(_ns(name="OpenAIKey", reason="need it"))
    payload = json.loads(capfd.readouterr().err)

    assert code == 1
    assert payload["code"] == "secret_name_case_conflict"
    assert "openAiKey" in payload["error"]


def test_request_for_existing_secret_returns_fulfilled(tmp_path, capfd, monkeypatch):
    _create_standard_secret("HAVE_KEY")
    assert cli.cmd_vault_request(_ns(name="HAVE_KEY", wait=30)) == 0
    assert json.loads(capfd.readouterr().out)["status"] == "fulfilled"


@pytest.mark.parametrize("already_exists", [False, True])
@pytest.mark.parametrize("with_spec", [False, True])
def test_field_provision_success_hints_use_current_subset(capfd, monkeypatch, already_exists, with_spec):
    def provide_subset():
        _create_standard_secret(
            "LOGIN", default_field="credential", sealed=_sealed("do-not-expose"),
            fields=[{"name": "username", "sealed": _sealed("hidden-user")}],
        )

    def complete_during_wait(request_id, **_kwargs):
        provide_subset()
        with cli._open_vault_engine().connect() as conn:
            return vault_service.get_request(conn, request_id)

    wait = Mock(side_effect=complete_during_wait)
    monkeypatch.setattr(cli, "_wait_for_provision", wait)
    if already_exists:
        provide_subset()
    request_args = ["vault", "request", "LOGIN", "--wait", "30"]
    if with_spec:
        request_args.extend(["--spec-json", '{"fields":["username","password","totp"],"default_field":"password"}'])
    args = cli.build_parser().parse_args(request_args)
    assert cli.cmd_vault_request(args) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["status"] == "fulfilled"
    assert wait.call_count == (0 if already_exists else 1)
    message = payload["message"]
    assert "credential" in message and "username" in message
    assert "LOGIN.credential" in message
    assert "vibe vault run --env LOGIN.username" in message
    assert "password" not in message and "totp" not in message
    assert "do-not-expose" not in message and "hidden-user" not in message


@pytest.mark.parametrize("fulfill", [True, False], ids=["fulfill", "decline"])
def test_request_wait_observes_provision_decision_within_lifetime(capfd, monkeypatch, fulfill):
    def decide_between_polls(_delay):
        with cli._open_vault_engine().begin() as conn:
            req = vault_service.find_pending_provision_request(conn, "WAIT_KEY")
            assert req and req["expires_at"]
            if fulfill:
                vault_service.fulfill_provision(conn, req["id"], Sealed("ct", "nonce", "wrap"))
            else:
                vault_service.deny_request(conn, req["id"])

    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=time.monotonic, sleep=decide_between_polls))
    args = cli.build_parser().parse_args(["vault", "request", "WAIT_KEY", "--wait", "30"])
    assert cli.cmd_vault_request(args) == (0 if fulfill else 1)
    out, err = capfd.readouterr()
    if fulfill:
        result = json.loads(out)
        assert result["request"]["status"] == result["status"] == "fulfilled"
        request_id = result["request_id"]
    else:
        error = json.loads(err)
        assert error["code"] == "request_denied"
        request_id = error["details"]["request_id"]
    with cli._open_vault_engine().connect() as conn:
        assert conn.execute(select(vault_requests.c.callback_status).where(
            vault_requests.c.id == request_id,
        )).scalar_one() == "skipped"


@pytest.mark.parametrize(
    ("terminal_status", "error_code"),
    [
        ("denied", "request_denied"),
        ("expired", "request_expired"),
        ("failed", "request_failed"),
    ],
)
def test_request_wait_suppresses_callback_for_terminal_error_outcomes(
    terminal_status, error_code, capfd, monkeypatch
):
    def wait_mock(request_id, *, timeout, poll_interval=2.0):
        with cli._open_vault_engine().begin() as conn:
            if terminal_status == "denied":
                vault_service.deny_request(conn, request_id)
            else:
                conn.execute(
                    vault_requests.update()
                    .where(vault_requests.c.id == request_id)
                    .values(
                        status=terminal_status,
                        decided_at="2026-01-01T00:00:00+00:00",
                        callback_status="pending",
                    )
                )
            return vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_AGENT)

    monkeypatch.setattr(cli, "_wait_for_provision", wait_mock)

    assert cli.cmd_vault_request(_ns(name="WAIT_KEY", wait=30)) == 1
    payload = json.loads(capfd.readouterr().err)

    assert payload["code"] == error_code
    request_id = payload["details"]["request_id"]
    with cli._open_vault_engine().connect() as conn:
        row = conn.execute(vault_requests.select().where(vault_requests.c.id == request_id)).mappings().one()
    assert row["status"] == terminal_status
    assert row["callback_status"] == "skipped"


def test_wait_for_provision_returns_denied_request():
    with cli._open_vault_engine().begin() as conn:
        req = vault_service.create_provision_request(conn, "WAIT_KEY")
        vault_service.deny_request(conn, req["id"])

    waited = cli._wait_for_provision(req["id"], timeout=1, poll_interval=0.01)

    assert waited is not None
    assert waited["status"] == "denied"


def test_key_export_calls_avault_and_audits(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    blob = {"scheme": "avault-backup-v1", "ciphertext": "wrapped"}
    export = Mock(return_value=blob)
    monkeypatch.setattr(api, "avault_key_export", export)
    monkeypatch.setattr("sys.stdin", io.StringIO("my-passphrase\n"))
    out = tmp_path / "vault-key.json"

    assert cli.cmd_vault_key_export(_ns(out=str(out))) == 0
    capfd.readouterr()
    export.assert_called_once_with("my-passphrase")
    assert json.loads(out.read_text()) == blob
    with cli._open_vault_engine().connect() as conn:
        rows = [dict(r) for r in conn.execute(vault_audit.select()).mappings()]
    assert "key_exported" in {r["event"] for r in rows}
    assert all("my-passphrase" not in json.dumps(r) for r in rows)


def test_key_import_calls_avault_and_audits(tmp_path, capfd, monkeypatch):
    from unittest.mock import Mock

    from vibe import api

    blob = {"scheme": "avault-backup-v1", "ciphertext": "wrapped"}
    path = tmp_path / "vault-key.json"
    path.write_text(json.dumps(blob))
    import_ = Mock(return_value=None)
    monkeypatch.setattr(api, "avault_key_import", import_)
    monkeypatch.setattr("sys.stdin", io.StringIO("pw\n"))

    assert cli.cmd_vault_key_import(_ns(file=str(path), force=True)) == 0
    assert json.loads(capfd.readouterr().out)["imported"] is True
    import_.assert_called_once_with(blob, "pw", force=True)
    with cli._open_vault_engine().connect() as conn:
        rows = [dict(r) for r in conn.execute(vault_audit.select()).mappings()]
    assert "key_imported" in {r["event"] for r in rows}
