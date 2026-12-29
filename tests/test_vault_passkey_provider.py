"""Vault and vault-sandbox must classify and gate the same registrations alike."""

import json
from pathlib import Path

import pytest

from storage import vault_webauthn


def _store_vectors():
    fixture = Path(__file__).parent / "fixtures" / "passkey_store_independence_vectors.json"
    cases = json.loads(fixture.read_text(encoding="utf-8"))["cases"]
    assert len(cases) == 32
    return cases


@pytest.mark.parametrize("case", _store_vectors(), ids=lambda case: case["name"])
def test_shared_passkey_store_independence(case):
    registration = vault_webauthn.VerifiedRegistration(
        "id", "key", -7, 1, aaguid=case["new_aaguid"], backup_eligible=case["new_be"],
    )
    provider = vault_webauthn.passkey_provider(registration, case["new_transports"])
    assert provider == case["expected_provider_id"]

    error = None
    try:
        vault_webauthn.assert_independent_passkey_provider(
            case["existing_provider_id"], provider,
            existing_aaguid=case["existing_aaguid"],
            new_aaguid=registration.aaguid,
            new_backup_eligible=registration.backup_eligible,
            confirm_legacy_not_apple=case["confirm_legacy_not_apple"],
            confirm_unverified_store=case["confirm_unverified_store"],
        )
    except ValueError as exc:
        error = str(exc)
    assert error == case["expected_error"]
