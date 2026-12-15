"""Offline evidence about OpenCode provider logins.

This evidence only decides whether Avibe must ask a live OpenCode server to
remove a login. It never authorizes a removal: the server owns that decision
and the caller re-checks the store after it acts.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable, Iterable

logger = logging.getLogger(__name__)

# Project-level config files OpenCode reads, relative to a project root.
PROJECT_CONFIG_NAMES = (
    "opencode.json",
    "opencode.jsonc",
    ".opencode/opencode.json",
    ".opencode/opencode.jsonc",
)


def _declared_integration_id(config: object, provider_id: str) -> str:
    from vibe.opencode_config import iter_opencode_config_providers

    if not isinstance(config, dict):
        return ""
    provider_cfg = iter_opencode_config_providers(config).get(provider_id)
    if not isinstance(provider_cfg, dict):
        return ""
    return str(provider_cfg.get("integrationID") or "").strip()


def _project_integration_ids(provider_id: str, project_roots: Iterable[Path]) -> tuple[set[str], bool]:
    """Return integration IDs declared for ``provider_id`` by project configs, and whether any was unreadable."""
    from vibe.opencode_config import parse_jsonc_object

    declared: set[str] = set()
    unreadable = False
    seen: set[Path] = set()
    for root in project_roots:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        for name in PROJECT_CONFIG_NAMES:
            path = resolved / name
            if not path.is_file():
                continue
            try:
                parsed = parse_jsonc_object(path.read_text(encoding="utf-8"))
            except Exception:
                unreadable = True
                logger.debug(
                    "Skipping unreadable project OpenCode config %s while checking %s",
                    path,
                    provider_id,
                    exc_info=True,
                )
                continue
            integration_id = _declared_integration_id(parsed, provider_id)
            if integration_id:
                declared.add(integration_id)
    return declared, unreadable


def may_hold_native_login(
    provider_id: str,
    *,
    project_roots: Callable[[], Iterable[Path]],
    include_any_active: bool = False,
    strict: bool = False,
) -> bool:
    """Return True if OpenCode 2.x may hold an active login that ``provider_id`` uses.

    A login matches by provider ID or by an ``integrationID`` declared in the
    user config or a project config. Project configs only force a live check;
    they never grant authority over another provider's login.

    ``include_any_active`` makes any active login require a live check, so a
    disabled or runtime-only alias fails closed. ``strict`` raises when the
    native store is unreadable and treats an unreadable project config as a
    possible login.
    """
    from modules.agents.opencode.v2_client import read_v2_credential_metadata_sync
    from vibe.opencode_config import load_first_opencode_user_config

    pid = str(provider_id or "").strip()
    if not pid:
        return False
    active_ids = {
        str(row.get("integration_id") or "").strip()
        for row in read_v2_credential_metadata_sync(strict=strict)
        if row.get("active", True) and str(row.get("integration_id") or "").strip()
    }
    if not active_ids:
        return False
    target_ids = {pid}
    try:
        probe = load_first_opencode_user_config(logger_instance=logger)
        declared = _declared_integration_id(probe.config if probe is not None else None, pid)
        if declared:
            target_ids.add(declared)
    except Exception:
        logger.debug("Could not inspect opencode.json integrationID for %s", pid, exc_info=True)
    if target_ids & active_ids:
        return True
    try:
        project_ids, unreadable_project_config = _project_integration_ids(pid, project_roots())
        target_ids |= project_ids
    except Exception:
        logger.debug("Could not inspect project opencode.json integrationID for %s", pid, exc_info=True)
        unreadable_project_config = True
    if target_ids & active_ids:
        return True
    if not include_any_active:
        return unreadable_project_config and strict
    return True
