"""Owner-only local mailbox settings. No directory or custody operations."""

from __future__ import annotations

from config.v2_config import V2Config, config_file_lock
from core import mail_names
from core.inbox_events import publish_mailboxes_updated
from core.mail import instance_label
from core.mail_exchange_work import registration_known
from core.mail_names import letters_released
from storage.agent_session_rows import reserve_write_lock
from storage.db import _is_sqlite_busy, retry_sqlite_write
from vibe.authorization import (
    AuthorizationContext, InstanceAuthorizationError, current_invocation_authority, require_room_owner,
)
from vibe.binding_admission import reset_in_progress


def authorize(context: AuthorizationContext, local: bool, headers) -> None:
    require_room_owner(context)
    if (not (context.is_remote or local) or current_invocation_authority() is not None
            or any(key in headers for key in ("X-Avibe-Delegated-Caller", "X-Vibe-Delegated-Change",
                                              "X-Avibe-Session-Id", "X-Vibe-Session-Id", "X-Session-Id",
                                              "X-Avibe-Session", "X-Vibe-Session", "X-Vibe-Show-Token"))):
        raise InstanceAuthorizationError("owner")


def availability(context: AuthorizationContext, config: V2Config | None) -> str | None:
    cloud = config.remote_access.vibe_cloud if config else None
    if context.is_remote and (not cloud or not cloud.instance_id or context.instance_id != cloud.instance_id):
        raise InstanceAuthorizationError("owner")
    if not cloud or not cloud.is_runtime_paired():
        return "not_paired"
    if cloud.instance_kind == "organization" or (context.is_remote and context.instance_kind == "organization"):
        return "not_offered"
    if instance_label(config) == "local":
        return "pair_again"
    if reset_in_progress():
        return "later"
    return None


def request_mailbox(get_engine, context: AuthorizationContext, action: str, data: dict, *, ring=None) -> tuple[dict, int]:
    """Off-loop. Retry admission and the complete transaction, never its notification."""
    require_room_owner(context)

    def attempt():
        with config_file_lock(), get_engine().begin() as conn:
            if not letters_released(conn):
                raise mail_names.Refused("not_offered")
            try:
                config = V2Config.load(recover=False, persist_migrations=False)
            except FileNotFoundError:
                raise mail_names.Refused("not_paired") from None
            except (ValueError, OSError):
                raise mail_names.Refused("later", 503) from None
            if error := availability(context, config):
                raise mail_names.Refused(error)
            if action == "list":
                credentials = config.remote_access.vibe_cloud.runtime_credentials()
                if not credentials:
                    raise mail_names.Refused("not_paired")
                bots = mail_names.list_mailboxes(conn, *credentials[:2])
                label = instance_label(config)
                return dict(available=True, avibe=label, bots=bots,
                            registering=any(bot["open"] for bot in bots) and not registration_known(conn, config, label))
            if action == "suggest":
                return {"name": mail_names.suggest(conn, data["bot"])}
            reserve_write_lock(conn)
            if not letters_released(conn):
                raise mail_names.Refused("not_offered")
            return mail_names.edit(conn, action, data)

    def unavailable(reason):
        return {"available": False, "reason": reason, "avibe": None, "bots": []}, 200

    try:
        if action in ("list", "suggest"):
            return attempt(), 200
        result = retry_sqlite_write(attempt)
    except mail_names.Refused as exc:
        if action == "list":
            return unavailable(exc.body["error"])
        return exc.body, exc.status
    except Exception as exc:
        if not _is_sqlite_busy(exc):
            raise
        return unavailable("later") if action == "list" else ({"error": "later"}, 503)
    if ring is not None:
        try:
            ring.nudge(wake=True)
        except Exception:
            pass  # The edit is committed; neither wake is part of its result.
    publish_mailboxes_updated()
    return result, 200
