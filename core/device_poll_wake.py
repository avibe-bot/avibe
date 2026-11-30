"""UI-process wake hints for native held polls. No authority or queue state lives here."""

import threading

_condition = threading.Condition()
_generation = 0


def generation() -> int:
    with _condition:
        return _generation


def changed() -> None:
    global _generation
    with _condition:
        _generation += 1
        _condition.notify_all()


def detached() -> None:
    # Only the disconnected poll's predicate changed.
    with _condition:
        _condition.notify_all()


def wait(previous: int, attachment, timeout: float) -> None:
    with _condition:
        _condition.wait_for(lambda: _generation != previous or attachment.is_set(), timeout)
