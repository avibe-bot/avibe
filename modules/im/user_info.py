"""Per-adapter cooldowns shared by profile and DM name lookups."""

import time


class UserInfoBackoff:
    def __init__(self) -> None:
        # Keep the last transient delay past expiry until success or explicit retry.
        self._entries: dict[str, tuple[float, int]] = {}

    def remaining(self, uid: str) -> float:
        entry = self._entries.get(uid)
        return max(0.0, entry[0] - time.monotonic()) if entry else 0.0

    def fail(self, uid: str, *, permanent: bool = False) -> None:
        _, previous = self._entries.get(uid, (0, 0))
        delay = 0 if permanent else min(600, max(60, previous * 2))
        self._entries[uid] = time.monotonic() + (6 * 3600 if permanent else delay), delay

    def clear(self, uid: str) -> None:
        self._entries.pop(uid, None)
