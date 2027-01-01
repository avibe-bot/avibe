"""Which passkeys the owner's avibe.bot account has now, as avibe.bot names them to this computer (docs/plans/new-device-sign-in.md, Part 3).

Asked before the writer's place is taken, never under it. What stands in the answer lets nobody in (storage/device_passkeys.py).
"""

from __future__ import annotations

import logging
from typing import Mapping

from storage.device_passkeys import Key, told

logger = logging.getLogger(__name__)


def read(config, owner: str | None, *, timeout: float = 8.0) -> Mapping[str, Key] | None:
    """By the id of each. None: it did not answer, or spoke of another owner than the one named here."""
    from vibe import remote_access

    if not owner or config is None or not config.remote_access.vibe_cloud.is_runtime_paired():
        return None
    try:
        return told(remote_access._device_json_request(config, "GET", "owner-passkeys", timeout=timeout), owner)
    except (remote_access.BackendRequestError, RuntimeError, OSError, ValueError) as error:
        logger.warning("the owner's passkeys could not be read at avibe.bot: %s", type(error).__name__)
        return None
