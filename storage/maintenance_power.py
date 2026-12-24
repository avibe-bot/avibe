"""Best-effort power hint for the joined, off-loop storage worker."""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

_cached: tuple[float, bool] = (0.0, False)


def is_on_battery() -> bool:
    """Probe at most once a minute. Treat unsupported or unknown power as AC."""
    global _cached
    now = time.monotonic()
    expires, result = _cached
    if now < expires:
        return result
    result = False
    try:
        if sys.platform == "darwin":
            output = subprocess.check_output(
                ["/usr/bin/pmset", "-g", "batt"], timeout=0.5, stderr=subprocess.DEVNULL,
            )
            result = b"Now drawing from 'Battery Power'" in output
        elif sys.platform == "linux":
            result = any(
                status.read_bytes().strip() == b"Discharging"
                for status in Path("/sys/class/power_supply").glob("*/status")
            )
    except (OSError, subprocess.SubprocessError):
        pass
    _cached = now + 60, result
    return result
