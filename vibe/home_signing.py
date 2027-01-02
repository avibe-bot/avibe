"""Local custody for the instance's direct statement. Only public bytes leave the worker."""

from __future__ import annotations

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from config.credential_fields import HOME_SIGNING_KEY
from config.v2_config import V2Config, VibeCloudRemoteAccessConfig, config_file_lock
from vibe import binding_admission
from vibe.home_statement import Statement
from vibe.system_secrets import SystemSecretStore


def _can_seal(store: SystemSecretStore) -> bool:
    from vibe import api

    return store.allow_remote_access_sealing and api.avault_supports_system_secrets()


def _create(store: SystemSecretStore, expected: VibeCloudRemoteAccessConfig) -> bool:
    # Never put even a temporary plaintext or a mask on a config object.
    prepared = store.prepare({HOME_SIGNING_KEY.key: Ed25519PrivateKey.generate().private_bytes_raw().hex()})
    with binding_admission.admitted('credential_migration'), config_file_lock(store.config_path):
        live = V2Config.load(store.config_path, recover=False)
        if (live.has_saved_binding or live.remote_access.vibe_cloud != expected
                or not SystemSecretStore().allow_remote_access_sealing):
            return False
        with store.publishing(live, live, prepared):
            live.save(store.config_path)
    return True


def refresh(cloud: VibeCloudRemoteAccessConfig, statement: Statement | None) -> dict[str, str] | None:
    """First eligible observation creates the key. Only an unnamed key may be created automatically."""
    try:
        store = SystemSecretStore()
        if not _can_seal(store) or binding_admission.reset_in_progress():
            return None
        if cloud.home_signing_key_ref is None and cloud.home_signing_key_generation is None:
            _create(store, cloud)
            return None  # The config observer will see the committed generation.
        if statement is None or statement.instance_id != cloud.instance_id:
            return None
        config = V2Config.load(store.config_path, recover=False)
        if config.has_saved_binding or config.remote_access.vibe_cloud != cloud:
            return None
        result = store.resolve(config, fields=(HOME_SIGNING_KEY,))
        seed = result.values.get(HOME_SIGNING_KEY.key)
        if not seed:
            return None
        signed = statement.sign(Ed25519PrivateKey.from_private_bytes(bytes.fromhex(seed)))
        # Custody ran without the config lock. Do not export an obsolete result.
        if (V2Config.load(store.config_path, recover=False).remote_access.vibe_cloud == cloud
                and SystemSecretStore().allow_remote_access_sealing and not binding_admission.reset_in_progress()):
            return signed
    except Exception:
        pass  # Optional; never send credential or provider text to logs or an asyncio exception.
    return None


def new_key() -> int:
    from vibe.remote_allow import by_hand

    if not by_hand():
        return 1
    try:
        store = SystemSecretStore()
        if not _can_seal(store):
            print('This computer keeps no key yet.')
            return 1
        cloud = V2Config.load(store.config_path, recover=False).remote_access.vibe_cloud
        answer = input("This replaces this computer's key. Devices that remember this computer will stop recognising it "
                       "until they are confirmed here again. Type NEW KEY to go on: ")
        if answer == 'NEW KEY' and _create(store, cloud):
            print('This computer has a new key.')
            return 0
    except (Exception, KeyboardInterrupt):
        pass
    print('Nothing was changed.')
    return 1
