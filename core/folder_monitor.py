"""One controller owns the probes, shared folder-health projection and outage alerts."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import threading
import time
from pathlib import Path

from core.chat_discovery import get_state_meta, set_state_meta
from core.folder_health import FolderFlushing, folder_message, folder_silence, on_folder_change, read_folder, report_folder
from core.inbox_events import bus
from core.process_isolation import isolated_subprocess_kwargs
from core.read_attribution import track_read_op
from storage.db import get_cached_sqlite_engine

_ALERTED = 'folders.alerted'
_CHILD = """
import os, sys
path, previous = sys.argv[1:]
try:
    try:
        device = os.stat(path).st_dev
        with os.scandir(path) as entries:
            next(entries, None)
        print(device)
    except FileNotFoundError:
        # Only a missing volume counts. Never guess from a missing worktree.
        while path != os.path.dirname(path):
            path = os.path.dirname(path)
            try:
                device = os.stat(path).st_dev
            except FileNotFoundError:
                continue
            if path == '/Volumes' or (previous and previous != str(device)):
                sys.exit(11)
            sys.exit(12)
except InterruptedError: sys.exit(10)
except OSError: pass
"""


@track_read_op("folder_monitor_in_use")
def _in_use() -> set[str]:
    with get_cached_sqlite_engine().connect() as conn:
        rows = conn.exec_driver_sql("""
            WITH jobs AS (
                SELECT session_id, cwd, CASE WHEN json_valid(metadata_json) THEN
                    coalesce(json_extract(metadata_json, '$.session_scope_id'), deliver_key, legacy_session_key) END scope
                FROM run_definitions WHERE retired_at IS NULL AND deleted_at IS NULL AND enabled = 1
                UNION ALL SELECT coalesce(r.session_id, d.session_id), d.cwd, CASE WHEN json_valid(d.metadata_json) THEN
                    coalesce(json_extract(d.metadata_json, '$.session_scope_id'), d.deliver_key, d.legacy_session_key) END
                FROM agent_runs r
                LEFT JOIN run_definitions d ON r.definition_id = d.id
                WHERE r.status IN ('pending','queued','running','processing')
            ), busy AS (
                SELECT session_id FROM jobs UNION SELECT id FROM agent_sessions WHERE agent_status = 'running'
                UNION SELECT session_id FROM session_turns INDEXED BY uq_session_turns_live_session WHERE state IN ('starting','active')
                UNION SELECT session_id FROM session_turns INDEXED BY uq_session_turns_waiting_successor WHERE state = 'waiting'
            )
            SELECT s.workdir, p.workdir FROM busy b JOIN agent_sessions s ON s.id = b.session_id
            LEFT JOIN scope_settings p ON p.scope_id = s.scope_id
            UNION ALL SELECT j.cwd, p.workdir FROM jobs j LEFT JOIN scope_settings p
            ON p.scope_id = CASE WHEN instr(j.scope,'::thread::') > 0
                THEN substr(j.scope,1,instr(j.scope,'::thread::')-1) ELSE j.scope END
        """)
        return {os.path.abspath(os.path.expanduser(path)) for row in rows for path in row if path}


def target_path(session_id, scope=None):
    with get_cached_sqlite_engine().connect() as conn:
        if session_id:
            return conn.exec_driver_sql('SELECT workdir FROM agent_sessions WHERE id=?', (session_id,)).scalar()
        if scope:
            return conn.exec_driver_sql('SELECT workdir FROM scope_settings WHERE scope_id=?',
                                        (scope.partition('::thread::')[0],)).scalar()


class FolderMonitor:
    def __init__(self, controller):
        self.controller = controller
        self.loop = asyncio.get_running_loop()
        self.known = set()
        self.devices = {}
        self.live = set()
        self.waiting = set()
        self.silent = {}
        self.alerted = {}
        self.probes = {}
        self.children = {}
        self.slots = asyncio.Semaphore(6)
        self.wake = asyncio.Event()
        self.refresh = True
        self.snapshot = []
        self.sending = False
        self.next_alert = 0
        on_folder_change(lambda path, state: self.loop.call_soon_threadsafe(self.changed, path, state))
        self.task = self.loop.create_task(self.run())

    def changed(self, path, state):
        if state:
            if path in self.live and path not in self.silent and path not in self.probes:
                self.refresh = True
            self.silent[path] = state
        else:
            self.silent.pop(path, None)
            self.alerted.pop(path, None)
        self.wake.set()

    def stall(self):
        self.refresh = True
        self.wake.set()

    def check_later(self, task, session_id):
        async def check():
            path = await asyncio.to_thread(target_path, session_id)
            if path and not task.done():
                self.probe(path)
        handle = self.loop.call_later(3, lambda: self.loop.create_task(check()))
        task.add_done_callback(lambda _: handle.cancel())

    async def blocked(self, path):
        if not path:
            return False
        path = os.path.abspath(os.path.expanduser(path))
        if state := folder_silence(path):
            self.silent[path] = state
            self.waiting.add(path)
            if path not in self.live:
                self.live.add(path)
                self.wake.set()
            return True
        if path not in self.known:
            self.probe(path)
            return True
        try:
            info = await read_folder(path, lambda: os.stat(path), fallback_on_flush=True)
            self.devices[path] = str(info.st_dev)
        except FolderFlushing:
            # Defer the start, not the shared lane. No outage or alert.
            return True
        except OSError:
            return await self.interrupted(path)
        return bool(folder_silence(path))

    async def interrupted(self, path):
        if not folder_silence(path):
            await asyncio.shield(self.probe(path))
        return bool(folder_silence(path))

    def probe(self, path):
        path = os.path.abspath(os.path.expanduser(path))
        if path not in self.probes:
            job = self.probes[path] = self.loop.create_task(self._probe(path))
            job.add_done_callback(lambda _: self.probes.pop(path, None))
        return self.probes[path]

    async def _probe(self, path):
        async with self.slots:
            if path in self.children and self.children[path].returncode is None:
                return True  # This very probe already timed out and is still stuck.
            previous = folder_silence(path)
            try:
                child = self.children[path] = await asyncio.create_subprocess_exec(
                    sys.executable, '-ISB', '-c', _CHILD, path, self.devices.get(path, ''),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    **isolated_subprocess_kwargs(console=False),
                )
                try:
                    data, _ = await asyncio.wait_for(child.communicate(), 3)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    with contextlib.suppress(OSError):
                        child.kill()
                    raise
                self.children.pop(path)
                if child.returncode not in (0, 10, 11, 12):
                    logging.warning('Inconclusive folder probe: %s', child.returncode)
                    return
                reason = {10: 'eintr', 11: 'missing'}.get(child.returncode)
                if child.returncode == 12:
                    self.devices.pop(path, None)
                if data.strip().isdigit():
                    self.devices[path] = data.strip().decode()
            except asyncio.TimeoutError:
                reason = 'hang'
            except (OSError, ValueError):
                logging.exception('Could not launch folder probe')
                return
            finally:
                self.known.add(path)  # Inconclusive probes never gate ordinary work.
            if folder_silence(path) is previous:
                report_folder(path, reason)
                if not folder_silence(path) and self.alerted.pop(path, None) is not None:
                    self.wake.set()
                return bool(reason)

    async def run(self):
        try:
            with contextlib.suppress(Exception):
                previous = await asyncio.to_thread(get_state_meta, _ALERTED)
                if isinstance(previous, dict):
                    self.alerted = {p: t for p, t in previous.items() if isinstance(t, (int, float))}
            saved = self.alerted.copy()
            retry = self.loop.time() + 15
            while True:
                self.wake.clear()
                try:
                    unknown = self.silent.keys() - self.live
                    if self.refresh or unknown or (self.silent and self.loop.time() >= retry):
                        full, self.refresh = self.refresh, False
                        self.live = await asyncio.to_thread(_in_use) | self.waiting
                        self.waiting.clear()
                        default = getattr(getattr(self.controller, 'config', None), 'default_cwd', None)
                        if default:
                            self.live.add(os.path.abspath(os.path.expanduser(default)))
                        self.known.intersection_update(self.live)
                        # Only classify a tool path after discovering new Session roots.
                        for path in unknown - self.live:
                            self.silent.pop(path, None)
                            for parent in Path(path).parents:
                                if str(parent) in self.live:
                                    self.probe(str(parent))
                                    break
                        for path in self.live if full else self.live.intersection(self.silent):
                            self.probe(path)
                        retry = self.loop.time() + 15
                    await self.publish()
                    if saved != self.alerted:
                        current = self.alerted.copy()
                        await asyncio.to_thread(set_state_meta, _ALERTED, current)
                        saved = current
                except Exception:
                    logging.exception('Folder monitoring failed')
                    self.refresh = True
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), 1 if self.silent or self.refresh else None)
        finally:
            on_folder_change(None)
            for job in self.probes.values():
                job.cancel()

    def row(self, path, state):
        reason = state.reason
        if sys.platform == 'darwin' and reason in ('hang', 'eintr'):
            reason = 'macos_prompt_possible'
        return dict(folder=path, since=self.alerted.get(path, state.since), reason=reason)

    async def publish(self):
        rows = [self.row(path, state) for path, state in self.silent.items() if path in self.live]
        if self.snapshot != rows:
            self.snapshot = rows
            bus.publish('folders.changed', {'silent_folders': rows})
        due = [r for r in rows if r['folder'] not in self.alerted]
        if not due or self.sending or self.loop.time() < self.next_alert:
            return
        if time.time() >= max(r['since'] for r in due) + 10:
            # A drive may have returned during the grace period without another reader.
            confirmed = await asyncio.gather(*(asyncio.shield(self.probe(r['folder'])) for r in due))
            due = [r for r, failed in zip(due, confirmed) if failed and self.current(r)]
            self.next_alert = self.loop.time() + 15
            if due:
                self.sending = True
                threading.Thread(target=self.notify, args=(due,), daemon=True).start()

    def current(self, row):
        state = folder_silence(row['folder'])
        return state and row in self.snapshot and row == self.row(row['folder'], state)

    def notify(self, rows):
        from core.web_push_notifications import push_folder_alert

        sent = False
        try:
            first = rows[0]
            label = os.path.basename(first['folder']) + (f' +{len(rows)-1}' if len(rows) > 1 else '')
            prompt = first['reason'] == 'macos_prompt_possible'
            text = (folder_message(label, self.controller._get_lang()) if prompt
                    else self.controller._t('error.folderSilent', folder=label))
            sent = push_folder_alert(text, lambda: all(self.current(r) for r in rows))
        finally:
            if not self.loop.is_closed():
                self.loop.call_soon_threadsafe(self.sent, rows, sent)

    def sent(self, rows, success):
        self.sending = False
        if success:
            self.alerted.update((r['folder'], r['since']) for r in rows if self.current(r))
        else:
            # A transient refusal retries next pass. An opted-out or unlinked Owner
            # needs no new issuer lookup and delivery record every fifteen seconds.
            self.next_alert = self.loop.time() + (3600 if success is None else 15)
        self.wake.set()
