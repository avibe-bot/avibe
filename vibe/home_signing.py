"""Local custody for the instance's direct statement. Only public bytes leave the worker."""

from __future__ import annotations

import json
from base64 import urlsafe_b64encode

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from config.atomic_io import read_snapshot, write_atomic
from config.credential_fields import HOME_SIGNING_KEY, valid_generation
from config.v2_config import V2Config, VibeCloudRemoteAccessConfig, config_file_lock, config_recovery_refusal
from vibe import binding_admission
from vibe.home_statement import Statement, verify
from vibe.system_secrets import SystemSecretStore


def _can_seal(store: SystemSecretStore) -> bool:
    from vibe import api

    return store.allow_remote_access_sealing and api.avault_supports_system_secrets()


def _binding(cloud: VibeCloudRemoteAccessConfig) -> str | None:
    from vibe.account_session_revoke import pairing_epoch

    if not cloud.instance_id:
        return None
    epoch = pairing_epoch(cloud)
    if not epoch:
        raise ValueError('binding unavailable')
    return epoch


def _record(store: SystemSecretStore) -> bytes | None:
    try:
        return read_snapshot(store.signer_record)
    except FileNotFoundError:
        return None


def _current(store: SystemSecretStore, expected: VibeCloudRemoteAccessConfig) -> V2Config | None:
    live = V2Config.load(store.config_path, recover=False)
    if (live.has_saved_binding or config_recovery_refusal(live, 'remote_access')
            or live.remote_access.vibe_cloud != expected or not SystemSecretStore().allow_remote_access_sealing):
        return None
    return live


def _backup(store: SystemSecretStore, candidate: V2Config, previous: bytes, binding: str | None) -> str | None:
    """Only settings with both signer fields absent may consult this copy."""
    try:
        record = json.loads(previous)
        generation = record['generation']
        if record['binding'] == binding and valid_generation(generation):
            cloud = candidate.remote_access.vibe_cloud
            cloud.home_signing_key_ref = HOME_SIGNING_KEY.key
            cloud.home_signing_key_generation = generation
            _open_key(store, candidate)
            return generation
    except (KeyError, ValueError, TypeError, RecursionError):
        pass  # No usable backup for this binding.
    return None


def _tidy(store: SystemSecretStore, generation: str, binding: str | None) -> None:
    marker = json.dumps({'binding': binding, 'generation': generation}).encode()
    if _record(store) != marker:
        write_atomic(store.signer_record, marker)
    store.retire_signers(generation)


def _create(store: SystemSecretStore, expected: VibeCloudRemoteAccessConfig, *, automatic: bool = False) -> bool:
    """Prepare outside the lock, then recheck both settings and backup at publication."""
    binding = _binding(expected)
    previous = _record(store)
    restore = None
    if automatic and previous is not None:
        candidate = _current(store, expected)
        if candidate is None:
            return False
        restore = _backup(store, candidate, previous, binding)

    # Never put even a temporary plaintext or a mask on a config object.
    prepared = {} if restore else store.prepare({HOME_SIGNING_KEY.key: Ed25519PrivateKey.generate().private_bytes_raw().hex()})
    with binding_admission.admitted('credential_migration'), config_file_lock(store.config_path):
        live = _current(store, expected)
        if live is None or _record(store) != previous:
            return False
        if restore:
            live.remote_access.vibe_cloud.home_signing_key_ref = HOME_SIGNING_KEY.key
            live.remote_access.vibe_cloud.home_signing_key_generation = restore
            live.save(store.config_path)
            _tidy(store, restore, binding)
            return True
        if automatic:
            # Nothing in settings or the backup names a usable key.
            store.retire_signers()
            previous = None
        with store.publishing(live, live, prepared):
            marker = {'binding': binding, 'generation': live.remote_access.vibe_cloud.home_signing_key_generation}
            try:
                write_atomic(store.signer_record, json.dumps(marker))
                live.save(store.config_path)
            except BaseException:
                # A save can be interrupted after commit. Follow the same commit
                # point as envelope cleanup rather than reverting a published key.
                if not store._names_any(prepared):
                    if previous is None:
                        store.signer_record.unlink(missing_ok=True)
                    else:
                        write_atomic(store.signer_record, previous)
                raise
    return True


def _open_key(store: SystemSecretStore, config: V2Config) -> Ed25519PrivateKey:
    seed = store.resolve(config, fields=(HOME_SIGNING_KEY,)).values[HOME_SIGNING_KEY.key]
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(seed))


def _sign(store: SystemSecretStore, config: V2Config, statement: Statement | None) -> dict[str, str] | None:
    # Even without an endpoint, a named key must open before we may tidy its siblings.
    key = _open_key(store, config)
    instance = config.remote_access.vibe_cloud.instance_id
    if statement is None or statement.instance_id != instance:
        return None
    public_key = urlsafe_b64encode(key.public_key().public_bytes_raw()).decode('ascii').rstrip('=')
    signed = statement.sign(key)
    checked = verify(signed, public_key=public_key, instance_id=instance, now=statement.issued_at)
    return signed if checked and checked.fields == statement else None


def refresh(cloud: VibeCloudRemoteAccessConfig, statement: Statement | None) -> dict[str, str] | None:
    """First eligible observation creates the key. Only an unnamed key may be created automatically."""
    try:
        store = SystemSecretStore()
        if not _can_seal(store) or binding_admission.reset_in_progress():
            return None
        if cloud.home_signing_key_ref is None and cloud.home_signing_key_generation is None:
            _create(store, cloud, automatic=True)
            return None  # The config observer will see the committed generation.
        config = _current(store, cloud)
        if config is None:
            return None
        signed = _sign(store, config, statement)
        binding = _binding(cloud)
        # Custody ran outside the lock. Only the still-current config can name
        # a generation to keep, regardless of what an interrupted writer recorded.
        with binding_admission.admitted('credential_migration'), config_file_lock(store.config_path):
            if _current(store, cloud) is not None:
                _tidy(store, cloud.home_signing_key_generation, binding)
                return signed
    except Exception:
        pass  # Optional; never send credential or provider text to logs or an asyncio exception.
    return None


def new_key() -> int:
    from vibe.remote_allow import by_hand

    if not by_hand('new-key'):
        return 1
    try:
        store = SystemSecretStore()
        if not _can_seal(store):
            print('This computer cannot make a new key now. Nothing was changed.')
            return 1
        cloud = V2Config.load(store.config_path, recover=False).remote_access.vibe_cloud
        answer = input("Your devices can use this computer's key to recognise it. This makes a new key. "
                       "A device that remembers the old one will no longer recognise this computer. "
                       "Type NEW KEY in capitals to go on, or press Enter to change nothing: ")
    except (KeyboardInterrupt, EOFError):
        print()
        answer = ''
    except Exception:
        print('The key could not be replaced. Nothing was changed.')
        return 1
    if answer != 'NEW KEY':
        print('Nothing was changed.')
        return 1
    try:
        changed = _create(store, cloud)
    except (Exception, KeyboardInterrupt):
        print('It is not certain whether the key was replaced. To be sure, run vibe remote new-key again.')
        return 1
    if not changed:
        print('The key could not be replaced. Nothing was changed.')
        return 1
    print('This computer has a new key.')
    return 0
