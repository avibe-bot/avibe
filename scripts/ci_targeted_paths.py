"""Proposed PR-only named proof boundaries. Unlisted verified paths use Linux CI.

Each key is a proof family, not a glob over all files for a platform. A new
Alembic revision is executable schema code (including a newly added revision).
"""
from __future__ import annotations

from pathlib import PurePosixPath

BOUNDARIES = {
    # The Linux floor builds the real mobile bundle, including `tsc -b`.
    # Mac is for Swift, its linked artifacts, the bridge, and native fixtures.
    'ios-app': frozenset({
        '.github/workflows/ios-shell.yml', 'Dockerfile', 'scripts/cargo_notices.py',
        'vibe/message_types.json', 'tests/fixtures/system_schedule_contract_vectors.json',
        'scripts/ci_native_pr_tests.py', 'tests/test_ci_native_pr_tests.py',
        'ui/src/lib/native.ts', 'ui/src/mobile/bridge.ts',
    }),
    # The wire comparison and its exception label exist only on pull requests.
    'engine-wire': frozenset({'vibe/model_hub_runtime/cliproxyapi_manifest.json'}),
    'engine-publication': frozenset({
        '.github/workflows/model-hub-engine-manifest.yml', 'scripts/model_hub_engine_manifest_publish.py',
        'vibe/model_hub_runtime/engine_channel_roots.json',
        'scripts/model_hub_engine_rehearsal.py', 'scripts/model_hub_engine_signing_key.py',
    }),
    'admission': frozenset({
        'vibe/binding_admission.py', 'vibe/personal_claims.py', 'core/agent_auth_service.py',
        # Browser callback, session/role resolution and resource ACL decisions.
        'vibe/ui_server.py', 'vibe/remote_access.py', 'vibe/authorization.py',
        'storage/remote_access_authorization_service.py', 'storage/resource_access_service.py',
        # Which requests require a remote identity instead of local authority.
        'vibe/direct_ingress.py', 'vibe/ui_compat.py', 'vibe/network_position.py',
        'vibe/declared_proxy.py', 'vibe/instance_address.py',
        # Browser issuance and revocation check the account reference, binding key and persisted fences.
        'vibe/account_session_revoke.py', 'vibe/account_signout_worker.py', 'vibe/device_metadata.py',
        'storage/device_registry.py', 'storage/device_account_signout.py', 'storage/device_activity.py',
        'storage/device_health_owner_checks.py',
        # Whole files: pairing locks and atomic watermark publication; scoped-row keys and writer transactions.
        'config/v2_config.py', 'storage/lock.py', 'vibe/runtime.py', 'config/atomic_io.py',
        'core/agent_core/tools/windows_files.py', 'storage/models.py', 'storage/db.py',
    }),
    # The manifest guard parses every tracked JSON/YAML file, validates
    # CI/release workflows with actionlint, and runs CI contract tests.
    'manifest-guard': frozenset({
        'scripts/ci_manifest_guard.py',
        'tests/test_ci_manifest_guard.py',
        'tests/test_ci_scope.py',
        'tests/test_ci_release_backstop.py',
        'tests/test_ci_docs_only.py',
        'tests/test_ci_scenario_evidence.py',
        'tests/test_workflow_call_permissions.py',
        'tests/test_workflow_runner_isolation.py',
        'tests/test_repository_guidance.py',
        'tests/test_ci_pipeline.py',
    }),
    'vault-policy': frozenset({'storage/vault_policy.py', 'storage/vault_service.py', 'storage/vault_protected.py', 'storage/vault_protected_hd.py', 'storage/vault_crypto.py', 'vibe/avault_authorization.py'}),
    'vault-window-macos': frozenset({'desktop/src-tauri/src/macos_vault_window.rs'}),
    'sign-context': frozenset({'storage/vault_signatures.py', 'storage/vault_signing_input.py', 'storage/vault_bitcoin.py', 'storage/vault_hd.py', 'storage/vault_solana.py'}),
    'sign-macos': frozenset({'desktop/scripts/macos_signing.py', 'desktop/scripts/check-restricted-entitlement-refusal.sh'}),
    'sign-windows': frozenset({'scripts/certum_signing.py', 'desktop/scripts/signpath_test_signing.py'}),
    'updater-ui': frozenset({'ui/src/components/update/versions.ts', 'ui/src/components/VersionBadge.tsx'}),
    'updater-native': frozenset({'desktop/src-tauri/src/updater.rs', 'desktop/src-tauri/src/updater/control.rs', 'desktop/src-tauri/src/updater/activity.rs', 'desktop/runtime-host/src/instance_client/instance_update.rs', 'desktop/runtime-host/src/instance_client/coordinator/local_upgrade.rs', 'desktop/runtime-host/src/instance_client/coordinator/updates.rs'}),
    'upgrade-runtime': frozenset({
        'vibe/upgrade.py', 'vibe/install_generations.py', 'vibe/upgrade_interruptions.py',
        'vibe/restart_supervisor.py', 'vibe/restart_state.py', 'vibe/runtime.py',
        'core/update_checker.py', 'core/install_integrity.py',
        'scripts/python315_install_regression.py', 'scripts/windows_launcher_upgrade_regression.py',
        'tests/test_upgrade_flow.py', 'tests/test_upgrade_interruptions.py',
        'tests/test_install_generation_retirement.py', 'tests/test_install_script.py',
        'tests/test_install_integrity.py', 'tests/test_installer_uninstall.py',
        'tests/test_distribution_artifacts.py', 'tests/test_python315_install_regression.py',
        'tests/test_restart_supervisor.py', 'tests/e2e/test_install_command.py',
    }),
    'install-posix': frozenset({'install.sh'}),
    'install-windows': frozenset({'install.ps1'}),
    'migration': frozenset({'storage/alembic/env.py', 'storage/compatibility.py'}),
}


def matched_proofs(path: str) -> set[str]:
    result = {name for name, files in BOUNDARIES.items() if path in files}
    if path.startswith(('ios/', 'packaging/iroh-apple/', 'vibe/data/',
                        'tests/fixtures/push/', 'tests/fixtures/live_activity/',
                        'tests/fixtures/device_channel_wire/')):
        result.add('ios-app')
    # This file first appears when a real engine update is proposed.
    if path == 'patches/model-hub-engine-channel.json':
        result.add('engine-publication')
    p = PurePosixPath(path)
    if (
        path.startswith(('.github/workflows/', '.github/actions/', 'scripts/ci_'))
        or (p.parent.as_posix() == '.github' and p.suffix in {'.yml', '.yaml'})
    ):
        result.add('manifest-guard')  # Workflows, actions, actionlint config, and CI scripts.
    if path.startswith('scripts/desktop_gate/tests/fixtures/') and p.suffix in {'.json', '.yaml', '.yml'}:
        result.add('manifest-guard')  # Scanned by the guard, including a removed or renamed old path.
    if p.parent.as_posix() == 'storage/alembic/versions' and p.suffix == '.py':
        result.add('migration')
    return result
