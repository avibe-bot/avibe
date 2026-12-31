"""The optional, lock-held relocation pass, after schema preparation and before serving."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from time import monotonic

from config import paths
from config.atomic_io import read_snapshot, write_atomic
from config.home_record import HomePathMapper, current_home_record, different_home, publish_service_record
from config.v2_config import try_config_file_lock
from storage.agent_session_rows import SESSION_ID_ALPHABET
from storage.bot_session_paths import BotSessionHome, former_home_parts, is_redirected
from storage.db import prepared_home_writer

_BUDGET = 10.0
_log = logging.getLogger(__name__)


def _check(deadline):
    if monotonic() >= deadline:
        raise TimeoutError('home relocation')


def _discover(conn, home, selected, deadline):
    from core.bots import is_valid_handle
    from storage.agent_session_rows import bot_handle_for_session
    from storage.bot_session_maintenance import _candidates, _repairs, PAGE_SIZE
    from storage.workbench_sessions_service import MainSessionArchivedError, MainSessionInvariantError

    bot_home = BotSessionHome.capture()
    found = set()
    after = None
    while True:
        _check(deadline)
        candidates = _candidates(conn, after)
        for agent_id, sid in candidates:
            _check(deadline)
            handle = bot_handle_for_session(conn, sid)
            if not is_valid_handle(handle):
                continue
            location = bot_home.location(handle)
            try:
                repairs = _repairs(conn, agent_id, sid, location)
            except (MainSessionArchivedError, MainSessionInvariantError):
                continue
            if 'workdir' in repairs:
                stored = conn.exec_driver_sql('SELECT workdir FROM agent_sessions WHERE id=?', (sid,)).scalar_one()
                # The existing recognizer also repairs the *present* legacy main/owner. It is not evidence.
                if former_home_parts(stored, location.homes) and Path(stored).is_absolute():
                    found.add(Path(stored).parent.parent)
        if len(candidates) < PAGE_SIZE:
            break
        after = candidates[-1]
    current = (selected, str(home), str(bot_home.home), str(paths.physical_home(bot_home.home)))
    show = bot_home.home / 'show'
    if not is_redirected(show):
        for sid, stored in conn.exec_driver_sql('SELECT id, workdir FROM agent_sessions WHERE scope_id IS NULL'):
            _check(deadline)
            if (not isinstance(stored, str) or len(sid) != 13 or not sid.startswith('ses')
                    or not all(c in SESSION_ID_ALPHABET for c in sid[3:]) or not Path(stored).is_absolute()
                    or former_home_parts(stored, current)[-2:] != ('show', sid)):
                continue
            child = show / sid
            if not is_redirected(child) and child.is_dir():
                found.add(Path(stored).parent.parent)
    identity = home.stat()
    roots = []
    for root in found:
        _check(deadline)
        if root == root.parent:
            continue
        try:
            if different_home(str(root), identity):
                roots.append(str(root))
        except (OSError, ValueError):
            # An unavailable file ID or mount is evidence about this candidate only.
            continue
    return sorted(roots)


def _reject_constant(value):
    raise ValueError('non-standard JSON constant')


_SESSION_KEYS = (('project_base',),)
_TASK_KEYS = (('session_workdir',), ('session_settings_snapshot', 'workdir'))
_JOB_KEY = ('watch_target', 'state_dir')


def _metadata_rows(conn, deadline, *, tasks):
    """Yield exactly the path fields inspected by relocation, without writing."""
    table = 'run_definitions' if tasks else 'agent_sessions'
    plain = 'cwd' if tasks else 'workdir'
    query = f'SELECT id, {plain}, metadata_json, json_valid(metadata_json) FROM {table}'
    for row_id, directory, raw, valid in conn.exec_driver_sql(query):
        _check(deadline)
        # Require both parsers to accept the document. In particular, some SQLite
        # versions reject NaN in json_set and others silently turn it into null.
        try:
            obj = json.loads(raw, parse_constant=_reject_constant) if valid else None
        except (ValueError, TypeError, RecursionError):
            obj = None
            valid = False
        fields = {}
        if isinstance(obj, dict):
            keys = _TASK_KEYS if tasks else _SESSION_KEYS
            target = obj.get('watch_target')
            if tasks and isinstance(target, dict) and target.get('kind') == 'job':
                keys += (_JOB_KEY,)
            for key in keys:
                parent = obj if len(key) == 1 else obj.get(key[0])
                if isinstance(parent, dict) and key[-1] in parent:
                    fields['.'.join(key)] = parent[key[-1]]
        yield row_id, directory, fields, not valid and raw is not None


def _rewrite_metadata(conn, mapper, deadline, *, tasks):
    table = 'run_definitions' if tasks else 'agent_sessions'
    plain = 'cwd' if tasks else 'workdir'
    malformed = 0
    for row_id, directory, fields, invalid in _metadata_rows(conn, deadline, tasks=tasks):
        malformed += invalid
        changes, params = [], []
        if isinstance(directory, str) and (new := mapper.translate(directory)) is not None:
            changes.append(f'{plain}=?')
            params.append(new)
        updates = []
        for key, value in fields.items():
            if isinstance(value, str) and (new := mapper.translate(value)) is not None:
                updates.extend(('$.' + key, new))
        if updates:
            # Do not round-trip unrelated numbers or strings through Python's serializer.
            changes.append(f"metadata_json=json_set(metadata_json,{','.join('?' for _ in updates)})")
            params.extend(updates)
        if changes:
            conn.exec_driver_sql(f"UPDATE {table} SET {','.join(changes)} WHERE id=?", (*params, row_id))
    return malformed


def _rewrite_agent_from_chat_workdirs(conn, mapper, deadline):
    malformed = 0
    for row_id, raw, valid in conn.exec_driver_sql(
        "SELECT id, metadata_json, json_valid(metadata_json) FROM agents "
        "WHERE json_extract(CASE WHEN json_valid(metadata_json) THEN metadata_json END, '$.bot.from_chat.workdir') IS NOT NULL"
    ):
        _check(deadline)
        try:
            obj = json.loads(raw, parse_constant=_reject_constant) if valid else None
        except (ValueError, TypeError, RecursionError):
            obj = None
            valid = False
        if not valid and raw is not None:
            malformed += 1
            continue
        bot_record = obj.get("bot") if isinstance(obj, dict) else None
        from_chat = bot_record.get("from_chat") if isinstance(bot_record, dict) else None
        stored = from_chat.get("workdir") if isinstance(from_chat, dict) else None
        if isinstance(stored, str) and (new := mapper.translate(stored)) is not None:
            conn.exec_driver_sql(
                "UPDATE agents SET metadata_json=json_set(metadata_json, '$.bot.from_chat.workdir', ?) WHERE id=?",
                (new, row_id),
            )
    return malformed


def _rewrite(conn, mapper, deadline):
    # Single prefix translation UPDATE per scalar column, no LIKE or SQL case folding.
    # The SQLite scalar calls the actual snapshot mapper, including for noncanonical stored paths.
    conn.connection.driver_connection.create_function('home_rebase', 1, lambda p: mapper.translate(p) if isinstance(p, str) else None,
                                                     deterministic=True)
    bad = sum(_rewrite_metadata(conn, mapper, deadline, tasks=t) for t in (False, True))
    bad += _rewrite_agent_from_chat_workdirs(conn, mapper, deadline)
    for table, col in (('scope_settings', 'workdir'), ('media_objects', 'local_path')):
        conn.exec_driver_sql(f'UPDATE {table} SET {col}=home_rebase({col}) WHERE home_rebase({col}) IS NOT NULL')
    return bad


def _config(config, mapper, deadline):
    path = paths.get_config_path()
    if not path.resolve().is_relative_to(paths.physical_home(paths.get_vibe_remote_dir())):
        raise ValueError('config outside home')
    with try_config_file_lock(path):
        # A missing or recovered setting is not a failed write. Keep the loader's
        # choice; only a usable value from the locked snapshot can supersede it.
        try:
            doc = json.loads(read_snapshot(path), parse_constant=_reject_constant)
        except (FileNotFoundError, ValueError, RecursionError):
            return
        runtime = doc.get('runtime') if isinstance(doc, dict) else None
        previous = runtime.get('default_cwd') if isinstance(runtime, dict) else None
        if not isinstance(previous, str) or not previous.strip():
            return
        new = mapper.translate(previous)
        if new is not None:
            runtime['default_cwd'] = new
            payload = json.dumps(doc, indent=2)
            _check(deadline)
            write_atomic(path, payload)
        config.runtime.default_cwd = new if new is not None else previous


def relocate_home_stores(config) -> None:
    start = monotonic()
    deadline = start + _BUDGET
    try:
        record = current_home_record()
        if record is None:
            return
        if not record['content_checked'] or not all(e['stores_done'] for e in record['former']):
            _relocate_stores(config, record, start, deadline)
        if any(e.get('files_done') is not True for e in record['former']):
            _check(deadline)
            from storage.home_relocation_files import relocate_files
            if relocate_files(record, lambda: _check(deadline)):
                for entry in record['former']:
                    entry['files_done'] = True
                _check(deadline)
                publish_service_record(record)
    except Exception as exc:
        _log.warning('Home store relocation deferred (%s)', type(exc).__name__)


def _relocate_stores(config, record, start, deadline):
    current = record['current']
    home = Path(current['physical'])
    with prepared_home_writer(home, deadline) as conn:
        if not record['content_checked']:
            known = {e['path'] for e in record['former']}
            for root in _discover(conn, home, current['selected'], deadline):
                if root not in known:
                    record['former'].append({'path': root, 'spelling': 'both', 'stores_done': False})
            record['content_checked'] = True
            _check(deadline)
            publish_service_record(record)
        if all(e['stores_done'] for e in record['former']):
            return
        mapper = HomePathMapper(record, Path(current['selected']))
        bad = _rewrite(conn, mapper, deadline)
    _check(deadline)
    try:
        _config(config, mapper, deadline)
    except Exception as exc:
        # The database committed. Independent files can still make progress.
        _log.warning('Home store relocation deferred (%s)', type(exc).__name__)
        return
    _check(deadline)
    for e in record['former']:
        e['stores_done'] = True
    publish_service_record(record)
    _log.info('Home store relocation completed in %.3fs (malformed JSON rows: %d)', monotonic() - start, bad)
