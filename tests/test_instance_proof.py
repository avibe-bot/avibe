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


@pytest.fixture(scope='module')
def sources():
    root = Path(__file__).resolve().parents[1]
    trees = {}
    for package in ('config', 'core', 'modules', 'storage', 'vibe'):
        for path in (root / package).rglob('*.py'):
            source = path.read_text(encoding='utf-8')
            if any(word in source.lower() for word in ('instance_secret', 'runtime_credentials',
                                                       'x-vibe-device-secret', 'pairing_epoch_for_identity')):
                trees[path.relative_to(root).as_posix()] = ast.parse(source, filename=str(path))
    return trees


def test_senders_do_not_take_a_filing_name(sources):
    # Review new wire sites, including low-level clients handed their proof by a caller.
    headers = Counter()
    # Inventory the remaining local uses, not a blanket exemption for their modules.
    names = Counter()
    for path, tree in sources.items():
        parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and 'x-vibe-device-secret' in node.value.lower():
                headers[path] += 1
            if not isinstance(node, ast.Attribute) or node.attr not in ('instance_secret', 'runtime_credentials'):
                continue
            parent = parents[node]
            while isinstance(parent, (ast.UnaryOp, ast.BoolOp)):
                parent = parents[parent]
            if isinstance(parent, ast.If):  # Presence check, never a value passed to a sender.
                continue
            while not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
                parent = parents[parent]
            names[f'{path}:{getattr(parent, "name", "?")}'] += 1
    assert headers == Counter('''
        core/audio_asr.py core/audio_asr.py core/handlers/device_realtime.py core/handlers/device_voice.py
        core/mail_relay.py vibe/account_session_revoke.py vibe/binding_health.py vibe/binding_unbind.py
        vibe/browser_account_transport.py vibe/permissions.py vibe/project_access_sync.py
        vibe/remote_access.py vibe/remote_access.py vibe/tunnel_renewal.py
    '''.split())
    assert names == Counter('''
        config/v2_config.py:runtime_credentials config/v2_config.py:has_any_credential
        config/v2_config.py:_plaintext_credentials config/v2_config.py:from_config
        vibe/system_secrets.py:instance_proof vibe/system_secrets.py:request_credentials
        vibe/account_session_revoke.py:pairing_epoch vibe/connection_settings.py:relay_pairing
        storage/web_push_cutover.py:_generation vibe/binding_health.py:_written_pairing
        vibe/remote_access.py:_authorization_revision_pairing_identity vibe/remote_access.py:_runtime_pairing_available
        vibe/browser_loopback.py:_configured_interfaces vibe/direct_lifecycle.py:_is_paired
        vibe/browser_channel_identity.py:_scope vibe/mail_identity.py:_scope vibe/mail_friends.py:_book
        vibe/mailboxes.py:attempt vibe/account_signout_worker.py:_claim vibe/account_signout_worker.py:_binding
        vibe/permissions.py:_configured_show_page_instance vibe/permissions.py:resolve_current_instance_ownership
        storage/resource_access_service.py:_configured_show_page_instance storage/resource_access_service.py:_configured_resource_state
        storage/mobile_read_proof.py:_scope core/mobile_health_authority.py:require_health_authority
        core/mail_box.py:_contacts core/mail_sending.py:bound core/mail_handover.py:opened
        core/web_push_notifications.py:_evaluate_record_authorization core/handlers/devices.py:_scope
        core/handlers/device_discovery.py:list_devices core/handlers/mobile_health.py:live_owner
        core/handlers/mobile_health.py:_checked_identity
    '''.split())


def test_epoch_only_takes_a_filing_name(sources):
    for path, tree in sources.items():
        aliases = {'pairing_epoch_for_identity'}
        aliases.update(n.asname for n in ast.walk(tree) if isinstance(n, ast.alias)
                       and n.name == 'pairing_epoch_for_identity' and n.asname)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or getattr(node.func, 'id', getattr(node.func, 'attr', '')) not in aliases:
                continue
            if len(node.args) == 1 and isinstance(node.args[0], ast.Starred):
                # The two mail sites unpack the identity tuple, never a transport tuple.
                assert path in ('core/mail_handover.py', 'vibe/mailboxes.py')
                name = ast.unparse(node.args[0].value)
                owner = next(f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and node in ast.walk(f))
                assignments = [n for n in ast.walk(owner) if isinstance(n, (ast.Assign, ast.NamedExpr))
                               and any(isinstance(c, ast.Name) and c.id == name for c in ast.iter_child_nodes(n)
                                       if c is not n.value)]
                assert len(assignments) == 1 and ast.unparse(assignments[0].value) == 'cloud.runtime_credentials()'
            else:
                assert len(node.args) == 3 and ast.unparse(node.args[2]) in {
                    'cloud.instance_secret', "target_identity['instance_secret']",
                }, (path, node.lineno)
