"""Closed local diagnostic contract. These observations grant no storage or process authority."""
from __future__ import annotations

from config import paths
from vibe.device_cutover_processes import Blocker

REGISTRY_REFUSALS = frozenset({
    'registry_phase_unknown', 'registry_unreadable', 'registry_link_target_missing',
    'registry_recovery_files_present', 'registry_busy',
})
STORAGE_REFUSALS = frozenset({'deferred_registry_not_verified', 'device_recovery_busy', 'device_recovery_failed'})
REFUSALS = REGISTRY_REFUSALS | STORAGE_REFUSALS | {'partial_cut_waiting_for_recovery', 'partial_cut_waiting_for_process',
                                'partial_cut_record_conflict'}
WAITS = frozenset({
    'coverage_unknown', 'coverage_unknown_process', 'record_conflict', 'waiting_for_previous_ui',
    'waiting_for_previous_service', 'waiting_for_new_listener', 'waiting_for_admission', 'installer_busy',
    'sealing', 'registry_uninitialized', 'private_store_unavailable',
})


def start_result(reason: str, blocker: Blocker | None) -> dict | None:
    """Project only the reason and its allowed fields; never return untrusted record fields."""
    from vibe import runtime

    # Only an attributed predecessor that is still the same process can be
    # named. A recorded PID, including one from conflicting role records, is
    # not attribution. Unknown birth and unreadable commands stay anonymous.
    conflict = blocker is not None and blocker.reason == 'record_conflict'
    identified = (blocker is not None and blocker.reason in ('awaiting_exit', 'respawning_ui')
                  and blocker.start is not None and not blocker.label.endswith('command unreadable')
                  and runtime.process_start_token(blocker.pid) == blocker.start)
    if reason == 'coverage_unknown':
        if conflict:
            reason = 'record_conflict'
        elif identified:
            reason = 'coverage_unknown_process'
    elif reason == 'partial_cut_waiting_for_recovery':
        if conflict:
            reason = 'partial_cut_record_conflict'
        elif identified:
            reason = 'partial_cut_waiting_for_process'
    if reason not in REFUSALS and reason not in WAITS:
        return None
    result = {'reason': reason}
    if reason in {'registry_link_target_missing', 'registry_unreadable', 'registry_recovery_files_present'}:
        path = str(paths.get_sqlite_state_path())
        if len(path.encode('utf-8', errors='surrogatepass')) <= 4096:
            result['path'] = path
    elif identified and reason in {
        'coverage_unknown_process', 'partial_cut_waiting_for_process',
        'waiting_for_previous_ui', 'waiting_for_previous_service',
    }:
        result.update(pid=blocker.pid, label=blocker.label)
    return result
