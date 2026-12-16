"""Value-free diagnostics at the native and legacy Health ingress boundaries."""

import logging
import re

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
