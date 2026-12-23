"""Web-side mail decisions. Only the directory request crosses the controller socket."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass

from sqlalchemy import select
from sqlalchemy.engine import Engine

from config.v2_config import V2Config, config_file_lock
from core import mail, mail_checks
from core.mail_checks import Answer, Result, Shown
from core.mail_holds import MailOwner
from core.mail_pins import Binding, Peer, validate_peer
from storage.device_registry import pairing_retired
from storage.models import state_meta
from vibe import internal_client
from vibe.account_session_revoke import pairing_epoch
from vibe.authorization import AuthorizationContext, InstanceAuthorizationError, current_invocation_authority, require_room_owner
from vibe.binding_admission import reset_in_progress
from vibe.remote_access import device_binding
from vibe.sse_broker import broker


@dataclass(frozen=True)
class _Admission:
    binding: Binding
    epoch: str | None
    device: str
    switch_version: str


def authorize(context: AuthorizationContext, local: bool, headers) -> None:
    require_room_owner(context)
    if (not (context.is_remote or local) or current_invocation_authority() is not None
            or any(key in headers for key in ("X-Avibe-Delegated-Caller", "X-Vibe-Delegated-Change",
                                              "X-Avibe-Session-Id", "X-Vibe-Session-Id", "X-Session-Id",
                                              "X-Avibe-Session", "X-Vibe-Session", "X-Vibe-Show-Token"))):
        raise InstanceAuthorizationError("owner")


def parse_answer(body: object) -> Answer:
    if (not isinstance(body, dict) or set(body) != {"instance_id", "key_id", "address", "cause", "answer"}
            or not all(isinstance(s, str) and 0 < len(s) <= 256 and s.isascii() for s in body.values())
            or body["cause"] not in ("key", "moved") or body["answer"] not in ("yes", "no", "allow_again")):
        raise ValueError
    return Answer(Shown(body["instance_id"], body["key_id"], body["address"], body["cause"]), body["answer"])


def _step(engine: Engine, context: AuthorizationContext, answer: Answer | None,
          expected: _Admission | None = None, directory: Peer | None = None) -> list[mail_checks.Card] | Result | _Admission:
    """Config publication and reset seal first take this lock; then reserve SQLite, in that order."""
    require_room_owner(context)
    gone = [] if answer is None else Result(409)
    store = mail.MailStore(engine)
    with engine.connect() as conn:
        if not mail.mailbox_enabled(conn):
            return gone
    preview = answer is not None and answer.answer != "no" and expected is None
    try:
        with config_file_lock():
            config = V2Config.load(recover=False)
            cloud = config.remote_access.vibe_cloud
            binding = Binding(cloud.backend_url.rstrip("/"), cloud.instance_id)
            if context.is_remote and context.instance_id != binding.local_instance_id:
                if expected:
                    return gone  # pairing changed during a permitted request
                raise InstanceAuthorizationError("owner")
            if not binding.local_instance_id or not binding.backend_origin:
                return gone
            owner = MailOwner(store, binding, mail.instance_label(config), authority=context, session_id="")
            with store._connection(write=answer is not None and not preview) as conn:
                version = conn.scalar(select(state_meta.c.updated_at).filter_by(key="experimental.mailbox"))
                live = _Admission(binding, pairing_epoch(config), device_binding(config), version)
                if ((expected and live != expected) or reset_in_progress()
                        or pairing_retired(conn, binding=live.device, epoch=live.epoch)):
                    return gone
                if answer is None:
                    return owner.checks(conn)
                if directory:
                    try:
                        validate_peer(directory, binding, owner.local_label)
                    except mail.MailError:
                        directory = None
                result = owner.answer(conn, answer, directory, preview=preview)
                if result is None:
                    return live
    except mail.MailError as exc:
        if exc.code == "owner_only":
            raise InstanceAuthorizationError("owner") from None
        if exc.code == "mailbox_disabled":
            return gone
        raise
    if result.changed:
        broker.publish(mail_checks.UPDATED, {})
    return result


async def request_checks(engine: Engine, context: AuthorizationContext, answer: Answer | None) -> tuple[dict, int]:
    result = await asyncio.to_thread(_step, engine, context, answer)
    if isinstance(result, list):
        return {"checks": [asdict(card) for card in result]}, 200
    if isinstance(result, _Admission):
        # Don't hold either lock across IPC. Recheck even on timeout: a concurrent
        # no, an Off/On cycle or a reset takes precedence over a retry prompt.
        instance_id = answer.shown.instance_id
        try:
            data = await asyncio.wait_for(internal_client.mail_lookup(instance_id), timeout=20)
            peer = Peer(**data) if data and data.get("instance_id") == instance_id else None
        except Exception:
            peer = None
        result = await asyncio.to_thread(_step, engine, context, answer, result, peer)
    if result.status == 503:
        return {"error": "later"}, 503
    return {"card": asdict(result.card) if result.card else None}, result.status
