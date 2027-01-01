"""His other Avibes: they stand in Contacts because they are his, not because anybody added them (contract, Part D).

avibe.bot says only which they are. Each is looked up like a friend, pinned like a friend, and is one from then on: the
same marks, receipts and threads. An entry differs in ``added_by`` alone, and in that a sealed letter between the two
machines carries the names of the partners.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta
import hashlib
import json
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert

from core import contact_labels, mail, mail_friends as grants, mail_key_notices, mail_lines, mail_names, mail_pins, mail_quiet
from core.mail import MailError
from core.mail_content import _CONTROL, Content, build_content
from core.mail_pins import Peer
from storage.models import mail_friend_work as work, mail_friends as friends, mail_letters as letters, mail_peer_refs as refs

#: In ``added_by``. No Bot can have such a handle.
OWN = "@own"
#: What is kept of an Avibe by its number, in ``mail_friend_work``: a question for him, his "not mine" for good, the key of
#: one that left, one that is missing just now, one without a mailbox, the names it told, what it was told, what it is owed,
#: that he has heard of it, who of his has said "not mine" of whom ("sender named", for that counts once), and who had added it, of one that he had made a friend before. Such a one is never lost by what avibe.bot says: every way
#: out of the group leads back to the friend it was. CALLED: his own name and remark for one partner there ("number name"). What that Avibe tells anew never touches it, and it is never told to anybody.
ASK, NO, LEFT, AWAY, NONE, NAMES, TOLD, OWED, SAID, WORD, HAND, CALLED = (
    "own_ask", "own_no", "own_left", "own_away", "own_none", "own_names", "own_told", "own_owed", "own_said", "own_word", "own_hand", "own_called")
MISSING = timedelta(hours=24)
AGAIN = timedelta(hours=1)  # The names are told again to one that has not got them, but not more often.
MOST = 100  # Entries and questions together, whatever avibe.bot names, and so many names of one Avibe.
AT_ONCE, OPEN = 10, 20  # Looked up after one answer; questions that stand at a time.
NOT_HIS = "{avibe} is not an Avibe of your user, though it was listed as one. Your user said so. Its letters are in Junk now."


def _drop(conn, scope, slot, *kinds) -> int:
    return conn.execute(work.delete().filter_by(**scope, slot=slot).where(work.c.kind.in_(kinds))).rowcount


def _data(row) -> dict:
    return json.loads(row.payload_json) if row else {}


def _own(scope):
    return select(friends).filter_by(**scope, added_by=OWN).where(friends.c.state.in_(grants._ACTIVE))


def resting(conn, scope) -> set[str]:
    """Those that a complete answer did not name. Nothing is sent to them, and what they send waits at avibe.bot."""
    return set(conn.scalars(select(work.c.slot).filter_by(**scope, kind=AWAY)))


def missing(conn, scope, instance) -> bool:
    return grants._entry(conn, scope, AWAY, instance) is not None


def standing(scope):
    """Of the questions those that are one now, and his answers that are still to be carried out. Whom he has blocked or
    put out is not asked about. That is said here alone, by what is so now: no way into such a state has to
    remember the question."""
    other = work.alias("shut").c
    return ((work.c.kind == ASK)
            & ~select(other.id).where(*(other[k] == v for k, v in scope.items()), other.slot == work.c.slot, other.kind.in_((NO, "blocked"))).exists()
            & ~select(friends.c.instance_id).filter_by(**scope).where(
                friends.c.instance_id == work.c.slot, friends.c.blocked_at.is_not(None)).exists())


def _agreed(conn, scope) -> list[str]:
    """Those of whom he has said that they are his, and that are not in yet."""
    stamp = mail._now().isoformat()
    rest = select(work.c.slot).filter_by(**scope, kind=NONE).where(work.c.due_at > stamp)
    return [row.slot for row in conn.execute(select(work).filter_by(**scope).where(standing(scope), work.c.slot.not_in(rest))) if _data(row).get("yes")]


def waits(conn, scope) -> list[str]:
    """His answers that can go out or be carried out now, each by its item: they are not for the next regular round."""
    rest = select(work.c.slot).filter_by(**scope, kind=AWAY)
    there = set(conn.scalars(_own(scope).with_only_columns(friends.c.instance_id).where(friends.c.state == "friend", friends.c.instance_id.not_in(rest))))
    owed = conn.execute(select(work.c.slot, work.c.id).filter_by(**scope, kind=OWED)).all()
    return _agreed(conn, scope) + [f"{to} {row.id}" for row in owed if (to := row.slot.split(" ")[0]) in there]


def _drop_each(conn, scope, instance, *kinds) -> None:
    """Of those that are kept by "number something"."""
    conn.execute(work.delete().filter_by(**scope).where(work.c.kind.in_(kinds), work.c.slot.startswith(instance + " ", autoescape=True)))


class OwnAvibes:
    """Operations on a binding already admitted by the exchange or by the owner's page."""

    def __init__(self, book: grants.Friends):
        self.book, self.store, self.scope, self.binding = book, book.store, book.scope, book.binding

    # What avibe.bot says

    def compare(self, ids: set[str], *, open_door: bool) -> list[str]:
        """A whole answer. Whoever is missing in it rests, and leaves after a day. Returns whom to look up."""
        now, stamp = mail._now(), mail._now().isoformat()
        with self.store._connection() as conn:
            if not (todo := self._changes(conn, ids, stamp)):
                return self._unknown(conn, ids, stamp)
        with self.store._connection(write=True) as conn:
            for what, row in self._changes(conn, ids, stamp):
                if what == "back":
                    _drop(conn, self.scope, row.instance_id, AWAY)
                    mail_quiet.befriended(conn, self.scope, grants._peer(row), now)  # What it left with the strangers meanwhile.
                elif what == "away":
                    grants._put(conn, self.scope, AWAY, row.instance_id, {}, now, due=now + MISSING)
                elif what == "leave":
                    self.leave(conn, row, now)
                elif what == "friend":
                    self._friend_again(conn, row)
                elif what == "asked":  # Named again, or not any more: then the question ends after a day, like an entry.
                    conn.execute(work.update().filter_by(id=row.id).values(due_at=None if row.due_at else (now + MISSING).isoformat()))
                elif what == "unasked":
                    _drop(conn, self.scope, row.slot, ASK)
                    mail_key_notices.settle(conn, self.scope, "own:" + row.slot)
                elif open_door and not self._wary(conn):
                    self._move_in(conn, row, now, told=False)
                else:
                    self._ask(conn, row.instance_id, row.label, row.key_id, now, friend=True)
            grants.changed(conn)
            return self._unknown(conn, ids, stamp) if todo else []

    def _changes(self, conn, ids, stamp):
        away = {row.slot: row.due_at for row in conn.execute(select(work).filter_by(**self.scope, kind=AWAY))}
        known, found = {(row.kind, row.slot) for row in conn.execute(select(work.c.kind, work.c.slot).filter_by(**self.scope).where(
            work.c.kind.in_((ASK, NO, HAND))))}, []
        for row in conn.execute(select(friends).filter_by(**self.scope).where(friends.c.state.in_(grants._ACTIVE))).all():
            named = row.instance_id in ids
            if row.added_by != OWN:
                if named and row.state == "friend" and not row.blocked_at and not {(ASK, row.instance_id), (NO, row.instance_id)} & known:
                    found.append(("his", row))
            elif not named and (HAND, row.instance_id) in known:
                found.append(("friend", row))
            elif named and row.instance_id in away:
                found.append(("back", row))
            elif not named and row.instance_id not in away:
                found.append(("away", row))
            elif not named and away[row.instance_id] <= stamp:
                found.append(("leave", row))
        stands = set(conn.scalars(select(work.c.id).filter_by(**self.scope).where(standing(self.scope))))
        for row in conn.execute(select(work).filter_by(**self.scope, kind=ASK)):
            if row.id not in stands:
                found.append(("unasked", row))
            elif row.due_at and row.slot not in ids and row.due_at <= stamp:
                found.append(("unasked", row))
            elif (row.slot in ids) == bool(row.due_at):
                found.append(("asked", row))
        return found

    def _unknown(self, conn, ids, stamp) -> list[str]:
        known = set(conn.scalars(select(friends.c.instance_id).filter_by(**self.scope).where(friends.c.state.in_(grants._ACTIVE))))
        # Whom he has shut out stays out, whatever avibe.bot says of him.
        for row in conn.execute(select(work).filter_by(**self.scope).where(work.c.kind.in_((ASK, NO, NONE, "blocked")))):
            if row.kind in (NO, "blocked") or row.kind == ASK and not _data(row).get("yes") or row.kind == NONE and row.due_at > stamp:
                known.add(row.slot)
        standing = sum(conn.scalar(select(func.count()).select_from(each.subquery())) for each in (
            _own(self.scope), select(work.c.id).filter_by(**self.scope, kind=ASK)))
        return sorted(ids - known - {self.binding.local_instance_id})[:max(0, min(AT_ONCE, MOST - standing))]

    def agreed(self) -> list[str]:
        with self.store._connection() as conn:
            return _agreed(conn, self.scope)

    def leave(self, conn, row, now) -> None:
        grants._put(conn, self.scope, LEFT, row.instance_id, dict(key_id=row.key_id), now)
        self._forget(conn, row)

    def _forget(self, conn, row) -> None:
        self.book.remove_in(conn, row)
        _drop(conn, self.scope, row.instance_id, AWAY, NAMES, TOLD)
        _drop_each(conn, self.scope, row.instance_id, OWED)  # What he calls its partners stays, for it may come back.
        mail_key_notices.settle(conn, self.scope, "own:" + row.instance_id)

    def _move_in(self, conn, row, now, *, told: bool) -> None:
        """A friend he had added himself. The pair, the letters and what he wrote about it stay as they are."""
        grants._put(conn, self.scope, HAND, row.instance_id, dict(added_by=row.added_by, name=row.name, display_name=row.display_name), now)
        conn.execute(friends.update().filter_by(**self.scope, instance_id=row.instance_id).values(added_by=OWN, same_owner=True))
        self._say_joined(conn, row.instance_id, row.label, now, told=told)
        grants.changed(conn)

    def _say_joined(self, conn, instance, label, now, *, told: bool) -> None:
        """Once for each. It may be missing and come back many times, as when it is paired again."""
        if not told and not grants._entry(conn, self.scope, SAID, instance):
            mail_key_notices.tell(conn, self.scope, "own:" + instance, "mail.notice.ownJoined", label, now)
        grants._put(conn, self.scope, SAID, instance, {}, now)

    def _friend_again(self, conn, row) -> None:
        before = _data(grants._entry(conn, self.scope, HAND, row.instance_id))
        conn.execute(friends.update().filter_by(**self.scope, instance_id=row.instance_id).values(
            added_by=before.get("added_by"), same_owner=False, name=row.name or before.get("name"), display_name=row.display_name or before.get("display_name")))
        _drop(conn, self.scope, row.instance_id, AWAY, NAMES, TOLD, HAND)
        _drop_each(conn, self.scope, row.instance_id, OWED)
        contact_labels.rest(conn, self.scope, mail._now(), grants.LIFETIME, instance=row.instance_id)  # The friend's own stay with him.
        mail_key_notices.settle(conn, self.scope, "own:" + row.instance_id)
        grants.changed(conn)

    def nobody(self, instance: str, *, wait=timedelta(hours=1)) -> None:
        """The directory has no mailbox for it, or it cannot be taken now. Not asked again with every answer."""
        now = mail._now()
        with self.store._connection(write=True) as conn:
            grants._put(conn, self.scope, NONE, instance, {}, now, due=now + wait)

    # Joining

    def meet(self, peer: Peer, *, open_door: bool) -> None:
        """A new one, with the pair the directory gives. ``open_door``: remote access is on, so letters open none."""
        instance, now = peer.instance_id, mail._now()
        with self.store._connection(write=True) as conn:
            friend, ask = grants._friend(conn, self.scope, instance), grants._entry(conn, self.scope, ASK, instance)
            if (friend and friend.state in grants._ACTIVE or grants._entry(conn, self.scope, NO, instance)
                    or grants._entry(conn, self.scope, "blocked", instance)):
                return
            asked = _data(ask)
            left, pin = _data(grants._entry(conn, self.scope, LEFT, instance)), mail_pins._pin(conn, self.binding, instance)
            before = left.get("key_id") or pin and pin.key_id
            # Another key never joins by itself, and a yes is for the key that stood there when he said it.
            new_key = bool(before and before != peer.key_id)
            # A name that still means a friend stays his: letters to it would go to that friend. One that a friend had once
            # is handed on by his own yes alone.
            holder = grants.resolve(conn, self.binding, peer.label)
            taken = grants.another(conn, self.scope, peer.label, instance)
            if holder and holder.instance_id != instance:
                return grants._put(conn, self.scope, NONE, instance, {}, now, due=now + AGAIN)
            # One that was in and left comes back as it was. Whatever is new needs the open door, or him.
            by_itself = not ask and not new_key and not taken and (left or open_door and not self._wary(conn))
            if asked.get("yes") and asked.get("key_id") == peer.key_id or by_itself:
                return self._join(conn, peer, now, told=bool(asked), claim=taken)
            if not ask and conn.scalar(select(func.count()).select_from(work).filter_by(**self.scope, kind=ASK)) >= OPEN:
                return grants._put(conn, self.scope, NONE, instance, {}, now, due=now + AGAIN)
            if not ask or asked.get("yes"):
                self._ask(conn, peer.instance_id, peer.label, peer.key_id, now, new_key=new_key or bool(asked))

    def _wary(self, conn) -> bool:
        """After one "not mine" everything new is asked about, until he lets that one go."""
        return any(_data(row).get("wary") for row in conn.execute(select(work).filter_by(**self.scope, kind=NO)).all())

    def _ask(self, conn, instance, label, key_id, now, *, new_key=False, said_by=None, friend=False) -> None:
        grants._put(conn, self.scope, ASK, instance, dict(label=label, key_id=key_id, new_key=new_key, said_by=said_by, friend=friend), now)
        text = "ownAskFriend" if friend else "ownAskAgain" if new_key or said_by else "ownAsk"
        mail_key_notices.tell(conn, self.scope, "own:" + instance, "mail.notice." + text, label, now)
        grants.changed(conn)

    def _join(self, conn, peer: Peer, now, *, told: bool, claim=False) -> None:
        mail_pins.validate_peer(peer, self.binding, self.book.label)
        if grants._owner(conn, self.scope, peer.label) == self.binding.local_instance_id:
            raise MailError("self")
        if conn.scalar(select(func.count()).select_from(grants._active(self.scope).subquery())) >= 5000:
            raise MailError("limit", retry_after=3600)
        peer = grants.follow(conn, self.binding, self.book.label, peer, now, claim=claim)
        prior = grants._friend(conn, self.scope, peer.instance_id)
        # It may have asked to be a friend. Letters under its own request are a yes to it, should one be there before the names.
        request = grants.number(conn, self.scope, peer, now)
        _drop(conn, self.scope, peer.instance_id, "blocked", "incoming", ASK, LEFT, NONE, AWAY, TOLD)
        conn.execute(work.delete().filter_by(**self.scope, kind="blocked").where(work.c.slot.endswith("@" + peer.instance_id, autoescape=True)))  # One partner of it.
        values = dict(**asdict(peer), entry_id=str(uuid4()), request=request, state="friend", since=now.isoformat(), added_by=OWN, name=None,
                      note=None, proposal_bot=None, asked_us=False, same_owner=True, display_name=None, key_changed=None, blocked_at=None,
                      nickname=prior.nickname if prior else None, remark=prior.remark if prior else None)
        conn.execute(insert(friends).values(**self.scope, **values).on_conflict_do_update(set_=values))
        mail_quiet.befriended(conn, self.scope, peer, now)
        grants._invalidate(conn, self.binding, now)
        mail_key_notices.settle(conn, self.scope, "own:" + peer.instance_id)
        self._say_joined(conn, peer.instance_id, peer.label, now, told=told)

    # What he says

    def answer(self, conn, uid: str, mine: bool) -> None:
        now = mail._now()
        row = conn.execute(select(friends).filter_by(**self.scope, entry_id=uid).where(friends.c.state.in_(("friend", "stopped")))).first()
        if row:
            if row.added_by != OWN:
                raise MailError("changed")
            if not mine and grants._entry(conn, self.scope, HAND, row.instance_id):
                return self._still_a_friend(conn, row, now)
            if not mine:
                return self._not_mine(conn, row.instance_id, row.label, now, entry=row)
            # It has another key, and he knows why. The yes is for the key that was seen then, and no other.
            seen = _data(grants._entry(conn, self.scope, LEFT, row.instance_id)).get("seen")
            if row.state != "stopped" or not seen:
                raise MailError("changed")
            self._forget(conn, row)
            grants._put(conn, self.scope, ASK, row.instance_id, dict(label=row.label, key_id=seen, yes=True), now)
            return grants.changed(conn)
        held = conn.execute(select(work).filter_by(**self.scope, id=uid).where(standing(self.scope) | (work.c.kind == "blocked"))).first()
        refused = grants._entry(conn, self.scope, NO, held.slot) if held and held.kind == "blocked" else None
        if not held or held.kind == "blocked" and not (refused and mine):
            raise MailError("changed")
        data = _data(held)
        friend = grants._friend(conn, self.scope, held.slot)
        if held.kind == ASK and friend and friend.state in ("friend", "stopped"):
            if not mine:
                return self._still_a_friend(conn, friend, now)
            _drop(conn, self.scope, held.slot, ASK)
            mail_key_notices.settle(conn, self.scope, "own:" + held.slot)
            self._move_in(conn, friend, now, told=True)
            if friend.state == "stopped" and data.get("seen"):  # Its key changed while he was asked. The card asks about that.
                another_key(conn, self.scope, friend, data["seen"], now)
            return
        if not mine:
            return self._not_mine(conn, held.slot, data["label"], now)
        if refused:  # A mistake. What it wrote comes back, and the next answer of avibe.bot brings it in again.
            mail_quiet.change(conn, self.book, "unblock", held.id)
            key_id = _data(refused).get("key_id")
            _drop(conn, self.scope, held.slot, NO)
        else:
            key_id = data["key_id"]
        grants._put(conn, self.scope, ASK, held.slot, dict(label=data["label"], key_id=key_id, yes=True), now)
        mail_key_notices.settle(conn, self.scope, "own:" + held.slot)
        grants.changed(conn)

    def _still_a_friend(self, conn, row, now) -> None:
        """A true "not mine" about somebody he had made a friend. It ends the question for good, and takes no friend from him."""
        if row.added_by == OWN:
            self._friend_again(conn, row)
        _drop(conn, self.scope, row.instance_id, ASK)
        _drop_each(conn, self.scope, row.instance_id, CALLED)
        grants._put(conn, self.scope, NO, row.instance_id, dict(label=row.label, wary=True), now)
        mail_key_notices.settle(conn, self.scope, "own:" + row.instance_id)
        self._tell_others(conn, row.instance_id, now)

    def _tell_others(self, conn, instance, now) -> None:
        # What it said of others, and they of it, is over with his own word about it.
        slot = work.c.slot
        conn.execute(work.delete().filter_by(**self.scope, kind=WORD).where(
            slot.startswith(instance + " ", autoescape=True) | slot.endswith(" " + instance, autoescape=True)))
        for other in conn.scalars(_own(self.scope).with_only_columns(friends.c.instance_id)).all():
            if other != instance:
                grants._put(conn, self.scope, OWED, f"{other} {instance}", dict(instance=instance), now, due=now)
        grants.changed(conn)

    def _not_mine(self, conn, instance, label, now, *, entry=None) -> None:
        """Out, for good, and with every letter it wrote. Partners that read one are told, and so are his other Avibes."""
        asked = _data(grants._entry(conn, self.scope, ASK, instance))
        names = _data(grants._entry(conn, self.scope, NAMES, instance)).get("names") or []
        if entry:
            c = letters.c
            its = select(c.id).join(refs, refs.c.row_id == c.id).where(
                *(refs.c[k] == v for k, v in self.scope.items()), c.peer_instance_id == instance, c.route == "incoming", c.quiet.is_(None),
                c.stranger.is_(None))  # What it wrote as a stranger, under another key, lies with the strangers and goes below.
            readers = conn.scalars(select(c.to_bot).where(c.id.in_(its), c.read_at.is_not(None)).distinct()).all()
            recent = its.where(c.read_at.is_(None) | (c.date > (now - mail_quiet.KEEP).isoformat()))
            mail_quiet.put_away(conn, list(conn.scalars(recent)), now)
            for bot in readers:
                if mail._recipient_enabled(conn, bot):
                    mail_lines.enqueue(conn, bot, NOT_HIS.format(avibe=label))
            self._forget(conn, entry)
        _drop(conn, self.scope, instance, ASK, LEFT, NONE)
        _drop_each(conn, self.scope, instance, CALLED)
        contact_labels.forget(conn, self.scope, instance=instance)
        grants._put(conn, self.scope, NO, instance, dict(label=label, key_id=entry.key_id if entry else asked.get("key_id"), wary=True), now)
        grants._put(conn, self.scope, "blocked", instance, dict(label=label, address=names[0]["name"] if names else "main", name=None), now)
        mail_quiet._hush(conn, self.scope, instance)
        mail_key_notices.settle(conn, self.scope, "own:" + instance)
        self._tell_others(conn, instance, now)

    def unblocked(self, conn, instance) -> None:
        """He let the refused one go. It never joins, but what is new is no longer asked about because of it."""
        if row := grants._entry(conn, self.scope, NO, instance):
            grants._put(conn, self.scope, NO, instance, dict(_data(row), wary=False), mail._now())

    def let_go(self, conn) -> None:
        """This Avibe has another owner. The group was the one of the owner before; a friend he had made by hand stays that friend."""
        for row in conn.execute(_own(self.scope)).all():
            hand = grants._entry(conn, self.scope, HAND, row.instance_id) is not None
            self._friend_again(conn, row) if hand else self._forget(conn, row)
            if not hand:
                contact_labels.forget(conn, self.scope, instance=row.instance_id)
        conn.execute(work.delete().filter_by(**self.scope).where(work.c.kind.in_(
            (ASK, NO, LEFT, AWAY, NONE, NAMES, TOLD, OWED, SAID, WORD, HAND, CALLED))
            | (work.c.kind == mail_key_notices.KIND) & work.c.slot.startswith("own:", autoescape=True)))
        grants.changed(conn)

    # What the two machines tell each other

    def roster(self, conn) -> list[dict]:
        """The partners here with a mailbox, by the name each writes from."""
        called, n = mail_names._bots(conn), mail_names.names.c
        rows = conn.execute(select(n.name, n.bot).filter_by(closed_at=None, writes_from=True).order_by(n.since, n.name).limit(MOST)).all()
        return [dict(name=name, display=_CONTROL.sub("", called.get(bot) or "").strip()[:64].strip() or None) for name, bot in rows]

    def due(self) -> list[tuple[Peer, str, str, str]]:
        """Letters for his other Avibes: (to, type, body, what it settles). The list of names goes at the first meeting and at every change."""
        with self.store._connection() as conn:
            rest, found, names = resting(conn, self.scope), [], self.roster(conn)
            theirs = set(conn.scalars(select(work.c.slot).filter_by(**self.scope, kind=NAMES)))
            now, told = mail._now().isoformat(), {row.slot: _data(row) for row in conn.execute(select(work).filter_by(**self.scope, kind=TOLD))}
            owed = conn.execute(select(work).filter_by(**self.scope, kind=OWED)).all()
            for row in conn.execute(_own(self.scope)).all():
                if row.state != "friend" or row.instance_id in rest:
                    continue
                # ``yours``: whether we have theirs. Whoever took the other in first told its names to somebody who threw them away.
                body = json.dumps(dict(names=names, yours=row.instance_id in theirs), ensure_ascii=False, separators=(",", ":"))
                mark = hashlib.sha256(body.encode()).hexdigest()
                before = told.get(row.instance_id, {})
                if before.get("mark") != mark and before.get("wait", "") <= now:
                    found.append((grants._peer(row), "roster", body, mark))
                found += [(grants._peer(row), "not_mine", each.payload_json, each.id) for each in owed if each.slot.startswith(row.instance_id + " ")]
            return found

    def heard_at(self) -> dict[str, str]:
        with self.store._connection() as conn:
            return {row.slot: row.created_at for row in conn.execute(select(work).filter_by(**self.scope, kind=NAMES))}

    def content(self, conn, kind, body, letter_id) -> bytes:
        n = mail_names.names.c
        name = mail_names.writer(conn, "main") or conn.scalar(select(n.name).filter_by(closed_at=None, writes_from=True).order_by(n.since, n.name).limit(1))
        if not name:
            raise MailError("no_own_mailbox")
        return build_content(Content(name, name, "", mail._now().isoformat(), 0, letter_id, None, None, body, self.book.label, letter_id, None, type=kind))

    def told(self, peer: Peer, kind: str, settles: str) -> None:
        with self.store._connection(write=True) as conn:
            if kind == "roster":
                before = _data(grants._entry(conn, self.scope, TOLD, peer.instance_id))
                grants._put(conn, self.scope, TOLD, peer.instance_id, dict(mark=settles, again=before.get("again")), mail._now())
            else:
                conn.execute(work.delete().filter_by(**self.scope, kind=OWED, id=settles))


def another_key(conn, scope, friend, seen: str, now) -> None:
    """Remembered with the stop, for his answer. Where he has not said yet whether it is his, with that question."""
    if friend.added_by == OWN or friend.state == "stopped":
        return grants._put(conn, scope, LEFT, friend.instance_id, dict(key_id=friend.key_id, seen=seen), now)
    if ask := grants._entry(conn, scope, ASK, friend.instance_id):
        conn.execute(work.update().filter_by(id=ask.id).values(payload_json=json.dumps(dict(_data(ask), seen=seen), ensure_ascii=False)))


def heard(conn, book, friend, value: Content, now) -> None:
    """From an entry of the group, under its pinned pair. Whatever else says such a thing is thrown away before."""
    own = OwnAvibes(book)
    try:
        said = json.loads(value.body)
        if value.type == "roster":
            names = _names(said)
            if names != _data(grants._entry(conn, book.scope, NAMES, friend.instance_id)).get("names"):
                grants._put(conn, book.scope, NAMES, friend.instance_id, dict(names=names), now)
                grants.changed(conn)
            told = _data(grants._entry(conn, book.scope, TOLD, friend.instance_id))
            if not said["yours"] and told.get("mark"):
                last = told.get("again")
                wait = max(now.isoformat(), (datetime.fromisoformat(last) + AGAIN).isoformat()) if last else now.isoformat()
                grants._put(conn, book.scope, TOLD, friend.instance_id, dict(mark=None, wait=wait, again=wait), now)
            return
        instance = said["instance"]
        if said.keys() != {"instance"} or not isinstance(instance, str):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return
    if instance in (book.binding.local_instance_id, friend.instance_id):
        return
    # It asks, it never deletes for good: a false one among his can make a question, and take no true one away.
    # And once: after his answer the same word from the same sender would throw it out again, and what waits with it.
    row = conn.execute(_own(book.scope).where(friends.c.instance_id == instance)).first()
    said_it = f"{friend.instance_id} {instance}"
    if row and not grants._entry(conn, book.scope, WORD, said_it):
        grants._put(conn, book.scope, WORD, said_it, {}, now)
        hand = grants._entry(conn, book.scope, HAND, instance) is not None
        own._friend_again(conn, row) if hand else own._forget(conn, row)
        own._ask(conn, instance, row.label, row.key_id, now, said_by=friend.label, friend=hand)


def _names(said) -> list[dict]:
    if not isinstance(said, dict) or said.keys() != {"names", "yours"} or type(said["yours"]) is not bool or not isinstance(said["names"], list) or len(said["names"]) > MOST:
        raise ValueError
    found = {}
    for each in said["names"]:
        if not isinstance(each, dict) or each.keys() != {"name", "display"}:
            raise ValueError
        mail_names.check_name(each["name"])
        display = each["display"]
        if display is not None and (not isinstance(display, str) or len(display) > 64 or _CONTROL.search(display)):
            raise ValueError
        found[each["name"]] = dict(name=each["name"], display=display and display.strip() or None)
    return list(found.values())


def _his(conn, scope) -> dict[tuple[str, str], dict]:
    """(Avibe, name) -> what he calls that partner, and his remark."""
    return {tuple(row.slot.split(" ", 1)): _data(row) for row in conn.execute(select(work).filter_by(**scope, kind=CALLED))}


def _shown(conn, scope):
    """(entry, partner, what it stands under where one line has to tell it from everybody): his name for it, else its own and its Avibe's,
    for many a main partner has the same one."""
    names = {row.slot: _data(row)["names"] for row in conn.execute(select(work).filter_by(**scope, kind=NAMES))}
    his = _his(conn, scope)
    for row in conn.execute(_own(scope)).all():
        for each in names.get(row.instance_id, []):
            own = his.get((row.instance_id, each["name"]), {}).get("name")
            yield row, each["name"], own or (f"{each['display']} · {row.label}" if each["display"] else None)


def partners(conn, scope) -> list[tuple[str, str, str]]:
    """(Avibe, name, what a row calls it), of each partner in the group that is called something."""
    return [(row.instance_id, name, shown) for row, name, shown in _shown(conn, scope) if shown]


def called(conn, scope) -> dict[str, dict]:
    """By the entry of each Avibe in the group: what its partners are called. What he once called a friend was one of them, not all."""
    found = {entry: {} for entry in conn.scalars(_own(scope).with_only_columns(friends.c.entry_id))}
    for row, name, shown in _shown(conn, scope):
        found[row.entry_id][name] = shown
    return found


def call(conn, scope, row, name: str, data: dict) -> None:
    """His name and remark for one partner there. Empty: its own name again."""
    told = _data(grants._entry(conn, scope, NAMES, row.instance_id)).get("names", [])
    slot = f"{row.instance_id} {name}"
    before = _data(grants._entry(conn, scope, CALLED, slot))
    if not before and name not in [each["name"] for each in told]:
        raise MailError("changed")
    now = dict(name=data.get("name", before.get("name")) or None, remark=data.get("remark", before.get("remark")) or None)
    if any(now.values()):
        grants._put(conn, scope, CALLED, slot, now, mail._now())
    else:
        _drop(conn, scope, slot, CALLED)
    grants.changed(conn)


def listed(conn, scope, dealings) -> tuple[list[dict], list[dict]]:
    """For the page: the group, and the questions. ``dealings``: with whom here each partner there has written."""
    rest, hand = resting(conn, scope), set(conn.scalars(select(work.c.slot).filter_by(**scope, kind=HAND)))
    names, his = {row.slot: _data(row)["names"] for row in conn.execute(select(work).filter_by(**scope, kind=NAMES))}, _his(conn, scope)
    from core import mail_faces

    group, labels, faces = [], contact_labels.of(conn, scope), mail_faces.shown(conn, scope)
    for row in conn.execute(_own(scope)).all():
        if row.instance_id in rest:
            continue
        partners = []
        for each in names.get(row.instance_id, []):
            people = dealings.get((row.instance_id, each["name"]), [])
            mine = his.get((row.instance_id, each["name"]), {})
            given = labels.get(f"{each['name']}@{row.instance_id}")
            face = faces.get(f"{each['name']}@{row.instance_id}")
            partners.append(dict(each, **(dict(avatar=face) if face else {}), called=mine.get("name"), remark=mine.get("remark"), **(dict(labels=given) if given else {}), last=people[0]["last"] if people else None, **{"with": people}))
        group.append(dict(id=row.entry_id, avibe=row.label, since=row.since, state=row.state, last=max((p["last"] or "" for p in partners), default="") or None,
                          friend=row.instance_id in hand,  # He had added it himself, and it stays that whatever he answers.
                          key_changed=dict(on=row.key_changed, ask_at=None) if row.key_changed else None,
                          names=partners))
    group.sort(key=lambda item: (item["last"] or "", item["since"] or ""), reverse=True)
    known = set(conn.scalars(select(friends.c.instance_id).filter_by(**scope).where(friends.c.state.in_(("friend", "stopped")))))
    asks = [dict(id=row.id, avibe=data["label"], at=row.created_at, said_by=data.get("said_by"), new_key=bool(data.get("new_key")), friend=row.slot in known)
            for row in conn.execute(select(work).filter_by(**scope).where(standing(scope)).order_by(work.c.created_at)) if not (data := _data(row)).get("yes")]
    return group, asks


def open_question(scope):
    """A question he has not answered. It has no end of its own."""
    return standing(scope) & func.json_extract(work.c.payload_json, "$.yes").is_(None)


def notice(conn, scope, slot: str, text: str) -> str | None:
    """What a notice says when it goes out: that of a question says what the question is by then. None: nothing is asked any more."""
    if not text.startswith("mail.notice.ownAsk"):
        return text
    instance = slot.removeprefix("own:")
    if not conn.scalar(select(work.c.id).filter_by(**scope, slot=instance).where(open_question(scope))):
        return None
    friend = grants._friend(conn, scope, instance)
    if friend and friend.state in ("friend", "stopped"):
        return "mail.notice.ownAskFriend"
    return "mail.notice.ownAsk" if text.endswith("Friend") else text
