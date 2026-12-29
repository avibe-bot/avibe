"""Value-free diagnostics at the native and legacy Health ingress boundaries."""

import logging
import re
import time
from pathlib import Path
from traceback import walk_tb

from core.mobile_health_contract import METRICS, MobileError

logger = logging.getLogger(__name__)
_CAUSES = {
    'schedule_proof': frozenset('''no_witness refresh_no_witness witness_read_failed service_not_owner health_repaired
        witness_read_busy reservation_busy stage_busy publish_busy
        reservation_not_owner reservation_scope_changed reservation_no_subject reservation_failed
        stage_no_generation stage_no_witness stage_bad_directory stage_failed publish_identity_invalid
        publish_scope_changed publish_rejected publish_subject_changed publish_superseded publish_expired publish_failed
        ipc_timeout ipc_transport_error ipc_os_error ipc_unavailable ipc_http_error ipc_invalid_response'''.split()),
    'live_owner': frozenset('''cloud_reset credentials_missing config_missing local_io_error invalid_value
        unexpected_source instance_mismatch permissions_cache permissions_redirect permissions_invalid_response
        permissions_instance_mismatch permissions_not_paired permissions_pairing_changed permissions_error
        permissions_get_timeout permissions_get_proxy permissions_get_connection permissions_get_request_error
        permissions_get_http_408 permissions_get_http_425 permissions_get_http_429 permissions_get_http_4xx
        permissions_get_http_5xx'''.split()),
}
_cause_times: dict[str, list] = {}


def log_device_cause(site: str, cause: str = 'unknown', *, status=None, error=None, kinds=None) -> None:
    """Process-local evidence only. Never attach backend or device values to a refusal."""
    try:
        if type(site) is not str or site not in _CAUSES:
            site = 'unknown'
        if kinds:
            cause = next((key for cls, key in kinds.items() if isinstance(error, cls)), cause)
            if cause == 'permissions_invalid_response':
                if error.args == ('permissions_backend_redirect_blocked',):
                    cause = 'permissions_redirect'
                elif error.args == ('permissions_instance_mismatch',):
                    cause = 'permissions_instance_mismatch'
        if type(status) is int and status >= 400:
            suffix = str(status) if status in (408, 425, 429) else '5xx' if status >= 500 else '4xx'
            cause = 'permissions_get_http_' + suffix
        if type(cause) is not str or cause not in _CAUSES.get(site, ()):
            cause = 'unknown'
    except Exception:
        cause = 'unknown'
    try:
        window = _cause_times.setdefault(cause, [float('-inf'), 0])
        now = time.monotonic()
        if now - window[0] < 30:
            window[1] += 1
            return
        held = window[1]
        window[:] = now, 0
        extra = ''
        if cause.endswith('_failed') and error is not None:
            name = type(error).__name__
            extra = ' error=' + (name if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}', name) else 'other')
        emit = logger.info if cause.endswith('_busy') else logger.warning
        emit('device_cause site=%s cause=%s suppressed=%d%s', site, cause, held, extra)
    except Exception:
        pass

_CODES = frozenset({
    'claim_mismatch', 'contract_unsupported', 'device_revoked', 'device_unauthorized',
    'device_unavailable', 'grant_retired', 'history_conflict', 'incomplete_window',
    'instance_not_eligible', 'invalid_operation', 'invalid_payload', 'invalid_receipt',
    'link_revoked', 'not_found', 'receipt_conflict', 'receipt_mismatch', 'recovery_required',
    'request_not_found', 'request_terminal', 'source_changed', 'stale_seq', 'unknown_credential',
    'unsupported_metric',
})
_FIELDS = frozenset({*METRICS, 'claim_token', 'complete', 'computed_at', 'device_seq', 'error',
                     'failures', 'generation', 'grant_id', 'id', 'item_id', 'items', 'lease_token',
                     'metrics', 'operation', 'outcome', 'receipt', 'result', 'stream', 'window'})


def log_refusal(route: str, error: MobileError, device_id=None, app_version=None) -> None:
    if not 400 <= error.status < 500:
        return
    if not isinstance(device_id, str) or not re.fullmatch(r'(?:[0-9a-f]{64}|mdev_[0-9a-f]{32})', device_id):
        device_id = None
    logger.warning('health_refused route=%s status=%d code=%s device=%s app_version=%s field=%s',
                   route, error.status, error.code if error.code in _CODES else 'other',
                   device_id[:8] if device_id else 'unknown',
                   app_version if isinstance(app_version, str) and re.fullmatch(r'(?=[0-9. ()]{1,16}\Z)[0-9]+(?:\.[0-9]+)*(?: \([0-9]+(?:\.[0-9]+)*\))?', app_version) else 'unknown',
                   error.field if error.field in _FIELDS else 'unknown')


_DEVICE_503_CODES = frozenset({
    'device_channel_not_ready', 'instance_eligibility_unavailable', 'private_storage_unavailable',
    'registry_unavailable',
})
_DEVICE_503_REASONS = frozenset({
    'cloud_unavailable', 'cloud_owner_subject_unsupported', 'legacy_owner_unproven', 'owner_record_missing',
})
_DEVICE_503_STAGES = frozenset({'precheck_no_witness', 'precheck_refresh_failed', 'locked_proof_unavailable'})
_SOURCE_ROOT = Path(__file__).parent.parent


def _raise_site(error: Exception) -> str:
    # Installed packages share a site-packages root with third-party code.
    site = 'none'
    for frame, line in walk_tb(error.__traceback__):
        path = Path(frame.f_code.co_filename)
        if path.is_relative_to(_SOURCE_ROOT):
            relative = path.relative_to(_SOURCE_ROOT)
            if relative.parts[0] in {'config', 'core', 'modules', 'storage', 'tests', 'vibe'} and re.fullmatch(
                r'[a-zA-Z0-9_]+\.py', path.name
            ):
                site = f'{path.name}:{line}'
    return site


def log_device_503(path: str, error: Exception, started: float, retry_after: str | None) -> None:
    try:
        from vibe.ui_device_channel_routes import DEVICE_ROUTE_LABELS

        reason = None
        extra = ''
        if isinstance(error, MobileError):
            code = error.code
            details = error.details if isinstance(error.details, dict) else {}
            reason = details.get('reason')
            if code == 'instance_eligibility_unavailable':
                stage = details.get('stage')
                extra = ' stage=' + (stage if type(stage) is str and stage in _DEVICE_503_STAGES else 'none')
        else:
            code = 'registry_unavailable'
            name = type(error).__name__
            extra = ' exception=' + (name if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}', name) else 'other')
        logger.warning('device_503 route=%s code=%s reason=%s%s site=%s elapsed_ms=%d retry_after=%s',
                       DEVICE_ROUTE_LABELS.get(path, 'other'),
                       code if type(code) is str and code in _DEVICE_503_CODES else 'other',
                       reason if type(reason) is str and reason in _DEVICE_503_REASONS else 'none',
                       extra, _raise_site(error), int((time.monotonic() - started) * 1000),
                       retry_after if retry_after and re.fullmatch(r'[0-9]{1,6}', retry_after) else 'none')
    except Exception:
        pass  # Diagnostics must not replace the original refusal.
