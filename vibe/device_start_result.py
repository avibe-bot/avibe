"""Closed local diagnostic contract. These observations grant no storage or process authority."""
from __future__ import annotations

from config import paths
from vibe.device_cutover_processes import Blocker

REGISTRY_REFUSALS = frozenset({
    'registry_phase_unknown', 'registry_unreadable', 'registry_link_target_missing',
    'registry_recovery_files_present', 'registry_busy',
})
REFUSALS = REGISTRY_REFUSALS | {'partial_cut_waiting_for_recovery', 'partial_cut_waiting_for_process',
                                'partial_cut_record_conflict'}
WAITS = frozenset({
    'coverage_unknown', 'coverage_unknown_process', 'record_conflict', 'waiting_for_previous_ui',
    'waiting_for_previous_service', 'waiting_for_new_listener', 'waiting_for_admission', 'installer_busy',
    'sealing', 'registry_uninitialized', 'private_store_unavailable',
})


def start_result(reason: str, blocker: Blocker | None) -> dict | None:
    """Project only the reason and its allowed fields; never return untrusted record fields."""
    if blocker is not None and reason == 'coverage_unknown':
        reason = 'record_conflict' if blocker.reason == 'record_conflict' else 'coverage_unknown_process'
    elif blocker is not None and reason == 'partial_cut_waiting_for_recovery':
        reason = 'partial_cut_record_conflict' if blocker.reason == 'record_conflict' else 'partial_cut_waiting_for_process'
    if reason not in REFUSALS and reason not in WAITS:
        return None
    result = {'reason': reason}
    if reason in {'registry_link_target_missing', 'registry_unreadable'}:
        path = str(paths.get_sqlite_state_path())
        if len(path.encode('utf-8', errors='surrogatepass')) <= 4096:
            result['path'] = path
    elif blocker is not None and reason in {
        'record_conflict', 'coverage_unknown_process', 'partial_cut_record_conflict', 'partial_cut_waiting_for_process',
        'waiting_for_previous_ui', 'waiting_for_previous_service',
    }:
        result.update(pid=blocker.pid, label=blocker.label)
    return result
