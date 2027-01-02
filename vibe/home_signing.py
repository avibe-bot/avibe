"""Local custody for the instance's direct statement. Only public bytes leave the worker."""

from __future__ import annotations

import json
import re
from base64 import urlsafe_b64encode

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from config.atomic_io import read_snapshot, write_atomic
from config.credential_fields import HOME_SIGNING_KEY, valid_generation
from config.v2_config import V2Config, VibeCloudRemoteAccessConfig, config_file_lock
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


def _create(store: SystemSecretStore, expected: VibeCloudRemoteAccessConfig, *, automatic: bool = False) -> bool:
    """A save by an older release drops unknown settings. Restore only the same issuer pairing."""
    binding = _binding(expected)
    previous = _record(store)
    restore = None
    if automatic:
        if previous is None:
            if any(store.signer_envelopes()):
                return False  # No reliable name for an existing envelope.
        else:
            record = json.loads(previous)
            generation, epoch = record['generation'], record['binding']
            if not valid_generation(generation) or (epoch is not None and not re.fullmatch('[0-9a-f]{64}', epoch)):
                return False
            if epoch == binding:
                # Never adopt a missing, damaged or unopenable generation. Do not hold
                # the settings lock while opening the envelope.
                candidate = V2Config.load(store.config_path, recover=False)
                cloud = candidate.remote_access.vibe_cloud
                if cloud != expected:
                    return False
                cloud.home_signing_key_ref = HOME_SIGNING_KEY.key
                cloud.home_signing_key_generation = generation
                _open_key(store, candidate)
                restore = generation

    # Never put even a temporary plaintext or a mask on a config object.
    prepared = {} if restore else store.prepare({HOME_SIGNING_KEY.key: Ed25519PrivateKey.generate().private_bytes_raw().hex()})
    with binding_admission.admitted('credential_migration'), config_file_lock(store.config_path):
        live = V2Config.load(store.config_path, recover=False)
        if (live.has_saved_binding or live.remote_access.vibe_cloud != expected or _record(store) != previous
                or not SystemSecretStore().allow_remote_access_sealing):
            return False
        if restore:
            live.remote_access.vibe_cloud.home_signing_key_ref = HOME_SIGNING_KEY.key
            live.remote_access.vibe_cloud.home_signing_key_generation = restore
            live.save(store.config_path)
            return True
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


def _sign(store: SystemSecretStore, config: V2Config, statement: Statement) -> tuple[str, dict[str, str]]:
    """Return only the local public key and signed wire."""
    key = _open_key(store, config)
    public_key = urlsafe_b64encode(key.public_key().public_bytes_raw()).decode('ascii').rstrip('=')
    return public_key, statement.sign(key)


def refresh(cloud: VibeCloudRemoteAccessConfig, statement: Statement | None) -> dict[str, str] | None:
    """First eligible observation creates the key. Only an unnamed key may be created automatically."""
    try:
        store = SystemSecretStore()
        if not _can_seal(store) or binding_admission.reset_in_progress():
            return None
        if cloud.home_signing_key_ref is None and cloud.home_signing_key_generation is None:
            _create(store, cloud, automatic=True)
            return None  # The config observer will see the committed generation.
        if statement is None or statement.instance_id != cloud.instance_id:
            return None
        config = V2Config.load(store.config_path, recover=False)
        if config.has_saved_binding or config.remote_access.vibe_cloud != cloud:
            return None
        public_key, signed = _sign(store, config, statement)
        # Validate the wire against the local key and the exact snapshot requested by
        # the lifecycle. The lifecycle checks the clock again when publishing it.
        checked = verify(signed, public_key=public_key, instance_id=cloud.instance_id, now=statement.issued_at)
        if checked is None or checked.fields != statement:
            return None
        # Custody ran without the config lock. Do not export an obsolete result.
        if (V2Config.load(store.config_path, recover=False).remote_access.vibe_cloud == cloud
                and SystemSecretStore().allow_remote_access_sealing and not binding_admission.reset_in_progress()):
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
