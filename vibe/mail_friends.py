"""What a person does with friend grants. A lookup holds neither lock and is never retried as a database write."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import logging
from math import ceil
from threading import BoundedSemaphore, Lock
from time import monotonic
from weakref import WeakKeyDictionary

from config.v2_config import V2Config
from core import mail, mail_asks, mail_faces, mail_friend_settings as settings, mail_list, mail_names, mail_pages, mail_quiet, mail_sending
from core.mail import MailError, MailStore
from core.mail_friends import Friends, another
from core.mail_peer import PeerMailStore
from core.mail_pins import Binding
from core.mail_relay import Failure, Relay, RelayError
from storage.agent_session_rows import reserve_write_lock
from storage.db import _is_sqlite_busy, retry_sqlite_write
from storage.device_registry import pairing_retired
from vibe.account_session_revoke import pairing_epoch
from vibe.authorization import (
    AuthorizationContext,
    InstanceAuthorizationError,
    current_invocation_authority,
    instance_owner_context,
    require_manager,
)
from vibe.mailboxes import availability, owner_access
from vibe.remote_access import device_binding
from vibe.system_secrets import (
    RemoteCredentialUnavailable, remote_config_lock as config_file_lock, request_credentials, resolve_remote_access,
)


logger = logging.getLogger(__name__)
# The only caller is the owner Web process. Never retain credentials, share
# exchange quotas, or hold this small lock during a directory request.
_previews = WeakKeyDictionary()
_preview_lock = Lock()
# HTTP waits end at the deadline. A stuck DNS call can outlive the request,
# so cap those separately and never occupy the ring resolver's slot.
_lookups = BoundedSemaphore(2)
_dials = BoundedSemaphore(2)
_reports = BoundedSemaphore(1)


def _directory(engine, identity, action, target, credentials, fence):
    with _preview_lock:
        now = monotonic()
        epoch, calls, entries = _previews.get(engine, (None, None, None))
        if epoch != identity:
            calls, entries = deque(), {}
            _previews[engine] = identity, calls, entries
        while calls and calls[0] <= now - 60:
            calls.popleft()
        for label, (stamp, _) in list(entries.items()):
            if stamp <= now - 60:
                del entries[label]
        if action in ("find", "add") and target.label in entries:
            return entries[target.label][1]
        if action == "find":
            if len(calls) >= 20:
                raise MailError("limit", retry_after=ceil(60 - (now - calls[0])))
            calls.append(now)
    if not _lookups.acquire(blocking=False):
        raise MailError("later")
    try:
        directory = Relay(credentials, fence, dial_slots=_dials)
        if action == "find":
            directory.deadline = monotonic() + 5
        result = directory.lookup_entry(label=target.label)
    finally:
        _lookups.release()
    if action == "find":
        fence()
        with _preview_lock:
            if target.label not in entries or entries[target.label][0] <= now:
                entries[target.label] = now, result
    return result


def _book(conn, store, config):
    cloud, status = resolve_remote_access(config)
    if status.error:
        raise MailError("later")
    credentials = cloud.runtime_credentials()
    if not credentials or cloud.backend_url not in (credentials[0], credentials[0] + "/") or credentials[1] != cloud.instance_id:
        raise MailError("not_paired")
    try:
        binding = device_binding(config)
    except RemoteCredentialUnavailable:
        raise MailError("later") from None
    epoch = pairing_epoch(config)
    if not epoch:
        raise MailError("later")
    if pairing_retired(conn, binding=binding, epoch=epoch):
        raise MailError("pair_again")
    return Friends(PeerMailStore(store, Binding(*credentials[:2]), mail.instance_label(config)))


def propose(store: MailStore, session_id: str, args, *, topic: str | None = None) -> dict:
    authority = current_invocation_authority() or instance_owner_context()
    require_manager(authority)
    retract = args.mail_command == "retract"
    if retract:
        store.caller(session_id, history=True)
    else:
        store.require_writer(session_id)
    required = {"mail_command", "address"} if retract else {"mail_command", "address", "note"}
    if vars(args).keys() != required or not all(isinstance(v, str) for v in vars(args).values()):
        raise MailError("invalid_arguments")
    with mail.transaction(store.engine, outer=config_file_lock()) as conn:
        reserve_write_lock(conn)
        if not mail_names.letters_released(conn):
            raise MailError("mailbox_disabled")
        try:
            config = V2Config.load(recover=False, persist_migrations=False)
        except (OSError, ValueError):
            raise MailError("not_paired") from None
        if reason := availability(authority, config):
            raise MailError(reason)
        book = _book(conn, store, config)
        if retract:
            return settings.retract(conn, book, session_id, args.address)
        return settings.propose(conn, book, session_id, args.address, args.note, topic=topic)


def quotable(get_engine, context: AuthorizationContext, uid: str, bot: str | None) -> dict | None:
    """The letter that may hang above the box of this partner's chat, or None: for whoever may open the list of letters,
    in which it must stand, and only one that this partner got or wrote."""
    if not bot or len(uid) > 64:
        return None
    require_manager(context)
    engine = get_engine()
    try:
        with owner_access(engine, context, history=True) as (conn, config):
            return mail_list.quotable(conn, _book(conn, MailStore(engine, config), config), uid, bot, strangers=mail_names.strangers_released(conn))
    except (mail_names.Refused, MailError):
        return None


class _ProofChanged(Exception):
    """A pre-send check or directory read saw a new proof of the very same binding."""


def request_friends(get_engine, context: AuthorizationContext, action: str, data: dict) -> tuple[dict, int]:
    require_manager(context)
    is_owner = context.is_instance_owner
    if action == "own" and not is_owner:
        raise InstanceAuthorizationError("owner")
    reading = action in ("list", "count", "quiet", "letter", "read", "strangers", "stranger", "letters", "file", "face", "threads", "thread")

    @contextmanager
    def admitted(*, write=False, expected=None):
        engine = get_engine()
        history = reading and action != "count"
        with owner_access(engine, context, write=write, history=history) as (conn, config):
            book = _book(conn, MailStore(engine, config), config)
            cloud, status = resolve_remote_access(config)
            if status.error:
                raise MailError("later")
            epoch = pairing_epoch(config)
            if not epoch:
                raise MailError("later")
            scope = (request_credentials(cloud), cloud.session_secret, cloud.public_url, mail_names.open_generation(conn), epoch)
            if expected is not None and expected[1:] != scope[1:]:
                raise MailError("changed")
            yield conn, book, scope, epoch

    def send(scope, verify, call):
        credentials = scope[0]

        def fence():
            nonlocal credentials
            with admitted(expected=scope) as (conn, book, live, _):
                verify(conn, book)
                if live[0] != credentials:
                    credentials = live[0]
                    raise _ProofChanged

        # Keep the original target and admission. Only a pre-write fence or a
        # directory read can ask for this retry, never an uncertain mutation.
        try:
            return call(credentials, fence)
        except _ProofChanged:
            return call(credentials, fence)

    def fetch():
        with admitted(write=True) as (conn, book, _, _):
            return mail_list.fetch(conn, book, data["id"], int(data["n"]), strangers=mail_names.strangers_released(conn))

    def look():
        with admitted(write=True) as (conn, book, _, _):
            return mail_pages.look(conn, book, data["id"], strangers=mail_names.strangers_released(conn))

    def decide():
        wanted, renamed = data.get("from"), None
        if wanted is not None:
            with admitted() as (conn, book, _, _):
                renamed = mail_sending.as_from(conn, data["id"], wanted, book.label)
        with admitted(write=True) as (conn, book, _, epoch):
            asked = book.scope, epoch, data["id"], data["digest"], data["answer"] == "send"
            state = mail_asks.decide(conn, *asked, label=book.label, sends_as=wanted) or mail_sending.decide(conn, *asked, sends_as=renamed)
            return dict(state=state)

    def report():
        with admitted() as (conn, book, scope, _):
            settings.validate(action, data)
            letter = mail_quiet.reported(conn, book, data["id"])

        def verify(conn, book):
            if mail_quiet.reported(conn, book, data["id"]) != letter:
                raise MailError("changed")

        if not _reports.acquire(blocking=False):
            raise MailError("later")
        try:
            send(scope, verify, lambda creds, fence: Relay(creds, fence, dial_slots=_dials).report(letter))
        finally:
            _reports.release()
        return dict(reported=True)

    def run():
        if action == "report":
            return report()
        if action in ("fetch", "seen", "decide"):
            settings.validate(action, data)
            return retry_sqlite_write(dict(fetch=fetch, seen=look, decide=decide)[action])
        with admitted() as (conn, book, scope, epoch):
            if action in ("quiet", "letter", "strangers", "stranger"):
                if action in ("letter", "stranger"):
                    settings.validate(action, data)
                strangers = action.startswith("stranger")
                if strangers and not mail_names.strangers_released(conn):
                    raise MailError("not_offered")
                return mail_quiet.read(conn, book, settings._partners(conn), data.get("id"), strangers=strangers)
            if action in ("letters", "threads", "thread"):
                settings.validate(action, data)
                strangers = mail_names.strangers_released(conn)
                if data.get("box") == "strangers" and not strangers:
                    raise MailError("not_offered")
                names = settings._partners(conn)
                if action == "thread":
                    return mail_pages.thread(conn, book, names, data["id"], before=data.get("before"), alone=data.get("alone") == "1", strangers=strangers)
                if action == "threads":
                    return dict(mail_pages.page(conn, book, names, strangers=strangers, **data), tabs=dict(strangers=strangers))
                return mail_list.page(conn, book, names, strangers=strangers, **data)
            if action == "file":
                settings.validate(action, data)
                return mail_list.file(conn, book, data["id"], strangers=mail_names.strangers_released(conn))
            if action == "face":
                settings.validate(action, data)
                return dict(png=mail_faces.picture(conn, book.scope, data["id"]))
            if action == "read":
                settings.validate(action, data)
                return settings.letter(conn, book, data["id"], data["bot"], data.get("at"))
            if reading:
                return settings.read(conn, book, count=action == "count", is_owner=is_owner)
            settings.validate(action, data)
            if action == "find" and (ordinary := settings.find_outside(conn, book, data)):
                return ordinary
            target = settings.target(conn, book, action, data)
            if action == "find":
                if known := settings.find(conn, book, target.label, target.name):
                    return known
                if not scope[3]:
                    raise MailError("no_own_mailbox")
            identity = book.binding, epoch, book.label, scope[3]

        def verify(conn, book):
            if settings.target(conn, book, action, data) != target:
                raise MailError("changed")

        peer = same_owner = None
        if target:
            peer, same_owner = send(scope, verify, lambda creds, fence: _directory(
                book.store.engine, identity, action, target, creds, fence))
            if peer.label == book.label or peer.instance_id == book.binding.local_instance_id:
                raise MailError("self")
            if action == "find":
                with admitted(expected=scope) as (conn, book, _, _):
                    if known := settings.find(conn, book, target.label, target.name, peer.instance_id):
                        return known
                    former = dict(former=True) if another(conn, book.scope, peer.label, peer.instance_id) else {}
                    return dict(result="found", avibe=peer.label, same_owner=same_owner, **former)

        def apply():
            with admitted(write=True, expected=scope) as (conn, book, _, _):
                return settings.apply(conn, book, action, data, target, peer, same_owner, is_owner=is_owner)

        return retry_sqlite_write(apply)

    def refused(code, status=409, **details):
        if reading and code not in ("changed", "invalid_request"):
            return {"available": False, "reason": code}, 200
        return {"error": code, **details}, status

    try:
        return run(), 200
    except _ProofChanged:
        return refused('later', 503)
    except mail_names.Refused as exc:
        return refused(exc.body["error"], exc.status)
    except RelayError as exc:
        # Only this answer is about the address. Any other 404 says that avibe.bot has no letters for us right now.
        if exc.code == Failure.NO_MAILBOX:
            return refused("unknown_avibe")
        # The page says "later" to most of them. Which it was stands here: what he did and one of our own words, never an address or a letter.
        logger.warning("Contacts: avibe.bot was asked for %s and did not do it: %s", action, exc.code.value)
        if exc.code == Failure.LIMIT:
            return refused("limit", retry_after=exc.retry_after or 60)
        return refused("later", 503)
    except MailError as exc:
        if action == "find" and exc.code == "self":
            return {"result": "self"}, 200
        if exc.code in ("directory_unusable", "retired_key", "later"):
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
