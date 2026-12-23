"""Persisted identities of Avibe's runtime credentials (not User Vault records)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PlatformCredentialHealth:
    """Only enabled IM transports paused by credential resolution, never values."""

    approval: tuple[str, ...] = ()
    reentry: tuple[str, ...] = ()

    outside_gui_session: tuple[str, ...] = ()
    remote_access: str = 'ok'
    remote_access_since: str | None = None

    def summary(self) -> dict:
        result = {'state': 'ok', 'affected_platforms': []}
        if self.outside_gui_session:
            result['outside_gui_session'] = list(self.outside_gui_session)
        if self.remote_access != 'ok':
            result.update(remote_access=self.remote_access, remote_access_since=self.remote_access_since)
        platform_state, affected = 'ok', []
        for state, platforms in (('needs_mac_approval', self.approval),
                                 ('outside_gui_session', self.outside_gui_session), ('needs_reentry', self.reentry)):
            if result['state'] == 'ok' and (platforms or self.remote_access == state):
                result['state'] = state
            if platforms:
                platform_state, affected = state, list(platforms)
                break
        if self.remote_access != 'ok':
            result.update(platform_state=platform_state, platform_affected=affected)
        # Older clients label every affected card with the overall state.
        if result['state'] == platform_state:
            result['affected_platforms'] = affected
        return result


@dataclass(frozen=True)
class CredentialField:
    section: str
    group: str
    field: str

    @property
    def key(self) -> str:
        return f"sys.{self.group}.default.{self.field}"

    def owner(self, config: Any) -> Any:
        for part in self.section.split("."):
            config = getattr(config, part, None)
        return config


FIELDS = tuple(
    CredentialField(section, group, field)
    for section, group, names in (
        ("slack", "im.slack", ("bot_token", "app_token", "signing_secret")),
        ("discord", "im.discord", ("bot_token",)),
        ("telegram", "im.telegram", ("bot_token", "webhook_secret_token")),
        ("lark", "im.lark", ("app_secret",)),
        ("wechat", "im.wechat", ("bot_token",)),
        ("gateway", "gateway.relay", ("workspace_token", "client_secret")),
        ("agents.claude", "agent.claude", ("api_key",)),
        ("agents.codex", "agent.codex", ("api_key",)),
        ("agents.antigravity", "agent.antigravity", ("api_key",)),
        ("remote_access.vibe_cloud", "remote.vibe_cloud", ("tunnel_token", "instance_secret", "session_secret")),
    )
    for field in names
)
BY_KEY = {item.key: item for item in FIELDS}
SYSTEM_KEY = re.compile(r"sys(?:\.[a-z0-9_-]{1,64}){4}")
GENERATION = re.compile(r"[0-9a-f]{32}")


def validate_system_key(key: str) -> None:
    if not isinstance(key, str) or len(key) > 256 or not SYSTEM_KEY.fullmatch(key):
        raise ValueError("invalid system credential key")


def valid_generation(value: object) -> bool:
    return isinstance(value, str) and GENERATION.fullmatch(value) is not None


def has_credential(owner: Any, field: str, group: str) -> bool:
    value = getattr(owner, field, None)
    return bool(
        (value.strip() if isinstance(value, str) else value)
        or (
            getattr(owner, field + "_ref", None) == f"sys.{group}.default.{field}"
            and valid_generation(getattr(owner, field + "_generation", None))
        )
    )


def mask_secret_value(value: str | None) -> str | None:
    if not value:
        return value
    if len(value) <= 8:
        return "****"
    prefix = next((p for p in ("xoxb-", "xapp-", "sk-ant-", "sk-") if value.startswith(p)), "")
    # The hint must hide at least one character even for a short prefixed token.
    return (prefix if len(value) > len(prefix) + 4 else "") + "****" + value[-4:]
