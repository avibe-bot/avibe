"""Letters from Avibes that do not stand in Contacts. They come by a lane of their own and wake nobody. The first one of each rings once.

The relay says nothing about who wrote one. The sealed letter does, and the directory has
to name the same pair. No pin, no friend and no receipt come of it.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, select

from core import mail, mail_enclosed, mail_friends, mail_key_notices, mail_names, mail_own, mail_quiet
from core.mail import Address, Envelope
from core.mail_content import Content, parse_content
from core.mail_peer import Opened, PeerMailStore, _ref_scope, _reference, stranger_scope
from core.mail_pins import Peer, blocked, validate_peer
from core.ulid import ulid
from storage.agent_messages import reserve_number
from storage.models import (
    mail_decisions as decisions, mail_letters as letters, mail_numbers,
    mail_open_limits as limits, mail_peer_refs as refs,
)

OPENS_PER_MINUTE = 30
PER_DAY = 1000  # Against a relay that has gone wrong. It has far tighter limits itself.


@dataclass(frozen=True)
class Taken:
    """The row can go, whatever became of the letter. `wakes` names a Bot that is to be told."""

    stored: bool = False
    wakes: str | None = None


class StrangerStore:
    def __init__(self, peers: PeerMailStore):
        self.peers = peers
        self.store = peers.store
        self.binding = peers.binding
        self.scope = asdict(peers.binding)

    def room(self) -> bool:
        """Before taking a lease, and before every opening. Friends' openings are counted elsewhere."""
        with self.store._connection() as conn:
            now = mail._now()
            opened = conn.scalar(select(func.count()).select_from(limits).filter_by(**self.scope, kind="stranger").where(
                limits.c.expires_at > now.isoformat(), limits.c.expires_at <= (now + timedelta(minutes=1)).isoformat()))
            today = conn.scalar(select(func.count()).select_from(limits).filter_by(**self.scope, kind="stranger_day").where(
                limits.c.expires_at > now.isoformat()))
            return opened < OPENS_PER_MINUTE and today < PER_DAY

    def reserve(self) -> None:
        with self.store._connection(write=True) as conn:
            now = mail._now()
            for kind, window in (("stranger", timedelta(minutes=1)), ("stranger_day", timedelta(days=1))):
                mine = limits.delete().filter_by(**self.scope, kind=kind)
                conn.execute(mine.where((limits.c.expires_at <= now.isoformat()) | (limits.c.expires_at > (now + window).isoformat())))
                conn.execute(limits.insert().values(**self.scope, kind=kind, entry_id=str(uuid4()),
                                                    expires_at=(now + window).isoformat()))

    def _pinned(self, conn, opened: Opened) -> tuple[Peer | None, str | None]:
        """Who stands in Contacts comes first, before any question to the directory. `ask`: under another key than the one he knows, or since that one has
        stopped. Whose it is now only the directory can say."""
        friend = self.peers._friend(conn, opened.sender_id)
        if not friend or friend.state not in ("friend", "stopped", "paused"):
            return None, None
        peer = Peer(friend.instance_id, friend.label, friend.seal_key, friend.sign_key, friend.key_id)
        if friend.state != "friend" or peer.keys() != _keys(opened):
            return None, "ask"
        if friend.added_by == mail_own.OWN and mail_own.missing(conn, self.scope, friend.instance_id):
            return peer, "away"
        return peer, "blocked" if friend.blocked_at else "friend"

    def unknown(self, opened: Opened) -> bool:
        """True if the directory has to be asked who signed it."""
        if opened.kind != 1 or opened.sender_id == self.binding.local_instance_id:
            return False
        with self.store._connection() as conn:
            return self._pinned(conn, opened)[1] in (None, "ask") and not self._settled(conn, opened)

    def _settled(self, conn, opened: Opened) -> bool:
        return bool(conn.scalar(select(decisions.c.action).filter_by(
            **self.scope, kind=1, sender_id=opened.sender_id, letter_id=opened.letter_id).limit(1)))

    def receive(self, opened: Opened, content: bytes, directory: Peer | None) -> Taken:
        """One transaction for the decision and the letter. What does not hold is dropped without a word."""
        if opened.kind != 1 or opened.sender_id == self.binding.local_instance_id:
            return Taken()
        with self.store._connection(write=True, durable=True) as conn:
            if self._settled(conn, opened):
                return Taken()
            peer, standing = self._pinned(conn, opened)
            there = directory if directory and directory.instance_id == opened.sender_id and directory.keys() == _keys(opened) else None
            if standing == "ask" and mail_own.missing(conn, self.scope, opened.sender_id):
                standing = "away"  # Not known to be his now, whatever its key: there is no card on which he could answer.
            elif standing == "ask" and there and mail_friends.observed(conn, self.binding, there, self.peers._friend(conn, opened.sender_id), mail._now()):
                peer, standing = self._pinned(conn, opened)  # The pair that he knows is back.
            if standing == "ask":
                # A new computer, most likely, and this letter may be the first that is heard of it: he is asked about the key, and the letter waits with the strangers'.
                standing = "new_key"
            result = Taken()
            row_id = None
            if peer := peer or there:
                result, row_id = self._store(conn, opened, content, peer, standing)
            conn.execute(decisions.insert().values(
                **self.scope, kind=1, sender_id=opened.sender_id, letter_id=opened.letter_id, sender_key_id=opened.sender_key_id,
                recipient_key_id=opened.recipient_key_id, action="stored" if row_id else "dropped", row_id=row_id))
            return result

    def _store(self, conn, opened: Opened, content: bytes, peer: Peer, standing: str | None) -> tuple[Taken, str | None]:
        try:
            value = parse_content(content, letter_id=opened.letter_id)
            validate_peer(peer, self.binding, self.peers.local_label)
        except (ValueError, RecursionError, mail.MailError):
            return Taken(), None
        friend = self.peers._friend(conn, peer.instance_id) if standing in ("friend", "new_key") else None
        if friend and not mail_friends.stands(conn, self.scope, friend, value.from_name):
            standing = None  # Another partner of a friend's Avibe. He never knew a key of it.
        if value.type != "stranger" or (standing in (None, "new_key") and mail_names.reserved(value.from_name)):
            return Taken(), None
        return self._write(conn, peer, value, standing, opened=opened)

    def first_words(self, conn, peer: Peer, value: Content, now) -> str | None:
        """What an older Avibe has sent along with its request."""
        return self._write(conn, peer, value, None, now)[1]

    def _write(self, conn, peer: Peer, value: Content, standing: str | None, now=None, opened: Opened | None = None) -> tuple[Taken, str | None]:
        bot = mail_names.recipient(conn, value.to_name)
        if bot and not mail._recipient_enabled(conn, bot):
            bot = None
        quiet = stranger = None
        # Is it still his? Until that is known it is a stranger, and wakes nobody, also if this partner wrote to it once.
        away, changed, standing = standing == "away", standing == "new_key", None if standing in ("away", "new_key") else standing
        friend = self.peers._friend(conn, peer.instance_id)
        if not bot:
            quiet = "no_name"
        elif (friend and friend.state != "ended" and friend.blocked_at) or blocked(conn, self.binding, peer.instance_id) or self.peers._shut(
                conn, peer.instance_id, f"{value.from_name}@{peer.instance_id}"):
            quiet = "blocked"
        if standing is None:
            stranger = "avibe" if away else "new_key" if changed else self.peers.known(conn, peer, value.from_name, bot)
        now = now or mail._now()
        # A friend's letter keeps to the friend's threads, whichever way it came.
        scope = _ref_scope(self.binding, peer.instance_id if standing else stranger_scope(peer))
        parent = _reference(conn, scope, value.in_reply_to)
        thread = parent or _reference(conn, scope, value.thread_id)
        uid = ulid(now)
        label = self.peers.local_label
        message_id = f"{uid}@{label}.avibe.email"
        envelope = Envelope(
            id=uid, message_id=message_id, in_reply_to=parent.message_id if parent else None,
            thread_id=thread.thread_id if thread else message_id, route="incoming", verified="peer",
            from_addr=str(Address(value.from_name, peer.label)), to_addr=str(Address(value.to_name, label)),
            from_bot=f"{value.from_name}@{peer.instance_id}", to_bot=bot or "", subject=value.subject,
            date=now.isoformat(), created_at=now.isoformat(), hops=value.hops, size_bytes=len(value.body.encode()),
            quiet=quiet,
        )
        wakes = bot if bot and not quiet and not stranger else None
        empty = bool(wakes) and not mail._has_unread(conn, bot)
        conn.execute(letters.insert().values(**asdict(envelope), body=value.body, peer_instance_id=peer.instance_id,
                                             peer_message_id=value.message_id, claimed_date=value.date, stranger=stranger,
                                             enclosed=mail_enclosed.facts(value.body, opened) if opened else None))
        conn.execute(mail_numbers.insert().values(number=reserve_number(conn), row_id=uid))
        conn.execute(refs.insert().values(**scope, row_id=uid, wire_id=value.message_id))
        self.peers.answered(conn, parent, bot)
        if quiet or stranger:
            mail_quiet.keep(conn, uid, now)
        else:
            self.peers._files(conn, uid, now)
        if stranger == "avibe" and not quiet and not away:
            mail_key_notices.first(conn, self.scope, peer.instance_id, uid, envelope.from_addr.removesuffix(mail._SUFFIX), now)
        if wakes:
            mail._arm_notice(conn, bot, envelope.date, empty_before=empty)
        conn.execution_options(mail_friends_changed=True)  # The owner's pages show it.
        return Taken(stored=True, wakes=wakes), uid


def _keys(opened: Opened) -> tuple[str | None, str, str]:
    return opened.sender_seal_key, opened.sender_sign_key, opened.sender_key_id
