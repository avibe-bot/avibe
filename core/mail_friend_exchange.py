"""Friendship work within one already-fenced mailbox exchange turn."""
from __future__ import annotations

import json

from core.mail import MailError
from core.mail_content import parse_content
from core.mail_friends import Friends
from core.mail_relay import Failure, RelayError
from vibe import mail_identity as identity


class FriendExchange:
    def __init__(self, turn):
        self.turn = turn
        self.store = Friends(turn.store)
        self.relay = turn.relay

    def synchronize(self, changed=None):
        """No stale comparison can mark a newer owner's choice as synchronized."""
        turn = self.turn
        expected = self.store.current()
        if changed is None and not expected.dirty:
            return expected
        marks = self.store.snapshot(expected)
        if marks is None:
            raise MailError("changed")

        def fence(_deadline):
            if self.store.current() != expected:
                raise MailError("changed")

        state = changed or expected.state
        for attempt in range(2):
            try:
                if state == "none" and marks:
                    add, remove = marks, set()
                else:
                    add, remove = self.relay.compare_friends(state, marks)
                if add or remove:
                    state = self.relay.change_friends(state, add, remove, before_write=fence)
            except RelayError as exc:
                if attempt or exc.friends_state is None:
                    raise
                state = exc.friends_state
                continue
            if not turn.commit(self.store.synchronized, expected, state):
                raise MailError("changed")
            return self.store.current()

    def pull(self, key):
        rev = self.synchronize()
        try:
            return self.relay.pull(key, rev.state)
        except RelayError as exc:
            if exc.code != Failure.FRIENDS:
                raise
            rev = self.synchronize(exc.friends_state)
            return self.relay.pull(key, rev.state)

    def receive(self, facts, content, same_owner):
        if facts.kind != 1 or facts.sender_id == self.turn.binding.local_instance_id:
            return
        try:
            value = parse_content(content, letter_id=facts.letter_id)
        except (ValueError, RecursionError):
            return
        if value.type != "request":
            return
        wanted = self.store.candidate(facts, value)
        if not wanted and not self.store.candidate(facts, value, named=False):
            return
        try:
            peer = self.relay.lookup(instance_id=facts.sender_id)
        except RelayError as exc:
            if exc.code == Failure.NO_MAILBOX:
                return
            raise
        if peer.keys() != (facts.sender_seal_key, facts.sender_sign_key, facts.sender_key_id):
            return
        if wanted:
            self.turn.commit(self.store.receive, peer, value, same_owner, facts.recipient_key_id)
        else:
            self.turn.commit(self.store.passed_over, peer, value, facts.recipient_key_id)

    def _send(self, row, rev):
        turn = self.turn
        try:
            peer = self.store.delivery(row, rev)
        except MailError as exc:
            if exc.code != "changed":
                raise
            turn.commit(self.store.finish, row, retry_after=3600)
            return
        if not peer:
            return  # Stale revision or replaced work: do not postpone a valid delivery.
        data = json.loads(row.payload_json)
        if "sealed" not in data:
            turn.check()
            sealed = identity.seal_letter(turn.snapshot, recipient=turn._recipient(peer), letter_id=data["letter_id"],
                                          content=self.store.seal_input(row), config=turn.config)
            row = turn.commit(self.store.remember_seal, row, sealed, peer.key_id)
            if not row:
                return
        elif data["key_id"] != peer.key_id:
            turn.commit(self.store.finish, row, retry_after=3600)
            return
        else:
            sealed = data["sealed"]

        def fence(_deadline):
            if not self.store.delivery(row, rev, peer=peer):
                raise MailError("changed")

        try:
            self.relay.send(turn.snapshot.current.key_id, peer, data["letter_id"], sealed,
                            before_write=fence, request=row.kind == "request")
        except RelayError as exc:
            slow = exc.code in (Failure.NO_MAILBOX, Failure.FULL, Failure.KEY)
            turn.commit(self.store.finish, row, retry_after=3600 if slow else exc.retry_after or 60)
            if slow:
                return  # The same yes remains pending, never a new request.
            if exc.code == Failure.NOTES:
                turn.notes()
                return
            raise
        turn.commit(self.store.finish, row, accepted=True)

    def run(self):
        turn = self.turn
        rev = self.synchronize()
        for row in self.store.due():
            if turn.network_failed or turn.exchange.submitting.is_set():
                return
            if not self.relay.available("request" if row.kind == "request" else "send"):
                continue
            turn.work("friend send", self._send, row, rev, item=row.id)
