"""Tests for Vault `--env-from` prefix-free multi-field expansion and tier field limits."""

from __future__ import annotations

import argparse
import base64

import pytest

from storage import vault_service as vs
from storage.db import create_sqlite_engine
from storage.models import metadata
from storage.vault_crypto import Sealed
from vibe import cli


def _sealed(tag: str = "x") -> Sealed:
    return Sealed(
        ciphertext=base64.b64encode(f"ct-{tag}".encode()).decode(),
        nonce=base64.b64encode(b"0123456789ab").decode(),
        wrap_meta='{"v":1,"scheme":"machine-aesgcm-v1","wrapped_dek":"AA=="}',
    )


@pytest.fixture
def vault_engine(tmp_path):
    engine = create_sqlite_engine(tmp_path / "env-from.sqlite")
    metadata.create_all(engine)
    yield engine
    engine.dispose()


def test_expand_env_from_maps_fields_to_uppercase_without_secret_prefix(vault_engine):
    with vault_engine.begin() as conn:
        vs.create_secret(
            conn,
            name="MY_APP_ENV",
            sealed=_sealed("db"),
            default_field="database_url",
            fields=[
                {"name": "redis_url", "sealed": _sealed("redis")},
                {"name": "next_public_api", "sealed": _sealed("pub")},
            ],
        )
        expanded = vs.expand_value_delivery_selector(conn, env_from=["MY_APP_ENV"])
    assert expanded["source_selector"] == {"env_from": ["MY_APP_ENV"]}
    assert [(item["env"], item["record"]) for item in expanded["secrets"]] == [
        ("DATABASE_URL", "MY_APP_ENV"),
        ("REDIS_URL", "MY_APP_ENV.redis_url"),
        ("NEXT_PUBLIC_API", "MY_APP_ENV.next_public_api"),
    ]


def test_expand_env_from_detects_cross_secret_and_env_conflicts(vault_engine):
    with vault_engine.begin() as conn:
        vs.create_secret(conn, name="APP_A", sealed=_sealed("a"), default_field="database_url")
        vs.create_secret(conn, name="APP_B", sealed=_sealed("b"), default_field="database_url")
        vs.create_secret(conn, name="DATABASE_URL", sealed=_sealed("top"))
        with pytest.raises(vs.InvalidRequestError, match="multiple vault records"):
            vs.expand_value_delivery_selector(conn, env_from=["APP_A", "APP_B"])
        with pytest.raises(vs.InvalidRequestError, match="multiple vault records"):
            vs.expand_value_delivery_selector(conn, env=["DATABASE_URL"], env_from=["APP_A"])


def test_expand_env_from_rejects_field_refs_and_keypairs(vault_engine):
    with vault_engine.begin() as conn:
        vs.create_secret(conn, name="APP_ENV", sealed=_sealed("a"), default_field="database_url")
        vs.create_secret(conn, name="WALLET", sealed=_sealed("k"), kind="keypair")
        with pytest.raises(vs.InvalidRequestError, match="invalid env_from"):
            vs.expand_value_delivery_selector(conn, env_from=["APP_ENV.database_url"])
        with pytest.raises(vs.KeypairNotValueDeliverableError):
            vs.expand_value_delivery_selector(conn, env_from=["WALLET"])


def test_cli_parsers_accept_env_from_for_run_and_inject(vault_engine):
    with vault_engine.begin() as conn:
        vs.create_secret(
            conn,
            name="MY_APP_ENV",
            sealed=_sealed("db"),
            default_field="database_url",
            fields=[{"name": "redis_url", "sealed": _sealed("redis")}],
        )
    parser = cli.build_parser()
    run_args = parser.parse_args(["vault", "run", "--env-from", "MY_APP_ENV", "--", "env"])
    mapping, selector = cli._resolve_vault_run_selectors(vault_engine, run_args)
    assert mapping == {"DATABASE_URL": "MY_APP_ENV", "REDIS_URL": "MY_APP_ENV.redis_url"}
    assert selector == {"env_from": ["MY_APP_ENV"]}

    inject_args = parser.parse_args(["vault", "inject", "--env-from", "MY_APP_ENV", "--out", "out.env"])
    assert inject_args.env_from == ["MY_APP_ENV"]
    mapping_inj, selector_inj = cli._resolve_vault_run_selectors(
        vault_engine,
        argparse.Namespace(**vars(inject_args)),
        help_command="vibe vault inject --help",
        delivery_mode="inject",
    )
    assert mapping_inj == {"DATABASE_URL": "MY_APP_ENV", "REDIS_URL": "MY_APP_ENV.redis_url"}
    assert selector_inj == {"env_from": ["MY_APP_ENV"]}


def test_field_cap_is_128_for_standard_and_32_for_protected(vault_engine):
    with vault_engine.begin() as conn:
        # Standard supports up to 128 fields.
        meta_std = vs.create_secret(
            conn,
            name="BIG_STD_ENV",
            sealed=_sealed("d"),
            default_field="f0",
            fields=[{"name": f"f{i}", "sealed": _sealed(str(i))} for i in range(1, 128)],
        )
        assert len(meta_std["fields"]) == 128
        with pytest.raises(vs.TooManyFieldsError, match="128"):
            vs.create_secret(
                conn,
                name="TOO_BIG_STD",
                sealed=_sealed("d"),
                default_field="f0",
                fields=[{"name": f"f{i}", "sealed": _sealed(str(i))} for i in range(1, 129)],
            )
        # Protected stays bounded at 32 until vault-sandbox promotes REVEAL_MAX_FIELDS=128.
        meta_prot = vs.create_secret(
            conn,
            name="PROT_ENV",
            sealed=_sealed("p"),
            protection="protected",
            default_field="f0",
            fields=[{"name": f"f{i}", "sealed": _sealed(str(i))} for i in range(1, 32)],
        )
        assert len(meta_prot["fields"]) == 32
        with pytest.raises(vs.TooManyFieldsError, match="32"):
            vs.create_secret(
                conn,
                name="TOO_BIG_PROT",
                sealed=_sealed("p"),
                protection="protected",
                default_field="f0",
                fields=[{"name": f"f{i}", "sealed": _sealed(str(i))} for i in range(1, 33)],
            )
