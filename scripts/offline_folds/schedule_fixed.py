"""Hosted-only test clock."""
import time

T0 = int(time.time()) - 5
HANDOFF = T0 + 600
CUT = T0 + 1500
DRAIN = CUT + 240
