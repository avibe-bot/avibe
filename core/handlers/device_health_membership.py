"""Ask avibe.bot which of the people with Health here are still in this Avibe.

The store says whom to ask and what an answer means (``storage.device_health_access``); this carries the question
and nothing else. The service's periodic pass runs it: never startup, a request, or a phone's path.
"""
from __future__ import annotations

#: One pass asks for at most this many groups of people, fewer than avibe.bot answers at a stretch; whoever is left
#: is due on the next pass.
GROUPS_PER_PASS = 5


def ask() -> None:
    """Raises when avibe.bot gave no answer: that is no evidence about anybody, and the caller asks again later."""
    from config.v2_config import V2Config
    from core.handlers import devices
    from storage import device_health_access as access
    from vibe import remote_access
    from vibe.binding_admission import reset_in_progress

    for _ in range(GROUPS_PER_PASS):
        if reset_in_progress():
            return
        config = V2Config.load()
        batch = access.reserve(remote_access.current_authorization_revision(config))
        if batch is None or (batch.instance, batch.binding, batch.pairing_epoch) != devices._scope(config):
            return
        answer = remote_access._device_json_request(config, 'POST', 'member-access', {'subs': list(batch.subs)})
        outcomes = set(access.apply(batch, answer).values())
        if 'reconcile_owner' in outcomes:
            devices._live_observation()  # somebody else owns this Avibe now: the existing owner check decides
            return
        if outcomes <= {'ignored'}:
            return  # nobody is less due than before; do not ask the same question in a circle
