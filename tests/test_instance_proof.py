"""A single-value fixture alone cannot detect proof/name swaps on the wire or in local identity."""
import ast
from collections import Counter
from pathlib import Path

import pytest

from config.v2_config import V2Config
from core.handlers import device_prompt_cache
from tests.test_remote_system_credentials import paired, seal  # noqa: F401
from tests.test_system_secrets import custody  # noqa: F401
from vibe import system_secrets as system
from vibe.account_session_revoke import pairing_epoch


def test_only_resolved_snapshots_can_prove_the_binding(paired):
    before = paired.remote_access.vibe_cloud.runtime_credentials()
    sealed = seal(paired)
    for config in (sealed, V2Config.read_network()):
        cloud = config.remote_access.vibe_cloud
        with pytest.raises(system.RemoteCredentialUnavailable):
            system.instance_proof(cloud)
        assert system.request_credentials(cloud) == before
        assert system.instance_proof(system.require_remote_access(config)) == before[2]
    assert system.request_credentials(paired.remote_access.vibe_cloud) == before
    sealed.remote_access.vibe_cloud.enabled = False
    assert system.request_credentials(sealed.remote_access.vibe_cloud) is None


def test_speech_files_prompts_by_config_not_by_what_was_sent(paired):
    from core.audio_asr import AudioAsrRuntimeConfig

    base, instance, _ = paired.remote_access.vibe_cloud.runtime_credentials()
    runtime = AudioAsrRuntimeConfig(base, instance, 'transport-only')
    assert device_prompt_cache.scope(paired, runtime)[-1] == pairing_epoch(paired)
    assert runtime.device_secret not in repr(runtime)


def test_device_secret_header_sites():
    root = Path(__file__).resolve().parents[1]
    headers = Counter()
    for package in ('config', 'core', 'modules', 'storage', 'vibe'):
        for path in (root / package).rglob('*.py'):
            source = path.read_text(encoding='utf-8')
            if 'x-vibe-device-secret' not in source.lower():
                continue
            for node in ast.walk(ast.parse(source, filename=str(path))):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and 'x-vibe-device-secret' in node.value.lower():
                    headers[path.relative_to(root).as_posix()] += 1
    assert headers == Counter('''
        core/audio_asr.py core/audio_asr.py core/handlers/device_realtime.py core/handlers/device_voice.py
        core/mail_relay.py vibe/account_session_revoke.py vibe/binding_health.py vibe/binding_unbind.py
        vibe/browser_account_transport.py vibe/permissions.py vibe/project_access_sync.py
        vibe/remote_access.py vibe/remote_access.py vibe/tunnel_renewal.py
    '''.split()), 'Send only the proof from instance_proof / request_credentials and add the wire site here.'
