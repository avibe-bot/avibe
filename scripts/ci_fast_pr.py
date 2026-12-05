"""Fixed Linux PR portfolio plus the union of path-specific native/contract proofs."""
from __future__ import annotations

import hashlib
import re

from scripts.ci_docs_only import Scope, WINDOWS_CONTROL_IPC_PATHS, well_formed
from scripts.ci_scope import DESKTOP_CONTRACTS
from scripts.ci_targeted_paths import matched_proofs

LINUX = frozenset(('ruff', 'unit-test-shards', 'ui-checks', 'ui-tests', 'show-router-integration',
                   'npm-wrapper', 'migration-release-guard', 'build-linux-artifacts'))
PROOFS = {
    'identity': {'ui-browser-checks', 'windows-control-ipc'},
    'vault': {'ui-browser-checks', 'windows-control-ipc'},
    'install': {'install-upgrade-shards', 'windows-install-smoke-runners'},
    'migration': {'install-upgrade-shards'},  # Linux floor already exercises the previous published reader/writer.
    'engine-wire': {'model-hub-hosted-wire'},
    'desktop': {'desktop-shell'},
    'shared': {'manifest-consistency'},  # The Linux floor also builds the wheel and UIs.
}
EXTRA = frozenset().union(*PROOFS.values())
IDENTITY = re.compile(r'auth|sign.?in|log.?in|log.?out|sign.?out|admission|onboard|pairing|binding|passkey|credential|remote.?access|device.?(?:claim|trust)|access.?token', re.I)
SHARED = re.compile(r'(^|/)([^/]*\.lock|package-lock\.json|pnpm-lock\.yaml|requirements[^/]*\.txt|pyproject\.toml|package\.json|cargo\.toml|go\.mod|go\.sum|package\.resolved|tsconfig[^/]*\.json|vite\.config\.[^/]+|conftest\.py|\.pre-commit-config\.yaml|dockerfile[^/]*)$', re.I)
LEGACY_SENSITIVE_REQUEST = '.github/request-sensitive-checks.md'
SENSITIVE_REQUEST_MARKER = re.compile(r'\.github/sensitive-requests/(?!\.)[^/\\\r\n]+\.md')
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


def path_groups(path: str) -> set[str]:
    p = path.lower()
    groups = set()
    if p == 'vibe/model_hub_runtime/cliproxyapi_manifest.json':
        groups.add('engine-wire')
    if p in {'scripts/desktop_release.py', 'scripts/check-restricted-entitlement-refusal.sh'}:
        groups.add('desktop')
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
    if path.startswith(DESKTOP_CONTRACTS) or any(s in p for s in ('updater', 'auto_update', 'signing', 'codesign', 'notariz')):
        groups.add('desktop')
    if SHARED.search(p) or p.startswith(('.github/', 'patches/', 'scripts/ci_')) or 'release' in p or p in ('hatch_build.py', 'hatch_exact_peer.py'):
        groups.add('shared')
    return groups


def selected(scope: Scope) -> tuple[set[str], set[str]]:
    paths = scope.verified_paths or (scope.paths if scope.routable else ())
    if not paths:
        raise ValueError('No verified PR change range; cannot select sensitive proofs')
    groups, jobs = _standard_portfolio(paths)
    # Only these inputs need the native snapshot step on both supported Windows runners.
    # This is additive even when a PR also requests the standard sensitive portfolio.
    if 'config/v2_config.py' in paths or 'tests/test_config_snapshots.py' in paths:
        groups = groups | {'windows-config'}
        jobs = jobs | {'windows-model-hub'}
    if not set(paths).isdisjoint({
        'storage/device_verified_image.py', 'storage/device_cutover.py', 'storage/device_cutover_admission.py',
        'storage/device_empty_move.py', 'vibe/device_cutover_handoff.py', 'vibe/device_cutover_processes.py',
        'tests/e2e/test_model_hub_service_acceptance.py',
    }):
        groups = groups | {'windows-device-start'}
        jobs = jobs | {'windows-model-hub'}
    if any(matches_windows_service_start(p) for p in paths):
        groups = groups | {'windows-service-start'}
        jobs = jobs | {'windows-model-hub'}
    # File semantics and configured ACP process identity both need native Windows proof.
    if any(p in WINDOWS_AGENT_PATHS for p in paths):
        groups = groups | {'windows-file-kinds'}
        jobs = jobs | {'windows-agent'}
    return groups, jobs


def _standard_portfolio(paths: tuple[str, ...]) -> tuple[set[str], set[str]]:
    # The allowlist controls admission only. Once admitted, evaluate the old
    # producer policy over the entire diff, not just the admitted files.
    if any(is_sensitive_request_marker(p) for p in paths):
        return set(PROOFS), set(LINUX | EXTRA)
    named = set().union(*(matched_proofs(p) for p in paths))
    desktop = any(p.startswith('desktop/') or p in {
        '.github/workflows/desktop-shell.yml', '.github/workflows/windows-driver.yml',
        'tests/test_windows_driver_source_harness.py',
    } for p in paths)
    if not named:
        return ({'desktop'}, set(LINUX | PROOFS['desktop'])) if desktop else (set(), set(LINUX))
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
    return groups, set(LINUX).union(*(PROOFS[g] for g in groups))


def _is_verified_docs_only_portfolio(outputs: dict, routed: dict) -> bool:
    """Only an explicit, validated PR docs-only plan may skip the Linux floor."""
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
    from scripts.ci_scope import validate_unit_matrix

    changes = needs['changes']
    if changes['result'] != 'success':
        raise ValueError('Classification did not succeed')
    outputs = changes['outputs']
    if outputs['portfolio'] not in ('true', 'false'):
        raise ValueError('Missing portfolio disposition')
    routed = json.loads(outputs['dispatch_jobs'])
    jobs = LINUX if gate == 'fast-gate' else EXTRA | {'windows-model-hub', 'windows-agent'}
    legacy = {'unit-tests', 'install-upgrade-regression', 'windows-install-smoke'} if gate == 'sensitive-proof' else set()
    if set(needs) != {'changes', *jobs, *legacy}:
        raise ValueError('Missing or unexpected gate dependencies')
    for job in legacy:
        expected = 'skipped' if outputs['portfolio'] == 'true' else 'success'
        if needs[job]['result'] != expected:
            raise ValueError(f'{job} must be {expected}')
    docs_only_portfolio = _is_verified_docs_only_portfolio(outputs, routed)
    for job in sorted(jobs):
        expected = {'run': 'success', 'skip': 'skipped'}[routed[job]]
        if gate == 'fast-gate' and outputs['portfolio'] == 'true' and not docs_only_portfolio and expected != 'success':
            raise ValueError(f'Linux floor producer {job} was not selected')
        if needs[job]['result'] != expected:
            raise ValueError(f"{job}: {needs[job]['result']} (expected {expected})")
    if gate == 'fast-gate' and routed.get('unit-test-shards') == 'run':
        problems = validate_unit_matrix(outputs, mode='PR', portfolio=outputs['portfolio'] == 'true')
        if problems:
            raise ValueError('; '.join(problems))
