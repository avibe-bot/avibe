"""Time-sortable identities for local mail and topics."""

from datetime import datetime
import secrets


def ulid(now: datetime) -> str:
    # 48 bits of UTC milliseconds followed by 80 random bits, Crockford base32.
    value = (int(now.timestamp() * 1000) << 80) | secrets.randbits(80)
    return "".join("0123456789ABCDEFGHJKMNPQRSTVWXYZ"[(value >> shift) & 31] for shift in range(125, -1, -5))
