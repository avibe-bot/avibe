"""Opt-in observations for the installed Windows upgrade acceptance, never admission input."""
import os
import stat
import time

from config import paths

SWITCH = 'AVIBE_TEST_DEVICE_START_TRACE'
FILE = 'device-start-acceptance.trace'
_STAGES = frozenset('service-start spawn worker-bind parent-check parent-deadline parent-pid parent-token parent-phase parent-lock registry-lock inspect space census move verify stage worker-end service-end'.split())
_DECISIONS = {'none', 'clear', 'wait'}
_REASONS = frozenset('none unknown argv_unavailable entry_unresolved origin_unresolved home_unplaced record_conflict identity_unverified awaiting_exit respawning_ui timeout'.split())
_EXITS = frozenset('none ready waiting quiet unusable timeout busy lock filesystem sqlite invalid unexpected child-error no-owner reset low-space'.split())
_origin = None


def trace(stage, *, decision='none', reason='none', exit_kind='none'):
    if os.environ.get(SWITCH) != '1':
        return
    if stage not in _STAGES or decision not in _DECISIONS or reason not in _REASONS or exit_kind not in _EXITS:
        return
    # The test alone provisions the sink. Never create it, follow a link, or
    # allow an exception from observation to alter the storage result.
    try:
        global _origin
        now = time.monotonic()
        if _origin is None:
            _origin = now
        line = f'{stage} {max(0, int((now - _origin) * 1000))} {decision} {reason} {exit_kind}\n'.encode('ascii')
        path = paths.get_runtime_dir() / FILE
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        try:
            if os.path.samestat(st, os.fstat(fd)):
                os.write(fd, line)
        finally:
            os.close(fd)
    except Exception:
        pass
