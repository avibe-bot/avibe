"""A Show connection owns its grant. Broker signals wake it; they never grant access."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import json
import math
from pathlib import Path
import time

from sqlalchemy import select

from config import paths
from config.v2_config import V2Config
from storage.db import get_cached_sqlite_engine
from storage.models import show_pages
from storage.remote_access_authorization_service import live_authority_rows
from vibe import remote_access as remote
from vibe.authorization import context_from_session_payload
from vibe.binding_admission import reset_intent_path


class ShowAccessEnded(Exception):
    def __init__(self, state):
        super().__init__(state)
        self.state = state


def _stamp(path: Path, *, optional=False, follow=True):
    try:
        st = path.stat() if follow else path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise
    return st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns, st.st_mtime_ns


class _StateFile:
    """Cache only a validated file read, never a grant. Writer publishes by replace."""

    def __init__(self, path):
        self.path = path
        self.stamp = None
        self.value = None

    def read(self):
        stamp = _stamp(self.path, optional=True)
        if stamp != self.stamp:
            if stamp is None:
                raise ValueError("authority file disappeared")
            value = json.loads(self.path.read_bytes())
            if not isinstance(value, dict) or value.get("schema_version") != 1 or _stamp(self.path) != stamp:
                raise ValueError("inconsistent authority file")
            self.value, self.stamp = value, stamp
        return self.value


@dataclass
class _Inputs:
    files: tuple
    binding: dict | None
    record: dict | None
    page_allowed: bool

    def key(self):
        # A successful poll may only extend outage freshness. It is not a new
        # role, claims set, or binding. Its deadline is evaluated separately.
        auth = (
            {k: v for k, v in self.record.items() if k not in {"updated_at", "last_checked_at"}}
            if self.record
            else None
        )
        return self.files, self.binding, auth


class ShowFence:
    def __init__(self, session_id: str, *, share_id=None):
        self.session_id = session_id
        self.share_id = share_id
        self.identity = self.cookie = self.host = self.config = None
        self.resolution = self.baseline = self.terminal = None
        self.decided_at = 0
        self.lock = asyncio.Lock()

    def _files(self):
        if _stamp(self.reset_path, optional=True, follow=False) is not None:
            raise ShowAccessEnded("invalid_identity")
        revision = self.revisions.read()
        number = current = None
        if revision is not None:
            number = remote._normalize_authorization_revision(revision["authorization_revision"])
            source_time = revision["source_updated_at"]
            if type(source_time) not in (int, float):
                raise ValueError("invalid revision timestamp")
            updated = float(source_time)
            if revision["instance_id"] != self.identity["instance_id"] or not math.isfinite(updated):
                raise ValueError("invalid revision source")
            if self.high_water is not None and number < self.high_water:
                raise ValueError("regressed revision")
            self.high_water = number
            age = time.time() - updated
            if age < 0:
                raise ValueError("future revision source")
            if age <= remote.AUTHORIZATION_REVISION_MAX_AGE_SECONDS:
                current = number
        # Includes a local acknowledgment not yet reflected on disk. Do not
        # accept a stale durable watermark when the resolver has seen a newer one.
        if remote._authorization_revision_sync_configured(self.config):
            observed = remote.current_authorization_revision(self.config)
            if observed != current:
                raise ValueError("inconsistent revision sources")
        hosts = self.hostnames.read() if self.custom_host else None
        if self.custom_host and (
            not hosts
            or hosts.get("instance_id") != self.identity["instance_id"]
            or self.host not in remote._normalize_active_hostnames(hosts["active_hostnames"])
        ):
            raise ShowAccessEnded("invalid_identity")
        return _stamp(self.config_path), number, current

    def _read(self, *, require_page=True):
        files = self._files() if self.identity else ()
        now = int(time.time())
        with get_cached_sqlite_engine().connect() as conn:
            # sqlite3 does not start a read transaction for SELECT implicitly.
            conn.exec_driver_sql("BEGIN")
            row = conn.execute(
                select(show_pages.c.access_mode, show_pages.c.offline_at, show_pages.c.share_id).where(
                    show_pages.c.session_id == self.session_id
                )
            ).first()
            allowed = bool(
                row
                and row.offline_at is None
                and row.access_mode in {"private", "limited", "public"}
                and (self.share_id is None or (row.access_mode == "public" and row.share_id == self.share_id))
            )
            if self.identity:
                revoked, binding, record = live_authority_rows(conn, self.identity, now)
                if revoked:
                    raise ShowAccessEnded("invalid_identity")
            else:
                binding = record = None
        if self.identity and files != self._files():
            raise ValueError("unstable authority snapshot")
        if require_page and not allowed:
            raise ShowAccessEnded("revoked")
        return _Inputs(files, binding, record, allowed)

    @classmethod
    def remote(cls, session_id, cookie, host):
        fence = cls(session_id)
        fence.cookie, fence.host = cookie, host
        fence.config_path = paths.get_config_path()
        fence.reset_path = reset_intent_path()
        fence.revisions = _StateFile(remote._authorization_revision_state_path())
        fence.hostnames = _StateFile(remote._active_hostnames_state_path())
        fence.high_water = None
        fence._resolve(require_page=False, admission=True)
        return fence

    def _resolve(self, *, require_page=True, admission=False):
        from vibe.ui_server import _remote_access_host_allowed, _remote_access_public_host

        config_stamp = _stamp(self.config_path)
        config = V2Config.load()
        if config.whole_config_recovery or any(
            section.startswith("remote_access") for section in config.recovered_sections
        ):
            raise ValueError("unreadable remote configuration")
        if not config.remote_access.vibe_cloud.enabled or not _remote_access_host_allowed(config, self.host):
            raise ShowAccessEnded("invalid_identity")
        # The resolution below checks revocation; the snapshot uses exactly
        # the same registry rows (including the legacy cookie's derived SID).
        identity = remote.parse_session_identity(config, self.cookie, allow_revoked=True)
        if not identity or (self.identity is not None and identity != self.identity):
            raise ShowAccessEnded("invalid_identity")
        self.identity, self.config = identity, config
        self.custom_host = self.host != _remote_access_public_host(config)
        before = self._read(require_page=require_page)
        if before.files[0] != config_stamp:
            raise ValueError("config changed during admission")
        decided_at = int(time.time())
        result = remote.resolve_current_authorization(config, identity)
        if not result.current:
            raise ShowAccessEnded(result.state)
        after = self._read(require_page=require_page)
        if after.record is None:
            raise ValueError("missing admitted authorization")
        if before.key() != after.key():
            # A successful refresh can write its own row. Only its exact
            # committed claims may become the baseline. The file and binding
            # decision still have to be stable across the resolve.
            if (
                before.files != after.files
                or before.binding != after.binding
                or not result.refreshed
                or after.record["authorization_state"] != "current"
                or after.record["id"] != result.payload.get("authorization_ref")
                or {**identity, **after.record["claims"], "authorization_ref": after.record["id"]} != result.payload
            ):
                if admission and (before.record is None or before.binding is None):
                    # First use may materialize legacy claims or bootstrap the
                    # binding. Verify that newly committed state, never attach
                    # it to the decision that preceded the write.
                    return self._resolve(require_page=require_page)
                raise ValueError("authority changed during resolution")
        if self.resolution and (
            self._context(result) != self._context(self.resolution) or self.baseline.binding != after.binding
        ):
            raise ShowAccessEnded("changed")
        self.resolution, self.baseline, self.decided_at = result, after, decided_at
        if time.time() >= self._deadline(after):
            raise ShowAccessEnded("unavailable")

    @staticmethod
    def _context(result):
        # Refresh timing is not a different principal or capability projection.
        return replace(context_from_session_payload(result.payload), claims_issued_at=None)

    def _deadline(self, inputs):
        return self.resolution.live_deadline(self.config, self.identity, inputs.record, now=self.decided_at)

    def _check(self):
        inputs = self._read()
        if time.time() < self.decided_at:
            raise ValueError("clock regressed")
        if self.identity and (inputs.record is None or (self.baseline.binding and not inputs.binding)):
            raise ValueError("missing live authority")
        if self.identity and self.resolution.reason in {"authorization_grace", "authorization_refresh_scheduled"}:
            checked = inputs.record["last_checked_at"] or inputs.record["created_at"]
            if checked > time.time():
                raise ValueError("future claims check")
        if self.identity and (self.baseline.key() != inputs.key() or time.time() >= self._deadline(inputs)):
            self._resolve()

    async def check(self):
        """Call after selecting/formatting ONE frame, immediately before handoff."""
        async with self.lock:
            if self.terminal is None:
                try:
                    await asyncio.to_thread(self._check)
                except asyncio.CancelledError:
                    self.terminal = "unavailable"
                    raise
                except ShowAccessEnded as exc:
                    self.terminal = exc.state
                except Exception:
                    self.terminal = "unavailable"
            if self.terminal is not None:
                raise ShowAccessEnded(self.terminal)
