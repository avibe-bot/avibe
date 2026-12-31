"""Proof, over any address, that an answer comes from the Web UI a program switch just started.

After a layer that touches sign-in, the restart job asks this computer's public
address whether the new program answers there. A `200` alone could be a cache or
the program before it. The job gives the new Web UI a random secret in its
environment and expects a keyed digest of a random challenge back. The secret is
only for this question, is removed from the environment at once, and is
forgotten after ten minutes. An answer discloses nothing about the instance.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import time

SECRET_ENV = "AVIBE_SWITCH_SECRET"
CHALLENGE = "X-Avibe-Switch-Challenge"
PROOF = "X-Avibe-Switch-Proof"
_LIFETIME_SECONDS = 600.0
_HEX_RE = re.compile(r"[0-9a-f]{64}")

_secret: tuple[str, float] | None = None


def digest(secret: str, challenge: str) -> str:
    return hmac.new(bytes.fromhex(secret), b"avibe:program-switch:v1\n" + challenge.encode("ascii"), hashlib.sha256).hexdigest()


def take_secret() -> None:
    """Called once by the Web UI process before it serves."""

    global _secret
    value = os.environ.pop(SECRET_ENV, "")
    _secret = (value, time.monotonic() + _LIFETIME_SECONDS) if _HEX_RE.fullmatch(value) else None


def answer(challenge: str | None) -> dict[str, str]:
    """The header that answers a challenge; nothing without one, without a secret, or after its time."""

    global _secret
    if _secret is None or not challenge or not _HEX_RE.fullmatch(challenge):
        return {}
    secret, until = _secret
    if time.monotonic() >= until:
        _secret = None
        return {}
    return {PROOF: digest(secret, challenge)}
