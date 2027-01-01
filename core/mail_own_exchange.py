"""His other Avibes within one fenced exchange round. Asked for every five minutes, on the budgets of friends."""
from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from core import mail
from core.mail import MailError
from core.mail_own import OwnAvibes
from core.mail_relay import Failure, RelayError
from vibe import mail_identity as identity
from vibe.remote_access import connector_requested

_EVERY, _ABSENT, _NOT_YET, _SOON = 300, 3600, 600, 30


class OwnExchange:
    def __init__(self, turn):
        self.turn = turn
        self.store = OwnAvibes(turn.friends.store)

    def run(self) -> None:
        from core.mail_exchange import _future, _now

        turn, service = self.turn, self.turn.exchange
        if not _future(service.own_at) and turn.relay.available("own"):
            service.own_at = _now() + _EVERY
            try:
                ids = turn.relay.own()
            except RelayError as exc:
                if exc.code != Failure.ABSENT:
                    raise
                service.own_at = _now() + _ABSENT  # An older avibe.bot. Friends' letters go on, and nobody leaves over it.
            else:
                for instance in turn.commit(self.store.compare, ids, open_door=connector_requested()):
                    self._meet(instance)
        else:
            for instance in self.store.agreed():  # He has just said that it is his.
                self._meet(instance)
        self.tell(self.store.due())

    def tell(self, due) -> None:
        from core.mail_exchange import _future

        turn, service = self.turn, self.turn.exchange
        taken_in = self.store.heard_at() if due else {}
        for peer, kind, body, settles in due:
            if turn.network_failed or turn.exchange.submitting.is_set() or not turn.relay.available("send"):
                return
            item = f"{peer.instance_id} {settles}"
            until, since = service.own_rests.get(item, (0, ""))
            # Whoever has told us its names since has taken us in.
            if not _future(until) or taken_in.get(peer.instance_id, "") > since:
                turn.work("own letter", self._tell, peer, kind, body, settles, item, item=item)

    def _meet(self, instance: str) -> None:
        if not self.turn.network_failed and self.turn.relay.available("lookup"):
            self.turn.work("own", self._join, instance, item=instance)

    def _join(self, instance: str) -> None:
        turn = self.turn
        try:
            peer = turn.relay.lookup(instance_id=instance)
            turn.validate_target(peer)
            turn.commit(self.store.meet, peer, open_door=connector_requested())
        except RelayError as exc:
            if exc.code != Failure.NO_MAILBOX:
                raise
            turn.commit(self.store.nobody, instance)
        except MailError as exc:
            if exc.code not in ("retired_key", "self", "limit"):
                raise
            turn.commit(self.store.nobody, instance)

    def still(self, peer, kind: str, body: str, settles: str) -> bool:
        return (peer, kind, body, settles) in self.store.due()

    def refused(self, peer, _settles: str, item: str) -> None:
        """It has not taken us in yet, or it is being paired again. Said again later, with the names as they are then. Where its own names
        have just come it has, and publishes its list with its next round."""
        from core.mail_exchange import _now

        just_now = self.store.heard_at().get(peer.instance_id, "") > (mail._now() - timedelta(seconds=_EVERY)).isoformat()
        self.turn.exchange.own_rests[item] = _now() + (_SOON if just_now else _NOT_YET), mail._now().isoformat()

    def _tell(self, peer, kind: str, body: str, settles: str, item: str) -> None:
        turn, letter_id = self.turn, str(uuid4())
        with turn.engine.connect() as conn:
            content = self.store.content(conn, kind, body, letter_id)
        turn.check()
        sealed = identity.seal_letter(turn.snapshot, recipient=turn._recipient(peer), letter_id=letter_id, content=content, config=turn.config)

        def fence(_deadline):
            if not self.still(peer, kind, body, settles):
                raise MailError("changed")

        try:
            turn.relay.send(turn.snapshot.current.key_id, peer, letter_id, sealed, before_write=fence)
        except RelayError as exc:
            if exc.code not in (Failure.NO_MAILBOX, Failure.FULL, Failure.KEY):
                raise
            return self.refused(peer, settles, item)
        turn.exchange.own_rests.pop(item, None)
        turn.commit(self.store.told, peer, kind, settles)
