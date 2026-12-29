"""Local authority and durable handoff to the mailbox exchange. No I/O outside the transaction."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
import json
import secrets
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from core import mail, mail_holds, mail_key_notices, mail_lines, mail_names, mail_pins, mail_quiet
from core.mail import MailError
from core.mail_content import Content, _CONTROL, build_content
from core.mail_pins import Binding, Peer
from core.mail_relay import Mark
from storage.models import (
    mail_addresses as addresses, mail_decisions as decisions, mail_friends as friends, mail_friend_work as work,
    mail_names as names, mail_outbox as outbox,
)

LIFETIME = timedelta(days=30)
_ACTIVE = ("friend", "asked", "stopped")
ALSO = "also"  # One more address of a friend's Avibe that stands in Contacts: "name@number".
ASKS_AS = "asks_as"  # Whom he has let ask, where he chose. It is that address that the other side adds, so a second try asks as the same one.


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
            found[each.slot] = Contact(each.id, row, name, data.get("nickname"), data.get("remark"), each.created_at, None, None, True)
    return found


def of(found: dict[str, Contact], who: str) -> Contact | None:
    """Whose card this address is under. A friendship from before 12-24 that names nobody is the whole Avibe's."""
    return found.get(who) or found.get("@" + who.rpartition("@")[2])


def contact(conn, scope, uid: str) -> Contact | None:
    return next((each for each in contacts(conn, scope).values() if each.id == uid), None)


def stands(conn, scope, friend, name: str) -> bool:
    """Whether this very address stands in Contacts. Of his other Avibes everybody does. Before 12-24 none was written down: then it is the Avibe."""
    return friend.added_by == "@own" or friend.name in (None, name) or _entry(conn, scope, ALSO, f"{name}@{friend.instance_id}") is not None


def also(conn, scope, friend, name: str, now, *, nickname=None, remark=None) -> None:
    """One more address of an Avibe that is a friend. Nobody is asked: the two know each other. What it wrote as a stranger is a friend's now."""
    who = f"{name}@{friend.instance_id}"
    if conn.scalar(select(func.count()).select_from(work).filter_by(**scope, kind=ALSO)) >= 5000:
        raise MailError("limit", retry_after=60)
    conn.execute(work.delete().filter_by(**scope, kind="blocked", slot=who))
    _put(conn, scope, ALSO, who, dict(nickname=nickname, remark=remark), now)
    # A partner had proposed this very address. Its user has said yes, whichever way.
    proposed = conn.execute(select(work.c.id, work.c.payload_json).filter_by(**scope, kind="proposal", slot=friend.label)).first()
    if proposed and (said := json.loads(proposed.payload_json))["address"] == f"{name}@{friend.label}":
        conn.execute(work.delete().filter_by(**scope, id=proposed.id))
        _tell_proposer(conn, said["bot"], mail_lines.FRIEND, said["address"], instance=friend.instance_id)
    mail_quiet.befriended(conn, scope, _peer(friend), now, name=name)
    changed(conn)


def beside(conn, binding: Binding, label: str, name: str):
    """The friendship under which this address can be added with nobody asked: another one of that Avibe stands in Contacts already. Only under the
    name that it has now: an earlier one may be somebody else's by this time, and he means the one that he has read."""
    friend = resolve(conn, binding, label)
    if friend and friend.label == label and friend.state == "friend" and not friend.blocked_at and friend.added_by != "@own" and not stands(conn, asdict(binding), friend, name):
        return friend
    return None


def annotate(conn, scope, each: Contact, *, nickname, remark) -> None:
    if each.also:
        conn.execute(work.update().filter_by(**scope, id=each.id).values(payload_json=json.dumps(dict(nickname=nickname, remark=remark), separators=(",", ":"))))
    else:
        conn.execute(friends.update().filter_by(**scope, entry_id=each.id).values(nickname=nickname, remark=remark))
    changed(conn)


def take_out(conn, scope, each: Contact) -> None:
    """One address out of Contacts, while another one of that Avibe stands there. The friendship goes on under the next."""
    if each.also:
        conn.execute(work.delete().filter_by(**scope, id=each.id))
    else:
        after = min((one for one in contacts(conn, scope, each.row.instance_id).values() if one.also), key=lambda one: (one.since, one.name))
        conn.execute(work.delete().filter_by(**scope, id=after.id))
        conn.execute(friends.update().filter_by(**scope, instance_id=each.row.instance_id).values(
            entry_id=after.id, name=after.name, nickname=after.nickname, remark=after.remark, since=after.since, display_name=None, added_by=None, asked_us=False, note=None))
    changed(conn)


def _put(conn, scope, kind, slot, payload, now, *, due=None):
    values = dict(id=str(uuid4()), created_at=now.isoformat(), due_at=due.isoformat() if due else None,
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


def _withdraw(conn, scope, instance):
    mail_key_notices.settle(conn, scope, instance)
    conn.execute(work.delete().filter_by(**scope, slot=instance).where(work.c.kind.in_(("request", "yes", ASKS_AS))))
    c = outbox.c
    mail.outbox_end(conn, (c.backend_origin == scope["backend_origin"]) & (c.local_instance_id == scope["local_instance_id"])
                    & (c.target_id == instance) & c.state.in_(mail.NOT_GONE), "withdrawn")


def _sender(conn, proposer=None, addressed=None):
    if addressed:
        bot = mail_names.recipient(conn, addressed)
        if bot:
            return bot, addressed
        raise MailError("no_own_mailbox")
    for bot in (proposer, "main"):
        if bot and (name := mail_names.writer(conn, bot)):
            return bot, name
    first = conn.execute(select(names.c.bot, names.c.name).filter_by(closed_at=None, writes_from=True)
                         .order_by(names.c.since, names.c.name).limit(1)).first()
    if not first:
        raise MailError("no_own_mailbox")
    return first


def senders(conn, label: str) -> list[dict]:
    """Who can ask, whoever asks where he does not choose first: as in `_sender`."""
    rows = conn.execute(select(names.c.bot, names.c.name).filter_by(closed_at=None, writes_from=True).order_by(names.c.bot != "main", names.c.since, names.c.name)).all()
    return [dict(bot=bot, address=f"{name}@{label}") for bot, name in rows]


def _schedule(conn, scope, peer, request, to, now, *, proposer=None, note="", addressed=None):
    bot, sender = _sender(conn, proposer, addressed)
    kind = "yes" if addressed else "request"
    subject = _CONTROL.sub("", mail_names._bots(conn).get(bot, ""))[:64]
    payload = dict(bot=bot, sender=sender, request=request, to=to, subject=subject, body=note,
                   letter_id=str(uuid4()) if addressed else request,
                   receipt=secrets.token_urlsafe(32) if addressed else None)
    _put(conn, scope, kind, peer.instance_id, payload, now, due=now)
    return bot


def _tell_proposer(conn, bot, template, address, *, instance=None):
    # An owner may decide on a proposal after its author lost the role.
    if bot and mail._recipient_enabled(conn, bot):
        mail_lines.enqueue(conn, bot, template.format(to=address), slot=f"friend:{instance}" if instance else None)


def promote(conn, binding, instance, now, *, sender=None, display_name=None):
    scope = asdict(binding)
    row = conn.execute(friends.update().filter_by(**scope, instance_id=instance, state="asked").values(
        state="friend", since=now.isoformat(), display_name=display_name or None).returning(
            friends.c.added_by, friends.c.proposal_bot, friends.c.name, *(friends.c[k] for k in Peer.__dataclass_fields__))).first()
    if row:
        changed(conn)
        mail_quiet.befriended(conn, scope, _peer(row), now, name=row.name)
        _tell_proposer(conn, row.proposal_bot or row.added_by, mail_lines.ACCEPTED,
                       f"{sender or row.name}@{row.label}", instance=instance)
    conn.execute(work.delete().filter_by(**scope, kind="request", slot=instance))


class Friends:
    """Operations on a binding already admitted by the owning caller or exchange."""

    def __init__(self, peer_store):
        self.store = peer_store.store
        self.binding = peer_store.binding
        self.label = peer_store.local_label
        self.scope = asdict(self.binding)

    def current(self) -> Revision:
        with self.store._connection() as conn:
            return revision(conn, self.binding)

    def snapshot(self, expected: Revision) -> set[Mark] | None:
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

    def _grant(self, conn, peer: Peer, name: str, now, *, incoming=None, note="", proposer=None, confirmed=False,
               claim=False, nickname=None, same_owner=None, asks_as=None):
        if peer.instance_id == self.binding.local_instance_id or _owner(conn, self.scope, peer.label) == self.binding.local_instance_id:
            raise MailError("self")
        mail_pins.validate_peer(peer, self.binding, self.label)
        mail_names.check_name(name)
        if not isinstance(note, str) or len(note) > 100 or _CONTROL.search(note):
            raise MailError("invalid_request")
        existing = _friend(conn, self.scope, peer.instance_id)
        if existing and existing.state in _ACTIVE:
            raise MailError("already_asked" if existing.state == "asked" else "already_friend")
        if conn.scalar(select(func.count()).select_from(_active(self.scope).subquery())) >= 5000:
            raise MailError("limit", retry_after=60)
        pin = mail_pins._pin(conn, self.binding, peer.instance_id)
        if not incoming and not confirmed:
            # An incoming request carries both warnings itself. One yes answers
            # both here, so say both when both hold.
            warnings = {}
            if claim and another(conn, self.scope, peer.label, peer.instance_id):
                warnings["other_avibe"] = peer.label
            if pin and pin.keys() != peer.keys():
                warnings["key_changed_on"] = now.date().isoformat()
            if warnings:
                raise MailError("confirm", **warnings)
        request = incoming["request"] if incoming else str(uuid4())
        peer = follow(conn, self.binding, self.label, peer, now, claim=claim)
        conn.execute(work.delete().filter_by(**self.scope, slot=peer.instance_id).where(work.c.kind.in_(("blocked", "incoming"))))
        # An independent owner add or agreement also settles the local proposal.
        # Keep its recipient separate: it is not the author of the owner's add.
        proposal_bot = None
        if claim or incoming:
            proposal = conn.scalar(work.delete().filter_by(**self.scope, kind="proposal", slot=peer.label)
                                   .where(work.c.due_at > now.isoformat()).returning(work.c.payload_json))
            if proposal:
                proposal_bot = json.loads(proposal)["bot"]
        elif existing and existing.state == "no_answer":
            proposal_bot = existing.proposal_bot
        keep = existing and (existing.state == "no_answer" or (existing.state == "ended" and not expired(existing, now)))
        # The local ID belongs to this relationship, not a particular request
        # or a revision of its annotations. State gates each owner action.
        entry_id = existing.entry_id if existing and existing.state != "ended" else None
        values = dict(**asdict(peer), entry_id=entry_id or str(uuid4()), request=request,
                      state="friend" if incoming else "asked",
                      since=now.isoformat(), added_by=proposer, name=name, note=note,
                      proposal_bot=proposal_bot if not incoming else None,
                      nickname=nickname if nickname is not None else existing.nickname if keep else None,
                      remark=existing.remark if keep else None, asked_us=bool(incoming),
                      display_name=(incoming["subject"] or None) if incoming else None,
                      same_owner=incoming["same_owner"] if incoming else same_owner, key_changed=None)
        conn.execute(insert(friends).values(**self.scope, **values).on_conflict_do_update(set_=values))
        if asks_as:
            _put(conn, self.scope, ASKS_AS, peer.instance_id, dict(bot=asks_as), now)
        elif claim or incoming:
            conn.execute(work.delete().filter_by(**self.scope, kind=ASKS_AS, slot=peer.instance_id))
        elif before := _entry(conn, self.scope, ASKS_AS, peer.instance_id):
            asks_as = json.loads(before.payload_json)["bot"]
            if not mail_names.writer(conn, asks_as):  # Never as somebody else than he has chosen.
                raise MailError("no_own_mailbox")
        bot = _schedule(conn, self.scope, peer, request, name, now, proposer=asks_as or proposer, note=note,
                        addressed=incoming and incoming["to"])
        if incoming:
            mail_quiet.befriended(conn, self.scope, peer, now, name=name)
            if bot != proposal_bot:
                mail_lines.enqueue(conn, bot, mail_lines.FRIEND.format(to=f"{name}@{peer.label}"),
                                   slot=f"friend:{peer.instance_id}")
            _tell_proposer(conn, proposal_bot, mail_lines.ACCEPTED, f"{name}@{peer.label}", instance=peer.instance_id)
        _invalidate(conn, self.binding, now)
        return request

    def add(self, peer: Peer, name: str, *, note="", proposer=None, confirmed=False) -> str:
        with self.store._connection(write=True) as conn:
            return self._grant(conn, peer, name, mail._now(), note=note, proposer=proposer, confirmed=confirmed, claim=True)

    def answer(self, entry_id: str, answer: str) -> str | None:
        with self.store._connection(write=True, history=True) as conn:
            return self.answer_in(conn, entry_id, answer)

    def answer_in(self, conn, entry_id, answer):
        row = conn.execute(select(work).filter_by(**self.scope, kind="incoming", id=entry_id)).first()
        now = mail._now()
        if not row or row.due_at <= now.isoformat():
            raise MailError("changed")
        data = json.loads(row.payload_json)
        if answer == "agree":
            peer = Peer(**data["peer"])
            friend = _friend(conn, self.scope, peer.instance_id)
            if friend and friend.state in ("friend", "stopped"):  # Another partner of a friend's Avibe, or it has asked anew after it had ended it.
                if friend.state != "friend" or peer.keys() != _peer(friend).keys():
                    raise MailError("changed")
                if not stands(conn, self.scope, friend, data["from"]):
                    also(conn, self.scope, friend, data["from"], now)
                _schedule(conn, self.scope, peer, data["request"], data["from"], now, addressed=data["to"])
                conn.execute(work.delete().filter_by(id=entry_id))
                return changed(conn)
            # The yes gives the name to this one, unless an active friend has it.
            return self._grant(conn, peer, data["from"], now, incoming=data,
                               claim=resolve(conn, self.binding, peer.label) is None)
        if answer == "block":
            friend = _friend(conn, self.scope, row.slot)  # Where somebody else of that Avibe stands in Contacts, it is this address alone.
            beside_him = friend and friend.state in ("friend", "stopped") and not stands(conn, self.scope, friend, data["from"])
            _put(conn, self.scope, "blocked", f"{data['from']}@{row.slot}" if beside_him else row.slot,
                 dict(label=data["peer"]["label"], address=data["from"], name=data["subject"]), now)
        elif answer != "dismiss":
            raise MailError("invalid_request")
        conn.execute(work.delete().filter_by(id=entry_id))
        changed(conn)

    def remove(self, instance: str, request: str) -> None:
        with self.store._connection(write=True, history=True) as conn:
            row = _friend(conn, self.scope, instance)
            if not row or row.blocked_at or row.state == "ended" or row.request != request:
                raise MailError("changed")
            self.remove_in(conn, row)

    def remove_in(self, conn, row):
        now = mail._now()
        _withdraw(conn, self.scope, row.instance_id)
        conn.execute(work.delete().filter_by(**self.scope, kind=ALSO).where(work.c.slot.endswith("@" + row.instance_id, autoescape=True)))
        conn.execute(work.delete().filter_by(backend_origin="", kind="notice", slot=f"friend:{row.instance_id}")
                     .where(work.c.local_instance_id > ""))
        key = dict(**self.scope, instance_id=row.instance_id)
        if row.state in ("friend", "stopped") or row.nickname or row.remark:
            # The original schema requires strings. Empty values are not a
            # pair, a request or an address. Only local annotations survive.
            conn.execute(friends.update().filter_by(**key).values(
                state="ended", since=now.isoformat(), label="", name=None, request="", key_id="", seal_key="", sign_key="",
                display_name=None, asked_us=None, entry_id=None, added_by=None, proposal_bot=None, note=None,
                same_owner=None, key_changed=None))
        else:
            conn.execute(friends.delete().filter_by(**key))
        _invalidate(conn, self.binding, now)

    def unblock(self, entry_id: str) -> None:
        with self.store._connection(write=True, history=True) as conn:
            self.unblock_in(conn, entry_id)

    def unblock_in(self, conn, entry_id):
        row = conn.execute(work.delete().filter_by(**self.scope, kind="blocked", id=entry_id).returning(work.c.slot, work.c.payload_json)).first()
        if not row:
            raise MailError("changed")
        name, _, instance = row.slot.rpartition("@")
        friend, was = _friend(conn, self.scope, instance), json.loads(row.payload_json).get("was")
        if was is not None and friend and friend.state in ("friend", "stopped") and not stands(conn, self.scope, friend, name):
            also(conn, self.scope, friend, name, mail._now(), **was)  # It stood in Contacts beside somebody else of its Avibe, and does again.
        changed(conn)

    def candidate(self, facts, value: Content) -> bool:
        peer = Peer(facts.sender_id, value.from_avibe, facts.sender_seal_key, facts.sender_sign_key, facts.sender_key_id)
        with self.store._connection() as conn:
            return self._candidate(conn, peer, value, mail._now())

    def _candidate(self, conn, peer, value, now):
        try:
            mail_pins.validate_peer(peer, self.binding, self.label)
        except MailError:
            return False
        instance = peer.instance_id
        target = mail_names.recipient(conn, value.to_name)
        if (not target or not mail._recipient_enabled(conn, target) or peer.label != value.from_avibe
                or _owner(conn, self.scope, peer.label) == self.binding.local_instance_id
                or mail_pins.blocked(conn, self.binding, instance) or _entry(conn, self.scope, "blocked", instance)):
            return False
        if conn.scalar(select(decisions.c.action).filter_by(**self.scope, kind=1, sender_id=instance,
                                                          letter_id=value.request).limit(1)):
            return False
        friend = _friend(conn, self.scope, instance)
        if _current(friend, now):
            return friend.state in ("asked", "friend") and peer.keys() == _peer(friend).keys()
        if mail_names.reserved(value.from_name):
            return False  # A changed client. No Avibe lets a partner claim such a name.
        prior = _entry(conn, self.scope, "incoming", instance)
        pending = select(func.count()).select_from(work).filter_by(**self.scope, kind="incoming")
        return (not prior or prior.due_at <= now.isoformat()) and conn.scalar(pending.where(work.c.due_at > now.isoformat())) < 100

    def receive(self, peer: Peer, value: Content, same_owner: bool, recipient_key: str) -> None:
        """Repeat local admission under the writer after looking up the authenticated number."""
        with self.store._connection(write=True) as conn:
            now = mail._now()
            if not self._candidate(conn, peer, value, now):
                return
            instance = peer.instance_id
            identity = dict(**self.scope, kind=1, sender_id=instance, letter_id=value.request)
            friend = _friend(conn, self.scope, instance)
            if _current(friend, now) and (friend.state == "asked" or stands(conn, self.scope, friend, value.from_name)):
                try:
                    follow(conn, self.binding, self.label, peer, now)
                except MailError as exc:
                    if exc.code != "retired_key":
                        raise
                    return
                promote(conn, self.binding, instance, now, sender=value.from_name, display_name=value.subject)
                changed(conn)
                # The name stays the one that he has agreed to. Where the two have asked each other, he had asked for another one there, perhaps:
                # then this one is a stranger, whom he can add.
                conn.execute(friends.update().filter_by(**self.scope, instance_id=instance).values(
                    request=value.request, same_owner=same_owner))
                _schedule(conn, self.scope, peer, value.request, value.from_name, now, addressed=value.to_name)
            else:
                uid = _put(conn, self.scope, "incoming", instance, {
                    "peer": asdict(peer), "from": value.from_name, "to": value.to_name, "subject": value.subject,
                    "note": value.body, "same_owner": same_owner, "request": value.request, "bot": mail_names.recipient(conn, value.to_name),
                }, now, due=now + LIFETIME)
                mail_key_notices.ask(conn, self.scope, "ask:", instance, uid, f"{value.from_name}@{peer.label}", now, note=value.body, again=LIFETIME)
            conn.execute(decisions.insert().values(**identity, recipient_key_id=recipient_key, sender_key_id=peer.key_id,
                                                   action="discarded", charged_at=now.isoformat()))

    def due(self):
        with self.store._connection() as conn:
            result = []
            now = mail._now().isoformat()
            for kind in ("yes", "request"):
                ready = select(work).filter_by(**self.scope, kind=kind).where(work.c.due_at <= now)
                result.extend(conn.execute(ready.order_by(work.c.due_at).limit(8)).all())
            return result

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
            state = "asked" if row.kind == "request" else "friend"
            if (not friend or friend.state != state or friend.request != data["request"]
                    or datetime.fromisoformat(row.created_at) + LIFETIME <= mail._now()
                    or mail_names.recipient(conn, data["sender"]) != data["bot"]
                    or (peer and _peer(friend).keys() != peer.keys())):
                raise MailError("changed")
            return _peer(friend)

    def seal_input(self, row) -> bytes:
        data = json.loads(row.payload_json)
        return build_content(Content(data["sender"], data["to"], data["subject"], row.created_at, 0,
                                     data["letter_id"], None, None, data["body"], self.label,
                                     data["request"], data["receipt"], type="letter" if row.kind == "yes" else "request"))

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
            work.c.kind.in_(("incoming", "proposal", mail_key_notices.RUNG)), work.c.due_at <= now.isoformat())
        due = select(friends.c.instance_id).filter_by(**self.scope).where(
            friends.c.state.in_(("asked", "ended")), friends.c.since <= (now - LIFETIME).isoformat())
        with self.store._connection() as conn:
            if not conn.scalar(waiting.limit(1)) and not conn.scalar(due.limit(1)) and not conn.scalar(mail_quiet.due(now)):
                return
        with self.store._connection(write=True) as conn:
            expire_local(conn, self.scope, now)


def decline(conn, data):
    _tell_proposer(conn, data["bot"], mail_lines.DECLINED, data["address"])


def expire_local(conn, scope, now):
    mail_quiet.expire(conn, now)
    mail_key_notices.expire(conn, scope, now)
    gone = select(friends.c.instance_id).filter_by(**scope, state="ended").where(
        friends.c.since <= (now - LIFETIME).isoformat()).limit(100)
    conn.execute(friends.delete().filter_by(**scope).where(friends.c.instance_id.in_(gone)))
    pending = work.delete().filter_by(**scope).where(work.c.kind.in_(("incoming", "proposal")),
                                                   work.c.due_at <= now.isoformat())
    for row in conn.execute(pending.returning(work.c.kind, work.c.payload_json)):
        changed(conn)
        if row.kind == "proposal":
            decline(conn, json.loads(row.payload_json))
    due = select(friends).filter_by(**scope, state="asked").where(friends.c.since <= (now - LIFETIME).isoformat()).limit(100)
    ids = []
    for row in conn.execute(due).all():
        ids.append(row.instance_id)
        _tell_proposer(conn, row.proposal_bot or row.added_by, mail_lines.UNANSWERED, f"{row.name}@{row.label}")
        conn.execute(friends.update().filter_by(**scope, instance_id=row.instance_id).values(
            state="no_answer"))
    if ids:
        conn.execute(work.delete().filter_by(**scope, kind="request").where(work.c.slot.in_(ids)))
        _invalidate(conn, Binding(**scope), now)


def _current(friend, now):
    return (friend and friend.state not in ("ended", "no_answer")
            and not (friend.state == "asked" and expired(friend, now)))


def expired(friend, now: datetime) -> bool:
    return bool(friend.since and friend.since <= (now - LIFETIME).isoformat())
