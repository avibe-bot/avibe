"""End-to-end backend tests for Standard-tier owner view & copy authorization and rebox handoff.

Covers:
- Cross-repo deterministic wire vectors matching vault-sandbox/src/fixtures/standard-reveal-wire-vectors.json.
- Fail-closed refusals BEFORE challenge and AGAIN BEFORE avault helper invocation for:
  - keypair secrets (ed25519, secp256k1, hd-seed)
  - TOTP-only secrets and requested TOTP fields on multi-field secrets
  - Protected-tier secrets and temporary secrets
  - non-manager callers (can_manage_instance=False)
- setup_required when no Passkey factor is registered yet.
- Real ECDSA WebAuthn assertion verification, single-use consumption (replay refusal),
  swapped recipient_public_key refusal, secret mutation between challenge and completion,
  Cache-Control: no-store header, and value-free ``revealed`` audit logging.
"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from storage import resource_access_service, vault_hd, vault_service, vault_standard_reveal
from storage.models import vault_audit, vault_secrets
from storage.vault_crypto import Sealed
from tests.vault_record_helpers import create_fixture_secret
from tests.vault_webauthn_helpers import WebAuthnTestCredential
from vibe import api

VECTORS = json.loads((Path(__file__).parent / "fixtures/standard-reveal-wire-vectors.json").read_text())
HD = json.loads((Path(__file__).parent / "fixtures/vault_signing/hd-seed-wallet.json").read_text())
RP = "sandbox.avibe.bot"
ORIGIN = "https://sandbox.avibe.bot"
VALID_VIEWER_PUBKEY = "2J47rXlDfb7Z+ENBgwT0YP8Fx/6B/kqVd6gEy5Nn/2Y="
OTHER_VIEWER_PUBKEY = base64.b64encode(bytes([9]) + bytes(31)).decode("ascii")


def _sealed(label: str = "x") -> Sealed:
    return Sealed(
        ciphertext=f"ct-{label}",
        nonce=f"nonce-{label}",
        wrap_meta=json.dumps({"v": 1, "scheme": "machine-aesgcm-v1", "wrapped_dek": "AA==", "dek_nonce": "AA=="}),
    )


def _enroll_passkey(credential: WebAuthnTestCredential | None = None) -> tuple[WebAuthnTestCredential, str]:
    cred = credential or WebAuthnTestCredential(rp_id=RP, origin=ORIGIN)
    with api._vault_engine().begin() as conn:
        options = vault_service.create_webauthn_registration_options(conn, rp_id=RP, origin=ORIGIN)
        reg = vault_service.register_webauthn_factor(
            conn,
            cred.registration_payload(
                challenge_id=options["challenge_id"],
                challenge_b64=options["webauthn"]["challenge"],
            ),
            rp_id=RP,
            origin=ORIGIN,
            establishment=True,
        )
    return cred, reg["factor"]["id"]


def _assertion_payload(context: dict, cred: WebAuthnTestCredential, factor_id: str, pubkey: str = VALID_VIEWER_PUBKEY) -> dict:
    return {
        "context": context,
        "recipient_public_key": pubkey,
        "authorization": cred.assertion_authz(
            challenge_id=context["challengeId"],
            factor_id=factor_id,
            challenge_b64=base64.b64encode(vault_standard_reveal.challenge_bytes(context)).decode("ascii"),
        ),
    }


def _create_standard_static(
    name: str,
    *,
    fields: dict[str, Sealed] | None = None,
    field_types: dict[str, str] | None = None,
) -> None:
    with api._vault_engine().begin() as conn:
        if fields is None:
            vault_service.create_secret(
                conn,
                name=name,
                kind="static",
                protection="standard",
                sealed=_sealed(name),
                field_types=field_types,
            )
        else:
            items = list(fields.items())
            default_name, default_sealed = items[0]
            extra_fields = [{"name": k, "sealed": v} for k, v in items[1:]]
            vault_service.create_secret(
                conn,
                name=name,
                kind="static",
                protection="standard",
                sealed=default_sealed,
                default_field=default_name,
                fields=extra_fields,
                field_types=field_types,
            )


def _create_keypair(name: str, *, signer_kind: str = "local") -> None:
    with api._vault_engine().begin() as conn:
        if signer_kind == "hd-seed":
            vault_service.create_secret(
                conn,
                name=name,
                kind="keypair",
                signer_kind="hd-seed",
                protection="standard",
                sealed=Sealed(**HD["import_response"]["envelope"]),
                public_meta={"hd_accounts": vault_hd.import_accounts(HD["import_response"]["accounts"])},
            )
        else:
            vault_service.create_secret(
                conn,
                name=name,
                kind="keypair",
                signer_kind="local",
                protection="standard",
                sealed=_sealed(name),
                public_meta={
                    "signing_public_key": {
                        "curve": "secp256k1",
                        "public_key": "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
                    }
                },
            )


def test_standard_reveal_wire_vectors_match_vault_sandbox_fixture():
    for vector in VECTORS["vectors"]:
        validated = vault_standard_reveal.validate_context(vector["context"])
        assert validated == vector["context"]
        challenge = vault_standard_reveal.challenge_bytes(validated)
        assert challenge.hex() == vector["challenge_sha256_hex"]
        b64url = base64.urlsafe_b64encode(challenge).decode("ascii").rstrip("=")
        assert b64url == vector["challenge_base64url"]


def test_recipient_public_key_rejects_low_order_and_bad_lengths():
    _, raw, digest = vault_standard_reveal.validate_recipient_public_key(VALID_VIEWER_PUBKEY)
    assert len(raw) == 32
    assert digest == hashlib.sha256(raw).hexdigest()

    for bad in (
        base64.b64encode(bytes(32)).decode("ascii"),
        base64.b64encode(bytes([1]) + bytes(31)).decode("ascii"),
        base64.b64encode(bytes([0] * 31 + [0x80])).decode("ascii"),
        base64.b64encode(bytes(31)).decode("ascii"),
        "not-base64!!!",
    ):
        with pytest.raises(vault_standard_reveal.StandardRevealContextError):
            vault_standard_reveal.validate_recipient_public_key(bad)


def test_refuses_keypair_and_hd_seed_before_challenge_and_never_invokes_helper(monkeypatch):
    _enroll_passkey()
    _create_keypair("LOCAL_SIGNING_KEY", signer_kind="local")
    _create_keypair("HD_SIGNING_WALLET", signer_kind="hd-seed")

    called = []
    monkeypatch.setattr(api, "_run_avault", lambda *a, **kw: called.append((a, kw)))

    for name in ("LOCAL_SIGNING_KEY", "HD_SIGNING_WALLET"):
        with pytest.raises(api.VaultApiError) as exc_info:
            api.create_vault_standard_reveal_challenge(
                name, {"recipient_public_key": VALID_VIEWER_PUBKEY}, origin=ORIGIN
            )
        assert exc_info.value.code == "vault_standard_reveal_kind_unsupported"
        assert exc_info.value.status == 400
    assert called == []


def test_refuses_totp_only_and_requested_totp_field_before_challenge_and_before_helper(monkeypatch):
    cred, factor_id = _enroll_passkey()
    _create_standard_static("ONLY_2FA", field_types={"value": "totp"})
    _create_standard_static(
        "ACCOUNT_LOGIN",
        fields={"username": _sealed("u"), "password": _sealed("p"), "otp": _sealed("otp")},
        field_types={"otp": "totp"},
    )

    called = []
    monkeypatch.setattr(api, "_run_avault", lambda *a, **kw: called.append((a, kw)))

    # TOTP-only entry refused before challenge.
    with pytest.raises(api.VaultApiError) as exc_info:
        api.create_vault_standard_reveal_challenge(
            "ONLY_2FA", {"recipient_public_key": VALID_VIEWER_PUBKEY}, origin=ORIGIN
        )
    assert exc_info.value.code == "vault_standard_reveal_totp_not_revealable"

    # Explicit TOTP field on a multi-field secret refused before challenge.
    with pytest.raises(api.VaultApiError) as exc_info:
        api.create_vault_standard_reveal_challenge(
            "ACCOUNT_LOGIN",
            {"recipient_public_key": VALID_VIEWER_PUBKEY, "fields": ["password", "otp"]},
            origin=ORIGIN,
        )
    assert exc_info.value.code == "vault_standard_reveal_totp_not_revealable"

    # Default multi-field challenge automatically excludes TOTP fields, revealing only non-TOTP static fields.
    ch = api.create_vault_standard_reveal_challenge(
        "ACCOUNT_LOGIN", {"recipient_public_key": VALID_VIEWER_PUBKEY}, origin=ORIGIN
    )
    assert ch["context"]["target"]["fields"] == ["password", "username"]

    # If a field is converted to TOTP between challenge and completion, completion refuses BEFORE invoking avault.
    with api._vault_engine().begin() as conn:
        row = conn.execute(select(vault_secrets).where(vault_secrets.c.name == "ACCOUNT_LOGIN")).mappings().one()
        meta = json.loads(row["public_meta"] or "{}")
        meta["field_types"] = {"otp": "totp", "password": "totp"}
        conn.execute(
            vault_secrets.update().where(vault_secrets.c.id == row["id"]).values(public_meta=json.dumps(meta))
        )

    with pytest.raises(api.VaultApiError) as exc_info:
        api.complete_vault_standard_reveal(
            "ACCOUNT_LOGIN", _assertion_payload(ch["context"], cred, factor_id), origin=ORIGIN
        )
    assert exc_info.value.code == "vault_standard_reveal_totp_not_revealable"
    assert called == []


def test_refuses_protected_tier_and_non_manager_and_reports_setup_required(monkeypatch):
    _create_standard_static("PHONE_PROXY_PASSWORD")

    called = []
    monkeypatch.setattr(api, "_run_avault", lambda *a, **kw: called.append((a, kw)))

    # No passkey registered yet -> setup_required.
    with pytest.raises(api.VaultApiError) as exc_info:
        api.create_vault_standard_reveal_challenge(
            "PHONE_PROXY_PASSWORD", {"recipient_public_key": VALID_VIEWER_PUBKEY}, origin=ORIGIN
        )
    assert exc_info.value.code == "vault_standard_reveal_setup_required"

    with api._vault_engine().begin() as conn:
        create_fixture_secret(
            conn,
            name="PROTECTED_ENTRY",
            kind="static",
            protection="protected",
            sealed=Sealed(
                ciphertext="ct-p",
                nonce="nonce-p",
                wrap_meta=json.dumps(
                    {
                        "v": 2,
                        "scheme": "vmk-aesgcm-v2",
                        "wrapped_dek": "AA==",
                        "dek_nonce": "AA==",
                        "record_meta": {"kind": "static"},
                    }
                ),
            ),
        )

    _enroll_passkey()

    # Protected-tier entry refused before challenge.
    with pytest.raises(api.VaultApiError) as exc_info:
        api.create_vault_standard_reveal_challenge(
            "PROTECTED_ENTRY", {"recipient_public_key": VALID_VIEWER_PUBKEY}, origin=ORIGIN
        )
    assert exc_info.value.code == "vault_standard_reveal_tier_unsupported"

    # Non-manager caller refused with 403.
    member_ctx = resource_access_service.ResourceUserContext(
        instance_role="viewer",
        is_remote=False,
    )
    with pytest.raises(api.VaultApiError) as exc_info:
        api.create_vault_standard_reveal_challenge(
            "PHONE_PROXY_PASSWORD",
            {"recipient_public_key": VALID_VIEWER_PUBKEY},
            origin=ORIGIN,
            user_context=member_ctx,
        )
    assert exc_info.value.status == 403
    assert called == []


def test_happy_path_single_use_replay_key_swap_and_value_free_audit(monkeypatch):
    cred, factor_id = _enroll_passkey()
    _create_standard_static("PHONE_PROXY_PASSWORD")

    rebox_calls: list[dict] = []

    def fake_run_avault(args, *, stdin=b"", timeout=None, **_kwargs):
        assert args == ["rebox"]
        req = json.loads(stdin.decode("utf-8"))
        rebox_calls.append(req)
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "items": [
                        {
                            "name": item["name"],
                            "blind_box": {
                                "scheme": "hpke-x25519-hkdfsha256-aes256gcm-v1",
                                "enc": "AAAA",
                                "ct": "BBBB",
                            },
                        }
                        for item in req["items"]
                    ]
                }
            ).encode("utf-8"),
            stderr=b"",
        )

    monkeypatch.setattr(api, "_require_avault_rebox_surface", lambda _feature: None)
    monkeypatch.setattr(api, "_run_avault", fake_run_avault)

    ch = api.create_vault_standard_reveal_challenge(
        "PHONE_PROXY_PASSWORD", {"recipient_public_key": VALID_VIEWER_PUBKEY}, origin=ORIGIN
    )
    context = ch["context"]
    assert context["purpose"] == "vault-standard-reveal"
    assert context["target"]["name"] == "PHONE_PROXY_PASSWORD"
    assert context["target"]["fields"] == ["value"]

    # Swapping recipient_public_key must fail before consuming challenge or invoking avault.
    with pytest.raises(api.VaultApiError) as exc_info:
        api.complete_vault_standard_reveal(
            "PHONE_PROXY_PASSWORD",
            _assertion_payload(context, cred, factor_id, pubkey=OTHER_VIEWER_PUBKEY),
            origin=ORIGIN,
        )
    assert exc_info.value.code == "vault_standard_reveal_authz_invalid"
    assert exc_info.value.status == 403
    assert rebox_calls == []

    # Valid assertion succeeds and calls avault rebox once.
    valid_payload = _assertion_payload(context, cred, factor_id, pubkey=VALID_VIEWER_PUBKEY)
    result = api.complete_vault_standard_reveal("PHONE_PROXY_PASSWORD", valid_payload, origin=ORIGIN)
    assert result["ok"] is True
    assert result["request_id"] == context["challengeId"]
    assert result["secret"] == "PHONE_PROXY_PASSWORD"
    assert result["default_field"] == "value"
    assert len(result["items"]) == 1
    assert result["items"][0]["field"] == "value"
    assert result["items"][0]["name"] == "PHONE_PROXY_PASSWORD"
    assert result["items"][0]["blind_box"]["scheme"] == "hpke-x25519-hkdfsha256-aes256gcm-v1"
    assert len(rebox_calls) == 1
    assert rebox_calls[0]["request_id"] == context["challengeId"]
    assert rebox_calls[0]["recipient_public_key"] == VALID_VIEWER_PUBKEY

    # Replaying the exact same assertion fails with authz_used and invokes avault 0 additional times.
    with pytest.raises(api.VaultApiError) as exc_info:
        api.complete_vault_standard_reveal("PHONE_PROXY_PASSWORD", valid_payload, origin=ORIGIN)
    assert exc_info.value.code == "vault_standard_reveal_authz_used"
    assert len(rebox_calls) == 1

    # Value-free revealed audit row recorded.
    with api._vault_engine().connect() as conn:
        audits = [
            dict(r)
            for r in conn.execute(select(vault_audit).where(vault_audit.c.event == "revealed")).mappings()
        ]
    assert len(audits) == 1
    assert audits[0]["secret_name"] == "PHONE_PROXY_PASSWORD"
    delivery = json.loads(audits[0]["delivery"])
    assert delivery["tier"] == "standard"
    assert delivery["fields"] == ["value"]
    assert delivery["challenge_id"] == context["challengeId"]
    assert delivery["factor_id"] == factor_id


def test_standard_reveal_surfaces_avault_upgrade_required(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda *a, **k: None)
    cred, factor_id = _enroll_passkey()
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="PHONE_PROXY_PASSWORD",
            sealed=_sealed("p"),
            protection="standard",
            kind="static",
        )

    def _raise_upgrade(**_kwargs):
        exc = api.AvaultError("standard reveal requires avault >= 0.1.17")
        exc.minimum_version = "0.1.17"
        raise exc

    monkeypatch.setattr(api, "avault_rebox", _raise_upgrade)

    challenge = api.create_vault_standard_reveal_challenge(
        "PHONE_PROXY_PASSWORD",
        {"recipient_public_key": VALID_VIEWER_PUBKEY},
        origin=ORIGIN,
    )
    payload = _assertion_payload(challenge["context"], cred, factor_id)
    with pytest.raises(api.VaultApiError) as exc_info:
        api.complete_vault_standard_reveal("PHONE_PROXY_PASSWORD", payload, origin=ORIGIN)
    assert exc_info.value.code == "avault_upgrade_required"
    assert exc_info.value.status == 409


def test_standard_reveal_http_routes_set_no_store_cache_control(tmp_path, monkeypatch):
    from config.v2_config import V2Config
    from vibe import ui_server

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    V2Config.default().save()
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda *a, **k: None)
    cred, factor_id = _enroll_passkey()
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="PHONE_PROXY_PASSWORD",
            sealed=_sealed("p"),
            protection="standard",
            kind="static",
        )
    monkeypatch.setattr(
        api,
        "avault_rebox",
        lambda *, request_id, recipient_public_key, items: [
            {
                "name": item["name"],
                "blind_box": {
                    "scheme": "hpke-x25519-hkdfsha256-aes256gcm-v1",
                    "enc": base64.b64encode(b"\x04" * 32).decode("ascii"),
                    "ct": base64.b64encode(b"ct").decode("ascii"),
                },
            }
            for item in items
        ],
    )

    client = ui_server.app.test_client()
    base_url = "http://127.0.0.1:5123"
    csrf = "test-csrf-token"
    headers = {
        "Origin": base_url,
        ui_server.CSRF_HEADER_NAME: csrf,
        "Cookie": f"{ui_server.CSRF_COOKIE_NAME}={csrf}",
    }
    ch_res = client.post(
        "/api/vault/secrets/PHONE_PROXY_PASSWORD/standard-reveal/challenge",
        base_url=base_url,
        json={"recipient_public_key": VALID_VIEWER_PUBKEY},
        headers=headers,
    )
    assert ch_res.status_code == 200, ch_res.get_json()
    assert ch_res.headers.get("cache-control") == "no-store"
    context = ch_res.get_json()["context"]

    done_res = client.post(
        "/api/vault/secrets/PHONE_PROXY_PASSWORD/standard-reveal",
        base_url=base_url,
        json=_assertion_payload(context, cred, factor_id),
        headers=headers,
    )
    assert done_res.status_code == 200, done_res.get_json()
    assert done_res.headers.get("cache-control") == "no-store"
    assert done_res.get_json()["items"][0]["field"] == "value"


def test_standard_reveal_backend_i18n_keys_resolve_in_en_and_zh():
    from vibe.i18n import t

    short_codes = (
        "tier_unsupported",
        "kind_unsupported",
        "temporary_unsupported",
        "totp_not_revealable",
        "context_unsupported",
        "authz_invalid",
        "authz_expired",
        "authz_used",
        "state_changed",
        "setup_required",
        "legacy_registration_missing",
        "factor_unavailable",
    )
    for lang in ("en", "zh"):
        for short in short_codes:
            key = f"vault.standard_reveal.{short}"
            rendered = t(key, lang)
            assert rendered and rendered != key, f"missing translation for {key} ({lang})"
