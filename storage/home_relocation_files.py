"""Optional, post-commit repairs for a stopped home. Never run a tool here."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat

from config.atomic_io import open_snapshot, write_atomic
from config.home_record import HomePathMapper
from storage.lock import _try_lock, _unlock


_MAX_DOCUMENT = 1024 * 1024
_TOOLS = ('git', 'ripgrep', 'tmux', 'cloudflared', 'direct-transport', 'voice-codec', 'show-runtime')


def _ordinary(path: Path, kind, *, missing=False) -> bool:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return missing
    return kind(info.st_mode) and not (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _directories(root: Path, path: Path) -> bool:
    for part in path.relative_to(root).parts:
        root /= part
        if not _ordinary(root, stat.S_ISDIR):
            return False
    return True


def _read(path: Path) -> bytes | None:
    if not _ordinary(path, stat.S_ISREG):
        return None
    with open_snapshot(path) as stream:
        data = stream.read(_MAX_DOCUMENT + 1)
    return data if len(data) <= _MAX_DOCUMENT else None


def _object(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError('duplicate key')
    return result


def _document(data):
    if not data:
        return {}
    obj = json.loads(data.decode('utf-8'), object_pairs_hook=_object)
    return obj if isinstance(obj, dict) else {}


@contextmanager
def _guard(path: Path):
    # Same OS lock as the producer. MigrationFileLock ordinarily creates the
    # directory/guard and writes a pid; here even a hardlinked guard stays intact.
    if not _ordinary(path, stat.S_ISREG):
        raise BlockingIOError
    flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
    with os.fdopen(os.open(path, flags), 'r+b') as handle:
        if not _try_lock(handle):
            raise BlockingIOError
        try:
            if not os.path.samestat(path.lstat(), os.fstat(handle.fileno())):
                raise BlockingIOError
            yield
        finally:
            _unlock(handle)


def _replace(path, original, data, check):
    def unchanged():
        check()
        if _read(path) != original:
            raise BlockingIOError
    unchanged()
    try:
        write_atomic(path, data, before_replace=unchanged)
    except (FileNotFoundError, NotADirectoryError) as exc:
        # A disappeared destination at publication isn't a missing install.
        raise BlockingIOError from exc


def _manager(directory):
    from core.cloudflared_runtime import CloudflaredRuntimeManager
    from core.direct_transport_runtime import DirectTransportRuntimeManager
    from core.git_runtime import GitRuntimeManager
    from core.ripgrep_runtime import RipgrepRuntimeManager
    from core.tmux_runtime import TmuxRuntimeManager
    from core.voice_codec_runtime import VoiceCodecRuntimeManager

    if directory.name == 'show-runtime':
        from core.show_runtime import ShowRuntimeManager
        return ShowRuntimeManager(runtime_dir=directory, offline=True)._shared_manifest_manager(offline=True)
    factory = {
        'git': GitRuntimeManager,
        'ripgrep': RipgrepRuntimeManager,
        'tmux': TmuxRuntimeManager,
        'cloudflared': CloudflaredRuntimeManager,
        'direct-transport': DirectTransportRuntimeManager,
        'voice-codec': VoiceCodecRuntimeManager,
    }[directory.name]
    return factory(runtime_dir=directory, offline=True)


def _destination(mapper: HomePathMapper, home: Path, value: object) -> Path | None:
    if not isinstance(value, str) or not os.path.isabs(value) or os.path.normpath(value) != value:
        return None
    translated = mapper.translate(value)
    # Anchor the mapper's answer at the physical home. Never resolve the old value.
    if translated is not None:
        for move in mapper.moves:
            if Path(value).is_relative_to(move.former):
                tail = Path(value).relative_to(move.former)
                if str(Path(move.present) / tail) == translated:
                    return home / tail
                break
    return None


def _admit(directory, pointer, mapper, check):
    install = Path(pointer['install_dir'])
    versions = directory / 'versions'
    if install == versions or not install.is_relative_to(versions) or not _directories(directory, install):
        return None
    if directory.name in ('prebuilt', 'package'):
        from core.show_runtime import ShowRuntimeManager
        npm = directory.name == 'package'
        provider = 'npm' if npm else 'archive'
        if install.parent != versions or pointer.get('provider') != provider:
            return None
        selected = ShowRuntimeManager._provider_install_dir(directory, pointer, provider)
        cli = (ShowRuntimeManager._npm_bin_path(selected) if npm else
               selected / 'node_modules/@avibe/show-runtime/dist/cli.js')
        target = cli.resolve(strict=True)
        if target.is_relative_to(selected) and target.is_file() and (not npm or os.access(target, os.X_OK)):
            return target
        return None
    manager = _manager(directory)
    metadata = install / manager.spec.metadata_filename
    if not _ordinary(metadata, stat.S_ISREG) or metadata.stat().st_size > _MAX_DOCUMENT:
        return None
    if manager.manifest_path is not None:
        manifest = manager.manifest_path.absolute()
        if mapper.translate(str(manifest)) is not None or not _ordinary(manifest, stat.S_ISREG, missing=True):
            return None
        if mapper.translate(str(manifest.resolve())) is not None:
            return None
    elif manager.manifest_url:
        # An absent cache is allowed by the installed-version fallback, but
        # not a cache redirected into a different installation.
        manifest = manager._remote_manifest_cache_path()
        if (not _ordinary(manifest.parent, stat.S_ISDIR, missing=True)
                or not _ordinary(manifest, stat.S_ISREG, missing=True)):
            return None
    else:
        manifest = None
    if manifest is not None:
        try:
            if manifest.stat().st_size > _MAX_DOCUMENT:
                return None
        except FileNotFoundError:
            pass
    check()
    binary = manager._resolve_pointer(pointer, relocation_check=check)
    if binary is None:
        return None
    if not manager.spec.binary_artifact and binary != (install / manager.spec.default_bin_path).resolve(strict=True):
        return None
    return binary


def _pointer(home, directory, mapper, check):
    if not _directories(home, directory):
        return
    path = directory / 'current.json'
    original = _read(path)
    pointer = _document(original)
    dest = _destination(mapper, home, pointer.get('install_dir'))
    if dest is None:
        return
    guard = directory.parent if directory.name in ('prebuilt', 'package') else directory
    with _guard(guard / '.install.lock'):
        pointer['install_dir'] = str(dest)
        if _admit(directory, pointer, mapper, check) is not None:
            _replace(path, original, json.dumps(pointer, sort_keys=True, allow_nan=False) + '\n', check)


def _connector(home, mapper, check):
    runtime = home / 'runtime'
    if not _ordinary(runtime, stat.S_ISDIR):
        return
    path = runtime / 'remote-access-cloudflared.json'
    original = _read(path)
    state = _document(original)
    dest = _destination(mapper, home, state.get('binary_path'))
    directory = runtime / 'cloudflared'
    if dest is None or not dest.is_relative_to(directory) or not _ordinary(directory, stat.S_ISDIR):
        return
    with _guard(runtime / 'remote-access-connector.lock'), _guard(directory / '.install.lock'):
        pointer = _document(_read(directory / 'current.json'))
        install = pointer.get('install_dir')
        if not isinstance(install, str) or os.path.normpath(install) != install:
            return
        if dest == _admit(directory, pointer, mapper, check):
            state['binary_path'] = str(dest)
            _replace(path, original, json.dumps(state, sort_keys=True, allow_nan=False) + '\n', check)


def _gitfile(home, workspace, mapper, check):
    from core.show_git import _SESSION_ID_PATTERN

    if not _SESSION_ID_PATTERN.fullmatch(workspace.name) or not _ordinary(workspace, stat.S_ISDIR):
        return
    pointer = workspace / '.git'
    original = _read(pointer)
    if not original or not original.startswith(b'gitdir: ') or not original.endswith(b'\n'):
        return
    line = original.removesuffix(b'\n').removesuffix(b'\r').decode('utf-8')
    raw = line[len('gitdir: '):]
    repo = home / 'show-git' / f'{workspace.name}.git'
    if ('\n' in raw or '\r' in raw or _destination(mapper, home, raw) != repo
            or not any(raw == str(Path(m.former) / 'show-git' / repo.name) for m in mapper.moves)):
        return
    if (_directories(home, repo) and _ordinary(repo / 'HEAD', stat.S_ISREG)
            and _ordinary(repo / 'objects', stat.S_ISDIR)):
        _replace(pointer, original, f'gitdir: {repo}\n', check)


def relocate_files(record: dict, check: Callable[[], None]) -> bool:
    """Only incomplete work needs a retry. Rejected selections stay for normal ensure."""
    current = record['current']
    home = Path(current['physical'])
    mapper = HomePathMapper(record, Path(current['selected']))
    complete = True

    def attempt(operation, *args):
        nonlocal complete
        check()
        try:
            operation(home, *args, mapper, check)
        except (FileNotFoundError, NotADirectoryError, ValueError, RecursionError):
            pass  # Missing target or malformed document.
        except TimeoutError:
            raise
        except OSError:
            complete = False

    for name in (*_TOOLS, 'show-runtime/prebuilt', 'show-runtime/package'):
        attempt(_pointer, home / 'runtime' / name)
    attempt(_connector)
    pages = home / 'show'
    if _ordinary(pages, stat.S_ISDIR):
        with os.scandir(pages) as entries:
            for entry in entries:
                attempt(_gitfile, pages / entry.name)
    check()
    return complete
