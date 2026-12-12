"""The service's record of this home's locations. Reading it never notes a move."""
from __future__ import annotations

import json
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from config import paths
from config.atomic_io import open_snapshot, write_atomic

_RECORD = Path('state/home-location.json')
_MAX_BYTES = 1024 * 1024


@dataclass(frozen=True)
class HomeMove:
    former: str
    present: str


def _home(home: Path | None) -> Path:
    if home is None:
        # get_vibe_remote_dir resolves explicit selections; keep the spelling
        # that the service was given as well as its physical root.
        custom = os.environ.get(paths.AVIBE_HOME_ENV)
        home = Path(custom) if custom else paths.get_vibe_remote_dir()
    return home.expanduser().absolute()


def _root(value: str) -> bool:
    return isinstance(value, str) and '\0' not in value and Path(value).is_absolute() and str(Path(value)) == value


def _load(path: Path) -> dict:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
        raise ValueError('not a small regular file')
    with open_snapshot(path) as stream:
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError('record too large')
    record = json.loads(data)
    if (type(record['version']) is not int or record['version'] != 1
            or not all(_root(record['current'][k]) for k in ('selected', 'physical'))
            or not isinstance(record['content_checked'], bool) or not isinstance(record['former'], list)
            or not all(_root(entry['path']) and entry['spelling'] in ('both', 'selected', 'physical')
                       and isinstance(entry['stores_done'], bool) for entry in record['former'])):
        raise ValueError('invalid home record')
    return record


def _different(path: str, present: os.stat_result) -> bool:
    # ENOENT/ENOTDIR positively identifies a missing former directory. Other
    # errors (including an unavailable file ID) leave the whole record alone.
    try:
        prior = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    if not prior.st_ino or not present.st_ino:
        raise ValueError('directory identity unavailable')
    return not os.path.samestat(prior, present)


def note_service_home() -> None:
    """Called only by the service-lock holder, before starting its controller."""
    try:
        home = _home(None)
        physical = home.resolve(strict=True)
        path = physical / _RECORD
        if not path.parent.resolve().is_relative_to(physical):
            raise ValueError('state directory outside home')
        current = {'selected': str(home), 'physical': str(physical)}
        try:
            record = _load(path)
        except FileNotFoundError:
            record = {'version': 1, 'former': [], 'content_checked': False}
        else:
            previous = record['current']
            if current == previous:
                return
            identity = physical.stat()
            spellings = [(previous['selected'], 'selected'), (previous['physical'], 'physical')]
            if previous['selected'] == previous['physical']:
                spellings = [(previous['physical'], 'both')]
            for prior, spelling in spellings:
                if _different(prior, identity):
                    record['former'].append({'path': prior, 'spelling': spelling, 'stores_done': False})
        record['current'] = current
        payload = json.dumps(record, separators=(',', ':')).encode('ascii')
        if len(payload) > _MAX_BYTES:
            raise ValueError('record too large')
        write_atomic(path, payload)
    except Exception as exc:
        logging.getLogger(__name__).warning('Could not note home location (%s)', type(exc).__name__)


def _read_here(home: Path | None) -> tuple[dict, tuple[HomeMove, ...]]:
    selected = _home(home)
    physical = selected.resolve(strict=True)
    record = _load(physical / _RECORD)
    current = record['current']
    # Without a successful note a copied file still describes its original.
    # Never use a historical move to direct a reader back into that original.
    if Path(current['physical']) != physical:
        return current, ()
    moves = []
    for entry in record['former']:
        kind = entry['spelling']
        if kind == 'both':
            if current['selected'] != current['physical']:
                moves.append(HomeMove(entry['path'], current['selected']))
            kind = 'physical'
        moves.append(HomeMove(entry['path'], current[kind]))
    return current, tuple(moves)


def recorded_home_moves(home: Path | None = None) -> tuple[HomeMove, ...]:
    """Read recorded roots oldest first. When one former spelling was both,
    both distinct pairs are returned, selected then physical; rebase uses physical.
    """
    try:
        return _read_here(home)[1]
    except Exception:
        return ()


def rebase_into_home(path: str | os.PathLike[str], home: Path | None = None) -> Path | None:
    """Translate a stored absolute path lexically; never inspect its target."""
    try:
        value = Path(os.path.normpath(path))
        if not value.is_absolute():
            return None
        selected = _home(home)
        current, moves = _read_here(selected)
        if any(value.is_relative_to(root) for root in (selected, current['selected'], current['physical'])):
            return None
        # Longest matching root wins; reverse order breaks a tie in favor of
        # the physical pair when both spellings used to be identical.
        move = max((m for m in reversed(moves) if value.is_relative_to(m.former)),
                   key=lambda m: len(Path(m.former).parts), default=None)
        return None if move is None else Path(move.present) / value.relative_to(move.former)
    except Exception:
        return None
