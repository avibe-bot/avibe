"""Owner operations on friend grants. A lookup holds neither lock and is never retried as a database write."""
from __future__ import annotations

from contextlib import contextmanager

from config.v2_config import V2Config, config_file_lock
from core import mail, mail_friend_settings as settings, mail_names
from core.mail import MailError, MailStore
from core.mail_friends import Friends
from core.mail_peer import PeerMailStore
from core.mail_pins import Binding
from core.mail_relay import Failure, Relay, RelayError
from storage.agent_session_rows import reserve_write_lock
from storage.db import _is_sqlite_busy, retry_sqlite_write
from storage.device_registry import pairing_retired
from vibe.account_session_revoke import pairing_epoch
from vibe.authorization import AuthorizationContext, require_room_owner
from vibe.mailboxes import availability, owner_config
from vibe.remote_access import device_binding


def _book(conn, store, config):
    cloud = config.remote_access.vibe_cloud
    credentials = cloud.runtime_credentials()
    if not credentials or cloud.backend_url not in (credentials[0], credentials[0] + "/") or credentials[1] != cloud.instance_id:
        raise MailError("not_paired")
    if pairing_retired(conn, binding=device_binding(config), epoch=pairing_epoch(config)):
        raise MailError("pair_again")
    return Friends(PeerMailStore(store, Binding(*credentials[:2]), mail.instance_label(config)))


def propose(store: MailStore, session_id: str, args) -> dict:
    store.require_writer(session_id)
    if (vars(args).keys() != {"mail_command", "address", "note"} or not isinstance(args.address, str)
            or not isinstance(args.note, str)):
        raise MailError("invalid_arguments")
    with config_file_lock(), store._connection(write=True) as conn:
        try:
            config = V2Config.load(recover=False, persist_migrations=False)
        except (OSError, ValueError):
            raise MailError("not_paired") from None
        if reason := availability(AuthorizationContext(), config):
            raise MailError(reason)
        return settings.propose(conn, _book(conn, store, config), session_id, args.address, args.note)


def request_friends(get_engine, context: AuthorizationContext, action: str, data: dict) -> tuple[dict, int]:
    require_room_owner(context)
    reading = action in ("list", "count")

    @contextmanager
    def admitted(*, write=False, expected=None):
        engine = get_engine()
        with mail.transaction(engine) as conn, config_file_lock():
            config = owner_config(conn, context)
            if write:
                reserve_write_lock(conn)
                if not mail_names.letters_released(conn):
                    raise MailError("not_offered")
            book = _book(conn, MailStore(engine, config), config)
            cloud = config.remote_access.vibe_cloud
            scope = (cloud.runtime_credentials(), cloud.session_secret, cloud.public_url, mail_names.open_generation(conn))
            if expected is not None and expected != scope:
                raise MailError("changed")
            yield conn, book, scope

    def run():
        with admitted() as (conn, book, scope):
            if reading:
                return settings.read(conn, book, count=action == "count")
            settings.validate(action, data)
            target = settings.target(conn, book, action, data)

        def fence():
            with admitted(expected=scope) as (conn, book, _):
                if settings.target(conn, book, action, data) != target:
                    raise MailError("changed")

        peer = None
        if target:
            directory = Relay(scope[0], fence)
            peer = directory.lookup(instance_id=target.instance) if target.instance else directory.lookup(label=target.label)
            if peer.label == book.label or peer.instance_id == book.binding.local_instance_id:
                raise MailError("self")

        def apply():
            with admitted(write=True, expected=scope) as (conn, book, _):
                return settings.apply(conn, book, action, data, target, peer)

        return retry_sqlite_write(apply)

    def refused(code, status=409, **details):
        if reading:
            return {"available": False, "reason": code}, 200
        return {"error": code, **details}, status

    try:
        return run(), 200
    except mail_names.Refused as exc:
        return refused(exc.body["error"], exc.status)
    except RelayError as exc:
        if exc.code in (Failure.NO_MAILBOX, Failure.ABSENT):
            return refused("unknown_avibe")
        if exc.code == Failure.LIMIT:
            return refused("limit", retry_after=exc.retry_after or 60)
        return refused("later", 503)
    except MailError as exc:
        if exc.code in ("directory_unusable", "retired_key"):
            return refused("later", 503)
        if exc.code in ("bare_avibe", "invalid_address", "invalid_request"):
            return refused("invalid_request" if exc.code == "invalid_request" else "invalid_address", 422)
        if exc.code == "limit":
            return refused("limit", retry_after=exc.retry_after or 60)
        return refused(exc.code, **exc.details)
    except Exception as exc:
        if not _is_sqlite_busy(exc):
            raise
        return refused("later", 503)
