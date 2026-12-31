"""Who stands in Contacts, and what of it has to leave this Avibe. No I/O outside the transaction.

An entry is his own: nobody has to agree, and nobody is told (the owner, 12-29). Who stands there wakes a partner and rings, and is written to at once.
Whether the other side has him too only decides the road: with both in each other's Contacts a letter goes as a friend's, else as a stranger's
(`PeerMailStore.other_road`). Until 12-29 both had to agree, and an older Avibe still asks and waits for a yes: `receive`, `_yes`."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
import json
import secrets
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import and_, case, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from core import contact_labels, mail, mail_holds, mail_key_notices, mail_lines, mail_names, mail_pins, mail_quiet
from core.mail import MailError
from core.mail_content import Content, _CONTROL, build_content
from core.mail_pins import Binding, Peer
from storage.models import (
    mail_addresses as addresses, mail_decisions as decisions, mail_friends as friends, mail_friend_work as work,
    mail_letters as letters, mail_names as names, mail_outbox as outbox,
)

if TYPE_CHECKING:
    from core.mail_relay import Mark

LIFETIME = timedelta(days=30)
_ACTIVE = ("friend", "stopped")
_OLDER = ("asked", "no_answer")  # Until 12-29 the other side had to agree. See `turn_over`.
ALSO = "also"  # One more address of a friend's Avibe that stands in Contacts: "name@number".
WORDS = "words"  # His name and his remark for an address that he has taken out, should he want it back: "name@number", for thirty days.


def changed(conn: Connection) -> None:
    conn.execution_options(mail_friends_changed=True)


@dataclass(frozen=True)
class Contact:
    id: str
    row: object  # The friendship.
    name: str
    nickname: str | None
    remark: str | None
    since: str | None
    display_name: str | None
    added_by: str | None
    also: bool

    @property
    def shown(self) -> str | None:
        return self.nickname or self.display_name


def require_may_lift_instance_block(conn, scope: dict, instance_id: str | None, *, is_owner: bool) -> None:
    """Only the Owner may lift or overwrite a whole-instance block placed by his own 'not mine'."""
    if is_owner or not instance_id or "@" in instance_id:
        return
    from core import mail_own
    from vibe.authorization import InstanceAuthorizationError

    if _entry(conn, scope, mail_own.NO, instance_id) is not None and _entry(conn, scope, "blocked", instance_id) is not None:
        raise InstanceAuthorizationError("owner")


def _entry(conn, scope, kind, slot):
    return conn.execute(select(work).filter_by(**scope, kind=kind, slot=slot)).first()


def contacts(conn, scope, instance: str | None = None) -> dict[str, Contact]:
    """Everybody who stands in Contacts as a friend, by the address: "name@number", as a letter names its writer and its receiver. The friendship,
    its pair of keys and its threads are the Avibe's; who stands there is an address, for an Avibe has many partners and he knows one of them
    (the owner, 12-24). The first one lies with the friendship, every other one beside it."""
    here = {} if instance is None else dict(instance_id=instance)
    rows = {row.instance_id: row for row in conn.execute(select(friends).filter_by(**scope, **here).where(
        friends.c.state.in_(("friend", "stopped")), friends.c.added_by.is_distinct_from("@own")))}
    found = {f"{row.name or ''}@{key}": Contact(row.entry_id, row, row.name, row.nickname, row.remark, row.since, row.display_name, row.added_by, False) for key, row in rows.items()}
    query = select(work).filter_by(**scope, kind=ALSO)
    for each in conn.execute(query if instance is None else query.where(work.c.slot.endswith("@" + instance, autoescape=True))):
        name, _, key = each.slot.rpartition("@")
        if row := rows.get(key):
            data = json.loads(each.payload_json)
            found[each.slot] = Contact(each.id, row, name, data.get("nickname"), data.get("remark"), each.created_at, None, data.get("by"), True)
    return found


def of(found: dict[str, Contact], who: str) -> Contact | None:
    """Whose card this address is under. A friendship from before 12-24 that names nobody is the whole Avibe's."""
    return found.get(who) or found.get("@" + who.rpartition("@")[2])


def contact(conn, scope, uid: str) -> Contact | None:
    return next((each for each in contacts(conn, scope).values() if each.id == uid), None)


def stands(conn, scope, friend, name: str) -> bool:
    """Whether this very address stands in Contacts. Of his other Avibes everybody does. Before 12-24 none was written down: then it is the Avibe."""
    return friend.added_by == "@own" or friend.name in (None, name) or _entry(conn, scope, ALSO, f"{name}@{friend.instance_id}") is not None


def also(conn, scope, friend, name: str, now, *, nickname=None, remark=None, by=None, uid=None) -> None:
    """One more address of an Avibe that is a friend. Nobody is asked: the two know each other. What it wrote as a stranger is a friend's now."""
    who, words = f"{name}@{friend.instance_id}", _words(conn, scope, f"{name}@{friend.instance_id}", now)
    if conn.scalar(select(func.count()).select_from(work).filter_by(**scope, kind=ALSO)) >= 5000:
        raise MailError("limit", retry_after=60)
    nickname, remark = nickname if nickname is not None else words.get("nickname"), remark if remark is not None else words.get("remark")
    conn.execute(work.delete().filter_by(**scope, kind="blocked", slot=who))
    _put(conn, scope, ALSO, who, dict(nickname=nickname, remark=remark, **(dict(by=by) if by else {})), now, uid=uid)
    _proposed(conn, scope, friend, name, now)
    _asked(conn, scope, _peer(friend), name, now)
    mail_quiet.befriended(conn, scope, _peer(friend), now, name=name)
    mail_key_notices.welcomed(conn, scope, now)
    changed(conn)


def _proposed(conn, scope, peer, name: str, now) -> None:
    """A partner had proposed this very address. Its user has said yes, whichever way."""
    row = _entry(conn, scope, "proposal", peer.label)
    if row and row.due_at > now.isoformat() and (said := json.loads(row.payload_json))["address"] == f"{name}@{peer.label}":
        conn.execute(work.delete().filter_by(**scope, id=row.id))
        _tell_proposer(conn, said["bot"], mail_lines.FRIEND, said["address"], instance=peer.instance_id)


def beside(conn, binding: Binding, label: str, name: str):
    """The friendship under which this address can be added with nobody asked: another one of that Avibe stands in Contacts already. Only under the
    name that it has now: an earlier one may be somebody else's by this time, and he means the one that he has read."""
    friend = resolve(conn, binding, label)
    if friend and friend.label == label and friend.state == "friend" and not friend.blocked_at and friend.added_by != "@own" and not stands(conn, asdict(binding), friend, name):
        return friend
    return None


def anew(conn, binding: Binding, label: str, name: str, *, standing=False):
    """The friendship that stopped because the key changed, where he adds an address of it: one that he has taken out, the way its card names, or,
    with ``standing``, one that stands there, as from a letter that came under the new key. With his second yes the pair that avibe.bot names now
    counts, for everybody of that Avibe, for it is the Avibe's."""
    friend = resolve(conn, binding, label)
    return friend if friend and _again(friend) and (standing or not stands(conn, asdict(binding), friend, name)) else None


def _again(friend) -> bool:
    return friend.state == "stopped" and not friend.blocked_at and friend.added_by != "@own"


def _words(conn, scope, who: str, now) -> dict:
    row = conn.execute(work.delete().filter_by(**scope, kind=WORDS, slot=who).returning(work.c.payload_json, work.c.due_at)).first()
    return json.loads(row.payload_json) if row and row.due_at > now.isoformat() else {}


def _let_go(conn, scope, each: Contact) -> None:
    """Of an address that he takes out: his words for it stay a while, a line about it that waits for a partner goes."""
    now, who = mail._now(), f"{each.name}@{each.row.instance_id}"
    if each.name and (each.nickname or each.remark):
        _put(conn, scope, WORDS, who, dict(nickname=each.nickname, remark=each.remark), now, due=now + LIFETIME)
    contact_labels.rest(conn, scope, now, LIFETIME, slot=who if each.name else f"@{each.row.instance_id}")
    conn.execute(work.delete().filter_by(backend_origin="", kind="notice").where(work.c.local_instance_id > "", work.c.slot.in_((f"friend:{who}", f"friend:{each.row.instance_id}"))))


def annotate(conn, scope, each: Contact, *, nickname, remark) -> None:
    if each.also:
        conn.execute(work.update().filter_by(**scope, id=each.id).values(payload_json=json.dumps(dict(nickname=nickname, remark=remark, **(dict(by=each.added_by) if each.added_by else {})), separators=(",", ":"))))
    else:
        conn.execute(friends.update().filter_by(**scope, entry_id=each.id).values(nickname=nickname, remark=remark))
    changed(conn)


def not_of(wrote: str | None, peer, now) -> dict:
    """He adds whoever wrote a letter, and that is not who has the address now: another Avibe took the name, or it has another key since."""
    instance, _, key = (wrote or "").partition("#")
    if instance and instance != peer.instance_id:
        return dict(other_avibe=peer.label)
    return dict(key_changed_on=now.date().isoformat()) if key and key != peer.key_id else {}


def take_out(conn, scope, each: Contact, *, reason="withdrawn") -> None:
    """One address out of Contacts, while another one of that Avibe stands there. The friendship goes on under the next. What waits for that address
    ends, whichever way it goes: it was to go at once because he stood there."""
    _let_go(conn, scope, each)
    _end(conn, scope, each.row.instance_id, reason, letters.c.to_bot == f"{each.name}@{each.row.instance_id}")
    if each.also:
        conn.execute(work.delete().filter_by(**scope, id=each.id))
    else:
        after = min((one for one in contacts(conn, scope, each.row.instance_id).values() if one.also), key=lambda one: (one.since, one.name))
        conn.execute(work.delete().filter_by(**scope, id=after.id))
        conn.execute(friends.update().filter_by(**scope, instance_id=each.row.instance_id).values(
            entry_id=after.id, name=after.name, nickname=after.nickname, remark=after.remark, since=after.since, display_name=None, added_by=after.added_by, asked_us=False, note=None))
    changed(conn)


def _put(conn, scope, kind, slot, payload, now, *, due=None, uid=None):
    """``uid``: it is the same entry for the page as before, only of another kind now."""
    values = dict(id=uid or str(uuid4()), created_at=now.isoformat(), due_at=due.isoformat() if due else None,
                  payload_json=json.dumps(payload, separators=(",", ":")))
    conn.execute(insert(work).values(**scope, kind=kind, slot=slot, **values).on_conflict_do_update(
        index_elements=list(work.primary_key), set_=values))
    if kind in ("incoming", "proposal", "blocked"):
        changed(conn)
    return values["id"]


def _peer(row) -> Peer:
    return Peer(row.instance_id, row.label, row.seal_key, row.sign_key, row.key_id)


def _friend(conn, scope, instance_id):
    return conn.execute(select(friends).filter_by(**scope, instance_id=instance_id)).first()


def resolve(conn: Connection, binding: Binding, label: str):
    """The original active owner keeps a label even when it becomes an alias."""
    scope = asdict(binding)
    known = _owner(conn, scope, label)
    if known == binding.local_instance_id:
        return None
    owner = _friend(conn, scope, known) if known else None
    if known is not None:
        return owner if owner and owner.state in _ACTIVE else None
    matches = conn.execute(select(friends).filter_by(**scope, label=label).where(friends.c.state.in_(_ACTIVE)).limit(2)).all()
    return matches[0] if len(matches) == 1 else None


def _owner(conn, scope, label):
    return conn.scalar(select(addresses.c.instance_id).filter_by(**scope, label=label))


def another(conn, scope, label, instance) -> bool:
    """The name meant another Avibe when it was last a friend here, or asked to
    be one. That memory outlives the friendship: a name can go to somebody else."""
    known = _owner(conn, scope, label)
    return known is not None and known != instance


def display_peer(conn: Connection, binding: Binding, label: str, peer: Peer, friend) -> Peer:
    """A directory rename must not redirect another friend's address or alias."""
    if peer.label == friend.label:
        return peer
    known = _owner(conn, asdict(binding), peer.label)
    owner = resolve(conn, binding, peer.label)
    if (peer.label in ("local", label) or (known is not None and known != peer.instance_id)
            or (owner and owner.instance_id != peer.instance_id)):
        return replace(peer, label=friend.label)
    return peer


def follow(conn: Connection, binding: Binding, label: str, peer: Peer, now: datetime, *, claim: bool = False) -> Peer:
    scope = asdict(binding)
    prior = _friend(conn, scope, peer.instance_id)
    if prior and prior.state != "ended" and not claim:
        peer = display_peer(conn, binding, label, peer, prior)
    # Pre-existing grants may not have been used yet, so cover a current
    # name even when the first friend's address row has not been written.
    owner = resolve(conn, binding, peer.label)
    if owner and owner.instance_id != peer.instance_id:
        if claim:
            raise MailError("already_asked" if owner.state == "asked" else "already_friend")
        conn.execute(insert(addresses).values(**scope, label=peer.label, instance_id=owner.instance_id)
                     .on_conflict_do_nothing())
    mail_holds.follow_friend(conn, binding, label, peer, now, claim=claim)
    if prior and prior.state != "ended" and prior.label != peer.label:
        conn.execute(insert(addresses).values(**scope, label=prior.label, instance_id=peer.instance_id).on_conflict_do_nothing())
        conn.execute(friends.update().filter_by(**scope, instance_id=peer.instance_id).values(label=peer.label))
        changed(conn)
    return peer


def observed(conn: Connection, binding: Binding, peer: Peer, friend, now: datetime) -> bool:
    """Only a fresh directory observation can restore a stopped friend."""
    matches = peer.keys() == _peer(friend).keys()
    if friend.state == "friend" and not matches:
        conn.execute(friends.update().filter_by(**asdict(binding), instance_id=peer.instance_id).values(
            state="stopped", key_changed=now.date().isoformat()))
        mail_key_notices.owe(conn, asdict(binding), friend, now)
        from core.mail_own import another_key

        another_key(conn, asdict(binding), friend, peer.key_id, now)
        changed(conn)
    elif friend.state == "stopped" and matches:
        conn.execute(friends.update().filter_by(**asdict(binding), instance_id=peer.instance_id).values(
            state="friend", key_changed=None))
        mail_key_notices.settle(conn, asdict(binding), peer.instance_id)
        changed(conn)
    return matches


@dataclass(frozen=True)
class Revision:
    token: str | None = None
    state: str = "none"
    dirty: bool = False


def revision(conn, binding: Binding) -> Revision:
    row = _entry(conn, asdict(binding), "list", "")
    return Revision(row.id, json.loads(row.payload_json), bool(row.due_at)) if row else Revision()


def _invalidate(conn, binding, now):
    changed(conn)
    _put(conn, asdict(binding), "list", "", revision(conn, binding).state, now, due=now)


def _active(scope):
    return select(friends.c.instance_id, friends.c.key_id).filter_by(**scope).where(friends.c.state.in_(_ACTIVE))


def _withdraw(conn, scope, instance, reason="withdrawn"):
    mail_key_notices.settle(conn, scope, instance)
    conn.execute(work.delete().filter_by(**scope, slot=instance).where(work.c.kind.in_(("request", "yes"))))
    _end(conn, scope, instance, reason)


def _end(conn, scope, instance, reason, *of) -> None:
    c = outbox.c
    those = [c.row_id.in_(select(letters.c.id).where(letters.c.route == "outgoing", letters.c.peer_instance_id == instance, *of))] if of else []
    mail.outbox_end(conn, and_(*(c[k] == v for k, v in scope.items()), c.target_id == instance, c.state.in_(mail.NOT_GONE), *those), reason)


def heard(conn, scope, peer: Peer, request: str) -> None:
    """An older Avibe waits for a yes under this number. To whom of us it wrote, and as whom, does not matter to it: any letter with the number is
    the yes, one without it is refused. So a contact there gets his letters with it, also those that wait already, unless one was tried: that stays
    the letter that it was."""
    friend, c = _friend(conn, scope, peer.instance_id), outbox.c
    if friend and friend.state in _ACTIVE and _peer(friend).keys() == peer.keys():
        conn.execute(friends.update().filter_by(**scope, instance_id=peer.instance_id).values(request=request))
        waiting = outbox.update().filter_by(**scope, target_id=peer.instance_id, stranger=None).where(c.state.in_(mail.NOT_GONE))
        conn.execute(waiting.values(request=request))
        conn.execute(waiting.where(c.attempted_at.is_(None)).values(sealed=None, sealed_for=None, sealed_at=None))


def number(conn, scope, peer: Peer, now) -> str:
    """Under which a friendship with it begins: that of the request with which it waits, for thirty days. Of each request there is a decision, also of
    one that he had declined under an older version: no letter lies behind it, and it has no receipt, as a yes from there has."""
    d = decisions.c
    return conn.scalar(select(d.letter_id).filter_by(**scope, kind=1, sender_id=peer.instance_id, sender_key_id=peer.key_id, action="discarded", row_id=None, receipt=None).where(
        d.charged_at > (now - LIFETIME).isoformat()).order_by(d.charged_at.desc()).limit(1)) or str(uuid4())


def _yes(conn, scope, peer, asked: dict, now) -> None:
    """An older Avibe waits for it, to write to us as one that it knows. Only to the pair of keys that stands in Contacts."""
    bot = mail_names.recipient(conn, asked["to"])
    if not bot:
        return
    subject = _CONTROL.sub("", mail_names._bots(conn).get(bot, ""))[:64]
    payload = dict(bot=bot, sender=asked["to"], request=asked["request"], to=asked["from"], subject=subject, body="", letter_id=str(uuid4()),
                   receipt=secrets.token_urlsafe(32))
    _put(conn, scope, "yes", peer.instance_id, payload, now, due=now)


def _asked(conn, scope, peer, name: str, now) -> dict | None:
    """An older Avibe has asked under this name and waits. It hears yes."""
    row = _entry(conn, scope, "incoming", peer.instance_id)
    data = json.loads(row.payload_json) if row and row.due_at > now.isoformat() else None
    if not data or data["from"] != name or Peer(**data["peer"]).keys() != peer.keys():
        return None
    conn.execute(work.delete().filter_by(**scope, id=row.id))
    _yes(conn, scope, peer, data, now)
    return data


def _tell_proposer(conn, bot, template, address, *, instance=None):
    # An owner may decide on a proposal after its author lost the role.
    if bot and mail._recipient_enabled(conn, bot):
        slot = f"friend:{address.partition('@')[0]}@{instance}" if instance else None
        conn.execute(work.delete().filter_by(backend_origin="", local_instance_id=bot, kind="notice", slot=slot))  # Of the same one a partner reads the last line.
        mail_lines.enqueue(conn, bot, template.format(to=address), slot=slot)


class Friends:
    """Operations on a binding already admitted by the owning caller or exchange."""

    def __init__(self, peer_store):
        self.peers, self.store = peer_store, peer_store.store
        self.binding = peer_store.binding
        self.label = peer_store.local_label
        self.scope = asdict(self.binding)

    def current(self) -> Revision:
        with self.store._connection() as conn:
            return revision(conn, self.binding)

    def snapshot(self, expected: Revision) -> set[Mark] | None:
        from core.mail_relay import Mark

        with self.store._connection() as conn:
            if expected != revision(conn, self.binding):
                return None
            return {Mark(*row) for row in conn.execute(_active(self.scope))}

    def synchronized(self, expected: Revision, state: str) -> bool:
        with self.store._connection(write=True) as conn:
            if expected != revision(conn, self.binding):
                return False
            _put(conn, self.scope, "list", "", state, mail._now())
            return True

    def take_in(self, conn, peer: Peer, name: str, now, *, confirmed=False, nickname=None, remark=None, same_owner=None, by=None, wrote=None, is_owner: bool = True) -> None:
        """The first address of an Avibe, or of one whose key changed the first that he adds again, with the pair of keys that avibe.bot has for it now.
        It counts at once. ``by``: the partner that proposed it. ``wrote``: the Avibe whose letter he adds it from,
        and with a stranger's its key (`stranger_scope`)."""
        if peer.instance_id == self.binding.local_instance_id or _owner(conn, self.scope, peer.label) == self.binding.local_instance_id:
            raise MailError("self")
        mail_pins.validate_peer(peer, self.binding, self.label)
        mail_names.check_name(name)
        require_may_lift_instance_block(conn, self.scope, peer.instance_id, is_owner=is_owner)
        existing = _friend(conn, self.scope, peer.instance_id)
        again = existing and _again(existing)
        if existing and existing.state in _ACTIVE and not again:
            raise MailError("already_friend")
        if conn.scalar(select(func.count()).select_from(_active(self.scope).subquery())) >= 5000:
            raise MailError("limit", retry_after=60)
        pin = mail_pins._pin(conn, self.binding, peer.instance_id)
        if not confirmed:
            warnings = not_of(wrote, peer, now)
            if another(conn, self.scope, peer.label, peer.instance_id):
                warnings["other_avibe"] = peer.label
            if pin and pin.keys() != peer.keys() or again and _peer(existing).keys() != peer.keys():
                warnings["key_changed_on"] = now.date().isoformat()
                if again:  # For whom else the new pair will count.
                    warnings["others"] = sorted(each.nickname or f"{each.name}@{peer.label}" for each in contacts(conn, self.scope, peer.instance_id).values() if each.name and each.name != name)
            if warnings:
                raise MailError("confirm", **warnings)
        if again:
            _withdraw(conn, self.scope, peer.instance_id, "key_changed")  # What waits was written for the pair of before.
        peer = follow(conn, self.binding, self.label, peer, now, claim=True)
        if again:
            conn.execute(friends.update().filter_by(**self.scope, instance_id=peer.instance_id).values(
                **asdict(peer), state="friend", key_changed=None, request=number(conn, self.scope, peer, now)))
            friend = _friend(conn, self.scope, peer.instance_id)
            if not stands(conn, self.scope, friend, name):
                also(conn, self.scope, friend, name, now, nickname=nickname, remark=remark, by=by)
            elif nickname or remark:
                here = of(contacts(conn, self.scope, peer.instance_id), f"{name}@{peer.instance_id}")
                annotate(conn, self.scope, here, nickname=nickname or here.nickname, remark=remark or here.remark)
            for each in contacts(conn, self.scope, peer.instance_id).values():  # What any of them wrote under this pair lay with the strangers.
                mail_quiet.befriended(conn, self.scope, peer, now, name=each.name or None)
            mail_key_notices.welcomed(conn, self.scope, now)
            return _invalidate(conn, self.binding, now)
        conn.execute(work.delete().filter_by(**self.scope, kind="blocked").where(work.c.slot.in_((peer.instance_id, f"{name}@{peer.instance_id}"))))
        asked, words = _asked(conn, self.scope, peer, name, now), _words(conn, self.scope, f"{name}@{peer.instance_id}", now)
        values = dict(**asdict(peer), entry_id=str(uuid4()), request=number(conn, self.scope, peer, now), state="friend", since=now.isoformat(), added_by=by, name=name,
                      note=None, proposal_bot=None, nickname=nickname if nickname is not None else words.get("nickname"),
                      remark=remark if remark is not None else words.get("remark"), asked_us=False, display_name=(asked["subject"] or None) if asked else None,
                      same_owner=asked["same_owner"] if asked else same_owner, key_changed=None)
        conn.execute(insert(friends).values(**self.scope, **values).on_conflict_do_update(set_=values))
        mail_quiet.befriended(conn, self.scope, peer, now, name=name)
        _proposed(conn, self.scope, peer, name, now)
        mail_key_notices.welcomed(conn, self.scope, now)
        _invalidate(conn, self.binding, now)

    def add(self, peer: Peer, name: str, *, confirmed=False) -> None:
        with self.store._connection(write=True) as conn:
            self.take_in(conn, peer, name, mail._now(), confirmed=confirmed)

    def remove(self, instance: str, request: str) -> None:
        with self.store._connection(write=True, history=True) as conn:
            row = _friend(conn, self.scope, instance)
            if not row or row.blocked_at or row.state == "ended" or row.request != request:
                raise MailError("changed")
            self.remove_in(conn, row)

    def remove_in(self, conn, row):
        now = mail._now()
        for each in contacts(conn, self.scope, row.instance_id).values():
            _let_go(conn, self.scope, each)
        _withdraw(conn, self.scope, row.instance_id)
        conn.execute(work.delete().filter_by(**self.scope, kind=ALSO).where(work.c.slot.endswith("@" + row.instance_id, autoescape=True)))
        key = dict(**self.scope, instance_id=row.instance_id)
        if row.state in _ACTIVE:
            # The original schema requires strings. Empty values are not a
            # pair, a request or an address.
            conn.execute(friends.update().filter_by(**key).values(
                state="ended", **({} if row.added_by == "@own" else dict(nickname=None, remark=None)), since=now.isoformat(), label="", name=None, request="", key_id="", seal_key="", sign_key="",
                display_name=None, asked_us=None, entry_id=None, added_by=None, proposal_bot=None, note=None,
                same_owner=None, key_changed=None))
        else:
            conn.execute(friends.delete().filter_by(**key))
        _invalidate(conn, self.binding, now)

    def unblock(self, entry_id: str) -> None:
        with self.store._connection(write=True, history=True) as conn:
            self.unblock_in(conn, entry_id)

    def unblock_in(self, conn, entry_id, *, is_owner: bool = True):
        row = conn.execute(select(work.c.slot, work.c.payload_json).filter_by(**self.scope, kind="blocked", id=entry_id)).first()
        if not row:
            raise MailError("changed")
        require_may_lift_instance_block(conn, self.scope, row.slot, is_owner=is_owner)
        deleted = conn.execute(work.delete().filter_by(**self.scope, kind="blocked", id=entry_id).returning(work.c.slot, work.c.payload_json)).first()
        if not deleted:
            raise MailError("changed")
        name, _, instance = deleted.slot.rpartition("@")
        friend, was = _friend(conn, self.scope, instance), json.loads(deleted.payload_json).get("was")
        if was is not None and friend and friend.state in ("friend", "stopped") and not stands(conn, self.scope, friend, name):
            also(conn, self.scope, friend, name, mail._now(), uid=entry_id, **was)  # It stood in Contacts beside somebody else of its Avibe, and does again.
        changed(conn)

    def candidate(self, facts, value: Content, *, named=True) -> bool:
        peer = Peer(facts.sender_id, value.from_avibe, facts.sender_seal_key, facts.sender_sign_key, facts.sender_key_id)
        with self.store._connection() as conn:
            return self._candidate(conn, peer, value, mail._now(), named=named)

    def _candidate(self, conn, peer, value, now, *, named=True):
        """``named``: somebody here has the name that it wrote to."""
        try:
            mail_pins.validate_peer(peer, self.binding, self.label)
        except MailError:
            return False
        instance = peer.instance_id
        target = mail_names.recipient(conn, value.to_name)
        if (named and not (target and mail._recipient_enabled(conn, target)) or peer.label != value.from_avibe
                or _owner(conn, self.scope, peer.label) == self.binding.local_instance_id or mail_pins.blocked(conn, self.binding, instance)
                or _entry(conn, self.scope, "blocked", instance) or _entry(conn, self.scope, "blocked", f"{value.from_name}@{instance}")):
            return False
        if conn.scalar(select(decisions.c.action).filter_by(**self.scope, kind=1, sender_id=instance,
                                                          letter_id=value.request).limit(1)):
            return False
        friend = _friend(conn, self.scope, instance)
        if friend and friend.state in _ACTIVE:
            return friend.state == "friend" and not friend.blocked_at and peer.keys() == _peer(friend).keys()
        return mail_names.strangers_released(conn) and not mail_names.reserved(value.from_name)  # A changed client: no Avibe lets a partner claim such a name.

    def _decided(self, conn, peer: Peer, value: Content, recipient_key: str, now) -> None:
        """Never the letter that came of it: that has its own row, and by this one `number` finds the request."""
        heard(conn, self.scope, peer, value.request)
        conn.execute(decisions.insert().values(**self.scope, kind=1, sender_id=peer.instance_id, letter_id=value.request, recipient_key_id=recipient_key, sender_key_id=peer.key_id,
                                               action="discarded", charged_at=now.isoformat()))

    def passed_over(self, peer: Peer, value: Content, recipient_key: str) -> None:
        """It asked for a name that nobody has here, and waits for its yes all the same."""
        with self.store._connection(write=True) as conn:
            if self._candidate(conn, peer, value, now := mail._now(), named=False):
                self._decided(conn, peer, value, recipient_key, now)

    def receive(self, peer: Peer, value: Content, same_owner: bool, recipient_key: str) -> None:
        """An older Avibe asks to be a friend, and its user waits for a yes. Whoever stands in Contacts here gets it at once. Anybody else has written
        for the first time: what it sent along is a stranger's letter like any other, and the yes goes out when he takes it in."""
        from core.mail_strangers import StrangerStore

        with self.store._connection(write=True) as conn:
            now = mail._now()
            if not self._candidate(conn, peer, value, now):
                return
            instance, friend = peer.instance_id, _friend(conn, self.scope, peer.instance_id)
            self._decided(conn, peer, value, recipient_key, now)
            asked = {"peer": asdict(peer), "from": value.from_name, "to": value.to_name, "subject": value.subject, "note": value.body, "same_owner": same_owner,
                     "request": value.request}
            if friend and friend.state in _ACTIVE and stands(conn, self.scope, friend, value.from_name):
                try:
                    follow(conn, self.binding, self.label, peer, now)
                except MailError as exc:
                    if exc.code != "retired_key":
                        raise
                    return
                conn.execute(friends.update().filter_by(**self.scope, instance_id=instance).values(
                    same_owner=same_owner, display_name=friend.display_name or (value.subject if friend.name in (None, value.from_name) else None) or None))
                _yes(conn, self.scope, peer, asked, now)
                changed(conn)
            else:
                if conn.scalar(select(func.count()).select_from(work).filter_by(**self.scope, kind="incoming")) < 1000:  # Beyond that its letter comes, and it hears no yes.
                    _put(conn, self.scope, "incoming", instance, asked, now, due=now + LIFETIME)
                StrangerStore(self.peers).first_words(conn, peer, value, now)

    def turn_over(self, conn, now) -> None:
        """What an older version left: a request of his that nobody has answered counts as added, and one of somebody else becomes the letter that it is.
        Once and whole, in one transaction: the mark of it is that nothing of either is left."""
        from core.mail_strangers import StrangerStore

        rows = conn.execute(select(friends).filter_by(**self.scope).where(friends.c.state.in_(_OLDER))).all()
        for row in rows:
            conn.execute(friends.update().filter_by(**self.scope, instance_id=row.instance_id).values(state="friend"))
            mail_quiet.befriended(conn, self.scope, _peer(row), now, name=row.name)
            if row.state == "asked":  # Its partner was to hear of a yes. This is it.
                _tell_proposer(conn, row.proposal_bot or row.added_by, mail_lines.FRIEND, f"{row.name}@{row.label}", instance=row.instance_id)
        if rows:
            _invalidate(conn, self.binding, now)
        conn.execute(work.delete().filter_by(**self.scope).where(
            work.c.kind.in_(("request", "asks_as")) | work.c.kind.in_((mail_key_notices.QUESTION, mail_key_notices.RUNG)) & work.c.slot.startswith("ask:")))
        for row in conn.execute(select(work).filter_by(**self.scope, kind="incoming").where(work.c.due_at > now.isoformat())).all():
            try:
                data = json.loads(row.payload_json)
                if "bot" not in data:  # Written by this version: its letter lies here already.
                    continue
                peer = Peer(**data.pop("peer"))
                del data["bot"]
                value = Content(data["from"], data["to"], data["subject"], row.created_at, 0, data["request"], None, None, data["note"], peer.label, data["request"], None, type="request")
            except (KeyError, TypeError, ValueError):  # Nobody can read it. It must not hold up every letter for that.
                conn.execute(work.delete().filter_by(**self.scope, id=row.id))
                continue
            conn.execute(work.update().filter_by(**self.scope, id=row.id).values(payload_json=json.dumps(dict(data, peer=asdict(peer)), separators=(",", ":"))))
            StrangerStore(self.peers).first_words(conn, peer, value, now)

    def due(self):
        with self.store._connection() as conn:
            now = mail._now().isoformat()
            ready = select(work).filter_by(**self.scope, kind="yes").where(work.c.due_at <= now)
            return conn.execute(ready.order_by(work.c.due_at).limit(8)).all()

    def delivery(self, row, expected: Revision, *, peer=None):
        """Check identity before sealing and again at dispatch. No work survives a removal."""
        data = json.loads(row.payload_json)
        with self.store._connection() as conn:
            if expected.dirty or revision(conn, self.binding) != expected:
                return None
            current = _entry(conn, self.scope, row.kind, row.slot)
            if not current or current.id != row.id or current.payload_json != row.payload_json:
                return None
            friend = _friend(conn, self.scope, row.slot)
            # He may have taken that one out since, or blocked it.
            if (not friend or friend.state != "friend" or friend.blocked_at or friend.request != data["request"] or not stands(conn, self.scope, friend, data["to"])
                    or _entry(conn, self.scope, "blocked", f"{data['to']}@{row.slot}")
                    or datetime.fromisoformat(row.created_at) + LIFETIME <= mail._now()
                    or mail_names.recipient(conn, data["sender"]) != data["bot"]
                    or (peer and _peer(friend).keys() != peer.keys())):
                raise MailError("changed")
            return _peer(friend)

    def seal_input(self, row) -> bytes:
        data = json.loads(row.payload_json)
        return build_content(Content(data["sender"], data["to"], data["subject"], row.created_at, 0,
                                     data["letter_id"], None, None, data["body"], self.label,
                                     data["request"], data["receipt"]))

    def remember_seal(self, row, sealed: str, key_id: str):
        data = json.loads(row.payload_json)
        data.update(sealed=sealed, key_id=key_id)
        with self.store._connection(write=True) as conn:
            changed = conn.execute(work.update().filter_by(**self.scope, id=row.id, payload_json=row.payload_json)
                                   .values(payload_json=json.dumps(data, separators=(",", ":"))))
            if changed.rowcount:
                return _entry(conn, self.scope, row.kind, row.slot)

    def finish(self, row, *, accepted=False, retry_after=60):
        with self.store._connection(write=True, history=True) as conn:
            now = mail._now()
            if accepted or datetime.fromisoformat(row.created_at) + LIFETIME <= now:
                conn.execute(work.delete().filter_by(**self.scope, id=row.id))
            else:
                conn.execute(work.update().filter_by(**self.scope, id=row.id).values(
                    due_at=(now + timedelta(seconds=max(30, retry_after))).isoformat()))

    def expire(self) -> None:
        now = mail._now()
        waiting = select(work.c.id).filter_by(**self.scope).where(
            work.c.kind.in_((*_ENDS, contact_labels.KIND, mail_key_notices.RUNG)), work.c.due_at <= now.isoformat())
        due = select(friends.c.instance_id).filter_by(**self.scope, state="ended").where(friends.c.since <= (now - LIFETIME).isoformat())
        older = select(friends.c.instance_id).filter_by(**self.scope).where(friends.c.state.in_(_OLDER)).limit(1)
        # One look by the index for everybody in every round, and nothing is written where nothing of it is left.
        theirs = case((func.json_valid(work.c.payload_json) == 1, func.json_extract(work.c.payload_json, "$.bot")), else_="")
        asked = select(work.c.id).filter_by(**self.scope).where(work.c.kind.in_(("incoming", "request")), (work.c.kind == "request") | theirs.is_not(None)).limit(1)
        with self.store._connection() as conn:
            if not conn.scalar(waiting.limit(1)) and not conn.scalar(due.limit(1)) and not conn.scalar(mail_quiet.due(now)) \
                    and not conn.scalar(older) and not conn.scalar(asked):
                return
        with self.store._connection(write=True) as conn:
            expire_local(conn, self.scope, now)
            self.turn_over(conn, now)


def decline(conn, data):
    _tell_proposer(conn, data["bot"], mail_lines.DECLINED, data["address"])


_ENDS = ("incoming", "proposal", WORDS)


def expire_local(conn, scope, now):
    mail_quiet.expire(conn, now)
    mail_key_notices.expire(conn, scope, now)
    gone = select(friends.c.instance_id).filter_by(**scope, state="ended").where(
        friends.c.since <= (now - LIFETIME).isoformat()).limit(100)
    conn.execute(friends.delete().filter_by(**scope).where(friends.c.instance_id.in_(gone)))
    pending = work.delete().filter_by(**scope).where(work.c.kind.in_(_ENDS),
                                                   work.c.due_at <= now.isoformat())
    for row in conn.execute(pending.returning(work.c.kind, work.c.payload_json)):
        changed(conn)
        if row.kind == "proposal":
            decline(conn, json.loads(row.payload_json))
    contact_labels.sweep(conn, scope, now, lambda: _standing(conn, scope))


def _standing(conn, scope):
    """Of an address: whether it is in Contacts, blocked by itself, or a partner's on another Avibe of his, where every one stands."""
    here = {*contacts(conn, scope), *conn.scalars(select(work.c.slot).filter_by(**scope, kind="blocked"))}
    own = set(conn.scalars(select(friends.c.instance_id).filter_by(**scope, added_by="@own").where(friends.c.state.in_(_ACTIVE))))
    return lambda slot: slot in here or slot.rpartition("@")[2] in own


def expired(friend, now: datetime) -> bool:
    return bool(friend.since and friend.since <= (now - LIFETIME).isoformat())
