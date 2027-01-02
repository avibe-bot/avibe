"""Recover a locally confirmed reset. No issuer call and no browser-supplied target.

The reset marker is authoritative only for the config fingerprints and fixed data
root it names. Every destructive step runs under binding admission. Broken or
stale markers leave enrollment closed; never guess which config to clear.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time
from contextlib import suppress

from config import paths
from config.atomic_io import write_atomic
from config.v2_config import VibeCloudRemoteAccessConfig
from vibe.system_secrets import (REMOTE_FIELDS, SystemSecretStore, remote_config_lock as config_file_lock,
                                 resolve_remote_access)
from vibe import binding_admission as gate, desktop_local_instance as local, remote_access as remote
from vibe.personal_claim_client import ClaimError


_PHASES = ('retire', 'clear', 'artifacts', 'address', 'health', 'done')


def _stamp(cloud):
    resolved, status = resolve_remote_access(cloud)
    if status.state == 'needs_reentry':
        # A damaged binding has no trustworthy logical fingerprint. Fence this
        # local-only reset to the exact stored identity, including generations.
        return hashlib.sha256(b'damaged-remote:v1:' + json.dumps(cloud.persisted_fields(), sort_keys=True).encode()).hexdigest()
    if status.error:
        raise ClaimError(status.error)
    return remote._pairing_identity_fingerprint(remote._pairing_identity_from_cloud(resolved))


def _save(intent):
    write_atomic(gate.reset_intent_path(), json.dumps(intent, sort_keys=True))
    if intent.get('phase') in ('cloud', 'retire'):
        # The real marker is authoritative and already sealed. This optional
        # early veto is not what authorizes, performs or retires the reset.
        from vibe.permissions import _observe_health_owner
        _observe_health_owner(None)


_CLOUD_PHASES = ('cloud', 'repair', 'invalid_credential', 'ineligible')


def _read():
    from vibe import binding_unbind as unbind
    path = gate.reset_intent_path()
    if path.is_symlink() or not path.is_file():
        raise ClaimError('reset_repair_required')
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
        common = {'schema', 'operation', 'phase', 'source', 'target', 'instance', 'registry', 'identity_file', 'pairing_file'}
        schema = record.get('schema') if isinstance(record, dict) else None
        fields = set(record) - {'connection_file'} if isinstance(record, dict) else set()
        legacy = (type(schema) is int and schema == 1 and fields == common
                  and record['phase'] in _PHASES and isinstance(record['operation'], str)
                  and re.fullmatch('[0-9a-f]{32}', record['operation']))
        hosted_fields = common | {'root', 'accepted', 'was_requested'}
        hosted = (type(schema) is int and schema == 2
                  and hosted_fields <= fields <= hosted_fields | {'dispatched', 'host', 'release_at', 'direct_stop'}
                  and (record.get('direct_stop') is None or isinstance(record['direct_stop'], str)
                       and re.fullmatch('[0-9a-f]{32}', record['direct_stop']))
                  and type(record.get('dispatched', False)) is bool
                  and unbind.valid_host(record.get('host')) and unbind.valid_release(record.get('release_at'))
                  and record['phase'] in _CLOUD_PHASES + _PHASES and unbind.valid_operation(record['operation'])
                  and type(record['accepted']) is bool and type(record['was_requested']) is bool
                  and isinstance(record['root'], str) and re.fullmatch('[0-9a-f]{64}', record['root']))
        valid = ((legacy or hosted)
                 and (record.get('connection_file') is None or isinstance(record['connection_file'], str)
                      and re.fullmatch('[0-9a-f]{64}', record['connection_file']))
                 and all(isinstance(record[k], str) and re.fullmatch('[0-9a-f]{64}', record[k])
                         for k in ('source', 'target', 'registry'))
                 and all(record[k] is None or isinstance(record[k], str) and re.fullmatch('[0-9a-f]{64}', record[k])
                         for k in ('identity_file', 'pairing_file')) and isinstance(record['instance'], str))
    except (OSError, ValueError, RecursionError):
        valid = False
    if not valid:
        raise ClaimError('reset_repair_required')
    return record


def _blank(cloud):
    # Keep connector tuning, not credentials, direct grants, or a private issuer.
    return VibeCloudRemoteAccessConfig(**{name: getattr(cloud, name) for name in (
        'cloudflared_path', 'transport_protocol', 'auto_recovery', 'optimization_profile', 'edge_ip_version', 'edge_bind_address')})


def _file_stamp(path):
    """Identify even malformed enrollment files, without following links or saving their contents."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    digest = hashlib.sha256()
    digest.update(f'{info.st_dev}:{info.st_ino}:{info.st_mode}:{info.st_size}:{info.st_mtime_ns}:'.encode())
    if stat.S_ISREG(info.st_mode):
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(fd, 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if (not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened)):
                raise ClaimError('local_binding_changed')
            # File identity and mtime fence replacement even for oversized damaged records.
            digest.update(stream.read(65536))
    elif not stat.S_ISLNK(info.st_mode):
        raise ClaimError('reset_repair_required')
    return digest.hexdigest()


def _file_stamps():
    return {'identity_file': _file_stamp(local._identity_path()), 'pairing_file': _file_stamp(remote._pending_pairing_path())}


def _new_record(config):
    cloud = config.remote_access.vibe_cloud
    return {'source': _stamp(cloud), 'target': _stamp(_blank(cloud)), 'instance': cloud.instance_id,
            'registry': (_stamp(cloud) if resolve_remote_access(config)[1].state == 'needs_reentry'
                         else remote.device_binding(config)), **_file_stamps()}


def _damaged_candidate():
    from vibe import personal_claims
    from vibe.binding_unbind import root_stamp
    if gate.reset_in_progress():
        raise ClaimError('operation_in_progress')
    gate.check_rename_admission(clearing_damaged=True)
    cfg = local._config()
    _, status = resolve_remote_access(cfg)
    if status.state != 'needs_reentry' or not cfg.remote_access.vibe_cloud.instance_id:
        raise ClaimError(status.error or 'local_binding_changed')
    pending, error = remote._read_pending_pairing_record()
    if error or (pending and not remote._issuer_replay_refused(pending) and not personal_claims.unanswered(pending)):
        raise ClaimError('pairing_recovery_required')
    from storage.mobile_store import has_synced_health_data
    try:
        synced = has_synced_health_data()
    except Exception:
        # Do not under-warn or clear unreadable history on a guessed answer.
        raise ClaimError('private_storage_unavailable') from None
    return cfg, {'root': root_stamp(), 'has_synced_health_data': synced, **_new_record(cfg)}


def _admitted_reset(*, fresh: bool = False):
    if not fresh and getattr(gate._owner, 'key', None) == (os.path.realpath(paths.get_state_dir()), 'reset'):
        return gate.admitted('reset')
    return config_file_lock(before_lock=lambda: gate.admitted('reset'), fresh=fresh, release_config=True)


def damaged_snapshot():
    with config_file_lock(before_lock=lambda: gate.admitted('reset'), fresh=True):
        return _damaged_candidate()[1]


def reset_damaged(expected):
    with _admitted_reset(fresh=True):
        with remote._connector_lifecycle(timeout=0), config_file_lock():
            config, actual = _damaged_candidate()
            if actual != expected:
                raise ClaimError('local_binding_changed')
            _seal(config)
        from vibe.binding_recovery import _resume_reset
        return _resume_reset()


def _unbind_candidate(config):
    from vibe import binding_health, binding_unbind as unbind
    if gate.reset_in_progress():
        raise ClaimError('operation_in_progress')
    cloud = config.remote_access.vibe_cloud
    _, status = resolve_remote_access(config)
    if status.error:
        raise ClaimError(status.error)
    if not cloud.instance_id or not cloud.has_credential('instance_secret') or cloud.backend_url.rstrip('/') != 'https://avibe.bot':
        raise ClaimError('not_bound')
    if binding_health.rejected_at(config) is not None:
        raise ClaimError('binding_rejected')
    pending, error = remote._read_pending_pairing_record()
    if error or (pending and not remote._issuer_replay_refused(pending)):
        raise ClaimError('operation_in_progress')
    return {'root': unbind.root_stamp(), **_new_record(config)}


def unbind_snapshot():
    """Server-private preview evidence. Never serialize this as the confirmation token."""
    with _admitted_reset():
        gate.check_rename_admission()
        with config_file_lock():
            return _unbind_candidate(local._config())


def seal_unbind(expected):
    """Trusted adapters call only after authenticating and consuming explicit consent."""
    from uuid import uuid4
    with _admitted_reset():
        gate.check_rename_admission()
        with remote._connector_lifecycle(timeout=0), config_file_lock():
            current = _unbind_candidate(local._config())
            if current != expected:
                raise ClaimError('local_binding_changed')
            from vibe import binding_unbind
            record = {**current, 'schema': 2, 'operation': str(uuid4()), 'phase': 'cloud',
                      'accepted': False, 'dispatched': False,
                      'host': binding_unbind.host_of(local._config()),
                      'was_requested': remote._connector_requested_path().is_file()}
            _save(record)
            return record['operation']


def stop_sealed_unbind():
    with _admitted_reset():
        with config_file_lock():
            cfg = local._config()
            record = _read()
            if record['phase'] != 'cloud':
                raise ClaimError('operation_in_progress')
            _verify_stage(record, cfg)
        # Sealed means accepted. If this stop fails, the worker stops again before any send.
        try:
            _remember_direct_stop(record, remote._stop_direct_lifecycle_before_pairing_discard(cfg))
            remote.stop(cfg)
        except Exception:
            pass
        return {'state': 'unbinding'}


def _remember_direct_stop(record, token):
    """Journal the direct-path stop this unbind made, so any later process undoes only that one."""
    if not isinstance(token, str) or record.get('direct_stop') == token:
        return
    with config_file_lock():
        if _read() != record:
            raise ClaimError('local_binding_changed')
        record['direct_stop'] = token
        _save(record)


def accept_unbind(expected):
    """Seal and quiesce locally under one admission; the scheduled worker owns all hosted I/O."""
    with _admitted_reset():
        seal_unbind(expected)
        return stop_sealed_unbind()


def _seal(config, *, replace=False):
    """Caller owns reset admission and the config lock after verifying consent."""
    if gate.reset_in_progress() != replace:
        raise ClaimError('operation_in_progress')
    record = {**_new_record(config), 'schema': 1, 'operation': secrets.token_hex(16), 'phase': 'retire'}
    _save(record)
    return record


def _verify_stage(record, config):
    if record.get('schema') == 2:
        from vibe.binding_unbind import root_stamp
        if record['root'] != root_stamp() or record['phase'] == 'repair':
            raise ClaimError('reset_repair_required')
    fingerprint = _stamp(config.remote_access.vibe_cloud)
    allowed = ({record['source']} if record['phase'] in ('retire', *_CLOUD_PHASES) else {record['source'], record['target']}
               if record['phase'] == 'clear' else {record['target']})
    if fingerprint not in allowed:
        raise ClaimError('local_binding_changed')
    for key, actual in _file_stamps().items():
        if record['phase'] in ('retire', 'clear', *_CLOUD_PHASES):
            matches = actual == record[key]
        elif record['phase'] == 'artifacts':
            matches = actual is None or actual == record[key]  # Crash partway through unlink.
        else:
            matches = actual is None
        if not matches:
            raise ClaimError('local_binding_changed')


def _repair_reason(config):
    try:
        record = _read()
    except ClaimError:
        return 'reset_record_damaged'
    try:
        _verify_stage(record, config)
    except ClaimError:
        if record['schema'] == 2:
            return 'unbind_requires_attention'
        allowed = ({record['source']} if record['phase'] in ('retire', *_CLOUD_PHASES) else {record['source'], record['target']}
                   if record['phase'] == 'clear' else {record['target']})
        try:
            stamp = _stamp(config.remote_access.vibe_cloud)
        except ClaimError as exc:
            return exc.code
        return 'binding_changed' if stamp not in allowed else 'files_changed'
    return None


def _advance(record, *, open_source=None):
    from core import device_channel_release, mail, mail_names
    from storage import device_registry
    from storage.models import (instance_address_clearings, instance_address_clearing_receipts,
                                mail_addresses, mail_changes, mail_decisions, mail_friend_work, mail_friends, mail_held, mail_known, mail_open_limits,
                                mail_outbox,
                                mail_peer_refs, mail_pins, mail_retired_keys, mail_sending,
                                remote_access_authorizations, remote_device_passkey_asks, remote_device_passkeys,
                                remote_device_sessions, state_meta)
    from sqlalchemy import select
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.mobile_store import MobileStore, mobile_store_path
    from vibe import binding_health, instance_address, personal_claims
    from vibe.account_session_revoke import pairing_epoch

    phase = record['phase']
    with config_file_lock():
        cfg = local._config()
        _verify_stage(record, cfg)
    if phase == 'retire':
        ensure_sqlite_state()
        if os.name == 'nt':
            from vibe.internal_client import retire_windows_sources
            from storage.vault_service import SourceError
            try:
                retire_windows_sources()
            except (SourceError, OSError):
                raise ClaimError('reset_in_progress') from None
        instance_address.drain_for_reset()
        remote._stop_direct_lifecycle_before_pairing_discard(cfg)
        from vibe.direct_certificates import discard_direct_certificates
        discard_direct_certificates()
        if not remote.stop(cfg).get('ok'):
            raise ClaimError('reset_in_progress')  # transient failure; the same sealed phase can retry
        # Explicit reset detaches this entire data root, not just the instance ID
        # still readable in its config. In particular repair can start after clear.
        with mail.transaction(get_cached_sqlite_engine()) as conn:
            generations = {binding for column in (remote_device_sessions.c.binding, remote_device_passkeys.c.binding, remote_device_passkey_asks.c.binding)
                           for binding in conn.scalars(select(column).distinct())}
            conn.execute(remote_access_authorizations.delete())
            # A session may have expired (and been pruned) before this whole-root reset.
            # After the first write: an optional step needs the transaction it must not lose.
            from storage import device_proofs
            device_proofs.end(conn, int(time.time()))
            conn.execute(state_meta.delete().where(state_meta.c.key.in_(("mail.exchange", mail_names.OUTSIDE_WORD, mail_names.SENDING_WORD, mail_names.WAITS))
                                                   | state_meta.c.key.startswith(mail_names.SEEN, autoescape=True)
                                                   | state_meta.c.key.startswith(mail_names.OPENING, autoescape=True)))
            # A new pairing must not inherit correspondents, wire references
            # or delivery work. Replay decisions follow the key in artifacts.
            # Keep a detached receipt with the local history, never an address,
            # key, binding or retry payload. A replay of reset is idempotent.
            if mail_names.close_mailbox(conn, None, mail._now()):
                conn.execution_options(mailboxes_changed=True)
            mail.outbox_end(conn, mail_outbox.c.state.in_(mail.NOT_GONE), "pairing_reset")
            conn.execute(mail_outbox.update().where(mail_outbox.c.backend_origin.is_not(None)).values(
                backend_origin=None, local_instance_id=None, peer_json=None, target_id=None,
                wire_parent=None, wire_thread=None, request=None, receipt=None))
            for table in (mail_addresses, mail_changes, mail_friend_work, mail_friends, mail_held, mail_known, mail_open_limits,
                          mail_peer_refs, mail_pins, mail_retired_keys, mail_sending):
                deletion = table.delete()
                if table is mail_friend_work:
                    # Preserve only anonymous local letter expiry. References
                    # to the old pairing are still cleared in this transaction.
                    deletion = deletion.where((table.c.kind != "quiet") | (table.c.backend_origin != "")
                                              | (table.c.local_instance_id != ""))
                removed = conn.execute(deletion)
                if table in (mail_friends, mail_friend_work) and removed.rowcount:
                    conn.execution_options(mail_friends_changed=True)
        for generation in generations | {record['registry']}:
            epoch = pairing_epoch(cfg) if generation == record['registry'] else None
            device_registry.retire_binding(generation, epoch=epoch, now=int(time.time()))
    elif phase == 'clear':
        with remote._connector_lifecycle(timeout=0), config_file_lock():
            cfg = local._config()
            _verify_stage(record, cfg)
            from vibe.connection_settings import journal
            # On replay of an already published config, never capture a newer
            # journal. A reset of an already blank config uses the saved token.
            if _stamp(cfg.remote_access.vibe_cloud) == record['source']:
                if epoch := pairing_epoch(cfg):
                    device_registry.retire_binding(record['registry'], epoch=epoch, now=int(time.time()))
                version, pins = journal.for_binding_cutover(cfg)
                if record['source'] != record['target'] or 'connection_file' not in record:
                    record['connection_file'] = version
                    _save(record)
                cleared = _blank(cfg.remote_access.vibe_cloud)
                for field, restored in pins.items():
                    setattr(cleared, field, restored)
                base = copy.deepcopy(cfg)
                cfg.remote_access.vibe_cloud = cleared
                with SystemSecretStore().publishing(base, cfg, {item.key: None for item in REMOTE_FIELDS}):
                    cfg.save()
            # A replay after the blank settings were committed skips publication.
            SystemSecretStore().retire_signers()
            from vibe import tunnel_renewal
            if tunnel_renewal.ENABLED:
                tunnel_renewal.retire()
            journal.retire_version(record.get('connection_file'))
    elif phase == 'artifacts':
        from core import binding_notice
        from vibe import remote_login_agent
        from vibe.browser_channel_identity import _key_path as browser_key_path
        from vibe.mail_identity import mail_key_path

        with config_file_lock():
            cfg = local._config()
            _verify_stage(record, cfg)
            for path in (remote._pending_pairing_path(), personal_claims._marker(), personal_claims._marker(True),
                         binding_health._path(), local._identity_path(), browser_key_path(), mail_key_path(),
                         binding_notice._path(), remote_login_agent._path()):
                path.unlink(missing_ok=True)
            for path in mail_key_path().parent.glob("mail-key-list-*"):  # Public, only large: no reset waits for it.
                with suppress(OSError):
                    path.unlink()
            # Never forget admissions while their receive key still exists.
            # Both steps replay under the same sealed reset: even a crash after
            # unlink cannot admit a new pairing before this commit succeeds.
            with get_cached_sqlite_engine().begin() as conn:
                conn.execute(mail_decisions.delete())
    elif phase == 'address':
        instance_address._state_path().unlink(missing_ok=True)
        with get_cached_sqlite_engine().begin() as conn:
            conn.execute(instance_address_clearing_receipts.delete())
            conn.execute(instance_address_clearings.delete())
    elif phase == 'health':
        if device_channel_release.SHIPS_V1:
            from storage.device_pool_erase import reset_pool
            from storage.lock import MigrationLockTimeout
            try:
                reset_pool(record)
            except (OSError, MigrationLockTimeout):
                # The sealed phase still excludes pairing. Resume may recognize
                # a completed rename, but never infer it from unreadable Health.
                raise ClaimError('reset_repair_required') from None
        else:
            _released_reset_health(device_channel_release, MobileStore, mobile_store_path)
    elif phase == 'done':
        if record['schema'] == 2:
            from vibe import binding_unbind
            binding_unbind.save_result(record['target'], 'unbound', host=record.get('host'),
                                       release_at=record.get('release_at'))
        gate.reset_intent_path().unlink()
        return False
    else:
        raise ClaimError('reset_repair_required')
    record['phase'] = _PHASES[_PHASES.index(phase) + 1]
    _save(record)
    return True


def _released_reset_health(release, store, path):
    try:
        os.lstat(path())
        present = True
    except FileNotFoundError:
        present = False
    except OSError:
        raise ClaimError('reset_repair_required') from None
    if release.SHIPS_V1:
        from storage.device_health_retirement import erase
        if not erase(caller='binding-reset').get('purged'):
            raise ClaimError('reset_repair_required')
    elif present and not store(existing_only=True).revoke(caller='binding-reset').get('purged'):
        raise ClaimError('reset_repair_required')


def _require_local_terminal():
    from core.caller_context import started_by_avibe
    from vibe.authorization import current_invocation_authority
    from vibe.cli import _cli_invocation_authority
    from vibe.ui_request_context import has_request_context

    if (current_invocation_authority() is not None or has_request_context() or _cli_invocation_authority() is not None
            or started_by_avibe() or not sys.stdin.isatty() or not sys.stdout.isatty()):
        raise ClaimError('local_operator_required')


def _cli_snapshot():
    if gate.reset_in_progress():
        raise ClaimError('operation_in_progress')
    config = local._config()
    cloud = config.remote_access.vibe_cloud
    files = _file_stamps()
    if not any((cloud.instance_id, cloud.has_any_credential(), cloud.client_id,
                files['identity_file'], files['pairing_file'])):
        raise ClaimError('not_bound')
    from vibe.binding_recovery import _pair_reason
    record, error = remote._read_pending_pairing_record()
    if _pair_reason(record, error, config) == 'exact_replay_pending':
        raise ClaimError('pairing_recovery_required')
    return config, (_stamp(cloud), files)


def reset_interactively(*, confirm, repair=False):
    """CLI adapter only. A trusted prompt returns literal True after explicit consent.

    Do not hold a config lock across input, or accept a serialized confirmation
    from an HTTP/Harness caller. Recheck the generation and both authorities
    before sealing. The ordinary link claim is a separate, later operation.
    """
    _require_local_terminal()
    if not callable(confirm):
        raise ClaimError('invalid_request')
    if repair:
        from vibe.binding_recovery import _repair
        return _repair(confirm=confirm, keep_pairing=False)
    with _admitted_reset(), config_file_lock():
        _, before = _cli_snapshot()
    try:
        decision = confirm()
    except (EOFError, KeyboardInterrupt):
        decision = False
    if decision is not True:
        return {'state': 'declined'}
    _require_local_terminal()
    with _admitted_reset():
        with config_file_lock():
            cfg, after = _cli_snapshot()
            if before != after:
                raise ClaimError('local_binding_changed')
            _seal(cfg)
        from vibe.binding_recovery import _resume_reset
        return _resume_reset()


def dispatch_evidence():
    """What a terminal may say about an unbind request this computer made. Read-only.

    ``received``: avibe.bot answered the exact pending receipt. ``maybe_sent``: a
    send may have happened without an exact answer. None: none was sent, or no
    hosted unbind is recorded. Never a reason to resend or to clear anything.
    """
    try:
        record = _read()
    except ClaimError:
        return None
    if record['schema'] != 2:
        return None
    if record['accepted']:
        return 'received'
    return 'maybe_sent' if record.get('dispatched', True) else None


def unbind_interactively(*, confirm):
    """Terminal "bind as a new computer" on a bound computer: delete first.

    The question is asked with no lock held. The answer seals the same hosted
    intent as the page, then one bounded attempt runs here; later attempts belong
    to the scheduled worker. Raises ``binding_rejected``/``not_bound`` before
    asking when this computer has no deletable binding (the caller keeps D1).
    """
    _require_local_terminal()
    if not callable(confirm):
        raise ClaimError('invalid_request')
    with _admitted_reset():
        gate.check_rename_admission()
        with config_file_lock():
            expected = _unbind_candidate(local._config())
    try:
        decision = confirm()
    except (EOFError, KeyboardInterrupt):
        decision = False
    if decision is not True:
        return {'state': 'declined'}
    _require_local_terminal()
    with _admitted_reset():
        accept_unbind(expected)
        operation = _read()['operation']
        from vibe.binding_recovery import _resume_reset
        view = _resume_reset()
    return {**view, 'operation': operation}


def reset_after_refusal_interactively(operation, *, confirm):
    """The separate local-only consent after this run's exact 401. Sends nothing."""
    from vibe import binding_unbind
    _require_local_terminal()
    with _admitted_reset(), config_file_lock():
        if binding_unbind.last_result(local._config(), operation=operation) != {
                'state': 'not_unbound', 'reason_code': 'invalid_credential'}:
            raise ClaimError('local_binding_changed')
    # reset_interactively re-snapshots the generation around the question.
    return reset_interactively(confirm=confirm)


def reset_local_only_interactively(*, confirm):
    """Local TTY escape, never an issuer request or an ordinary claim start."""
    _require_local_terminal()
    if not gate.reset_in_progress():
        return reset_interactively(confirm=confirm)
    from vibe.binding_recovery import _repair, _resume_reset
    with _admitted_reset():
        try:
            record = _read()
            with config_file_lock():
                _verify_stage(record, local._config())
        except ClaimError:
            pass  # Invalid or stale intent needs a fresh, independently scoped TTY decision.
        else:
            if record['phase'] in _PHASES:
                # Consent is already durable; these phases cannot issue a cloud request.
                return _resume_reset()
    return _repair(confirm=confirm, keep_pairing=False, allow_cloud=True)


def _resume_cloud(record):
    """One dispatch under reset admission, without a config or SQLite lock during I/O."""
    from vibe import binding_unbind
    with config_file_lock():
        cfg = local._config()
        if resolve_remote_access(cfg)[1].error:
            return {'state': 'unbinding'}
        _verify_stage(record, cfg)
    _remember_direct_stop(record, remote._stop_direct_lifecycle_before_pairing_discard(cfg))
    if not remote.stop(cfg).get('ok'):
        return {'state': 'unbinding'}
    if record.get('dispatched') is False:
        with config_file_lock():
            if _read() != record:
                raise ClaimError('local_binding_changed')
            record['dispatched'] = True  # Before the first byte: from now on it may have been sent.
            _save(record)
    result = binding_unbind.send_original(cfg, record['operation'], accepted=record['accepted'])
    outcome, release_at = result if isinstance(result, tuple) else (result, None)
    with config_file_lock():
        if _read() != record:
            raise ClaimError('local_binding_changed')
        _verify_stage(record, local._config())
        if outcome == 'retry':
            return {'state': 'unbinding'}
        if outcome == 'pending':
            if not record['accepted']:
                record['accepted'] = True
                _save(record)
            return {'state': 'unbinding'}
        if outcome == 'unbound':
            record['release_at'] = release_at  # Frozen with the receipt; a replay returns the same value.
        record['phase'] = {'unbound': 'retire', 'ineligible': 'ineligible',
                           'invalid_credential': 'invalid_credential'}.get(outcome, 'repair')
        _save(record)
    return None


def _finish_denial(record):
    from vibe import binding_unbind as unbind
    with remote._connector_lifecycle(timeout=0), config_file_lock():
        if record != _read() or record['accepted']:
            raise ClaimError('reset_repair_required')
        _verify_stage(record, local._config())
        request = remote._connector_requested_path()
        if record['was_requested']:
            request.parent.mkdir(parents=True, exist_ok=True)
            request.touch(exist_ok=True)
        else:
            request.unlink(missing_ok=True)
        reason = record['phase']
        unbind.save_result(record['source'], 'not_unbound', reason, operation=record['operation'])
        gate.reset_intent_path().unlink()
        cfg = local._config()
    # A token from before a UI restart matches nothing there, and releases nothing.
    remote._release_direct_lifecycle_after_refused_change(cfg, record.get('direct_stop'))
    return {'state': 'not_unbound', 'reason_code': reason, 'operation': record['operation']}


def resume(*, open_source=None):
    """Only replay a previously sealed intent. Absence is not authorization."""
    from storage.device_legacy_provider import serving_resolver
    open_source = serving_resolver(open_source)
    with _admitted_reset():
        record = _read()
        if record['phase'] == 'cloud':
            waiting = _resume_cloud(record)
            if waiting is not None:
                return waiting
        if record['phase'] in ('ineligible', 'invalid_credential'):
            return _finish_denial(record)
        while _advance(record, **({'open_source':open_source} if open_source is not None else {})):
            pass
        return {'state': 'unpaired'}
