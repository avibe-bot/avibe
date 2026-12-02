"""Process-local hint to run the existing ready-service count pass; start covers a missed hint."""
from contextlib import contextmanager, suppress

_listener = None


@contextmanager
def listen_for_backup_pass(loop, event):
    global _listener
    listener = (loop, event)
    _listener = listener
    try:
        yield
    finally:
        if _listener is listener:
            _listener = None


def request_backup_pass():
    listener = _listener
    if listener is not None:
        loop, event = listener
        # A closing loop need not receive the hint. Never unlink on the issuer.
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(event.set)
