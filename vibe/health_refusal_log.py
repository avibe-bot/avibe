"""Value-free diagnostics at the native and legacy Health ingress boundaries."""

import logging
import re
import time
from pathlib import Path
from traceback import walk_tb

from core.mobile_health_contract import METRICS, MobileError

logger = logging.getLogger(__name__)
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
