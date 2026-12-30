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
from core.show_pages import topic_page_shut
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

    def freshness_only_refresh(self, other):
        if self.files != other.files or self.binding != other.binding:
            return False

        def unchanged_authority(record):
            if not record or record["authorization_state"] != "current" or not record["id"]:
                return None
            return {
                **{k: v for k, v in record.items() if k not in {"updated_at", "last_checked_at"}},
                "claims": {k: v for k, v in record["claims"].items() if k != "claims_issued_at"},
            }

        before = unchanged_authority(self.record)
        return before is not None and before == unchanged_authority(other.record)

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
        self.grant_until = self.retry_at = None
        self.decided_at = 0
        self.lock = asyncio.Lock()

    def _files(self):
        if _stamp(self.reset_path, optional=True, follow=False) is not None:
            raise ShowAccessEnded("invalid_identity")
        revision = self.revisions.read()
        if revision is not None:
            number = remote._normalize_authorization_revision(revision["authorization_revision"])
            source_time = revision["source_updated_at"]
            if type(source_time) not in (int, float):
                raise ValueError("invalid revision timestamp")
            updated = float(source_time)
            if (
                not isinstance(revision["instance_id"], str)
                or not revision["instance_id"]
                or not math.isfinite(updated)
                or updated <= 0
                or updated > time.time()
            ):
                raise ValueError("invalid revision source")
            if revision["instance_id"] == self.identity["instance_id"]:
                if self.high_water is not None and number < self.high_water:
                    raise ValueError("regressed revision")
                self.high_water = number
        # A previous instance's file isn't this pairing's authority. The
        # resolver also retains legitimate local acknowledgments if persistence
        # fails. Use its effective value AND its own producer timestamp.
        snapshot = remote._load_authorization_revision_snapshot(self.config)
        number = snapshot[0] if snapshot else None
        now = time.time()
        if snapshot and (not math.isfinite(snapshot[1]) or snapshot[1] > now):
            raise ValueError("invalid effective revision time")
        current = remote._fresh_authorization_revision(snapshot, now=now)
        hosts = self.hostnames.read() if self.custom_host else None
        if self.custom_host and (
            not hosts
            or hosts.get("instance_id") != self.identity["instance_id"]
            or self.host not in remote._normalize_active_hostnames(hosts["active_hostnames"])
        ):
            raise ShowAccessEnded("invalid_identity")
        return _stamp(self.config_path), number, current

    def _resource_allowed(self, conn):
        row = conn.execute(
            select(show_pages.c.access_mode, show_pages.c.offline_at, show_pages.c.share_id).where(
                show_pages.c.session_id == self.session_id
            )
        ).first()
        return bool(
            row and row.offline_at is None and not topic_page_shut(conn, self.session_id) and row.access_mode in {"private", "limited", "public"}
            and (self.share_id is None or (row.access_mode == "public" and row.share_id == self.share_id))
        )

    def _read(self, *, require_page=True):
        files = self._files() if self.identity else ()
        now = int(time.time())
        with get_cached_sqlite_engine().connect() as conn:
            # sqlite3 does not start a read transaction for SELECT implicitly.
            conn.exec_driver_sql("BEGIN")
            allowed = self._resource_allowed(conn)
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
        # A refresh or first-use bootstrap can publish new durable evidence.
        # Never adopt a provisional decision across that change. Both cases
        # share exactly one confirmation, including during a live recheck.
        for confirming in (False, True):
            if self._resolve_once(require_page=require_page, admission=admission and not confirming):
                return
        raise ValueError("authority changed during confirmation")

    def _resolve_once(self, *, require_page, admission) -> bool:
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
        baseline = before
        if before.key() != after.key():
            # A successful refresh can write its own row. Only its exact
            # committed claims may become the baseline. The file and binding
            # decision still have to be stable across the resolve.
            if admission and before.freshness_only_refresh(after):
                # Keep BEFORE. The accept/first frame must observe the newly
                # committed claims and resolve them before its handoff.
                pass
            elif (
                before.binding == after.binding
                and result.refreshed
                and after.record["authorization_state"] == "current"
                and after.record["id"] == result.payload.get("authorization_ref")
                and {
                    **{
                        key: value
                        for key, value in identity.items()
                        if key not in remote._SESSION_AUTHORIZATION_CLAIM_KEYS
                        and key not in {"vibe_instance_kind", "claims_issued_at"}
                    },
                    **(
                        {"email": after.record["email"].strip()}
                        if isinstance(after.record.get("email"), str) and after.record["email"].strip()
                        else {}
                    ),
                    **after.record["claims"],
                    "authorization_ref": after.record["id"],
                } == result.payload
            ):
                if before.files == after.files:
                    baseline = after
                elif (
                    before.files[0] == after.files[0]
                    and after.files[2] is not None
                    and after.files[2] == remote._authorization_revision_from_claims(result.payload)
                ):
                    # Refresh renewed the watermark. Re-read the cookie, host,
                    # binding and record under that watermark before any grant.
                    return False
                else:
                    raise ValueError("authority changed during refresh")
            elif admission and (before.record is None or before.binding is None):
                return False
            else:
                raise ValueError("authority changed during resolution")
        if self.resolution and (
            self._context(result) != self._context(self.resolution) or self.baseline.binding != after.binding
        ):
            raise ShowAccessEnded("changed")
        self.resolution, self.baseline, self.decided_at = result, baseline, decided_at
        self.grant_until = self._deadline(baseline)
        self.retry_at = result.live_retry_deadline(decided_at=time.time())
        if time.time() >= self.grant_until:
            raise ShowAccessEnded("unavailable")
        return True

    @staticmethod
    def _context(result):
        # A new instance-wide revision requires a recheck, not a reconnect for an unchanged grant.
        return replace(context_from_session_payload(result.payload), claims_issued_at=None, authorization_revision=None)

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
        if self.identity and (
            self.baseline.key() != inputs.key()
            or time.time() >= min(self.grant_until, self._deadline(inputs))
            or (self.retry_at is not None and time.time() >= self.retry_at)
        ):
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


class InstanceStreamFence(ShowFence):
    """Private instance stream, not a Show Page. Its caller owns event/command policy."""

    @classmethod
    def admit(cls, cookie, host):
        return cls.remote(None, cookie, host)

    def _resource_allowed(self, conn):
        # No anonymous/public variant of this fence.
        return self.identity is not None
