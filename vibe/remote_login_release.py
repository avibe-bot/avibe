"""``vibe remote login`` sleeps until the page at avibe.bot offers everything it needs (Product: one version for all).

Asleep, no help, message or guide names it, ``vibe remote`` guides with a pairing key as before, and nothing
else changes on the wire. ``AVIBE_REMOTE_LOGIN=1`` wakes it for one process: for tests and the walk on a real server.
The change that wakes it for everybody removes this file.
"""
import os


def awake() -> bool:
    return os.environ.get("AVIBE_REMOTE_LOGIN") == "1"
