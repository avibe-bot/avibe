"""The rollback window starts only after a confirmed archive-capable service boot."""
import json
import logging
import time

from config import paths
from config.atomic_io import read_snapshot, write_atomic

_WEEK = 604800
logger = logging.getLogger(__name__)


def _path():
    return paths.get_state_dir() / 'archive-move.json'


def _read() -> dict:
    try:
        value = json.loads(read_snapshot(_path(), encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, ValueError, RecursionError):
        return {}


def note_new_home() -> None:
    from vibe.runtime import read_service_instance_lock_record

    note = {'archive_move_after': 0}
    if not read_service_instance_lock_record():
        note['before_first_start'] = True
    try:
        write_atomic(_path(), json.dumps(note))
    except OSError:
        logger.info('New registry will observe the ordinary archive wait')


def begin_start(previous: dict) -> bool:
    """Under the service lock, before replacing its predecessor's record.

    Never certify stale evidence on a reset failure, even on clean shutdown.
    A command may have bootstrapped a new home before its very first start.
    """
    try:
        note = _read()
        if 'before_first_start' in note:
            first = (not previous and note['before_first_start'] is True
                     and type(note.get('archive_move_after')) is int and note['archive_move_after'] == 0)
            write_atomic(_path(), '{"archive_move_after":0}' if first else '{}')
        elif previous.get('reads_session_archive') is not True and note:
            write_atomic(_path(), '{}')
        return True
    except OSError:
        logger.warning('Archive wait reset deferred; movement disabled for this start')
        return False


def confirm() -> bool:
    from vibe import runtime

    if not runtime.service_credential_migration_ready():
        return False
    if (runtime.read_service_instance_lock_record() or {}).get('reads_session_archive') is not True:
        return False
    deadline = int(time.time()) + _WEEK
    note = _read()
    stamp = note.get('archive_move_after')
    if type(stamp) is not int or not 0 <= stamp <= deadline or 'before_first_start' in note:
        write_atomic(_path(), json.dumps({'archive_move_after': deadline}))
    return True
