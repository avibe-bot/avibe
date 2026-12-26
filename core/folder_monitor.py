"""Controller-owned probes. Only the child ever touches the project directory."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import stat
import sys
import time

from core.chat_discovery import get_state_meta, set_state_meta
from core.folder_health import folder_silence, on_folder_change, read_folder, report_folder
from core.inbox_events import bus
from storage.db import get_cached_sqlite_engine

_ALERTED = "folders.alerted"
_CHILD = """
import os, sys
try:
    os.stat(sys.argv[1])
    with os.scandir(sys.argv[1]) as entries:
        next(entries, None)
except InterruptedError: sys.exit(10)
except (FileNotFoundError, NotADirectoryError): sys.exit(11)
except PermissionError: sys.exit(12)
except OSError: sys.exit(13)
"""


def _in_use() -> set[str]:
    with get_cached_sqlite_engine().connect() as conn:
        rows = conn.exec_driver_sql("""
            WITH jobs AS (
                SELECT session_id, cwd FROM run_definitions
                WHERE retired_at IS NULL AND deleted_at IS NULL AND enabled = 1
                UNION ALL SELECT r.session_id, d.cwd FROM agent_runs r
                LEFT JOIN run_definitions d ON r.definition_id = d.id
                WHERE r.status IN ('pending','queued','running','processing')
            ), busy AS (
                SELECT session_id FROM jobs UNION SELECT id FROM agent_sessions WHERE agent_status = 'running'
                UNION SELECT session_id FROM session_turns WHERE state IN ('starting','active')
                UNION SELECT session_id FROM session_turns WHERE state = 'waiting'
            )
            SELECT s.workdir, p.workdir FROM busy b JOIN agent_sessions s ON s.id = b.session_id
            LEFT JOIN scope_settings p ON p.scope_id = s.scope_id
            UNION ALL SELECT cwd, NULL FROM jobs
        """)
        return {os.path.abspath(path) for row in rows for path in row if path}


class FolderMonitor:
    def __init__(self, controller):
        self.controller = controller
        self.loop = asyncio.get_running_loop()
        self.known = set()
        self.live = set()
        self.silent = {}
        self.alerted = {}
        self.probes = {}
        self.children = {}
        self.slots = asyncio.Semaphore(6)
        self.wake = asyncio.Event()
        self.refresh = True
        self.snapshot = []
        on_folder_change(lambda path, state: self.loop.call_soon_threadsafe(self.changed, path, state))
        self.task = self.loop.create_task(self.run())

    def changed(self, path, state):
        if state:
            if path not in self.live or (path not in self.silent and path not in self.probes):
                self.refresh = True
            self.silent[path] = state
        else:
            self.silent.pop(path, None)
        self.wake.set()

    def stall(self):
        self.refresh = True
        self.wake.set()

    def check_later(self, task):
        handle = self.loop.call_later(3, self.stall)
        task.add_done_callback(lambda _: handle.cancel())

    async def blocked(self, path):
        if not path:
            return False
        path = os.path.abspath(path)
        if folder_silence(path):
            if path not in self.live:
                self.stall()
            return True
        if path not in self.known:
            self.probe(path)
            return True
        try:
            info = await read_folder(path, lambda: os.stat(path))
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(path)
        except OSError:
            self.probe(path)
            return True
        return bool(folder_silence(path))

    async def interrupted(self, path):
        self.stall()
        if not folder_silence(path):
            await asyncio.shield(self.probe(os.path.abspath(path)))
        return bool(folder_silence(path))

    def probe(self, path):
        if path not in self.probes:
            job = self.probes[path] = self.loop.create_task(self._probe(path))
            job.add_done_callback(lambda _: self.probes.pop(path, None))
        return self.probes[path]

    async def _probe(self, path):
        async with self.slots:
            if path in self.children and self.children[path].returncode is None:
                return
            try:
                child = self.children[path] = await asyncio.create_subprocess_exec(
                    sys.executable, '-ISB', '-c', _CHILD, path, stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    code = await asyncio.wait_for(child.wait(), 3)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    with contextlib.suppress(OSError):
                        child.kill()
                    raise
                self.children.pop(path)
                if code not in (0, 10, 11, 12, 13):
                    return
                reason = {10: 'eintr', 11: 'missing', 12: 'denied', 13: 'hang'}.get(code)
            except asyncio.TimeoutError:
                reason = 'hang'
            except (OSError, ValueError):
                logging.exception('Could not launch folder probe')
                return
            self.known.add(path)
            report_folder(path, reason)
            self.wake.set()

    async def run(self):
        try:
            with contextlib.suppress(Exception):
                previous = await asyncio.to_thread(get_state_meta, _ALERTED)
                if isinstance(previous, dict):
                    self.alerted = {p: t for p, t in previous.items() if isinstance(t, (int, float))}
            retry = self.loop.time() + 15
            while True:
                self.wake.clear()
                try:
                    if self.refresh or (self.silent and self.loop.time() >= retry):
                        full, self.refresh = self.refresh, False
                        self.live = await asyncio.to_thread(_in_use)
                        self.known.intersection_update(self.live)
                        for path in self.live if full else self.live.intersection(self.silent):
                            self.probe(path)
                        retry = self.loop.time() + 15
                    await self.publish()
                except Exception:
                    logging.exception('Folder monitoring failed')
                    self.refresh = True
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), 1 if self.silent or self.refresh else None)
        finally:
            on_folder_change(None)
            for job in self.probes.values():
                job.cancel()

    async def publish(self):
        rows = []
        for path, state in self.silent.items():
            if path in self.live:
                reason = state.reason
                if sys.platform == 'darwin' and reason in ('hang', 'eintr'):
                    reason = 'macos_prompt_possible'
                rows.append(dict(folder=path, since=self.alerted.get(path, state.since), reason=reason))
        if self.snapshot != rows:
            self.snapshot = rows
            bus.publish('folders.changed', {'silent_folders': rows})
        due = [r for r in rows if r['folder'] not in self.alerted]
        ready = {p: t for p, t in self.alerted.items() if p in self.live and (p in self.silent or p not in self.known)}
        if due and time.time() >= max(r['since'] for r in due) + 10:
            # A drive may have returned during the grace period without another reader.
            await asyncio.gather(*(asyncio.shield(self.probe(r['folder'])) for r in due))
            if all(self.silent.get(r['folder']) == folder_silence(r['folder']) and folder_silence(r['folder'])
                   and r['since'] == folder_silence(r['folder']).since for r in due):
                ready.update((r['folder'], r['since']) for r in due)
                self.notify(due)
        if ready != self.alerted:
            self.alerted = ready
            await asyncio.to_thread(set_state_meta, _ALERTED, ready)

    def notify(self, rows):
        from core.web_push_notifications import push_folder_alert

        first = rows[0]
        label = os.path.basename(first['folder']) + (f' +{len(rows)-1}' if len(rows) > 1 else '')
        prompt = first['reason'] == 'macos_prompt_possible'
        text = self.controller._t('harness.folderMacQuestion' if prompt else 'harness.folderUnreadable', folder=label)
        push_folder_alert(text, lambda: all(folder_silence(row['folder']) for row in rows))
