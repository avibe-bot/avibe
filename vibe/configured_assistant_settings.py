"""Transaction boundary for backend Settings. Nothing in this module starts a process."""

from __future__ import annotations

import json
from contextlib import nullcontext

from sqlalchemy.exc import SQLAlchemyError

from storage import configured_assistants as registry
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from vibe.assistant_settings import TrialReceipts, command_arguments


class SettingsError(ValueError):
    def __init__(self, key: str, status: int):
        self.key, self.status = key, status
        super().__init__(key)


def apply_settings(method: str, backend: str | None, payload: dict, actor: tuple, receipts: TrialReceipts):
    if backend is not None and not registry.configured_id(backend):
        raise SettingsError("assistant_not_found", 404)
    if method in {"POST", "PATCH"}:
        if set(payload) - {"name", "enabled", "command", "trial_id"} or not payload:
            raise SettingsError("invalid_request", 400)
        if method == "POST" and not {"name", "command"} <= payload.keys():
            raise SettingsError("invalid_request", 400)
        if "name" in payload and not isinstance(payload["name"], str):
            raise SettingsError("invalid_name", 400)
        if "enabled" in payload and type(payload["enabled"]) is not bool:
            raise SettingsError("invalid_enabled", 400)
        if ("command" in payload) != ("trial_id" in payload):
            raise SettingsError("trial_required", 409)
    claim = nullcontext(None)
    if "command" in payload:
        try:
            argv = command_arguments(payload["command"])
        except ValueError as exc:
            raise SettingsError("invalid_command", 400) from exc
        token = payload.get("trial_id")
        if not isinstance(token, str):
            raise SettingsError("trial_expired", 409)
        claim = receipts.claim(token, actor, argv)
    with claim as verified:
        checked = None
        if "command" in payload:
            if verified is None:
                raise SettingsError("trial_expired", 409)
            checked = registry.CheckedCommand(payload["command"], verified.can_resume, json.loads(verified.models_json))
        return _persist_settings(method, backend, payload, checked)


def _persist_settings(method, backend, payload, checked):
    try:
        ensure_sqlite_state()
        engine = get_cached_sqlite_engine()
        if method == "GET":
            with engine.connect() as conn:
                return None, {"ok": True, "assistants": registry.settings_rows(conn)}
        with engine.begin() as conn:
            if method == "POST" and checked is not None:
                backend = registry.create(conn, name=payload["name"], verified=checked, enabled=payload.get("enabled", True))
            elif method == "PATCH" and backend is not None:
                registry.change(conn, backend, name=payload.get("name"), enabled=payload.get("enabled"), verified=checked)
            elif method == "DELETE" and backend is not None:
                registry.remove(conn, backend)
                return backend, {"ok": True}
            else:
                raise SettingsError("invalid_request", 400)
            return backend, {"ok": True, "assistant": registry.settings_rows(conn, backend)[0]}
    except KeyError as exc:
        raise SettingsError("assistant_not_found", 404) from exc
    except SettingsError:
        raise
    except ValueError as exc:
        key = str(exc)
        if key == "agent_no_default_replacement":
            raise SettingsError(key, 409) from exc
        if key in {"invalid_name", "invalid_enabled", "invalid_request", "invalid_model_menu"}:
            raise SettingsError(key, 400) from exc
        raise SettingsError("assistant_state_unavailable", 503) from exc
    except SQLAlchemyError as exc:
        # SQLAlchemy errors may contain the bound command; never project them into HTTP.
        raise SettingsError("assistant_state_unavailable", 503) from exc
