"""Domain-isolated Linux PR portfolio plus the union of path-specific native/contract proofs."""
from __future__ import annotations

import hashlib
import re

from scripts.ci_desktop_bootstrap_paths import DESKTOP_BOOTSTRAP_BUILD_FILES, DESKTOP_BOOTSTRAP_CI_FILES
from scripts.ci_docs_only import (
    PLAYWRIGHT_CONFIG,
    Scope,
    UI_SOURCE_FILES,
    WINDOWS_CONTROL_IPC_PATHS,
    narrative_path,
    well_formed,
)
from scripts.ci_scope import (
    KNOWN_ROOTS,
    REHEARSAL_CONTRACT_FILES,
    is_direct_desktop_shell_path,
    matches_desktop_contract,
)
from scripts.ci_targeted_paths import matched_proofs

LINUX = frozenset(('ruff', 'unit-test-shards', 'ui-checks', 'ui-tests', 'show-router-integration',
                   'npm-wrapper', 'migration-release-guard', 'build-linux-artifacts',
                   'rehearsal-contract'))
FAST_GATE_PR_ONLY_JOBS = frozenset(('ui-browser-targeted', 'desktop-clippy'))
PROOFS = {
    'identity': {'ui-browser-checks', 'windows-control-ipc'},
    'vault': {'ui-browser-checks', 'windows-control-ipc'},
    'install': {'install-upgrade-shards', 'macos-native-checks', 'windows-install-smoke-runners'},
    'migration': {'install-upgrade-shards', 'macos-native-checks'},  # Linux floor already exercises the previous published reader/writer.
    'engine-wire': {'model-hub-hosted-wire'},
    'desktop': {'desktop-shell'},
    'shared': {'manifest-consistency'},  # The Linux floor also builds the wheel and UIs.
}
EXTRA = frozenset().union(*PROOFS.values())
IDENTITY = re.compile(r'auth|sign.?in|log.?in|log.?out|sign.?out|admission|onboard|pairing|binding|passkey|credential|remote.?access|device.?(?:claim|trust)|access.?token', re.I)
SHARED = re.compile(r'(^|/)([^/]*\.lock|package-lock\.json|pnpm-lock\.yaml|requirements[^/]*\.txt|pyproject\.toml|package\.json|cargo\.toml|go\.mod|go\.sum|package\.resolved|tsconfig[^/]*\.json|vite\.config\.[^/]+|conftest\.py|\.pre-commit-config\.yaml|dockerfile[^/]*)$', re.I)
LEGACY_SENSITIVE_REQUEST = '.github/request-sensitive-checks.md'
SENSITIVE_REQUEST_MARKER = re.compile(r'\.github/sensitive-requests/(?!\.)[^/\\\r\n]+\.md')

# Exact UI source paths read directly by Python unit tests. Any edit to these,
# ui/src/i18n/, or *.fixture.json keeps unit-test-shards in scope on PRs.
UI_PYTHON_CONTRACT_FILES = frozenset({
    'ui/src/components/onboarding/collaborationTimeline.ts',
    'ui/src/components/settings/PlatformConfigEmbed.tsx',
    'ui/src/components/settings/SettingsPlatformsPage.tsx',
    'ui/src/components/settings/models/modelsApi.ts',
    'ui/src/components/settings/shared/savePlatformSettings.ts',
    'ui/src/components/steps/PlatformSelection.tsx',
    'ui/src/components/steps/WeChatConfig.tsx',
    'ui/src/components/workbench/ShowPageShareControl.tsx',
    'ui/src/components/workbench/harnessLifecycle.ts',
    'ui/src/context/ApiContext.tsx',
    'ui/src/lib/addressRetired.ts',
    'ui/src/lib/agentBackendCatalog.generated.ts',
    'ui/src/lib/apiClient/domains/modelsApi.ts',
    'ui/src/lib/apiClient/domains/settingsApi.ts',
    'ui/src/lib/apiClient/types/botsAgents.ts',
    'ui/src/lib/bootSession.ts',
    'ui/src/lib/botVoices.ts',
    'ui/src/lib/effortOptions.ts',
    'ui/src/lib/localStore/index.ts',
    'ui/src/lib/platforms.ts',
    'ui/src/lib/signOutGeneration.ts',
    'ui/src/lib/support.ts',
    'ui/e2e/address-retired/write_fixture.py',
    'ui/e2e/event-transport/.build/fixture.js',
})
UI_PYTHON_CONTRACT_PREFIXES = (
    'ui/src/i18n/',
)

# Exact Desktop paths read directly by Python unit tests.
DESKTOP_PYTHON_CONTRACT_FILES = frozenset({
    'desktop/src-tauri/tauri.conf.json',
    'desktop/src-tauri/src/lib.rs',
    'desktop/src-tauri/src/login_launch.rs',
    'desktop/src-tauri/src/main.rs',
    'desktop/src-tauri/src/updater.rs',
    'desktop/src-tauri/src/vault_page.rs',
    'desktop/src-tauri/src/updater/activity.rs',
    'desktop/src-tauri/src/update_install.rs',
    'desktop/src-tauri/src/update_windows.ps1',
    'desktop/src-tauri/src/open_updates.js',
    'desktop/src-tauri/src/macos_show_share.rs',
    'desktop/src-tauri/examples/dsmoke_runner.rs',
    'desktop/src-tauri/examples/support/fixture_native_update.rs',
    'desktop/src-tauri/tests/run_desktop_main_flow_smoke.py',
    'desktop/runtime-host/src/launcher.rs',
    'desktop/runtime-host/src/update.rs',
    'desktop/runtime-sources.json',
    'desktop/tauri.release.conf.json',
    'desktop/updater/public-key.txt',
})
DESKTOP_PYTHON_CONTRACT_PREFIXES = (
    'desktop/cua-driver/',
    'desktop/program-layer/',
    'desktop/scripts/',
    'desktop/runtime-host/tests/fixtures/',
    'desktop/src-tauri/binaries/',
    'desktop/src-tauri/resources/',
    'desktop/src-tauri/tests/native_update/',
    'desktop/src-tauri/vault-pages/',
)

# Exact external paths outside ui/ that ui-checks or ui-tests read.
# Covering the entire tests/fixtures/ prefix guarantees every shared contract
# fixture (citations, vault signing/bitcoin, message answers, device storage,
# self-update) exercises its Vitest consumer.
UI_EXTERNAL_INPUT_FILES = frozenset({
    'Dockerfile',
    'assets/logo.png',
    'assets/mascot/cloud-tuanzi-v2.png',
    'core/bots.py',
    'desktop/package.json',
    'desktop/package-lock.json',
    'desktop/tsconfig.json',
    'desktop/vite.config.ts',
    'desktop/src-tauri/src/direct/page_bridge.js',
    'desktop/src-tauri/src/direct/page_delivery.js',
    'desktop/src-tauri/src/lib.rs',
    'desktop/src-tauri/src/open_updates.js',
    'desktop/src-tauri/src/workbench-routes.json',
    'desktop/src-tauri/tauri.conf.json',
    'docs/plans/web-ui-first-load.md',
    'ios/Avibe/Resources/Localizable.xcstrings',
    'tests/e2e/drivers/browser_main_flow_harness.py',
    'vibe/backend_model_catalog.py',
    'vibe/message_types.json',
    'vibe/model_hub_client.py',
    'vibe/ui_server.py',
}) | DESKTOP_BOOTSTRAP_BUILD_FILES | DESKTOP_BOOTSTRAP_CI_FILES
UI_EXTERNAL_INPUT_PREFIXES = (
    'ui/',
    'desktop/account/',
    'desktop/src/',
    'docs/plans/model-hub-contracts/',
    'tests/fixtures/',
    'vibe/data/',
    'vibe/i18n/',
)

# Paths that can affect migration-release-guard (Alembic history, released
# SQLite compatibility, device cutover/health/legacy/sealed upgrades,
# predecessor reader/writer, config/storage schema).
MIGRATION_GUARD_PREFIXES = (
    'storage/',
    'config/',
    'vibe/device_',
    'vibe/restart_',
    'core/device_',
    'core/mobile_health',
    'core/handlers/device',
    'core/handlers/mobile_health',
    'tests/test_migration_',
    'tests/test_device_',
    'tests/test_sqlite_',
    'tests/test_mobile_health',
    'tests/test_epoch3_',
    'tests/test_github_read_retry',
    'tests/fixtures/device_storage/',
)
MIGRATION_GUARD_FILES = frozenset({
    'core/__init__.py',
    'core/avault_verification.py',
    'core/control_ipc.py',
    'core/handlers/__init__.py',
    'core/handlers/cli_requests.py',
    'core/inbox_events.py',
    'core/internal_server.py',
    'core/private_fs.py',
    'core/runtime_work.py',
    'core/scheduled_tasks.py',
    'core/scheduled_tasks_models.py',
    'core/scheduled_tasks_store.py',
    'core/task_execution_store.py',
    'core/watches.py',
    'core/web_push.py',
    'vibe/__init__.py',
    'vibe/api.py',
    'vibe/authorization.py',
    'vibe/binding_admission.py',
    'vibe/cli.py',
    'vibe/desktop_runtime.py',
    'vibe/instance_address.py',
    'vibe/internal_client.py',
    'vibe/local_origin.py',
    'vibe/paths.py',
    'vibe/permissions.py',
    'vibe/release_asset_download.py',
    'vibe/remote_access.py',
    'vibe/runtime.py',
    'vibe/ui_device_channel_routes.py',
    'vibe/ui_server.py',
    'vibe/upgrade.py',
    'scripts/migration_release_guard.py',
    'scripts/sqlite_predecessor_contract.py',
    'scripts/ci_migration_release_guard_lanes.py',
    'tests/__init__.py',
    'tests/cli_control_support.py',
    'tests/conftest.py',
    'tests/credential_guard.py',
    'tests/fake_pid_helpers.py',
    'tests/fixtures/cutover_admission.py',
    'tests/fixtures/device_evidence_oracle.py',
    'tests/fixtures/device_fresh_paired.py',
    'tests/fixtures/device_handoff_entry.py',
    'tests/fixtures/device_legacy_upgrade.py',
    'tests/fixtures/device_serving_origin.py',
    'tests/fixtures/device_test_helpers.py',
    'tests/fixtures/health_owner_v1.py',
    'tests/fixtures/post_cut_graph.py',
    'tests/fixtures/process_cleanup_api.py',
    'tests/fixtures/registry_positions.py',
    'tests/fixtures/released_cutover.py',
    'tests/fixtures/released_health_history_actor.py',
    'tests/fixtures/released_health_listener.py',
    'tests/fixtures/released_health_phone.py',
    'tests/fixtures/released_schedule_items.py',
    'tests/fixtures/sealed_health_guards.py',
    'tests/fixtures/vault_measurement_writer.py',
    'tests/hang_guard.py',
    'tests/network_guard.py',
    'tests/process_reaper.py',
    'tests/release_vault_measurement.py',
    'tests/session_home.py',
    'tests/test_instance_address.py',
    'tests/test_instance_device_registry.py',
    'tests/test_internal_server.py',
    'tests/test_release_asset_download.py',
    'tests/test_remote_access_vibe_cloud.py',
    'tests/ui_server_test_helpers.py',
})

SHOW_ROUTER_PREFIXES = (
    'core/show_',
    'vibe/show_',
    'ui/src/apps/show',
    'tests/test_show_',
    'tests/fixtures/show_pages/',
)
SHOW_ROUTER_FILES = frozenset({
    'scripts/check_show_router.mjs',
    'scripts/prepare_local_show_runtime_manifest.py',
})

BUILD_ARTIFACT_PREFIXES = (
    'ui/',
    'packaging/',
    'ios/Avibe/Resources/MobileApp',
    'ios/scripts/',
    'vibe/show_',
    'vibe/data/',
    'assets/mascot/',
)
BUILD_ARTIFACT_FILES = frozenset({
    'docs/plans/web-ui-first-load.md',
    'vibe/message_types.json',
    'vibe/ui_server.py',
    'tests/test_distribution_artifacts.py',
})
ARTIFACT_CONSUMING_EXTRAS = frozenset({
    'install-upgrade-shards',
    'web-fetch-runtime',
    'macos-native-checks',
    'windows-install-smoke-runners',
    'windows-model-hub',
    'windows-control-ipc',
})
RUFF_PREFIXES = (
    'core/', 'modules/', 'vibe/', 'storage/', 'config/', 'tests/',
    'scripts/', 'skills/', 'desktop/scripts/', 'ios/scripts/',
)
PYTHON_MAIN_FLOW_SMOKE_SKIP_TEST_PREFIXES = (
    'tests/e2e/drivers/',
    'tests/e2e/test_browser_main_flow',
    'tests/test_ui_',
    'tests/test_auth',
    'tests/test_remote_access',
    'tests/test_binding_',
    'tests/test_pairing_',
    'tests/test_event_websocket',
    'tests/test_hosted_',
    'tests/test_session',
)

WINDOWS_AGENT_PATHS = frozenset({
    'core/agent_core/tools/args.py',
    'core/agent_core/tools/base.py',
    'core/agent_core/tools/edit.py',
    'core/agent_core/tools/edit_diff.py',
    'core/agent_core/tools/job_wrapper.py',
    'core/agent_core/tools/jobs.py',
    'core/agent_core/tools/normalize.py',
    'core/agent_core/tools/paths.py',
    'core/agent_core/tools/read.py',
    'core/agent_core/tools/text.py',
    'core/agent_core/tools/truncate.py',
    'core/agent_core/tools/windows_files.py',
    'core/agent_core/tools/windows_job.py',
    'core/agent_core/tools/write.py',
    'core/file_browser_service.py',
    'core/live_database_files.py',
    'core/process_isolation.py',
    'modules/agents/acp/child_owner.py',
    'modules/agents/acp/client.py',
    'tests/test_configured_child_owner.py',
    'tests/agent_core/tools/test_args.py',
    'tests/agent_core/tools/test_database_file_reads.py',
    'tests/agent_core/tools/test_file_kinds.py',
    'tests/agent_core/tools/test_jobs_retention.py',
    'tests/agent_core/tools/test_jobs_windows.py',
    'tests/agent_core/tools/test_normalize.py',
    'tests/agent_core/tools/test_read.py',
    'tests/agent_core/tools/test_write_edit.py',
    'tests/test_file_browser_backend.py',
    'tests/test_file_browser_database_reads.py',
})
# Real installed-service startup, restart, single-instance/service lock, handoff,
# and shared migration/storage call-chain paths (disjoint from the 7 exact
# windows-device-start paths in selected()) that must run windows-model-hub
# (x64 and ARM64) on PRs rather than waiting for post-merge master.
WINDOWS_SERVICE_START_PATHS = frozenset({
    # Service entrypoints and readiness.
    'main.py',
    'vibe/cli.py',
    'vibe/runtime.py',
    'vibe/restart_supervisor.py',
    'vibe/upgrade.py',
    'vibe/device_storage_state.py',
    'vibe/ui_server.py',
    'vibe/ui_device_channel_routes.py',
    # Remaining startup handoff helpers (complementing windows-device-start).
    'vibe/device_listener_readiness.py',
    'vibe/device_start_messages.py',
    'vibe/device_start_result.py',
    # Shared storage, startup cutover/migration call chain, private-fs, release-flag, and paths.
    'storage/migrations.py',
    'storage/compatibility.py',
    'storage/db.py',
    'storage/registry_binding.py',
    'storage/mobile_store.py',
    'storage/mobile_store_file.py',
    'storage/mobile_read_proof.py',
    'storage/device_migration_target.py',
    'storage/device_move_space.py',
    'storage/device_private_namespace.py',
    'storage/device_cutover_predecessor.py',
    'storage/device_evidence_domains.py',
    'storage/device_evidence_slice.py',
    'storage/device_legacy_attach.py',
    'storage/device_legacy_notice.py',
    'core/private_fs.py',
    'core/device_channel_release.py',
    'config/paths.py',
    # Scripts executing real service startup and predecessor migration contracts.
    'scripts/migration_release_guard.py',
    'scripts/sqlite_predecessor_contract.py',
})
# Startup worker preload boundaries (os.name == "nt" branch, Windows CLI unseal,
# DACL staging, and V2Config reload) run on the lightweight windows-control-ipc job.
WINDOWS_STARTUP_PRELOAD_PATHS = frozenset({
    'main.py',
    'vibe/system_secrets.py',
    'tests/test_restart_startup_exit.py',
})
# Test the installed controller and actual command jobs with the offline source pair.
WINDOWS_SOURCE_PATHS = frozenset({
    'core/windows_source_process.py', 'core/windows_source_service.py', 'vibe/windows_source.py',
    'core/avault_verification.py', 'vibe/vault_sources.py', 'storage/vault_sources.py',
    'tests/test_windows_source.py', 'tests/test_vault_sources.py',
    'tests/e2e/windows_source_service.py', 'tests/e2e/source_box.rs',
})
# Mail slots and pipe handling need native Windows proof, not the browser portfolio.
WINDOWS_MAIL_CUSTODY_PATHS = frozenset({
    'vibe/mail_custody.py', 'vibe/mail_identity.py',
    'tests/test_mail_custody.py', 'tests/test_mail_identity.py', 'tests/fixtures/avault/mail_v1.json',
})


def matches_windows_service_start(path: str) -> bool:
    """Match named startup/restart/lock/handoff/shared files and Alembic revisions."""
    if not well_formed(path):
        return False
    return path in WINDOWS_SERVICE_START_PATHS or path.startswith('storage/alembic/versions/')


def is_sensitive_request_marker(path: str) -> bool:
    """Match either the legacy shared marker or a single-level per-PR request file."""
    return path == LEGACY_SENSITIVE_REQUEST or SENSITIVE_REQUEST_MARKER.fullmatch(path) is not None


def native_path_receipt(merge: str, paths: tuple[str, ...]) -> str:
    """Bind the classifier's complete path set to its immutable synthetic merge."""
    if not re.fullmatch(r'[a-f0-9]{40}', merge) or not paths:
        raise ValueError('Missing verified native PR range')
    return hashlib.sha256('\0'.join((merge, *sorted(paths))).encode()).hexdigest()


def _is_shared_or_uncertain_for_linux(path: str) -> bool:
    """Return True if path cannot be safely domain-isolated across Linux producers."""
    if not well_formed(path):
        return True
    p = path.lower()
    if is_sensitive_request_marker(path):
        return True
    if SHARED.search(p):
        return True
    if path.startswith(('.github/', 'scripts/', 'patches/', 'packaging/')):
        return True
    if path in ('main.py', 'hatch_build.py', 'hatch_exact_peer.py', 'install.sh', 'install.ps1'):
        return True
    if path.startswith('ui/') and not (
        path.startswith(('ui/src/', 'ui/e2e/', 'ui/design/'))
        or path in UI_SOURCE_FILES
        or PLAYWRIGHT_CONFIG.fullmatch(path) is not None
    ):
        return True
    root = path.split('/', 1)[0]
    if root not in KNOWN_ROOTS and root != 'npm' and not narrative_path(path):
        return True
    return False


def _is_python_unit_independent(path: str) -> bool:
    """Return True only when path is audited invisible to Python unit-test-shards."""
    if not well_formed(path):
        return False
    if narrative_path(path):
        return True
    if path.startswith(('shots/', 'assets/screenshots/', 'design/', 'frames/')):
        return True
    if path.startswith(('ui/src/', 'ui/e2e/', 'ui/design/')):
        if path in UI_PYTHON_CONTRACT_FILES or path.startswith(UI_PYTHON_CONTRACT_PREFIXES):
            return False
        if path.endswith('.fixture.json'):
            return False
        return True
    if path in UI_SOURCE_FILES or PLAYWRIGHT_CONFIG.fullmatch(path) is not None:
        return True
    if path.startswith(('desktop/src-tauri/', 'desktop/runtime-host/', 'desktop/src/')):
        if path in DESKTOP_PYTHON_CONTRACT_FILES or path.startswith(DESKTOP_PYTHON_CONTRACT_PREFIXES):
            return False
        return True
    return False


def _needs_ui_jobs(path: str) -> bool:
    return path in UI_EXTERNAL_INPUT_FILES or path.startswith(UI_EXTERNAL_INPUT_PREFIXES)


def _needs_ruff(path: str) -> bool:
    return path.endswith('.py') or path.startswith(RUFF_PREFIXES)


def _needs_migration_guard(path: str) -> bool:
    return path in MIGRATION_GUARD_FILES or path.startswith(MIGRATION_GUARD_PREFIXES)


def _needs_show_router(path: str) -> bool:
    return path in SHOW_ROUTER_FILES or path.startswith(SHOW_ROUTER_PREFIXES)


def _needs_build_linux_artifacts(path: str) -> bool:
    return path in BUILD_ARTIFACT_FILES or path.startswith(BUILD_ARTIFACT_PREFIXES)


def linux_jobs_for_scope(scope: Scope, paths: tuple[str, ...], extra_jobs: set[str]) -> set[str]:
    """Select the minimal proven-lossless Linux producer set for a verified PR diff.

    Fails closed to the complete LINUX set on any unknown, non-routable,
    non-portable, or shared/config/CI input.
    """
    if (
        not scope.routable
        or not paths
        or scope.platform_reason.startswith('added name ')
        or any(_is_shared_or_uncertain_for_linux(p) for p in paths)
    ):
        return set(LINUX)

    selected_linux: set[str] = set()
    if any(_needs_ruff(p) for p in paths):
        selected_linux.add('ruff')
    if any(not _is_python_unit_independent(p) for p in paths):
        selected_linux.add('unit-test-shards')
    if any(_needs_ui_jobs(p) for p in paths):
        selected_linux.add('ui-checks')
        selected_linux.add('ui-tests')
    if any(_needs_migration_guard(p) for p in paths):
        selected_linux.add('migration-release-guard')
    if any(_needs_show_router(p) for p in paths):
        selected_linux.add('show-router-integration')
    if any(p.startswith('npm/') for p in paths):
        selected_linux.add('npm-wrapper')
    if (extra_jobs & ARTIFACT_CONSUMING_EXTRAS) or any(_needs_build_linux_artifacts(p) for p in paths):
        selected_linux.add('build-linux-artifacts')
    if any(p in REHEARSAL_CONTRACT_FILES for p in paths):
        selected_linux.add('rehearsal-contract')

    # Fail closed: a non-docs PR must never run zero producers across LINUX | EXTRA.
    if not (selected_linux | extra_jobs):
        return set(LINUX)
    return selected_linux


def browser_smoke_routes(mode: str, scope: Scope | None, docs_only: bool) -> tuple[str, str]:
    """Return (main_flow_smoke, u1_update_check) dispositions ('run' or 'skip').

    Non-PR modes and any unroutable/shared/unknown PR diff fail closed to ('run', 'run').
    """
    if mode != 'PR':
        return 'run', 'run'
    if docs_only:
        return 'skip', 'skip'
    if scope is None:
        return 'run', 'run'
    paths = scope.verified_paths or (scope.paths if scope.routable else ())
    if (
        not scope.routable
        or not paths
        or scope.platform_reason.startswith('added name ')
        or any(_is_shared_or_uncertain_for_linux(p) for p in paths)
    ):
        return 'run', 'run'

    def _outside_main_flow(path: str) -> bool:
        if narrative_path(path):
            return True
        if path.startswith(('desktop/src-tauri/', 'desktop/runtime-host/', 'ios/', 'npm/', 'standards/', 'examples/', '.agents/', 'shots/', 'assets/screenshots/', 'design/', 'frames/')):
            return True
        if path.startswith('ui/design/frames/') and path.endswith('.design.tsx'):
            return True
        if path.startswith('tests/') and not path.startswith(PYTHON_MAIN_FLOW_SMOKE_SKIP_TEST_PREFIXES):
            return True
        return False

    main_flow = 'skip' if all(_outside_main_flow(p) for p in paths) else 'run'
    u1_inputs = any(
        _needs_ui_jobs(p) or p in ('core/update_checker.py', 'vibe/ui_server.py', 'vibe/upgrade.py')
        for p in paths
    )
    u1_check = 'run' if u1_inputs else 'skip'
    return main_flow, u1_check


def path_groups(path: str) -> set[str]:
    p = path.lower()
    groups = set()
    if p == 'vibe/model_hub_runtime/cliproxyapi_manifest.json':
        groups.add('engine-wire')
    if IDENTITY.search(p) or p in WINDOWS_CONTROL_IPC_PATHS or p in {
        'core/control_ipc.py', 'core/private_fs.py', 'tests/test_control_ipc.py',
    }:
        groups.add('identity')
    if any(s in p for s in ('vault', 'sandbox')):
        groups.add('vault')
    if any(s in p for s in ('install', 'upgrade', 'bootstrap', 'distribution')) or p.startswith(('packaging/', 'npm/')):
        groups.add('install')
    if 'alembic' in p or 'migrat' in p or p == 'storage/compatibility.py':
        groups.add('migration')
    if matches_desktop_contract(path):
        groups.add('desktop')
    if SHARED.search(p) or p.startswith(('.github/', 'patches/', 'scripts/ci_')) or 'release' in p or p in ('hatch_build.py', 'hatch_exact_peer.py'):
        groups.add('shared')
    return groups


def selected(scope: Scope) -> tuple[set[str], set[str]]:
    paths = scope.verified_paths or (scope.paths if scope.routable else ())
    if not paths:
        raise ValueError('No verified PR change range; cannot select sensitive proofs')
    groups, extra_jobs = _standard_portfolio_extras(paths)
    # Only these inputs need the native snapshot step on both supported Windows runners.
    # This is additive even when a PR also requests the standard sensitive portfolio.
    if 'config/v2_config.py' in paths or 'tests/test_config_snapshots.py' in paths:
        groups = groups | {'windows-config'}
        extra_jobs = extra_jobs | {'windows-model-hub'}
    if not set(paths).isdisjoint({
        'storage/device_verified_image.py', 'storage/device_cutover.py', 'storage/device_cutover_admission.py',
        'storage/device_empty_move.py', 'vibe/device_cutover_handoff.py', 'vibe/device_cutover_processes.py',
        'tests/e2e/test_model_hub_service_acceptance.py',
    }):
        groups = groups | {'windows-device-start'}
        extra_jobs = extra_jobs | {'windows-model-hub'}
    if any(matches_windows_service_start(p) for p in paths):
        groups = groups | {'windows-service-start'}
        extra_jobs = extra_jobs | {'windows-model-hub'}
    # File semantics and configured ACP process identity both need native Windows proof.
    if any(p in WINDOWS_AGENT_PATHS for p in paths):
        groups = groups | {'windows-file-kinds'}
        extra_jobs = extra_jobs | {'windows-agent'}
    if any(p in WINDOWS_STARTUP_PRELOAD_PATHS for p in paths):
        groups = groups | {'windows-startup-preload'}
        extra_jobs = extra_jobs | {'windows-control-ipc'}
    if not WINDOWS_SOURCE_PATHS.isdisjoint(paths):
        groups = groups | {'windows-source'}
        extra_jobs = extra_jobs | {'windows-control-ipc'}
    if not WINDOWS_MAIL_CUSTODY_PATHS.isdisjoint(paths):
        groups = groups | {'windows-mail-custody'}
        extra_jobs = extra_jobs | {'windows-control-ipc'}
    if not {'vibe/local_origin.py', 'tests/test_ui_connector_origin.py'}.isdisjoint(paths):
        groups = groups | {'windows-connector-origin'}
        extra_jobs = extra_jobs | {'windows-control-ipc'}
    if not {'vibe/local_caller.py', 'vibe/remote_allow.py', 'tests/test_agent_at_a_terminal.py', 'tests/test_terminal_caller.py'}.isdisjoint(paths):
        groups = groups | {'terminal-caller'}
        extra_jobs = extra_jobs | {'windows-control-ipc', 'macos-native-checks', 'model-hub-lifecycle-native'}
    if 'core/macos_desktop_wake.py' in paths or 'tests/test_macos_desktop_wake.py' in paths:
        groups = groups | {'macos-desktop-wake'}
        extra_jobs = extra_jobs | {'macos-native-checks', 'model-hub-lifecycle-native'}
    linux_jobs = linux_jobs_for_scope(scope, paths, extra_jobs)
    return groups, linux_jobs | extra_jobs


def _standard_portfolio(paths: tuple[str, ...]) -> tuple[set[str], set[str]]:
    """Return (groups, LINUX | extra_jobs) for the standard sensitive portfolio."""
    groups, extra_jobs = _standard_portfolio_extras(paths)
    return groups, set(LINUX) | extra_jobs


def _standard_portfolio_extras(paths: tuple[str, ...]) -> tuple[set[str], set[str]]:
    # The allowlist controls admission only. Once admitted, evaluate the
    # producer policy over the entire diff, not just the admitted files.
    if any(is_sensitive_request_marker(p) for p in paths):
        return set(PROOFS), set(EXTRA)
    named = set().union(*(matched_proofs(p) for p in paths))
    desktop = any(is_direct_desktop_shell_path(p) for p in paths)
    if not named:
        return ({'desktop'}, set(PROOFS['desktop'])) if desktop else (set(), set())
    groups = set().union(*(path_groups(p) for p in paths))
    if desktop:
        groups.add('desktop')
    if named & {'engine-publication', 'manifest-guard'}:
        groups.add('shared')
    # Named inputs that the old path heuristic did not recognize in isolation.
    if 'updater-ui' in named:
        groups.add('desktop')
    if 'admission' in named:
        groups.add('identity')
    if 'upgrade-runtime' in named:
        groups.add('install')
    return groups, set().union(*(PROOFS[g] for g in groups))


def _is_verified_docs_only_portfolio(outputs: dict, routed: dict) -> bool:
    """Only an explicit, validated PR docs-only plan may skip every producer."""
    if outputs.get('portfolio') != 'true' or outputs.get('docs_only') != 'true':
        return False
    import json
    from scripts.ci_scope import PRODUCERS, validate_plan

    if outputs.get('mode') != 'PR' or outputs.get('sensitive') != 'false':
        raise ValueError('Invalid docs-only portfolio metadata')
    plan = validate_plan(json.loads(outputs.get('plan', '')))
    if plan['mode'] != 'PR' or not plan['docs_only']:
        raise ValueError('Docs-only portfolio requires a validated PR docs-only plan')
    if routed != plan['jobs'] or set(routed) != set(PRODUCERS) or set(routed.values()) != {'skip'}:
        raise ValueError('Docs-only portfolio must explicitly skip every producer')
    return True


def verify(gate: str, needs: dict) -> None:
    import json
    from scripts.ci_scope import validate_macos_native_matrix, validate_ui_test_matrix, validate_unit_matrix
    from scripts.ci_ui_browser_tia import validate_ui_browser_targeted_outputs

    changes = needs['changes']
    if changes['result'] != 'success':
        raise ValueError('Classification did not succeed')
    outputs = changes['outputs']
    if outputs['portfolio'] not in ('true', 'false'):
        raise ValueError('Missing portfolio disposition')
    routed = json.loads(outputs['dispatch_jobs'])
    jobs = LINUX if gate == 'fast-gate' else EXTRA | {'windows-model-hub', 'windows-agent'}
    pr_only = FAST_GATE_PR_ONLY_JOBS if gate == 'fast-gate' else frozenset()
    legacy = {'unit-tests', 'install-upgrade-regression', 'windows-install-smoke'} if gate == 'sensitive-proof' else set()
    if set(needs) != {'changes', *jobs, *pr_only, *legacy}:
        raise ValueError('Missing or unexpected gate dependencies')
    for job in legacy:
        expected = 'skipped' if outputs['portfolio'] == 'true' else 'success'
        if needs[job]['result'] != expected:
            raise ValueError(f'{job} must be {expected}')
    docs_only_portfolio = _is_verified_docs_only_portfolio(outputs, routed)
    if gate == 'fast-gate' and outputs['portfolio'] == 'true' and not docs_only_portfolio:
        if not any(v == 'run' for v in routed.values()):
            raise ValueError('Non-docs portfolio must run at least one producer')
    for job in sorted(jobs):
        expected = {'run': 'success', 'skip': 'skipped'}[routed[job]]
        if needs[job]['result'] != expected:
            raise ValueError(f"{job}: {needs[job]['result']} (expected {expected})")
    if gate == 'fast-gate':
        browser_problems = validate_ui_browser_targeted_outputs(
            outputs,
            mode=outputs.get('mode', 'PR'),
            docs_only=outputs.get('docs_only') == 'true',
        )
        if browser_problems:
            raise ValueError('; '.join(browser_problems))
        expected_browser = {'run': 'success', 'skip': 'skipped'}[outputs['ui_browser_targeted_mode']]
        actual_browser = needs['ui-browser-targeted']['result']
        if actual_browser != expected_browser:
            raise ValueError(f"ui-browser-targeted: {actual_browser} (expected {expected_browser})")
        clippy_mode = outputs.get('desktop_clippy')
        if clippy_mode not in ('run', 'skip'):
            raise ValueError(f"Missing or invalid desktop_clippy disposition: {clippy_mode!r}")
        if outputs.get('mode', 'PR') != 'PR' and clippy_mode != 'skip':
            raise ValueError(f"desktop_clippy must be skip outside PR mode, got {clippy_mode!r}")
        if outputs.get('docs_only') == 'true' and clippy_mode != 'skip':
            raise ValueError(f"desktop_clippy must be skip on docs-only PRs, got {clippy_mode!r}")
        expected_clippy = {'run': 'success', 'skip': 'skipped'}[clippy_mode]
        actual_clippy = needs['desktop-clippy']['result']
        if actual_clippy != expected_clippy:
            raise ValueError(f"desktop-clippy: {actual_clippy} (expected {expected_clippy})")
    if gate == 'fast-gate' and routed.get('unit-test-shards') == 'run':
        problems = validate_unit_matrix(outputs, mode='PR', portfolio=outputs['portfolio'] == 'true')
        if problems:
            raise ValueError('; '.join(problems))
    if (
        gate == 'fast-gate'
        and routed.get('ui-tests') == 'run'
        and any(k in outputs for k in ('ui_test_mode', 'ui_test_shards', 'ui_test_selected_files'))
    ):
        ui_problems = validate_ui_test_matrix(outputs, mode='PR', portfolio=outputs['portfolio'] == 'true')
        if ui_problems:
            raise ValueError('; '.join(ui_problems))
    if gate == 'sensitive-proof':
        macos_problems = validate_macos_native_matrix(
            outputs,
            mode=outputs.get('mode', 'PR'),
            dispatch=routed,
            portfolio=outputs['portfolio'] == 'true',
        )
        if macos_problems:
            raise ValueError('; '.join(macos_problems))
