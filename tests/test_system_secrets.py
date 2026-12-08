"""Contract tests for config credential identity and passive, secret-free reads."""

import json

import pytest

from config.credential_fields import BY_KEY, mask_secret_value, validate_system_key
from config.v2_config import V2Config
from vibe import api


# Literal on-disk names from the custody wire contract, not derived from the implementation.
FIELDS = {
    "slack": (
        "im.slack",
        {"bot_token": "xoxb-fixture-slack", "app_token": "xapp-fixture-slack", "signing_secret": "fixture-signing"},
    ),
    "discord": ("im.discord", {"bot_token": "fixture-discord"}),
    "telegram": ("im.telegram", {"bot_token": "123:fixture-telegram", "webhook_secret_token": "fixture-webhook"}),
    "lark": ("im.lark", {"app_secret": "fixture-lark"}),
    "wechat": ("im.wechat", {"bot_token": "fixture-wechat"}),
    "gateway": ("gateway.relay", {"workspace_token": "fixture-workspace", "client_secret": "fixture-client"}),
    "agents.claude": ("agent.claude", {"api_key": "fixture-claude"}),
    "agents.codex": ("agent.codex", {"api_key": "fixture-codex"}),
    "agents.antigravity": ("agent.antigravity", {"api_key": "fixture-antigravity"}),
    "remote_access.vibe_cloud": (
        "remote.vibe_cloud",
        {"instance_secret": "fixture-instance", "tunnel_token": "fixture-tunnel", "session_secret": "fixture-session"},
    ),
}
GEN = "12" * 16


def section(doc, path):
    for part in path.split("."):
        doc = doc.setdefault(part, {})
    return doc


@pytest.mark.parametrize("shape", ["legacy", "refs", "mixed"])
def test_persisted_shapes_and_passive_projection(tmp_path, monkeypatch, shape):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))

    # A passive request must not even resolve a binary path or connect to a socket.
    def unexpected(*args, **kwargs):
        pytest.fail("passive config read reached custody")

    monkeypatch.setattr(api, "_resolve_avault_cli_path", unexpected)
    monkeypatch.setattr(api, "_avault_agent_client", unexpected)
    payload = {
        "mode": "self_host",
        "runtime": {"default_cwd": str(tmp_path)},
        "agents": {},
        "language": "en",
        "platforms": {"enabled": ["slack", "discord", "telegram", "lark", "wechat"], "primary": "slack"},
        "lark": {"app_id": "fixture-app"},
        "remote_access": {"vibe_cloud": {"enabled": True, "instance_id": "fixture-id"}},
    }
    expected = []
    for name, (group, values) in FIELDS.items():
        owner = section(payload, name)
        for field, value in values.items():
            ref = f"sys.{group}.default.{field}"
            sealed = shape == "refs" or (shape == "mixed" and len(expected) % 2 == 0)
            owner[field] = "" if sealed else value
            if sealed:
                owner.update({field + "_ref": ref, field + "_generation": GEN, field + "_masked": "****" + value[-4:]})
            expected.append((name, field, ref, value, sealed))
    assert set(BY_KEY) == {ref for _, _, ref, _, _ in expected}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    config = V2Config.load(path)
    assert not config.load_warnings
    assert config.remote_access.vibe_cloud.is_runtime_paired()
    assert set(config.configured_platforms()) == set(payload["platforms"]["enabled"])
    assert not config.setup_state()["missing_credentials"]
    projection = api.config_to_payload(config)
    config.save(path)
    disk = json.loads(path.read_text(encoding="utf-8"))
    for name, field, ref, value, sealed in expected:
        raw, public = section(disk, name), section(projection, name)
        assert raw[field] == ("" if sealed else value)
        assert raw.get(field + "_ref") == (ref if sealed else None)
        assert raw.get(field + "_generation") == (GEN if sealed else None)
        assert public["has_" + field]
        assert not public.get(field)
        assert public[field + "_masked"].endswith("****" + value[-4:])
        assert field + "_ref" not in public and field + "_generation" not in public


@pytest.mark.parametrize(
    "key",
    [
        "",
        "im.slack.default.bot_token",
        "sys.im.Slack.default.bot_token",
        "sys.im.x./.field",
        "sys.im..default.field",
        "sys.im.x.default.extra.field",
        "sys." + "a" * 65 + ".p.i.f",
        "sys." + ".".join(["a" * 64] * 4),
    ],
)
def test_invalid_names(key):
    with pytest.raises(ValueError, match="invalid system credential key"):
        validate_system_key(key)


def test_short_values_do_not_escape_mask():
    assert mask_secret_value("short") == "****"
    assert mask_secret_value("xoxb-1234") == "****1234"
    assert mask_secret_value("xoxb-testing-1234") == "xoxb-****1234"
    assert mask_secret_value(None) is None
