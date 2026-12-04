"""The one place that knows a home was left unmoved at its start with nothing waiting to be moved.

A home whose Health file exists but holds no phone and no Health day is moved only when the service
starts before the page server; otherwise it is left for a later start, silently, by rule: no wait, no
status record, no update hold. Until then the instance answers ``device_channel: 0`` and device features
stay closed, and nothing tells the person how to go on. This predicate is the fact the surfaces that a
person asks for devices on (``vibe device list``, the Devices page, the App's not-ready answer) share;
each renders the sentence its own way. It is never a notice at start-up and never a hold.
"""

from __future__ import annotations

import os
import sqlite3

from config import paths
from storage.compatibility import CompatibilityEpochError
from storage import device_cutover_admission as admission


def _on_windows() -> bool:
    return os.name == "nt"


def _status_record_exists(handoff) -> bool:
    """A status record the handoff wrote. The handoff reads it only where it can open it without following a
    link, which is nowhere on Windows, so there the file's own presence stands for it (this check only)."""

    if handoff.local_status() is not None:
        return True
    if _on_windows():
        try:
            handoff._status_path().lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return True
    return False


def restart_hint() -> dict[str, str] | None:
    """The sentence, in both languages, for an answer that carries it as a field; None on every other home."""

    if not quiet_unmoved_home():
        return None
    from vibe.i18n import t

    return {lang: t("device.restartToLink", lang) for lang in ("en", "zh")}


def quiet_unmoved_home() -> bool:
    """True only when all four hold, so a restart is the way forward:

    1. the registry is still the predecessor's (the home is unmoved);
    2. the service has answered and staged no device generation (its start is over, and it did not move);
    3. no status record and no update hold (nothing is waiting for a program or a seal);
    4. no device data in the main registry. The private Health file is NOT opened: a serving process must not
       open it before the move, and a home with device data that waits has a status record (3) and its own
       sentences. A pending Health request in the file alone leaves neither a status record nor a hold, so that
       home is told to restart too, which is also the way forward for it.

    A home still starting fails 2, a home with data that waits fails 3 or 4, a moved home fails 1.
    """

    from core import device_channel_release

    if not device_channel_release.SHIPS_V1:
        return False
    from storage.device_empty_move import main_has_device_data
    from vibe import device_cutover_handoff as handoff, internal_client
    from vibe.device_update_hold import update_hold

    try:
        if handoff.cut_state(budget_seconds=0) != "predecessor":
            return False
        if _status_record_exists(handoff) or update_hold() is not None:
            return False
        if main_has_device_data(paths.get_sqlite_state_path()):
            return False
        identity = internal_client.health_identity_sync()
    except (OSError, sqlite3.Error, CompatibilityEpochError, admission.CutoverNotReady, ValueError, RuntimeError):
        return False
    return identity is not None and "device_staged_generation" not in identity
