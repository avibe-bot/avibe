"""Ask avibe.bot which of the people with Health here are still in this Avibe.

The store says whom to ask and what an answer means (``storage.device_health_access``); this carries the question
and nothing else, in three steps, so that the service holds no store work while it waits for the network
(``ScheduledTaskService._ask_who_is_still_here``): never at startup, in a request, or on a phone's path.
"""
from __future__ import annotations

#: One pass asks for at most this many groups of people, fewer than avibe.bot answers at a stretch; whoever is left
#: is due on the next pass.
GROUPS_PER_PASS = 5


def due():
    """The next group to ask about, with the installation it belongs to, or None."""
    from config.v2_config import V2Config
    from core.handlers import devices
    from storage import device_health_access as access
    from vibe import remote_access
    from vibe.binding_admission import reset_in_progress

    if reset_in_progress():
        return None
    config = V2Config.load()
    batch = access.reserve(remote_access.current_authorization_revision(config))
    if batch is None or (batch.instance, batch.binding, batch.pairing_epoch) != devices._scope(config):
        return None
    return config, batch


def ask(question):
    """Raises when avibe.bot gave no answer: that is no evidence about anybody, and the caller asks again later."""
    from vibe import remote_access

    config, batch = question
    return remote_access._device_json_request(config, 'POST', 'member-access', {'subs': list(batch.subs)})


def settle(question, answer) -> bool:
    """Hand the answer to the store. True when another group may follow in this pass."""
    from storage import device_health_access as access

    outcomes = set(access.apply(question[1], answer).values())
    # Somebody else owns this Avibe now: the owner check of every minute sees and decides that, not this question.
    # And an answer that counted for nobody leaves them due: do not ask the same in a circle.
    return 'reconcile_owner' not in outcomes and not outcomes <= {'ignored'}
