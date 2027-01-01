from __future__ import annotations

import errno
import json
import os
import sqlite3
import logging
import re
import sys
import threading
import time
import uuid
import warnings
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
from contextlib import closing
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

if TYPE_CHECKING:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

from config import paths
from storage.backups import (
    _fsync_directory,
    _fsync_file,
    BackupCopySpaceUnavailableError,
    DirectBackupEdge,
    begin_sqlite_backup_migration,
    complete_sqlite_backup_migration,
    create_sqlite_migration_backup,
    prune_state_backups,
)
from storage.compatibility import (
    BRIDGE_REVISION, VERIFIED_PREDECESSOR_EPOCH, CompatibilityEpochError, epoch3_parent_proven,
    read_compatibility_epoch, require_supported_compatibility_epoch,
)
from storage.dev_state_guard import (
    ALLOW_DEV_STATE_MIGRATION_ENV,
    UnsafeDefaultStateMigrationError,
)
from storage.registry_binding import IncompatibleDatabaseRevisionError
from storage.db import RegistryBinding, _is_sqlite_busy, create_sqlite_engine, resolve_sqlite_path, sqlite_url
from storage.installed_head import HEAD_EPOCH, installed_head
from storage.interrupted_first_start import InterruptedFirstStartError, interrupted_first_start
from storage.lock import MigrationFileLock, migration_lock_path_for


_SOURCE_ROOT = Path(__file__).resolve().parents[1]


@lru_cache(maxsize=1)
def _alembic():
    from alembic import command, util as alembic_util
    from alembic.config import Config
    from alembic.runtime.environment import EnvironmentContext
    from alembic.script import ScriptDirectory
    from alembic.script.revision import RevisionError
    from alembic.util import CommandError
    from storage.migration_policy import classify_migration, declared_migration_epoch

    return SimpleNamespace(
        command=command, alembic_util=alembic_util, Config=Config, EnvironmentContext=EnvironmentContext,
        ScriptDirectory=ScriptDirectory, RevisionError=RevisionError, CommandError=CommandError,
        classify_migration=classify_migration, declared_migration_epoch=declared_migration_epoch,
        upgrade=command.upgrade, stamp=command.stamp, messaging_opts=getattr(Config(), 'messaging_opts', None),
    )


def __getattr__(name: str):
    # Preserve the public imports and command monkeypatch surface. In particular
    # asking for command must capture its original callables *before* patching.
    if name in ('command', 'alembic_util', 'Config', 'EnvironmentContext', 'ScriptDirectory',
                'RevisionError', 'CommandError', 'classify_migration', 'declared_migration_epoch'):
        return getattr(_alembic(), name)
    raise AttributeError(name)


logger = logging.getLogger(__name__)

# Alembic's EnvironmentContext installs module-level proxies while an upgrade
# runs. Concurrent store initialization can otherwise tear down another
# thread's proxy and surface errors such as KeyError("config"). This owns that
# hazard and nothing else: the proxies are per interpreter, not per database, so
# it must stay global, and it says nothing about other processes.
_MIGRATION_LOCK = threading.RLock()

INITIAL_REVISION = "20260501_0001"
# Stamp FLOOR for head-shaped unversioned databases, deliberately NOT head: after
# `_stamp_existing_initial_schema` stamps it, `_run_migrations_locked` upgrades to head,
# so every revision after this one replays on a schema that already looks like head.
# Each such migration must therefore stay idempotent/replay-safe against head shape
# (e.g. `drop index if exists` before `create index`) rather than assume a virgin table.
LATEST_SCHEMA_REVISION = "20260622_0023"
REMOVE_LEGACY_DEFAULT_AGENT_REVISION = "20260530_0008"
INITIAL_TABLES = {
    "state_meta",
    "agents",
    "scopes",
    "scope_settings",
    "auth_codes",
    "agent_sessions",
    "runtime_records",
}


class DatabaseDiskFullError(RuntimeError):
    """An epoch-3 conversion hit real disk exhaustion, not reserve admission."""

    def __init__(self, *, rollback_confirmed: bool):
        self.rollback_confirmed = rollback_confirmed
        super().__init__(f"SQLite conversion failed: disk full; rollback confirmed={rollback_confirmed}")


def _is_disk_full_error(exc: Exception) -> bool:
    error = getattr(exc, "orig", exc)
    if isinstance(error, OSError):
        return error.errno == errno.ENOSPC
    if not isinstance(error, sqlite3.Error):
        return False
    code = getattr(error, "sqlite_errorcode", None)
    return (code & 0xff) == 13 if code is not None else str(error) == "database or disk is full"


def _epoch3_transaction_state(path: Path) -> tuple:
    """Bounded rollback witness: schema, stamp and the only mutable marker rows.

    0089 never updates historical rows. Comparing this witness after connection
    teardown proves its schema and metadata transaction did not partially commit;
    full history equality is separately exercised on the real-disk fixture.
    """
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        schema = tuple(conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"))
        revisions = tuple(conn.execute("SELECT version_num FROM alembic_version ORDER BY version_num"))
        markers = tuple(conn.execute(
            "SELECT key,value_json,updated_at FROM state_meta WHERE key IN "
            "('compatibility_epoch','vault_audit_snapshot_high_water','storage.epoch3_backup_skipped') ORDER BY key"
        ))
        return schema, revisions, markers


def _epoch3_omission_recorded(value: str | None) -> bool:
    if value is None:
        return False
    try:
        receipt = json.loads(value)
        valid = (
            isinstance(receipt, dict)
            and type(receipt.get("database_bytes")) is int and receipt["database_bytes"] > 0
            and isinstance(receipt.get("converted_at"), str)
            and datetime.fromisoformat(receipt["converted_at"].replace("Z", "+00:00")).tzinfo is not None
        )
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise CompatibilityEpochError("invalid epoch-3 backup omission receipt")
    return True


@dataclass(frozen=True)
class MigrationPreflight:
    """One decision shared by migration, bootstrap, explicit stores and readiness."""

    effective_revision: str = 'head'
    stored_revisions: frozenset[str] = frozenset()
    compatible_open: bool = False
    compatibility_epoch: int | None = None
    backup_revisions: tuple[set[str], set[str]] | None = None
    skip_snapshot: bool = False
    recovered_hot_journal: bool = False
    clone_first_backup: bool = False
    backup_omitted: bool = False
    imports_complete: bool = False
    fresh_registry: bool = False
    move_after_parent: bool = False
    committed_cut_hop: tuple[str, str] | None = None
    direct_backup_edge: DirectBackupEdge | None = None
    background_ready: bool = False
    schema_check: str = "alembic"


PRE_CUT_HEAD_TABLES = INITIAL_TABLES | {
    "command_failure_incidents",
    "live_activity_trackings",
    "run_definitions",
    "agent_runs",
    "show_pages",
    "show_page_access_entries",
    "messages",
    "message_deliveries",
    "message_search_dirty",
    "message_search_documents",
    "message_search_state",
    "session_turns",
    "session_turn_replies",
    "session_delegations",
    "agent_events",
    "session_who_lines",
    "configured_assistants",
    "session_digests",
    "session_cache_state",
    "skill_usage_daily",
    "skill_catalogs",
    "system_schedule_operations",
    "system_schedule_attempts",
    "message_answer_operations",
    "device_channel_codes",
    "device_channel_digests",
    "device_channel_links",
    "device_channel_observations",
    "device_health_links",
    "device_activity_events",
    "device_function_settings",
    "device_session_extensions",
    "device_schedule_links",
    "device_health_owner_checks",
    "remote_account_refs",
    "remote_account_revocations",
    "remote_account_pairings",
    "remote_signout_receipts",
    "remote_signout_items",
    "remote_signout_receipt_roles",
    "instance_address_clearings",
    "instance_address_clearing_receipts",
    "remote_device_sessions",
    "remote_device_push_links",
    "remote_device_deadlines",
    "show_session_events",
    "media_objects",
    "media_object_references",
    "web_push_subscriptions",
    "project_access_policies",
    "project_access_bindings",
    "remote_access_authorizations",
    "vault_secrets",
    "vault_requests",
    "vault_grants",
    "vault_audit",
    "vault_audit_access_snapshots",
    "vault_auth_factors",
    "vault_operation_challenges",
    "resource_access_policies",
    "resource_access_groups",
}
SEALED_SCHEDULE_TABLES = {
    "device_sealed_system_schedule_operations", "device_sealed_system_schedule_attempts",
}
RESTORE_POINT_TABLES = {
    "restore_points", "context_versions", "restore_point_budget", "context_roots", "context_message_epochs", "context_display_heads",
}
HEAD_TABLES = (
    (PRE_CUT_HEAD_TABLES - {"system_schedule_operations", "system_schedule_attempts"})
    | SEALED_SCHEDULE_TABLES
    | RESTORE_POINT_TABLES
    | {
        "vault_temporary_lifetimes",
        "payload_blobs",
        "session_prompt_overrides",
        "remote_device_proofs",
        "device_channel_link_kinds",
        "device_surface_links", "device_surface_credentials", "device_surface_invitations", "device_surface_requests",
        "browser_handover_requests",
        "vault_standard_upgrade_staged",
        "browser_account_links",
        "browser_handover_grants",
        "browser_handover_successors",
        "agent_messages", "agent_message_bodies", "session_message_when",
        "mail_numbers", "mail_names", "mail_friends", "mail_friend_work", "mail_letters", "mail_pins", "mail_addresses", "mail_retired_keys", "mail_peer_refs",
        "mail_outbox", "mail_held", "mail_open_limits", "mail_decisions", "mail_changes", "mail_known", "mail_sending",
        "topics",
        "topic_messages",
        "session_status",
        "session_digest_runs",
        "session_envelopes",
        "message_revision_heads", "message_revisions", "message_revision_splits",
        "message_search_words", "message_search_words_state",
        "definition_revisions",
        "message_todos", "message_keeps",
        "session_matters", "session_waits", "matter_news",
        "task_clock",
        "remote_known_devices", "remote_new_device_mails",
    }
)
PRE_SHOW_SESSION_EVENTS_HEAD_TABLES = INITIAL_TABLES | {
    "run_definitions",
    "agent_runs",
    "show_pages",
    "messages",
}
PRE_SHOW_SESSION_EVENTS_REQUIRED_COLUMNS = {
    "agents": {"enabled"},
    "scope_settings": {"agent_name"},
    "agent_sessions": {"agent_id", "agent_name", "visibility", "pinned"},
    "messages": {"type", "source"},
    "run_definitions": {
        "deleted_at",
        "definition_type",
        "agent_name",
        "session_policy",
        "message",
        "message_payload_json",
        "last_run_id",
        "retired_at",
    },
    "agent_runs": {
        "definition_id",
        "source_kind",
        "source_actor",
        "parent_run_id",
        "agent_name",
        "agent_id",
        "agent_backend",
        "model",
        "reasoning_effort",
        "session_policy",
        "message",
        "message_payload_json",
        "result_text",
        "result_payload_json",
        "message_ids_json",
        "callback_session_id",
        "callback_status",
        "callback_error",
        "callback_run_id",
        "callback_completed_at",
        "callback_terminal_turn_id",
        "cancel_requested",
        "cancel_requested_at",
    },
}
HEAD_REQUIRED_COLUMNS = PRE_SHOW_SESSION_EVENTS_REQUIRED_COLUMNS | {
    "run_definitions": PRE_SHOW_SESSION_EVENTS_REQUIRED_COLUMNS["run_definitions"]
    | {"retirement_reason"},
    "agent_sessions": PRE_SHOW_SESSION_EVENTS_REQUIRED_COLUMNS["agent_sessions"]
    | {
        "composer_draft_text",
        "composer_draft_updated_at",
    },
    "message_deliveries": {
        "message_id",
        "priority",
        "state",
        "dispatch_text",
        "delivery_history_json",
        "version",
    },
    "messages": PRE_SHOW_SESSION_EVENTS_REQUIRED_COLUMNS["messages"] | {"context_seq"},
    "agent_events": {"context_seq"},
    "session_turns": {
        "initial_delivery_id",
        "state",
        "native_turn_id",
        "control_state",
        "terminal_outcome",
        "settled_by",
        "version",
    },
}
HEAD_ONLY_REQUIRED_COLUMNS = {
    "session_cache_state": {"session_id", "provider", "model", "record_json"},
    "session_delegations": {
        "sender_session_id", "recipient_session_id", "message_id", "run_id", "state", "notice_run_id", "updated_at",
    },
    "vault_secrets": {"fields"},
    "show_pages": {"access_mode", "access_revision", "share_id", "offline_at"},
    "show_page_access_entries": {
        "page_id",
        "kind",
        "value",
        "organization_id",
        "created_at",
    },
    "web_push_subscriptions": {"device_id", "provider_invalidated_at"},
    "remote_access_authorizations": {
        "instance_id",
        "subject",
        "email",
        "scope_kind",
        "scope_ref",
        "authorization_state",
        "claims_json",
        "expires_at",
        "created_at",
        "last_checked_at",
        "updated_at",
    },
    "vault_requests": {"callback_status"},
    "vault_grants": {"agent_ready", "agent_ready_at"},
    "vault_auth_factors": {"credential_id", "public_key", "alg", "sign_count"},
    "vault_operation_challenges": {"challenge_hash", "rp_id", "origin", "expires_at", "consumed_at"},
    "resource_access_policies": {
        "organization_id",
        "owner_user_id",
        "owner_email",
        "access_level",
        "policy_revision",
        "last_applied_control_plane_revision",
        "created_by_user_id",
        "updated_by_user_id",
    },
    "resource_access_groups": {"organization_id", "group_id"},
}
UNRELEASED_OLD_INITIAL_TABLES = [
    "session_messages",
    "chat_sessions",
    "channel_settings",
    "guild_settings",
    "guild_policies",
    "user_settings",
    "bind_codes",
    "agent_session_bindings",
    "active_threads",
    "active_polls",
    "processed_messages",
    "discovered_chats",
    "scopes",
    "schema_meta",
    "alembic_version",
]
# The members above that no release could have produced, which is what makes the presence
# of one evidence of an unreleased build. `scopes` is in INITIAL_TABLES and every stamped
# database has `alembic_version` -- the check below requires it a few lines earlier -- so
# testing the full list proved nothing: any database short of INITIAL_TABLES matched, and
# a released one then had its `scopes` and its stamp dropped out from under it. Derived
# rather than written out, so a table added to INITIAL_TABLES leaves this correct.
UNRELEASED_ONLY_INITIAL_TABLES = [
    table
    for table in UNRELEASED_OLD_INITIAL_TABLES
    if table not in INITIAL_TABLES and table != "alembic_version"
]


def alembic_dir() -> Path:
    return Path(__file__).resolve().parent / "alembic"


def set_literal_main_option(cfg: Config, name: str, value: str) -> None:
    """Store `value` in Alembic's config so it reads back unchanged.

    Alembic keeps main options in a ConfigParser with `%` interpolation, so a raw
    `%` is rejected on write, or, shaped like `%(here)s`, silently replaced on
    read with a different path. Paths reach here verbatim: a directory can contain a
    literal `%`, and SQLAlchemy 2.1 percent-encodes every non-ASCII character when
    rendering a URL, so a state directory under a Chinese user name became
    `%E9%...` and migrations failed before they started. Escaping is the
    documented way to pass a literal through; interpolation undoes it on read.
    """
    cfg.set_main_option(name, value.replace("%", "%%"))


def alembic_config(db_path: Path | None = None, *, binding: RegistryBinding | None = None) -> Config:
    cfg = sys.modules[__name__].Config()
    set_literal_main_option(cfg, "script_location", str(alembic_dir()))
    original = db_path or paths.get_sqlite_state_path()
    from core import device_channel_release

    if device_channel_release.SHIPS_V1:
        from sqlalchemy.engine import URL
        binding = binding or RegistryBinding(original)
        if original.expanduser().absolute() not in (binding.original, binding.path):
            raise IncompatibleDatabaseRevisionError('Migration configuration selects another registry')
        binding.check()
        url = URL.create('sqlite', database=str(binding.path)).render_as_string(hide_password=False)
        cfg.attributes['device_registry_open'] = (url, binding)
    else:
        url = sqlite_url(original)
    set_literal_main_option(cfg, 'sqlalchemy.url', url)
    return cfg


def _versions_fingerprint(versions_dir: Path) -> tuple[tuple[str, int, int, int, int, int], ...]:
    entries: list[tuple[str, int, int, int, int, int]] = []
    with os.scandir(versions_dir) as it:
        for entry in it:
            if entry.name.endswith(".py") and entry.is_file():
                st = entry.stat()
                entries.append(
                    (entry.name, st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_dev, st.st_ino)
                )
    entries.sort()
    return tuple(entries)


@lru_cache(maxsize=8)
def _installed_script_directory(
    location: str,
    versions_fingerprint: tuple[tuple[str, int, int, int, int, int], ...],
) -> ScriptDirectory:
    # An installed binary's graph is immutable. Keying on each version file's
    # stat metadata keeps isolated source/test graphs honest on additions,
    # deletions, replacements, and in-place edits.
    cfg = sys.modules[__name__].Config()
    set_literal_main_option(cfg, "script_location", location)
    script = sys.modules[__name__].ScriptDirectory.from_config(cfg)
    # Eagerly materialize Alembic's lazy revision map before publishing the
    # cached instance so concurrent readers never race on its initialization.
    script.get_heads()
    return script


def _script_directory(cfg: Config) -> ScriptDirectory:
    location = cfg.get_main_option("script_location")
    if (
        location
        and not cfg.get_main_option("version_locations")
        and not cfg.get_main_option("recursive_version_locations")
        and not cfg.get_main_option("sourceless")
        and not cfg.get_main_option("file_template")
        and not cfg.get_main_option("truncate_slug_length")
        and not cfg.get_main_option("prepend_sys_path")
        and cfg.get_main_option("output_encoding", "utf-8") == "utf-8"
        and not cfg.get_main_option("timezone")
        and not cfg.get_section("post_write_hooks")
        and getattr(cfg, "messaging_opts", _alembic().messaging_opts) == _alembic().messaging_opts
        and not getattr(cfg, "toml_file_name", None)
    ):
        versions_dir = Path(location) / "versions"
        if versions_dir.is_dir():
            return _installed_script_directory(location, _versions_fingerprint(versions_dir))
    return sys.modules[__name__].ScriptDirectory.from_config(cfg)


_DEFAULT_CONFIG = alembic_config
_DEFAULT_DIRECTORY = _script_directory
_DEFAULT_LOCATION = alembic_dir


def _startup_head() -> str | None:
    from core import device_channel_release

    # Never substitute for a custom graph, configuration, or patched command.
    # Once Alembic is loaded, keep using its existing cached graph.
    if (not device_channel_release.SHIPS_V1 or 'alembic' in sys.modules or 'command' in globals()
            or alembic_config is not _DEFAULT_CONFIG or _script_directory is not _DEFAULT_DIRECTORY
            or alembic_dir is not _DEFAULT_LOCATION):
        return None
    versions = alembic_dir() / 'versions'
    try:
        return installed_head(versions, _versions_fingerprint(versions))
    except (OSError, SyntaxError, ValueError, RecursionError):
        return None


def _matches_startup_head(db: sqlite3.Connection, path: Path) -> bool:
    """Recognize only the physical post-cut stamp; not an application schema check."""
    head = _startup_head()
    if not head:
        return False
    RegistryBinding(path).check()  # Same path validation as the default alembic_config.
    return _has_exact_stamp(db, head) and read_compatibility_epoch(db) == HEAD_EPOCH


def _has_exact_stamp(db: sqlite3.Connection, head: str) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='alembic_version'").fetchone()
                and [row[0] for row in db.execute('SELECT version_num FROM alembic_version LIMIT 2')] == [head])


def _original_alembic_command(fn, name: str) -> bool:
    # A direct patch may predate our lazy snapshot, even with functools.wraps.
    return (fn is getattr(_alembic(), name) and getattr(fn, '__module__', None) == 'alembic.command'
            and getattr(fn, '__qualname__', None) == name and not hasattr(fn, '__wrapped__'))


def _run_alembic_upgrade(cfg: Config, revision: str) -> None:
    """Run Alembic upgrade reusing ``_script_directory(cfg)`` when unpatched.

    Matches ``alembic.command.upgrade(cfg, revision)`` line-for-line without
    re-loading every revision module from disk on each upgrade call. Delegates
    to ``command.upgrade`` whenever a test or caller monkeypatches
    ``command.upgrade`` (or ``storage.migrations.command``).
    """
    command = sys.modules[__name__].command
    if not _original_alembic_command(command.upgrade, 'upgrade'):
        command.upgrade(cfg, revision)
        return

    script = _script_directory(cfg)
    if ":" in revision:
        raise _alembic().CommandError("Range revision not allowed")

    def upgrade(rev, _context):
        return script._upgrade_revs(revision, rev)

    with _alembic().EnvironmentContext(
        cfg,
        script,
        fn=upgrade,
        as_sql=False,
        starting_rev=None,
        destination_rev=revision,
        tag=None,
    ), warnings.catch_warnings():
        # Released rebuilds put these seven back themselves. Whoever runs the first command of a new home would
        # otherwise read a technical line for each of them in his terminal. Any other index still warns.
        warnings.filterwarnings("ignore", message="Skipped unsupported reflection of expression-based index ix_("
                                "agent_runs_(owed_notice|definition_settled)|messages_(inbox_(user_send|agent_reply|"
                                "activity)|mark_read|session_transcript_id))$")
        script.run_env()


def _run_alembic_stamp(cfg: Config, revision: str) -> None:
    """Run Alembic stamp reusing ``_script_directory(cfg)`` when unpatched.

    Matches ``alembic.command.stamp(cfg, revision)`` line-for-line without
    re-loading every revision module from disk. Delegates to ``command.stamp``
    whenever a test or caller monkeypatches ``command.stamp``.
    """
    command = sys.modules[__name__].command
    if not _original_alembic_command(command.stamp, 'stamp'):
        command.stamp(cfg, revision)
        return

    script = _script_directory(cfg)
    alembic_util = _alembic().alembic_util
    destination_revs = alembic_util.to_tuple(alembic_util.to_list(revision))

    def do_stamp(rev, _context):
        return script._stamp_revs(destination_revs, rev)

    with _alembic().EnvironmentContext(
        cfg,
        script,
        fn=do_stamp,
        as_sql=False,
        starting_rev=None,
        destination_rev=destination_revs,
        tag=None,
        purge=False,
    ):
        script.run_env()


_SCRIPT_BRIDGE_ANCESTRY_LOCK = threading.Lock()
_SCRIPT_BRIDGE_ANCESTRY: WeakKeyDictionary[ScriptDirectory, dict[frozenset[str], tuple]] = WeakKeyDictionary()


def _bridge_ancestry(script: ScriptDirectory, revisions: set[str]) -> tuple:
    key = frozenset(revisions)
    with _SCRIPT_BRIDGE_ANCESTRY_LOCK:
        per_script = _SCRIPT_BRIDGE_ANCESTRY.get(script)
        if per_script is not None and key in per_script:
            return per_script[key]
    items = tuple(script.iterate_revisions(tuple(revisions), BRIDGE_REVISION, inclusive=True))
    with _SCRIPT_BRIDGE_ANCESTRY_LOCK:
        per_script = _SCRIPT_BRIDGE_ANCESTRY.setdefault(script, {})
        per_script[key] = items
    return items


@lru_cache(maxsize=512)
def _cached_file_migration_epoch(
    path: str, mtime_ns: int, ctime_ns: int, size: int, dev: int, ino: int
) -> int | None:
    return sys.modules[__name__].declared_migration_epoch(Path(path).read_text(encoding="utf-8"), strict=True)


def declared_compatibility_epoch(
    script: ScriptDirectory,
    revisions: set[str],
    *,
    _file_epoch_cache: dict[str, int] | None = None,
) -> int:
    """Epoch at an exact bridge-or-later revision set, using the Alembic graph."""
    epochs = []
    for item in _bridge_ancestry(script, revisions):
        if _file_epoch_cache is not None and item.revision in _file_epoch_cache:
            epochs.append(_file_epoch_cache[item.revision])
            continue
        path = Path(item.path)
        st = path.stat()
        try:
            epoch = _cached_file_migration_epoch(
                str(path), st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_dev, st.st_ino
            )
        except (ValueError, SyntaxError) as exc:
            raise CompatibilityEpochError(f"invalid compatibility_epoch declaration in {item.revision}: {exc}") from exc
        # Module-level annotations/defaults and opaque breaking helpers can
        # mutate module attributes. The literal source is the contract that
        # commit validation must enforce, regardless of those Python effects.
        resolved = epoch or 1
        if _file_epoch_cache is not None:
            _file_epoch_cache[item.revision] = resolved
        epochs.append(resolved)
    return max(epochs)


_DEFAULT_DECLARED_COMPATIBILITY_EPOCH = declared_compatibility_epoch


def is_proven_additive_successor(
    current_revisions: set[str], target_revisions: set[str], epoch: int | None,
    *, script: ScriptDirectory | None = None,
) -> bool:
    """Exact same-epoch forward path, shared by no-copy admission and old-copy expiry."""
    if epoch is None or not current_revisions or current_revisions == target_revisions:
        return False
    try:
        script = script or _script_directory(alembic_config())
        known = {item.revision for item in script.walk_revisions(base=BRIDGE_REVISION)}
        if not current_revisions.issubset(known) or not target_revisions or not target_revisions.issubset(known):
            return False
        pending = tuple(script.iterate_revisions(tuple(target_revisions), tuple(current_revisions)))
        return (
            bool(pending)
            and declared_compatibility_epoch(script, current_revisions) == epoch
            and declared_compatibility_epoch(script, target_revisions) == epoch
            and all(sys.modules[__name__].classify_migration(item.path).permitted == "additive" for item in pending)
        )
    except (_alembic().CommandError, _alembic().RevisionError, CompatibilityEpochError, OSError):
        return False


def run_migrations(
    db_path: Path | None = None,
    *,
    revision: str = "head",
    prune_backups_after_upgrade: bool = True,
    move_empty: bool = False,
) -> MigrationPreflight:
    """Bring one SQLite state database to `revision`, or open a compatible future schema.

    Exclusion belongs here rather than at the call sites, because "at most one
    migrator per database" is a property of the database, and a call site can
    only promise it for itself. It was previously promised by `ensure_sqlite_state`
    alone, which left every other entry point -- the discovery helpers, a store
    constructed with an explicit `db_path`, the background-table bootstrap --
    running `command.upgrade` against a file another process could be upgrading
    at the same moment. The controller and the Web UI are separate processes on
    one state directory, so that pairing is the ordinary case, not a corner.

    Both locks are load-bearing and neither substitutes for the other: the file
    lock is machine-wide and per database, and `_MIGRATION_LOCK` is per
    interpreter and global, guarding Alembic's module-level proxies.

    The file lock is taken first, and always first, which is what makes the pair
    deadlock-free. Taking the global one first would also let a thread hold every
    database's migrations in this process while it waits on a foreign process --
    a remote stall propagating into unrelated local work.

    The wait is deliberately unbounded. A file lock is released by the OS when
    its holder dies, so the only way to wait forever is for a live process to
    still be migrating -- and a migration's duration is bounded by the data, not
    by anything we could name here. Any deadline would be a guess that turns a
    slow, correct upgrade into a failed startup for every other entry point.
    Waiting is logged with the holder's pid so the wait stays diagnosable.
    """

    from core import device_channel_release

    original = db_path or paths.get_sqlite_state_path()
    bootstrap = revision == 'head' and not move_empty
    candidate = bootstrap and _startup_head() is not None
    cfg = None
    if bootstrap and device_channel_release.SHIPS_V1:
        # Select the path once. Do not make a second identity check until we hold
        # the lock: another builder might publish between those two observations.
        binding = RegistryBinding(original)
    else:
        cfg = alembic_config(original) if device_channel_release.SHIPS_V1 else None
        if cfg is not None and move_empty:
            # Only the service owner opts into the breaking empty move.
            cfg.attributes['move_empty'] = True
        binding = _migration_binding(original, cfg)
    target_db = binding.path if binding is not None else resolve_sqlite_path(original)
    guard_source_checkout_default_state_migration(target_db)
    # The optional empty move must yield to ordinary database work. Ordinary
    # repair retains the unbounded lock it owns for migration and validation.
    with MigrationFileLock(migration_lock_path_for(target_db), timeout_seconds=0 if move_empty else None):
        with _MIGRATION_LOCK:
            if bootstrap:
                if binding is not None:
                    if binding.identity is None:
                        binding = RegistryBinding(original)
                        if binding.path != target_db:
                            raise IncompatibleDatabaseRevisionError('Registry path changed since selection')
                    else:
                        binding.check()
                absent = binding is None or binding.identity is None
                if absent and not any(os.path.lexists(f'{target_db}{s}') for s in _DB_FILES):
                    made = _build_first_database(target_db, binding)
                    if target_db == paths.get_sqlite_state_path().resolve():
                        from vibe.system_secrets import note_new_home

                        note_new_home()
                    return made
                if binding is not None and not candidate:
                    cfg = alembic_config(original, binding=binding)
            if candidate:
                decision = _current_head_preflight(binding)
                if decision is not None:
                    require_upgrade_space(target_db, decision)
                    return decision
                cfg = alembic_config(original, binding=binding)
            try:
                return _run_migrations_locked(
                    target_db,
                    revision=revision,
                    prune_backups_after_upgrade=prune_backups_after_upgrade,
                    **({'cfg': cfg} if cfg is not None else {}),
                )
            except Exception as exc:
                if bootstrap and binding is not None and interrupted_first_start(binding, exc, cfg):
                    raise InterruptedFirstStartError(target_db, exc) from exc
                raise


_DB_FILES = ('', '-wal', '-shm', '-journal')


def _discard_build_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning('Could not remove SQLite build file %s: %s', path.name, exc)


def _publish_database(source: Path, target: Path) -> None:
    from storage.mobile_store_file import UnsupportedPublication, rename_exclusive

    try:
        rename_exclusive(source, target)
    except UnsupportedPublication:
        try:
            os.link(source, target)  # The private name is unlinked in finally.
        except OSError as exc:
            if exc.errno not in (errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EPERM):
                raise
            # Some filesystems have neither primitive. Only cooperating creators
            # are excluded between this final check and ordinary POSIX rename.
            try:
                target.lstat()
            except FileNotFoundError:
                os.rename(source, target)
            else:
                raise FileExistsError(target) from exc


def _build_first_database(target: Path, binding: RegistryBinding | None) -> MigrationPreflight:
    """Under the real migration lock, publish pre-bridge DDL and stamps together."""
    prefix = f'.{target.name}.building-'
    try:
        for entry in target.parent.iterdir():
            if entry.name.startswith(prefix) and re.fullmatch(r'[0-9a-f]{32}(?:-wal|-shm|-journal)?', entry.name[len(prefix):]):
                _discard_build_file(entry)
    except OSError as exc:
        logger.warning('Could not list SQLite build files: %s', exc)
    stage = target.with_name(prefix + uuid.uuid4().hex)
    try:
        cfg = alembic_config(stage)
        result = _run_migrations_locked(stage, revision='head', prune_backups_after_upgrade=False, cfg=cfg)
        staged = _migration_binding(stage, cfg)
        with closing(_open_existing_for_write(stage, staged)) as db:
            busy, frames, copied = db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            if busy or frames != copied:
                raise sqlite3.OperationalError('The new database is still in use')
        deadline = time.monotonic() + 3
        while True:
            try:
                if staged is not None:
                    staged.check()
                _fsync_file(stage)
                if binding is not None:
                    binding.check()
                if any(os.path.lexists(f'{p}{s}') for p in (stage, target) for s in _DB_FILES[1:]):
                    raise IncompatibleDatabaseRevisionError('SQLite recovery files present before publication')
                _publish_database(stage, target)
                break
            except PermissionError as exc:
                if getattr(exc, 'winerror', None) not in (5, 32) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        _fsync_directory(target.parent)
        return result
    except Exception as exc:
        if _is_disk_full_error(exc):
            raise DatabaseDiskFullError(rollback_confirmed=not target.exists()) from exc
        raise
    finally:
        for suffix in _DB_FILES:
            _discard_build_file(Path(f'{stage}{suffix}'))


def _run_migrations_locked(
    target_db: Path,
    *,
    revision: str,
    prune_backups_after_upgrade: bool,
    cfg: Config | None = None,
) -> MigrationPreflight:
    cfg = cfg or alembic_config(target_db)
    from storage.migration_space import InsufficientMigrationSpaceError

    decision = preflight_for_write(target_db, cfg=cfg, revision=revision)
    if decision.fresh_registry:
        from vibe.runtime import preparing_fresh_registry, service_preparation_owns

        if not service_preparation_owns(target_db):
            # Only this creation, on this physical binding under the existing migration lock.
            # A retry after a committed stamp is an existing database, not a new grant.
            with preparing_fresh_registry(_migration_binding(target_db, cfg)):
                result = _run_migrations_locked(target_db, revision=revision, cfg=cfg,
                                                prune_backups_after_upgrade=prune_backups_after_upgrade)
                # Preserve the creation fact across the intervening parent commit. The
                # final edge's no-copy policy does not own a new import's JSON backups.
                return replace(result, fresh_registry=True)
    if decision.compatible_open or (decision.compatibility_epoch is not None and decision.backup_revisions is None):
        return decision
    backup_revisions = decision.backup_revisions
    if backup_revisions is not None and target_db.resolve() == paths.get_sqlite_state_path().resolve():
        from vibe import runtime

        # Even no-copy additive upgrades can block all writers. Probe under
        # migration.lock: a service arriving later must take this same lock
        # for its startup repair before it can serve. Never wait for its lock.
        if not runtime.registry_upgrade_allowed(target_db):
            raise ServiceUpdatePending()
    backup_attempt: str | None = None
    if backup_revisions is not None and not (decision.skip_snapshot or decision.backup_omitted):
        _current_revisions, target_revisions = backup_revisions
        try:
            backup_path = create_sqlite_migration_backup(
                target_db, to_revisions=target_revisions, clone_first=decision.clone_first_backup,
                binding=_migration_binding(target_db, cfg),
            )
        except BackupCopySpaceUnavailableError:
            if not decision.clone_first_backup:
                raise
            # Only capacity admission after an unsupported/busy clone attempt
            # can omit the copy. Never reinterpret disk I/O or corruption errors.
            # The receipt is written by 0089 inside its DDL/epoch transaction.
            cfg.attributes["epoch3_backup_omitted"] = target_db.stat().st_size
            decision = replace(decision, backup_omitted=True)
        except InsufficientMigrationSpaceError as exc:
            if decision.recovered_hot_journal:
                raise InsufficientMigrationSpaceError(exc.plan, recovered=True) from exc
            raise
        else:
            backup_attempt = begin_sqlite_backup_migration(target_db, backup_path)
            logger.info("Pre-migration SQLite rollback point at %s", backup_path)
    if decision.compatibility_epoch is None:
        # Each legacy step owns both its transaction and connection. Leaving
        # handles for GC can keep our own WAL/SHM alive past a failed upgrade.
        _reset_unreleased_initial_schema_drift(target_db, cfg=cfg)
        _repair_unreleased_head_schema_drift(target_db, cfg=cfg)
        _stamp_existing_initial_schema(target_db, cfg)
    rollback_witness = _epoch3_transaction_state(target_db) if decision.clone_first_backup else None
    from storage.device_empty_move import DeviceDataAppeared, finish_empty
    binding = _migration_binding(target_db, cfg)
    if binding is not None:
        cfg.attributes['empty_move_binding'] = binding
    fresh_empty = _configure_fresh_empty_database(target_db, binding=binding)
    try:
        from vibe.runtime import publish_database_step

        cfg.attributes['publish_database_step'] = publish_database_step
        _run_alembic_upgrade(cfg, decision.effective_revision)
        publish_database_step('validation')
        sealed = cfg.attributes.pop('empty_move_record', None)
        if sealed is not None:
            finish_empty(binding, sealed)
    except DeviceDataAppeared:
        # Earlier revisions have their own commits; the cut transaction was
        # rolled back before mutation. Bare callers may only use the parent.
        from storage.device_migration_target import device_boundary
        parent = device_boundary(_script_directory(cfg)).down_revision
        return preflight_for_write(target_db, cfg=cfg, revision=parent)
    except Exception as exc:
        if rollback_witness is None or not _is_disk_full_error(exc):
            raise
        try:
            rollback_confirmed = _epoch3_transaction_state(target_db) == rollback_witness
        except (OSError, sqlite3.Error):
            rollback_confirmed = False
            logger.warning("Could not verify SQLite rollback after disk exhaustion", exc_info=True)
        raise DatabaseDiskFullError(rollback_confirmed=rollback_confirmed) from exc
    if cfg.attributes.get("epoch3_backup_omitted") is not None:
        # User-facing copy/log policy belongs to the notice consumer. A failed
        # log must not turn a committed conversion into a failed startup; its
        # durable receipt still causes the workspace notice once the service is up.
        try:
            from core.storage_notices import log_epoch3_backup_skipped

            log_epoch3_backup_skipped()
        except Exception:
            logger.warning("SQLite conversion completed; backup-omission notice logging failed", exc_info=True)
    if backup_attempt is not None:
        try:
            complete_sqlite_backup_migration(target_db, backup_attempt)
        except OSError:
            logger.warning("SQLite migration completed without expiry evidence; retaining backups", exc_info=True)
    if prune_backups_after_upgrade and not decision.skip_snapshot and not decision.backup_omitted:
        prune_state_backups(target_db.parent / "backups", json_retention=None)
    final = decision
    if decision.move_after_parent:
        final = _run_migrations_locked(target_db, revision=revision, cfg=cfg,
                                       prune_backups_after_upgrade=prune_backups_after_upgrade)
    if fresh_empty:
        # Only the frame that initialized an empty file owns bootstrap cleanup.
        # Wait for the full chain: 0126 frees index roots created by earlier
        # revisions. Existing homes keep their freelist for ordinary reuse.
        with closing(_open_existing_for_write(target_db, binding)) as conn:
            conn.isolation_level = None
            if (
                conn.execute("PRAGMA auto_vacuum").fetchone() == (2,)
                and conn.execute("PRAGMA freelist_count").fetchone()[0] > 0
            ):
                # SQLite yields between pages; step the statement to completion.
                conn.execute("PRAGMA incremental_vacuum").fetchall()
    if decision.backup_omitted and binding is not None:
        from storage.device_migration_target import device_boundary
        from vibe.runtime import service_preparation_owns

        cut = device_boundary(_script_directory(cfg))
        if (cut is not None and decision.stored_revisions == {cut.down_revision}
                and decision.effective_revision == cut.revision and service_preparation_owns(target_db)):
            # This frame committed the no-copy hop; subsequent migrations returned successfully.
            final = replace(final, committed_cut_hop=(cut.down_revision, cut.revision))
    if backup_attempt is not None and binding is not None and final.committed_cut_hop is not None:
        parent, cut_revision = final.committed_cut_hop
        if decision.effective_revision == parent:
            # Only the frame that made the copy owns its attempt, under the same migration lock.
            info = binding.check()
            return replace(final, direct_backup_edge=DirectBackupEdge(
                backup_attempt, parent, cut_revision, (info.st_dev, info.st_ino)))
    return final


def _needs_hot_journal_recovery(exc: sqlite3.OperationalError, db_path: Path) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code == 776  # SQLITE_READONLY_ROLLBACK; Python 3.10 has no named code.
    # Python 3.10 lacks extended error attributes. Never treat generic busy,
    # corrupt or readonly failures as permission to open read/write.
    if str(exc) != "attempt to write a readonly database":
        return False
    try:
        with db_path.with_name(db_path.name + "-journal").open("rb") as journal:
            return journal.read(8) == b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"
    except OSError:
        return False


def preflight_for_write(db_path: Path, *, cfg: Config | None = None, revision: str = "head",
                        binding: RegistryBinding | None = None) -> MigrationPreflight:
    """RO admission first; recovery is a separately admitted mutation phase."""
    if binding is not None:
        if db_path.expanduser().absolute() not in (binding.original, binding.path):
            raise IncompatibleDatabaseRevisionError('Migration configuration selects another registry')
        binding.check()
    if cfg is None and revision == 'head' and _startup_head() is not None:
        binding = binding or RegistryBinding(db_path)
        decision = _current_head_preflight(binding)
        if decision is not None:
            require_upgrade_space(binding.path, decision)
            return decision
    cfg = cfg or (alembic_config(db_path, binding=binding) if binding is not None else alembic_config(db_path))
    binding = _migration_binding(db_path, cfg)
    if binding is not None:
        db_path = binding.path
    try:
        decision = preflight_database(db_path, cfg=cfg, revision=revision, read_only=True)
    except sqlite3.OperationalError as exc:
        if not _needs_hot_journal_recovery(exc, db_path):
            raise
        from storage.migration_space import plan_space

        with MigrationFileLock(migration_lock_path_for(db_path), timeout_seconds=None):
            # No committed schema can be read until SQLite rolls the journal
            # back. Admit that recovery with a filesystem-only generic policy.
            # It is NOT a bound on every possible later migration's reserve.
            plan_space(db_path, migration=True).require()
            # Keep the generic policy for this entire recovery attempt. A
            # policy switch after recovery could refuse solely due to a larger
            # coordinated reserve, despite unchanged available capacity.
            decision = replace(
                preflight_database(db_path, cfg=cfg, revision=revision),
                recovered_hot_journal=True, clone_first_backup=False,
            )
    require_upgrade_space(db_path, decision)
    return decision


def require_upgrade_space(db_path: Path, decision: MigrationPreflight):
    """Admission only for a pending copy-backed migration, before RW opens.

    Rechecked under the migration lock before copying. Compatible/current and
    proven no-copy opens keep their existing low-space behavior.
    """
    if (
        decision.compatible_open or decision.backup_revisions is None
        or decision.skip_snapshot or decision.clone_first_backup or decision.backup_omitted
    ):
        return None
    from storage.migration_space import plan_space

    current, target = decision.backup_revisions
    plan = plan_space(db_path, migration=True, coordinated=(
        not decision.recovered_hot_journal and current == {"20261112_0088"} and target == {"20261114_0089"}
    )).require(recovered=decision.recovered_hot_journal)
    logger.info("SQLite upgrade space admission: %s", plan.to_dict())
    return plan


def _migration_binding(path: Path, cfg: Config | None) -> RegistryBinding | None:
    from core import device_channel_release

    if not device_channel_release.SHIPS_V1:
        return None
    selected = cfg.attributes.get('device_registry_open') if cfg is not None else None
    if selected is None:
        binding = RegistryBinding(path)
        if cfg is not None:
            url = sqlite_url(binding.path)
            if cfg.get_main_option('sqlalchemy.url') != url:
                raise IncompatibleDatabaseRevisionError('Unsupported migration registry URL')
            cfg.attributes['device_registry_open'] = (url, binding)
    else:
        _, binding = selected
    if path.expanduser().absolute() not in (binding.original, binding.path):
        raise IncompatibleDatabaseRevisionError('Migration operation selects another registry')
    binding.check()
    return binding


def _open_existing_for_write(
    path: Path, binding: RegistryBinding | None, *, allow_create: bool = False
) -> sqlite3.Connection:
    if binding is not None:
        conn = binding.open_writer(sqlite3.connect, allow_create=allow_create)
    else:
        if allow_create:
            path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA synchronous = FULL")
    except Exception:
        conn.close()
        raise
    return conn


def _configure_fresh_empty_database(
    target_db: Path, *, binding: RegistryBinding | None
) -> bool:
    """Return whether we initialized an empty database for incremental vacuum.

    SQLite only accepts ``PRAGMA auto_vacuum = INCREMENTAL`` without a full
    ``VACUUM`` before page 1 is written (``page_count == 0``), and persists the
    header once ``PRAGMA journal_mode = WAL`` writes page 1. Pre-existing
    non-empty databases are never touched here.
    """
    try:
        size = target_db.stat().st_size
    except FileNotFoundError:
        size = 0
    if size != 0:
        return False
    with closing(_open_existing_for_write(target_db, binding, allow_create=True)) as conn:
        page_count_row = conn.execute("PRAGMA page_count").fetchone()
        if page_count_row != (0,):
            return False
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        conn.execute("PRAGMA journal_mode = WAL")
        return True


def _current_head_preflight(binding: RegistryBinding, *, background: bool = False) -> MigrationPreflight | None:
    """Positive read-only admission. Recovery, diagnostics and all writes stay with full preflight."""
    global _last_background_admission
    head = _startup_head()
    observed = binding.check()
    if not head or not observed or not observed.st_size:
        return None
    try:
        with closing(sqlite3.connect(binding.path.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.execute('BEGIN')
            if not _has_exact_stamp(conn, head) or read_compatibility_epoch(conn) != HEAD_EPOCH:
                return None
            require_supported_compatibility_epoch(HEAD_EPOCH)
            decision = MigrationPreflight(effective_revision='head', stored_revisions=frozenset((head,)),
                                          compatibility_epoch=HEAD_EPOCH, background_ready=background,
                                          schema_check='installed_head')
            if background:
                key = (os.getpid(), binding.original, binding.path, binding.identity, head, HEAD_EPOCH,
                       conn.execute('PRAGMA schema_version').fetchone(),
                       tuple(conn.execute('SELECT type, name, tbl_name, sql FROM sqlite_schema')))
                binding.check()
                if _last_background_admission == key:
                    return decision
            if _compatible_schema_problem(conn):
                return None
            if background:
                if not _head_schema_ready(conn, _table_names(conn), background_only=True):
                    return None
                binding.check()
                _last_background_admission = key
            return decision
    except (sqlite3.Error, CompatibilityEpochError) as exc:
        if _is_sqlite_busy(exc):
            raise  # Retrying full preflight would spend a second busy timeout.
        return None


def preflight_database(
    db_path: Path, *, cfg: Config | None = None, revision: str = "head", read_only: bool = False,
    application_open: bool = True, _background_open: bool = False,
) -> MigrationPreflight:
    """Refuse incompatible state before backup, repair, import or index rebuild.

    The caller holds the existing migration lock when it will mutate state.
    Compatible-open is deliberately read-only *initialization*, not a read-only
    database: supported application readers/writers may operate afterwards.
    A non-application inspection of the capped parent need not use head models;
    this exception is read-only and never applies to an unknown or installed head.
    """
    global _last_background_admission
    from storage.device_migration_target import device_boundary, target

    background_key = None
    if cfg is None and read_only and revision == 'head' and _startup_head() is not None:
        binding = RegistryBinding(db_path)
        decision = _current_head_preflight(binding, background=_background_open and application_open)
        if decision is not None:
            return decision
        cfg = alembic_config(db_path, binding=binding)
    cfg = cfg or alembic_config(db_path)
    binding = _migration_binding(db_path, cfg)
    db_path = binding.path if binding is not None else resolve_sqlite_path(db_path)
    script = _script_directory(cfg)
    move_empty = cfg.attributes.get('move_empty') is True
    cut = device_boundary(script) if binding is not None else None
    if not db_path.exists() or db_path.stat().st_size == 0:
        if cut is not None:
            cfg.attributes['new_device_registry'] = True
        selected = target(script, revision, db_path, moving=move_empty)
        if cut is not None and selected == cut.revision:
            return MigrationPreflight(effective_revision=cut.down_revision, move_after_parent=True)
        return MigrationPreflight(effective_revision=selected, fresh_registry=cut is not None)
    installed_heads = set(script.get_heads())
    target_revisions: set[str] = set()
    current_revisions: set[str] = set()
    skip_snapshot = False
    clone_first_backup = False
    backup_omitted = False
    imports_complete = False
    try:
        # An ordinary connection preserves SQLite's hot-journal recovery. BEGIN
        # makes marker, stamp and schema observations one committed snapshot.
        connection = (sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)
                      if read_only else _open_existing_for_write(db_path, binding))
        with closing(connection) as conn:
            conn.execute("BEGIN")
            tables = _table_names(conn)
            current_revisions = (
                {str(row[0]) for row in conn.execute("select version_num from alembic_version")}
                if "alembic_version" in tables else set()
            )
            # Alembic may have committed the empty version table before the first
            # migration. The table itself does not identify a former owner.
            if cut is not None and not current_revisions:
                cfg.attributes['new_device_registry'] = True
            epoch = read_compatibility_epoch(conn)
            effective_revision = target(script, revision, db_path, db=conn, epoch=epoch, tables=tables,
                                        stamps=current_revisions, moving=move_empty)
            fresh_registry = bool(cut and not current_revisions and not conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE tbl_name != 'alembic_version' LIMIT 1"
            ).fetchone())
            cfg.attributes['parent_ceiling'] = bool(cut and effective_revision == cut.down_revision and
                                                    {r.revision for r in script.get_revisions(revision)} != {cut.down_revision})
            move_after_parent = False
            if cut is not None and effective_revision == cut.revision and current_revisions != {cut.revision}:
                if current_revisions == {cut.down_revision}:
                    backup_omitted = True  # The one-way edge never takes a main-database copy.
                    move_after_parent = {item.revision for item in script.get_revisions(revision)} != {cut.revision}
                else:
                    effective_revision, move_after_parent = cut.down_revision, True
            target_revisions = {item.revision for item in script.get_revisions(effective_revision)}
            if (
                _background_open and read_only and application_open and revision == 'head'
                and binding is not None and epoch is not None and cut is not None
                and current_revisions == installed_heads == target_revisions and len(installed_heads) == 1
            ):
                # Only the ordinary epoch-owned head. Re-evaluate the binding,
                # graph, device target and stamps even on a hit. A schema cookie
                # alone can repeat after a restore; compare the actual DDL too.
                background_key = (
                    os.getpid(), binding.original, binding.path, binding.identity, script,
                    cut.revision, epoch, effective_revision, frozenset(current_revisions),
                    conn.execute('PRAGMA schema_version').fetchone(),
                    tuple(conn.execute('SELECT type, name, tbl_name, sql FROM sqlite_schema')),
                )
                binding.check()
                if background_key == _last_background_admission:
                    return MigrationPreflight(
                        effective_revision=effective_revision, stored_revisions=frozenset(current_revisions),
                        compatibility_epoch=epoch, background_ready=True,
                    )
            if cut is not None and epoch is not None and current_revisions != target_revisions:
                from storage.device_migration_target import cut_epoch
                if epoch >= cut_epoch(cut):
                    # The committed main stamp owns migration selection; no Health opener here.
                    backup_omitted = True
            installed_revisions = {item.revision for item in script.walk_revisions()}
            unknown = current_revisions - installed_revisions
            if unknown and current_revisions != {""}:
                # Full repository revision IDs only. Never treat a symbolic or
                # partial Alembic identifier, or mixed known/unknown heads, as a
                # future revision. No ordering is inferred from these digits.
                if (
                    epoch is None or revision != "head" or len(current_revisions) != 1
                    or not re.fullmatch(r"\d{8}_\d{4}", next(iter(unknown)))
                ):
                    raise _alembic().RevisionError("Stored revisions are not in the installed migration graph")
                require_supported_compatibility_epoch(epoch)
                problem = _compatible_schema_problem(conn, script=script)
                if problem:
                    raise CompatibilityEpochError(problem)
                return MigrationPreflight(
                    compatible_open=True, compatibility_epoch=epoch, effective_revision=effective_revision,
                    stored_revisions=frozenset(current_revisions),
                )
            if current_revisions and current_revisions != {""}:
                tuple(script.iterate_revisions(tuple(target_revisions), tuple(current_revisions)))
            if epoch is not None:
                if BRIDGE_REVISION not in installed_revisions or not current_revisions:
                    raise CompatibilityEpochError("compatibility_epoch has no bridge revision")
                bridge_descendants = {item.revision for item in script.walk_revisions(base=BRIDGE_REVISION)}
                if not current_revisions.issubset(bridge_descendants):
                    raise CompatibilityEpochError("compatibility_epoch precedes its bridge schema")
                expected_epoch = declared_compatibility_epoch(script, current_revisions)
                if epoch != expected_epoch:
                    raise CompatibilityEpochError(
                        f"compatibility_epoch {epoch} does not match stored revision's epoch {expected_epoch}"
                    )
                # A known forward upgrade may legitimately lack this binary's
                # new columns until its pending migrations run. Check the
                # required application schema only when opening current head.
                boundary = device_boundary(script)
                if current_revisions == installed_heads or (
                    boundary is not None and cfg.attributes['parent_ceiling']
                    and current_revisions == target_revisions == {boundary.down_revision}
                ):
                    require_supported_compatibility_epoch(epoch)
                    if current_revisions == installed_heads or application_open or not read_only:
                        problem = _compatible_schema_problem(conn, script=script)
                        if problem:
                            if cfg.attributes['parent_ceiling'] and isinstance(problem, _MissingApplicationSchema):
                                raise ServiceUpdatePending()
                            raise CompatibilityEpochError(problem)
            elif BRIDGE_REVISION in installed_revisions:
                bridge_descendants = {item.revision for item in script.walk_revisions(base=BRIDGE_REVISION)}
                if current_revisions & bridge_descendants:
                    raise CompatibilityEpochError("bridge schema is missing compatibility_epoch")
            if (
                epoch is not None and (epoch == VERIFIED_PREDECESSOR_EPOCH or (
                    epoch == 3 and boundary is not None and target_revisions == {boundary.down_revision}
                    and epoch3_parent_proven()
                ))
                and is_proven_additive_successor(current_revisions, target_revisions, epoch, script=script)
            ):
                # Incomplete importer work normally needs a rollback copy.
                # For the selected home only, also prove the intentional
                # missing receipt of an unpaired home with no legacy work.
                from storage.importer import completed_sqlite_imports

                skip_snapshot = completed_sqlite_imports(conn, additive_upgrade_db=db_path if read_only else None)
            if (
                epoch == 2 and epoch3_parent_proven()
                and current_revisions == {"20261112_0088"}
                and target_revisions == {"20261114_0089"}
            ):
                from storage.importer import completed_sqlite_imports

                # Importer repair is independent of 0089 and already runs
                # without a new snapshot on the released 0088 startup path.
                # Completion permits skipping that work, never controls S2.
                clone_first_backup = _compatible_schema_problem(conn, script=script) is None
                imports_complete = completed_sqlite_imports(conn)
            if epoch == 3 and current_revisions == target_revisions == {"20261114_0089"}:
                from storage.importer import completed_sqlite_imports

                # A crash after conversion but before repair/notice must not
                # adopt a stale backup from a prior failed attempt to 0089.
                receipt = conn.execute(
                    "SELECT value_json FROM state_meta WHERE key='storage.epoch3_backup_skipped'"
                ).fetchone()
                backup_omitted = _epoch3_omission_recorded(receipt[0] if receipt else None)
                imports_complete = completed_sqlite_imports(conn)
            if background_key is not None and _head_schema_ready(conn, tables, background_only=True):
                binding.check()
                _last_background_admission = background_key
                return MigrationPreflight(
                    effective_revision=effective_revision, stored_revisions=frozenset(current_revisions),
                    compatibility_epoch=epoch, background_ready=True,
                )
    except (_alembic().CommandError, _alembic().RevisionError, CompatibilityEpochError) as exc:
        from vibe import __version__

        raise IncompatibleDatabaseRevisionError(
            f"Refusing SQLite migration for {db_path}: {exc}. "
            f"Executable: {sys.executable}; Avibe version: {__version__}; "
            f"migration code: {Path(__file__).resolve()}; "
            f"stored revisions: {sorted(current_revisions)}; "
            f"installed heads: {sorted(installed_heads)}; "
            f"requested target: {revision!r} ({sorted(target_revisions)}).\n"
            "Hint: a newer Avibe may have migrated this database; this executable may be older, "
            "or the requested target is incompatible. Use a matching/newer Avibe executable. "
            "Do not restamp or lower compatibility_epoch. Across epochs or to a pre-bridge binary, "
            "stop all writers and explicitly restore a verified backup; restoring discards writes "
            "made since that snapshot. Prefer forward repair."
        ) from exc
    backup = (
        (current_revisions, target_revisions)
        if tables - {"alembic_version"} and current_revisions != target_revisions else None
    )
    return MigrationPreflight(
        effective_revision=effective_revision, stored_revisions=frozenset(current_revisions),
        compatibility_epoch=epoch, backup_revisions=backup, skip_snapshot=skip_snapshot,
        imports_complete=imports_complete, move_after_parent=move_after_parent, fresh_registry=fresh_registry,
        clone_first_backup=clone_first_backup, backup_omitted=backup_omitted,
    )


def _uses_sealed_schedule_schema(conn: sqlite3.Connection, script: ScriptDirectory | None = None) -> bool:
    """Select table names only. Reader admission and migration authority are separate."""
    from storage.device_migration_target import cut_epoch, device_boundary

    epoch = read_compatibility_epoch(conn)
    if epoch is None:
        return False
    if script is None:
        if epoch == HEAD_EPOCH and _startup_head() is not None:
            return True
        # Normal readiness uses the installed graph, not a URL for a second DB.
        location = alembic_dir()
        script = _installed_script_directory(str(location), _versions_fingerprint(location / 'versions'))
    boundary = device_boundary(script)
    return boundary is not None and epoch >= cut_epoch(boundary)


class ServiceUpdatePending(IncompatibleDatabaseRevisionError):
    code = 'service_update_pending'
    message_key = 'storage.update.serviceUpdatePending'

    def __init__(self):
        from vibe.i18n import t

        super().__init__(t(self.message_key, 'en'))


class _MissingApplicationSchema(str):
    """A missing model table/column, distinct from an incompatible writer or index."""


def _compatible_schema_problem(conn: sqlite3.Connection, *, script: ScriptDirectory | None = None) -> str | None:
    """Bounded schema inspection, never a repair or a full-database scan."""
    from storage.models import metadata

    from storage.device_cutover import MAIN_TABLES, PREFIX

    tables = _table_names(conn)
    cut = _uses_sealed_schedule_schema(conn, script)
    for table in metadata.tables.values():
        name = table.name
        if cut and name in MAIN_TABLES:
            name = PREFIX + name
        if table.name in MAIN_TABLES:
            # The version/epoch fence still applies. A damaged optional
            # namespace is diagnosed by the move; no general query uses it.
            from core.device_channel_release import SHIPS_V1
            if SHIPS_V1:
                continue
        if name not in tables:
            return _MissingApplicationSchema(f"compatible schema is missing table {name}")
        columns = {row[1]: row for row in conn.execute(f'PRAGMA table_info("{name}")')}
        missing = set(table.columns.keys()) - columns.keys()
        if missing:
            return _MissingApplicationSchema(f"compatible schema is missing {table.name} columns: {sorted(missing)}")
        for name in columns.keys() - set(table.columns.keys()):
            column = columns[name]
            if column[3] and (column[4] is None or str(column[4]).strip("() ").upper() == "NULL"):
                return f"compatible schema requires old writers to supply new column {table.name}.{name}"
    # INDEXED BY is a correctness dependency, not an optional performance hint.
    for table, index in (
        ("messages", "ix_messages_turn_id"),
        ("agent_events", "ix_agent_events_turn_sequence_id"),
        ("agent_events", "ix_agent_events_session_type_context_seq"),
        ("message_deliveries", "ix_message_deliveries_turn"),
        ("message_deliveries", "ix_message_deliveries_recovery_owner"),
    ):
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND name = ?", (table, index)
        ).fetchone():
            return f"compatible schema is missing required index {index}"
    return None


# One immutable positive observation, never a connection or a writer capability.
# Concurrent misses may duplicate work; no caller trusts an unmatched observation.
_last_background_admission: tuple | None = None


def background_store_current(db_path: Path) -> bool:
    """Prove both table and index admission on one snapshot, or use ordinary repair."""
    try:
        return preflight_database(db_path, read_only=True, _background_open=True).background_ready
    except IncompatibleDatabaseRevisionError:
        return False
    except sqlite3.OperationalError as exc:
        if _needs_hot_journal_recovery(exc, db_path.expanduser().resolve()):
            return False
        raise


def background_tables_ready(db_path: Path | None = None) -> bool:
    target_db = resolve_sqlite_path(db_path)
    if not target_db.exists():
        return False
    try:
        preflight_database(target_db, read_only=True)
    except IncompatibleDatabaseRevisionError:
        return False
    except sqlite3.OperationalError as exc:
        if _needs_hot_journal_recovery(exc, target_db):
            return False  # Writable migration admission owns crash recovery.
        raise
    with closing(sqlite3.connect(f"{target_db.as_uri()}?mode=ro", uri=True)) as conn:
        tables = _table_names(conn)
        return _head_schema_ready(conn, tables, background_only=True)


def initialize_background_tables(db_path: Path | None = None) -> None:
    target_db = db_path or paths.get_sqlite_state_path()
    run_migrations(target_db)


def ensure_background_indexes(db_path: Path | None = None) -> None:
    """Repair head indexes even when the tables already pass readiness checks.

    ``metadata.create_all`` can produce every required table and column without
    migration-owned indexes. Such a database correctly skips schema migration,
    so store construction must still enter the index repair path. Correct indexes
    are detected byte-for-byte against their owning migration DDL and are not
    rebuilt on ordinary opens.
    """

    original = db_path or paths.get_sqlite_state_path()
    cfg = alembic_config(original)
    binding = _migration_binding(original, cfg)
    target_db = binding.path if binding is not None else resolve_sqlite_path(original)
    if not target_db.exists():
        return
    if preflight_database(target_db, cfg=cfg, read_only=True).compatibility_epoch is not None:
        # Epoch schemas are migration-owned, never repaired by old helpers.
        return
    with closing(sqlite3.connect(f"{target_db.as_uri()}?mode=ro", uri=True)) as conn:
        tables = _table_names(conn)
        if not {"run_definitions", "agent_runs"}.issubset(tables) or _agent_runs_managed_indexes_ready(conn):
            return
    with MigrationFileLock(migration_lock_path_for(target_db), timeout_seconds=None):
        if preflight_database(target_db, cfg=cfg, read_only=True).compatibility_epoch is not None:
            return
        with _open_existing_for_write(target_db, binding) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not _agent_runs_managed_indexes_ready(conn):
                _ensure_agent_runs_managed_indexes(conn)
            conn.commit()


def guard_source_checkout_default_state_migration(
    db_path: Path | None = None, *, state_dir: Path | None = None
) -> None:
    if _env_flag_enabled(ALLOW_DEV_STATE_MIGRATION_ENV):
        return
    if not _running_from_source_checkout():
        return
    target_db = (db_path or paths.get_sqlite_state_path()).expanduser().resolve()
    default_dirs = _default_user_state_dir_candidates()
    # Resolve the DB and JSON/backup roots independently: vibe.sqlite itself may be a symlink.
    if any(target_db == (root / "vibe.sqlite").resolve() for root in default_dirs):
        target = f"DB at {target_db}"
    elif state_dir is not None:
        source = state_dir.expanduser().resolve()
        if not any(source.is_relative_to(root.resolve()) for root in default_dirs):
            return
        target = f"directory at {source}"
    else:
        return

    raise UnsafeDefaultStateMigrationError(
        "Refusing to run SQLite migrations from an Avibe source checkout "
        f"against the default user state {target}. "
        f"Source root: {_SOURCE_ROOT}. "
        "Set AVIBE_HOME to an isolated development directory before running "
        "worktree/source CLI commands. If you intentionally need to migrate the "
        f"default local state from source, set {ALLOW_DEV_STATE_MIGRATION_ENV}=1."
    )


def guard_source_checkout_default_state_bootstrap() -> None:
    guard_source_checkout_default_state_migration()


def _running_from_source_checkout() -> bool:
    return (_SOURCE_ROOT / "pyproject.toml").exists() and (_SOURCE_ROOT / "storage" / "migrations.py").exists()


def _default_user_state_dir_candidates() -> tuple[Path, Path]:
    home = Path.home().expanduser().resolve()
    return home / paths.AVIBE_HOME_DIRNAME / "state", home / paths.LEGACY_HOME_DIRNAME / "state"


def _env_flag_enabled(name: str) -> bool:
    value = os.environ.get(name)
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _reset_unreleased_initial_schema_drift(db_path: Path, *, cfg: Config | None = None) -> None:
    binding = _migration_binding(db_path, cfg)
    path = binding.path if binding is not None else db_path.expanduser().resolve()
    if not path.exists():
        return

    with closing(_open_existing_for_write(path, binding)) as conn, conn:
        tables = _table_names(conn)
        if INITIAL_TABLES.issubset(tables):
            return
        if "alembic_version" not in tables:
            return
        version = conn.execute("select version_num from alembic_version").fetchone()
        if version != (INITIAL_REVISION,):
            return
        if not any(table in tables for table in UNRELEASED_ONLY_INITIAL_TABLES):
            return

        conn.execute("PRAGMA foreign_keys = OFF")
        for table in UNRELEASED_OLD_INITIAL_TABLES:
            if table in tables:
                conn.execute(f'drop table if exists "{table}"')
        conn.commit()


def _repair_unreleased_head_schema_drift(db_path: Path, *, cfg: Config | None = None) -> None:
    binding = _migration_binding(db_path, cfg)
    path = binding.path if binding is not None else db_path.expanduser().resolve()
    if not path.exists():
        return

    with closing(_open_existing_for_write(path, binding)) as conn, conn:
        tables = _table_names(conn)
        _rename_legacy_background_tables(conn, tables)
        tables = _table_names(conn)
        if not (tables <= {"alembic_version", "agents"}):
            _ensure_agents_table(conn, tables)
            tables = _table_names(conn)
        _repair_initial_required_columns(conn, tables)
        tables = _table_names(conn)
        if not PRE_SHOW_SESSION_EVENTS_HEAD_TABLES.issubset(tables):
            return
        if "alembic_version" not in tables:
            return
        version = conn.execute("select version_num from alembic_version").fetchone()
        if version not in {("20260515_0002",), ("20260522_0003",), ("20260523_0004",)}:
            return

        if not _pre_show_session_events_head_schema_ready(conn, tables) and _repair_head_required_columns(conn, tables):
            conn.commit()


def _stamp_existing_initial_schema(db_path: Path, cfg: Config) -> None:
    binding = _migration_binding(db_path, cfg)
    path = binding.path if binding is not None else db_path.expanduser().resolve()
    if not path.exists():
        return

    with closing(_open_existing_for_write(path, binding)) as conn, conn:
        tables = _table_names(conn)
        _rename_legacy_background_tables(conn, tables)
        tables = _table_names(conn)
        if not (tables <= {"alembic_version"}):
            _ensure_agents_table(conn, tables)
            tables = _table_names(conn)
        _repair_initial_required_columns(conn, tables)
        tables = _table_names(conn)
        if not tables:
            return
        if not (tables - {"alembic_version", "agents"}):
            return
        if "alembic_version" in tables:
            version = conn.execute("select version_num from alembic_version").fetchone()
            if version is not None and version[0]:
                return
        missing_initial_tables = INITIAL_TABLES - tables
        if not (tables & (INITIAL_TABLES - {"agents"})) and (tables & {"run_definitions", "agent_runs"}):
            return
        if missing_initial_tables and (tables & INITIAL_TABLES):
            missing = ", ".join(sorted(missing_initial_tables))
            raise RuntimeError(f"existing SQLite schema is incomplete; missing initial tables: {missing}")
        if not INITIAL_TABLES.issubset(tables):
            return
        if _expected_head_tables(conn).issubset(tables):
            if not _head_schema_ready(conn, tables):
                _repair_head_required_columns(conn, tables)
                conn.commit()
                tables = _table_names(conn)
            if not _head_schema_ready(conn, tables):
                missing = _missing_head_schema_description(conn, tables)
                raise RuntimeError(f"existing SQLite head schema is incomplete; missing: {missing}")
            _ensure_head_indexes(conn, tables)
            _delete_historical_message_tool_calls(conn, tables)
            conn.commit()
            _run_remove_legacy_default_agent_migration(db_path)
            _run_alembic_stamp(cfg, LATEST_SCHEMA_REVISION)
            _run_post_stamp_data_migrations(db_path)
            return
        if PRE_SHOW_SESSION_EVENTS_HEAD_TABLES.issubset(tables):
            if not _pre_show_session_events_head_schema_ready(conn, tables):
                _repair_head_required_columns(conn, tables)
                conn.commit()
                tables = _table_names(conn)
            if not _pre_show_session_events_head_schema_ready(conn, tables):
                missing = _missing_pre_show_session_events_head_schema_description(conn, tables)
                raise RuntimeError(f"existing SQLite head schema is incomplete; missing: {missing}")
            _run_remove_legacy_default_agent_migration(db_path)
            _run_alembic_stamp(cfg, REMOVE_LEGACY_DEFAULT_AGENT_REVISION)
            _run_post_stamp_data_migrations(db_path)
            return

    _run_alembic_stamp(cfg, INITIAL_REVISION)


def _run_remove_legacy_default_agent_migration(db_path: Path) -> None:
    revision_module = import_module("storage.alembic.versions.20260530_0008_remove_legacy_default_agent")
    engine = create_sqlite_engine(db_path, synchronous_full=True)
    try:
        with engine.begin() as conn:
            original_op = revision_module.op
            revision_module.op = SimpleNamespace(get_bind=lambda: conn)
            try:
                revision_module.upgrade()
            finally:
                revision_module.op = original_op
    finally:
        engine.dispose()


def _run_post_stamp_data_migrations(db_path: Path) -> None:
    from storage.importer import _run_sqlite_data_migrations

    engine = create_sqlite_engine(db_path, synchronous_full=True)
    try:
        with engine.begin() as conn:
            _run_sqlite_data_migrations(conn)
    finally:
        engine.dispose()


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "select name from sqlite_master where type = 'table'",
        )
    }


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'pragma table_info("{table}")')}


def _expected_head_tables(conn: sqlite3.Connection) -> set[str]:
    return HEAD_TABLES if _uses_sealed_schedule_schema(conn) else PRE_CUT_HEAD_TABLES


def _head_schema_ready(conn: sqlite3.Connection, tables: set[str], *, background_only: bool = False) -> bool:
    expected = _expected_head_tables(conn)
    if expected is HEAD_TABLES:
        if (PRE_CUT_HEAD_TABLES - HEAD_TABLES) & tables:
            return False
        if "key_since" not in _column_names(conn, "mail_pins"):
            return False
        if not {"name", "since", "added_by", "note", "key_changed", "same_owner", "entry_id", "nickname",
                "display_name", "remark", "asked_us", "proposal_bot", "blocked_at"}.issubset(_column_names(conn, "mail_friends")):
            return False
        if not {"peer_instance_id", "peer_message_id", "claimed_date", "quiet"}.issubset(_column_names(conn, "mail_letters")):
            return False
        if background_only:
            # The sealed schedule tables belong to the device boundary. Ordinary
            # post-cut initialization neither creates nor repairs them.
            # Optional context stores ship on fresh installs but are not startup dependencies.
            expected = expected - SEALED_SCHEDULE_TABLES - RESTORE_POINT_TABLES - {
                "session_prompt_overrides", "remote_device_proofs",
            }
    if not expected.issubset(tables):
        return False
    required = HEAD_REQUIRED_COLUMNS | HEAD_ONLY_REQUIRED_COLUMNS
    return all(required_columns.issubset(_column_names(conn, table)) for table, required_columns in required.items())


def _pre_show_session_events_head_schema_ready(conn: sqlite3.Connection, tables: set[str]) -> bool:
    if not PRE_SHOW_SESSION_EVENTS_HEAD_TABLES.issubset(tables):
        return False
    return all(
        required_columns.issubset(_column_names(conn, table))
        for table, required_columns in PRE_SHOW_SESSION_EVENTS_REQUIRED_COLUMNS.items()
    )


def _repair_head_required_columns(conn: sqlite3.Connection, tables: set[str]) -> bool:
    if not PRE_SHOW_SESSION_EVENTS_HEAD_TABLES.issubset(tables):
        return False
    changed = False
    changed = _repair_initial_required_columns(conn, tables) or changed

    definition_columns = _column_names(conn, "run_definitions")
    if "definition_type" not in definition_columns and "task_type" in definition_columns:
        conn.execute('alter table "run_definitions" rename column "task_type" to "definition_type"')
        changed = True
        definition_columns = _column_names(conn, "run_definitions")
    for column, column_type in {
        "deleted_at": "VARCHAR",
        "agent_name": "VARCHAR",
        "session_policy": "VARCHAR",
        "message": "TEXT",
        "message_payload_json": "TEXT",
        "last_run_id": "VARCHAR",
        "retired_at": "VARCHAR",
        "retirement_reason": "VARCHAR",
    }.items():
        if column not in definition_columns:
            conn.execute(f'alter table "run_definitions" add column "{column}" {column_type}')
            changed = True
    definition_columns = _column_names(conn, "run_definitions")
    if "message" in definition_columns and "prompt" in definition_columns:
        conn.execute('update "run_definitions" set message = prompt where message is null')
    if "session_policy" in definition_columns:
        conn.execute(
            'update "run_definitions" set session_policy = '
            'case '
            'when session_id is not null and session_id != "" then "existing" '
            'when legacy_session_key is not null and legacy_session_key != "" then "existing" '
            "else null end "
            'where session_policy is null'
        )

    run_columns = _column_names(conn, "agent_runs")
    if "definition_id" not in run_columns and "task_id" in run_columns:
        conn.execute('alter table "agent_runs" rename column "task_id" to "definition_id"')
        changed = True
        run_columns = _column_names(conn, "agent_runs")
    for column, column_type in {
        "source_kind": "VARCHAR",
        "source_actor": "TEXT",
        "parent_run_id": "VARCHAR",
        "agent_name": "VARCHAR",
        "agent_id": "VARCHAR",
        "agent_backend": "VARCHAR",
        "model": "VARCHAR",
        "reasoning_effort": "VARCHAR",
        "session_policy": "VARCHAR",
        "message": "TEXT",
        "message_payload_json": "TEXT",
        "result_text": "TEXT",
        "result_payload_json": "TEXT",
        "message_ids_json": "TEXT",
        "callback_session_id": "VARCHAR",
        "callback_status": "VARCHAR",
        "callback_error": "TEXT",
        "callback_run_id": "VARCHAR",
        "callback_completed_at": "VARCHAR",
        "callback_terminal_turn_id": "VARCHAR",
        "cancel_requested": "INTEGER not null default 0",
        "cancel_requested_at": "VARCHAR",
    }.items():
        if column not in run_columns:
            conn.execute(f'alter table "agent_runs" add column "{column}" {column_type}')
            changed = True
    run_columns = _column_names(conn, "agent_runs")
    if "message" in run_columns and "prompt" in run_columns:
        conn.execute('update "agent_runs" set message = prompt where message is null')

    # messages.type (20260531_0009): add + backfill, mirroring the migration, so
    # a drifted/unversioned head schema reaches readiness instead of leaving
    # messages_service.append writing a column that doesn't exist.
    if "messages" in tables and "type" not in _column_names(conn, "messages"):
        conn.execute('alter table "messages" add column "type" VARCHAR not null default \'assistant\'')
        conn.execute(
            """
            update messages set type = case
                when author = 'user' then 'user'
                when json_extract(content_json, '$.kind') = 'notify' then 'notify'
                when json_extract(content_json, '$.kind') = 'result' then 'result'
                when json_extract(content_json, '$.kind') in ('toolcall', 'tool_call') then 'tool_call'
                else 'assistant'
            end
            """
        )
        changed = True

    # messages.source (20260531_0010): origin (user/agent/harness), distinct
    # from author. Mirror the migration's add + backfill for drifted heads.
    if "messages" in tables and "source" not in _column_names(conn, "messages"):
        conn.execute('alter table "messages" add column "source" VARCHAR')
        conn.execute(
            """
            update messages set source = case
                when author = 'user' then 'user'
                when author = 'agent' then 'agent'
                when author = 'system' then 'agent'
                else null
            end
            """
        )
        changed = True

    if "web_push_subscriptions" in tables and "device_id" not in _column_names(conn, "web_push_subscriptions"):
        conn.execute('alter table "web_push_subscriptions" add column "device_id" VARCHAR')
        changed = True
    if "web_push_subscriptions" in tables and "provider_invalidated_at" not in _column_names(conn, "web_push_subscriptions"):
        conn.execute('alter table "web_push_subscriptions" add column "provider_invalidated_at" VARCHAR')
        changed = True
    # context_seq (20261002_0063): the Avibe Agent's model-context order key.
    for table in ("messages", "agent_events"):
        if table in tables and "context_seq" not in _column_names(conn, table):
            conn.execute(f'alter table "{table}" add column "context_seq" INTEGER')
            changed = True
    if "vault_secrets" in tables and "fields" not in _column_names(conn, "vault_secrets"):
        conn.execute('alter table "vault_secrets" add column "fields" TEXT')
        changed = True

    _ensure_head_indexes(conn, tables)
    return changed


def _rename_legacy_background_tables(conn: sqlite3.Connection, tables: set[str]) -> bool:
    changed = False
    if "background_tasks" in tables and "run_definitions" not in tables:
        conn.execute('alter table "background_tasks" rename to "run_definitions"')
        changed = True
    if "background_runs" in tables and "agent_runs" not in tables:
        conn.execute('alter table "background_runs" rename to "agent_runs"')
        changed = True
    return changed


def _ensure_agents_table(conn: sqlite3.Connection, tables: set[str]) -> bool:
    if "agents" in tables:
        return False
    conn.execute(
        """
        create table agents (
            id varchar primary key,
            name varchar not null,
            normalized_name varchar not null,
            description text,
            backend varchar not null,
            model varchar,
            reasoning_effort varchar,
            system_prompt text,
            enabled integer not null default 1,
            source varchar not null,
            source_ref text,
            metadata_json text not null,
            archived_at varchar,
            created_at varchar not null,
            updated_at varchar not null,
            constraint uq_agents_normalized_name unique (normalized_name)
        )
        """
    )
    conn.execute('create index if not exists ix_agents_backend on agents (backend)')
    conn.execute('create index if not exists ix_agents_updated on agents (updated_at)')
    return True


def _repair_initial_required_columns(conn: sqlite3.Connection, tables: set[str]) -> bool:
    changed = False
    if "agents" in tables:
        columns = _column_names(conn, "agents")
        if "enabled" not in columns:
            conn.execute('alter table "agents" add column "enabled" INTEGER not null default 1')
            changed = True
        if "archived_at" not in columns:
            conn.execute('alter table "agents" add column "archived_at" VARCHAR')
            changed = True
    if "scope_settings" in tables:
        columns = _column_names(conn, "scope_settings")
        if "agent_name" not in columns:
            conn.execute('alter table "scope_settings" add column "agent_name" VARCHAR')
            changed = True
    if "agent_sessions" in tables:
        columns = _column_names(conn, "agent_sessions")
        if "agent_id" not in columns:
            conn.execute('alter table "agent_sessions" add column "agent_id" VARCHAR')
            changed = True
        if "agent_name" not in columns:
            conn.execute('alter table "agent_sessions" add column "agent_name" VARCHAR')
            changed = True
        if "visibility" not in columns:
            conn.execute(
                'alter table "agent_sessions" add column "visibility" '
                "VARCHAR not null default 'foreground'"
            )
            changed = True
        if "pinned" not in columns:
            conn.execute(
                'alter table "agent_sessions" add column "pinned" '
                "INTEGER not null default 0"
            )
            changed = True
    return changed


def _ensure_new_background_indexes(conn: sqlite3.Connection) -> None:
    conn.execute('create index if not exists ix_run_definitions_type_enabled on run_definitions (definition_type, enabled)')
    conn.execute('create index if not exists ix_run_definitions_agent on run_definitions (agent_name)')
    conn.execute('create index if not exists ix_run_definitions_updated on run_definitions (updated_at)')
    conn.execute('create index if not exists ix_agent_runs_definition_status on agent_runs (definition_id, status)')
    conn.execute('create index if not exists ix_agent_runs_status_created on agent_runs (status, created_at)')
    conn.execute('create index if not exists ix_agent_runs_type_status_created on agent_runs (run_type, status, created_at)')
    conn.execute('create index if not exists ix_agent_runs_session_created on agent_runs (session_id, created_at)')
    conn.execute('create index if not exists ix_agent_runs_callback_session on agent_runs (callback_session_id)')
    conn.execute('create index if not exists ix_agent_runs_source_session on agent_runs (source_kind, session_id, source_actor)')
    conn.execute('create index if not exists ix_agent_runs_agent_created on agent_runs (agent_name, created_at)')
    conn.execute('create index if not exists ix_agent_runs_callback_status on agent_runs (callback_status, completed_at)')
    conn.execute('create index if not exists ix_agent_runs_updated on agent_runs (updated_at)')
    live_index = import_module("storage.alembic.versions.20261018_0070_run_definitions_live_index")
    live_row = conn.execute(
        "select sql from sqlite_master where type = 'index' and name = ?",
        (live_index._INDEX,),
    ).fetchone()
    if live_row is None or _normalized_index_sql(live_row[0]) != _normalized_index_sql(live_index.CREATE_INDEX_SQL):
        conn.execute(live_index.DROP_INDEX_SQL)
        conn.execute(live_index.CREATE_INDEX_SQL)
    resident_index = import_module("storage.alembic.versions.20261107_0074_resident_definitions_index")
    conn.execute(resident_index.CREATE_INDEX_SQL)
    if not _agent_runs_managed_indexes_ready(conn):
        _ensure_agent_runs_managed_indexes(conn)


#: The ``agent_runs`` index migrations whose DDL the head-schema repair path must also
#: install, oldest first. 0040 is deliberately absent: 0041 drops the index 0040 created
#: and recreates it under its own two-expression definition, so 0040's shape is never a
#: valid end state and replaying it here would only build an index 0041 has to replace.
_AGENT_RUNS_INDEX_REVISION_MODULES = (
    "storage.alembic.versions.20260728_0039_agent_runs_settled_at_index",
    "storage.alembic.versions.20260728_0041_agent_runs_owed_notice_backoff_index",
    "storage.alembic.versions.20260729_0042_agent_runs_definition_streak_index",
    "storage.alembic.versions.20260811_0051_callback_terminal_turn_identity",
    "storage.alembic.versions.20261015_0066_agent_runs_callback_parent_index",
)
#: Columns the managed indexes read. A head-shaped database has all of them, but
#: this helper is also reached from ``_repair_head_required_columns`` on older drifted
#: shapes, and ``create index`` on a missing column raises rather than skipping.
_AGENT_RUNS_INDEX_COLUMNS = frozenset(
    {
        "definition_id",
        "created_at",
        "completed_at",
        "metadata_json",
        "callback_terminal_turn_id",
        "session_id",
        "run_type",
        "source_kind",
        "parent_run_id",
        "source_actor",
        "id",
    }
)


def _normalized_index_sql(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def _agent_runs_managed_indexes_ready(conn: sqlite3.Connection) -> bool:
    if not _AGENT_RUNS_INDEX_COLUMNS.issubset(_column_names(conn, "agent_runs")):
        return True
    for module_name in _AGENT_RUNS_INDEX_REVISION_MODULES:
        revision_module = import_module(module_name)
        row = conn.execute(
            "select sql from sqlite_master where type = 'index' and name = ?",
            (revision_module._INDEX,),
        ).fetchone()
        if row is None or _normalized_index_sql(row[0]) != _normalized_index_sql(revision_module.CREATE_INDEX_SQL):
            return False
    return True


def _ensure_agent_runs_managed_indexes(conn: sqlite3.Connection) -> None:
    """Install migration-owned ``agent_runs`` indexes on a head-shaped database.

    ``_ensure_head_indexes`` promises that a head-shaped unversioned database ends up
    with every index head has. It once silently lagged the three performance indexes;
    the same repair path now owns the callback identity index too.
    Two lanes make that gap reachable without any migration ever running: a database
    born from ``metadata.create_all`` satisfies ``background_tables_ready`` (tables and
    columns only — never indexes), so ``SQLiteBackgroundTaskStore`` accepts it as ready
    and never calls ``initialize_background_tables``; and the day
    ``LATEST_SCHEMA_REVISION`` moves past 0038 the stamp floor stops replaying them for
    everyone. Both leave the two-second owed-notice tick, the health window and the
    streak read scanning run history with nothing to repair them.

    The DDL is IMPORTED from the revision that owns it, never retyped. The owed-notice
    index is an expression index and SQLite matches an index expression against a query
    expression by text, so a second copy of that string is an index that gets built and
    silently ignored — the failure 0040 and 0041 were each written to correct. Importing
    the revision module is the same technique ``_run_remove_legacy_default_agent_migration``
    already uses; ``storage.background`` (which holds the query-side twins) cannot be
    imported here because it imports this module.

    Drop-then-create rather than ``create index if not exists``: a database carrying the
    superseded 0040 shape of ``ix_agent_runs_owed_notice`` has the NAME already taken by
    an index missing the backoff expression, and ``if not exists`` would leave that
    weaker definition in place. Recreating unconditionally also makes the resulting
    ``sqlite_master`` SQL byte-identical to the migration's, whichever route a database
    took to head.
    """

    if not _AGENT_RUNS_INDEX_COLUMNS.issubset(_column_names(conn, "agent_runs")):
        return
    for module_name in _AGENT_RUNS_INDEX_REVISION_MODULES:
        revision_module = import_module(module_name)
        conn.execute(revision_module.DROP_INDEX_SQL)
        conn.execute(revision_module.CREATE_INDEX_SQL)


def _ensure_messages_query_indexes(conn: sqlite3.Connection, tables: set[str]) -> None:
    if "agent_sessions" in tables:
        conn.execute(
            "create index if not exists ix_agent_sessions_visibility "
            "on agent_sessions (visibility)"
        )
        conn.execute(
            "create index if not exists ix_agent_sessions_status_visibility_activity "
            "on agent_sessions (status, visibility, last_active_at, created_at, id)"
        )
        conn.execute(
            "create index if not exists ix_agent_sessions_scope_status_visibility_activity "
            "on agent_sessions (scope_id, status, visibility, last_active_at, created_at, id)"
        )
        conn.execute(
            "create index if not exists ix_agent_sessions_scope_status_activity "
            "on agent_sessions (scope_id, status, last_active_at, created_at, id)"
        )
        conn.execute(
            "create index if not exists ix_agent_sessions_scope_status_pinned_activity "
            "on agent_sessions (scope_id, status, pinned, last_active_at, created_at, id)"
        )
        status_index = import_module(
            "storage.alembic.versions.20261016_0068_agent_sessions_agent_status_index"
        )
        status_row = conn.execute(
            "select sql from sqlite_master where type = 'index' and name = ?",
            (status_index._INDEX,),
        ).fetchone()
        if status_row is None or _normalized_index_sql(status_row[0]) != _normalized_index_sql(
            status_index.CREATE_INDEX_SQL
        ):
            conn.execute(status_index.DROP_INDEX_SQL)
            conn.execute(status_index.CREATE_INDEX_SQL)
    if "messages" not in tables:
        return
    transcript_index = import_module(
        "storage.alembic.versions.20260804_0046_message_transcript_order"
    )
    transcript_row = conn.execute(
        "select sql from sqlite_master where type = 'index' and name = ?",
        (transcript_index._INDEX,),
    ).fetchone()
    if (
        transcript_row is None
        or _normalized_index_sql(transcript_row[0])
        != _normalized_index_sql(transcript_index.CREATE_INDEX_SQL)
    ):
        conn.execute(transcript_index.DROP_INDEX_SQL)
        conn.execute(transcript_index.CREATE_INDEX_SQL)
    # Read expression/partial-index DDL from its owning revision: SQLite matches
    # these predicates syntactically, so a retyped copy may be silently ignored.
    turn_index = import_module("storage.alembic.versions.20261012_0064_messages_turn_id_index")
    recovery_index = import_module("storage.alembic.versions.20261016_0067_vibey_recovery_input_index")
    indexes = [
        (turn_index._INDEX, turn_index.DROP_INDEX_SQL, turn_index.CREATE_INDEX_SQL),
        (recovery_index._INDEX, recovery_index.DROP_INDEX_SQL, recovery_index.CREATE_INDEX_SQL),
    ]
    if "message_deliveries" in tables:
        indexes.append((
            recovery_index._DELIVERY_INDEX,
            recovery_index.DROP_DELIVERY_INDEX_SQL,
            recovery_index.CREATE_DELIVERY_INDEX_SQL,
        ))
    for index_name, drop_sql, create_sql in indexes:
        row = conn.execute(
            "select sql from sqlite_master where type = 'index' and name = ?", (index_name,)
        ).fetchone()
        if row is None or _normalized_index_sql(row[0]) != _normalized_index_sql(create_sql):
            conn.execute(drop_sql)
            conn.execute(create_sql)
    conn.execute('create index if not exists ix_messages_session_created_id on messages (session_id, created_at, id)')
    conn.execute('create index if not exists ix_messages_session_type_created_id on messages (session_id, type, created_at, id)')
    conn.execute('create index if not exists ix_messages_platform_session_created_id on messages (platform, session_id, created_at, id)')
    conn.execute(
        'create index if not exists ix_messages_unread_session '
        'on messages (platform, type, author, read_at, session_id)'
    )
    for index_name, index_sql in transcript_index._INDEX_SQL.items():
        if index_name == transcript_index._INDEX:
            continue
        row = conn.execute(
            "select sql from sqlite_master where type = 'index' and name = ?",
            (index_name,),
        ).fetchone()
        if row is not None and _normalized_index_sql(row[0]) == _normalized_index_sql(
            index_sql
        ):
            continue
        conn.execute(f"drop index if exists {index_name}")
        conn.execute(index_sql)


def _ensure_agent_events_indexes(conn: sqlite3.Connection, tables: set[str]) -> None:
    if "agent_events" not in tables:
        return
    conn.execute(
        "create index if not exists ix_agent_events_session_created_id "
        "on agent_events (session_id, created_at, id)"
    )
    conn.execute(
        "create index if not exists ix_agent_events_session_type_created_id "
        "on agent_events (session_id, event_type, created_at, id)"
    )
    conn.execute(
        "create index if not exists ix_agent_events_scope_created_id "
        "on agent_events (scope_id, created_at, id)"
    )
    conn.execute(
        "create index if not exists ix_agent_events_turn_sequence_id "
        "on agent_events (turn_id, sequence, id)"
    )
    # The model-context order key of both tables (20261002_0063).
    for table in ("messages", "agent_events"):
        conn.execute(
            f"create unique index if not exists uq_{table}_session_context_seq "
            f"on {table} (session_id, context_seq) where context_seq is not null"
        )


def _ensure_vault_authz_indexes(conn: sqlite3.Connection, tables: set[str]) -> None:
    if "vault_auth_factors" in tables:
        conn.execute(
            "create index if not exists ix_vault_auth_factors_kind_rp "
            "on vault_auth_factors (kind, rp_id, disabled_at)"
        )
    if "vault_operation_challenges" in tables:
        conn.execute(
            "create index if not exists ix_vault_operation_challenges_lookup "
            "on vault_operation_challenges (operation, secret_name, expires_at)"
        )
        conn.execute(
            "create index if not exists ix_vault_operation_challenges_consumed "
            "on vault_operation_challenges (consumed_at, expires_at)"
        )


def _ensure_resource_access_indexes(conn: sqlite3.Connection, tables: set[str]) -> None:
    if "resource_access_policies" in tables:
        conn.execute(
            "create index if not exists ix_resource_access_policies_org_level "
            "on resource_access_policies (organization_id, access_level, resource_kind)"
        )
        conn.execute(
            "create index if not exists ix_resource_access_policies_owner "
            "on resource_access_policies (owner_user_id, resource_kind)"
        )
    if "resource_access_groups" in tables:
        conn.execute(
            "create index if not exists ix_resource_access_groups_group "
            "on resource_access_groups (organization_id, group_id, resource_kind)"
        )


def _delete_historical_message_tool_calls(conn: sqlite3.Connection, tables: set[str]) -> None:
    if "messages" not in tables:
        return
    if "show_session_events" in tables:
        conn.execute(
            """
            update show_session_events
            set message_id = null
            where message_id in (select id from messages where type = 'tool_call')
            """
        )
    if "media_objects" in tables:
        conn.execute(
            """
            update media_objects
            set message_id = null
            where message_id in (select id from messages where type = 'tool_call')
            """
        )
    conn.execute("delete from messages where type = 'tool_call'")


def _ensure_head_indexes(conn: sqlite3.Connection, tables: set[str]) -> None:
    if {"run_definitions", "agent_runs"}.issubset(tables):
        _ensure_new_background_indexes(conn)
    _ensure_messages_query_indexes(conn, tables)
    _ensure_agent_events_indexes(conn, tables)
    _ensure_vault_authz_indexes(conn, tables)
    _ensure_resource_access_indexes(conn, tables)


def _missing_head_schema_description(conn: sqlite3.Connection, tables: set[str]) -> str:
    missing = _expected_head_tables(conn) - tables
    missing_parts = [f"tables {', '.join(sorted(missing))}"] if missing else []
    for table, required_columns in (HEAD_REQUIRED_COLUMNS | HEAD_ONLY_REQUIRED_COLUMNS).items():
        if table not in tables:
            continue
        missing_columns = required_columns - _column_names(conn, table)
        if missing_columns:
            missing_parts.append(f"{table}.{', '.join(sorted(missing_columns))}")
    return "; ".join(missing_parts) or "unknown head schema drift"


def _missing_pre_show_session_events_head_schema_description(conn: sqlite3.Connection, tables: set[str]) -> str:
    missing_parts = (
        [f"tables {', '.join(sorted(PRE_SHOW_SESSION_EVENTS_HEAD_TABLES - tables))}"]
        if not PRE_SHOW_SESSION_EVENTS_HEAD_TABLES.issubset(tables)
        else []
    )
    for table, required_columns in PRE_SHOW_SESSION_EVENTS_REQUIRED_COLUMNS.items():
        if table not in tables:
            continue
        missing_columns = required_columns - _column_names(conn, table)
        if missing_columns:
            missing_parts.append(f"{table}.{', '.join(sorted(missing_columns))}")
    return "; ".join(missing_parts) or "unknown head schema drift"
