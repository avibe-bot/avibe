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
        elif sys.platform.startswith("linux"):
            online: list[str] = []
            for supply in Path("/sys/class/power_supply").glob("*"):
                try:
                    if (supply / "scope").read_text().strip() == "Device":
                        continue  # A discharging mouse says nothing about host power.
                except FileNotFoundError:
                    pass  # scope is optional for system power supplies.
                except (OSError, UnicodeError):
                    continue
                try:
                    if (supply / "status").read_text().strip() == "Discharging":
                        result = True
                        break
                except (OSError, UnicodeError):
                    pass
                try:
                    online.append((supply / "online").read_text().strip())
                except (OSError, UnicodeError):
                    pass
            result = result or (bool(online) and all(value == "0" for value in online))
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    _cached = now + 60, result
    return result
