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


def _home(home: Path | None, *, physical: bool = False) -> Path:
    if home is None:
        # get_vibe_remote_dir resolves explicit selections; keep the spelling
        # that the service was given as well as its physical root.
        custom = os.environ.get(paths.AVIBE_HOME_ENV)
        home = Path(custom) if custom else paths.get_vibe_remote_dir()
    absolute = home.expanduser().absolute()
    # Resolve the actual selection, not the collapsed spelling: a link may precede '..'.
    return absolute.resolve(strict=True) if physical else Path(os.path.normpath(absolute))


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
    # Earlier v1 records could contain a lexical '..' in selected spellings.
    record['current']['selected'] = os.path.normpath(record['current']['selected'])
    for entry in record['former']:
        entry['path'] = os.path.normpath(entry['path'])
    return record


def different_home(path: str, present: os.stat_result) -> bool:
    # An inaccessible former account cannot be the accessible home we are serving.
    # Other OS errors (including an unavailable file ID) are not evidence.
    try:
        prior = os.stat(path)
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return True
    if not prior.st_ino or not present.st_ino:
        raise ValueError('directory identity unavailable')
    return not os.path.samestat(prior, present)


def note_service_home() -> None:
    """Called only by the service-lock holder, before starting its controller."""
    try:
        home = _home(None)
        physical = _home(None, physical=True)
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
                if different_home(prior, identity):
                    record['former'].append({'path': prior, 'spelling': spelling, 'stores_done': False})
        record['current'] = current
        _publish(path, record)
    except Exception as exc:
        logging.getLogger(__name__).warning('Could not note home location (%s)', type(exc).__name__)


def _publish(path: Path, record: dict) -> None:
    payload = json.dumps(record, separators=(',', ':')).encode('ascii')
    if len(payload) > _MAX_BYTES:
        raise ValueError('record too large')
    write_atomic(path, payload)


def current_home_record(home: Path | None = None) -> dict | None:
    """A validated snapshot belonging to this physical home, not its source copy."""
    physical = _home(home, physical=True)
    try:
        record = _load(physical / _RECORD)
    except FileNotFoundError:
        return None
    return record if Path(record['current']['physical']) == physical else None


def publish_service_record(record: dict) -> None:
    """Only the lock-held start updates the content check and store completion."""
    home = _home(None, physical=True)
    path = home / _RECORD
    if Path(record['current']['physical']) != home or not path.parent.resolve(strict=True).is_relative_to(home):
        raise ValueError('record belongs to another home')
    _publish(path, record)


def _moves(record: dict) -> tuple[HomeMove, ...]:
    current = record['current']
    moves = []
    for entry in record['former']:
        kind = entry['spelling']
        if kind == 'both':
            if current['selected'] != current['physical']:
                moves.append(HomeMove(entry['path'], current['selected']))
            kind = 'physical'
        moves.append(HomeMove(entry['path'], current[kind]))
    return tuple(moves)


class HomePathMapper:
    """One record snapshot, shared by individual readers and bulk updates."""

    def __init__(self, record: dict, selected: Path):
        self.present = tuple(map(str, (selected, record['current']['selected'], record['current']['physical'])))
        self.moves = sorted(reversed(_moves(record)), key=lambda m: len(Path(m.former).parts), reverse=True)

    def translate(self, value: str) -> str | None:
        value = os.path.normpath(value)
        if os.name == 'posix' and value.startswith('/') and not value.startswith('//'):
            # Fast path for canonical media paths. Require a full component, even at '/'.
            if any(value == p or value.startswith(p.rstrip('/') + '/') for p in self.present):
                return None
            for m in self.moves:
                if value == m.former:
                    return m.present
                prefix = m.former.rstrip('/') + '/'
                if value.startswith(prefix):
                    return os.path.join(m.present, value[len(prefix):])
            return None
        path = Path(value)
        if path.is_absolute() and not any(path.is_relative_to(p) for p in self.present):
            for m in self.moves:
                if path.is_relative_to(m.former):
                    return str(Path(m.present) / path.relative_to(m.former))
        return None


def recorded_home_moves(home: Path | None = None) -> tuple[HomeMove, ...]:
    """Read recorded roots oldest first. When one former spelling was both,
    both distinct pairs are returned, selected then physical; rebase uses physical.
    """
    try:
        record = current_home_record(home)
        return _moves(record) if record is not None else ()
    except Exception:
        return ()


def rebase_into_home(path: str | os.PathLike[str], home: Path | None = None) -> Path | None:
    """Translate a stored absolute path lexically; never inspect its target."""
    try:
        selected = _home(home)
        record = current_home_record(home)
        if not record or not record['former']:
            return None
        result = HomePathMapper(record, selected).translate(os.fspath(path))
        return Path(result) if result is not None else None
    except Exception:
        return None
