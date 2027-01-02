"""Server-only caller for the paired issuer's exact-session revoke contract."""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import threading
from urllib.parse import quote, urlsplit

_REF = re.compile(r"asr1_[A-Za-z0-9_-]{43}\Z", re.ASCII)


def verified_reference(claims):
    value = claims.get("avibe_account_session_ref")
    if (claims.get("vibe_instance_access_source") == "owner"
            and claims.get("vibe_instance_role") == "owner"
            and isinstance(value, str) and _REF.fullmatch(value)):
        return value
    return None


def pairing_epoch(config, *, instance_id=None):
    """Identity of the authenticated issuer pairing, even while remote access is Off."""
    return credential_scope(config, instance_id=instance_id)[0]


def credential_scope(config, *, instance_id=None) -> tuple[str | None, str | None]:
    """A verdict belongs to one proof. The original, sealed or not, owns untagged verdicts."""
    if config is None:
        return None, None
    from vibe.system_secrets import resolve_remote_access
    cloud, _ = resolve_remote_access(config)
    if not cloud.instance_id:
        return None, None
    epoch = pairing_epoch_for_identity(
        cloud.backend_url, cloud.instance_id if instance_id is None else instance_id, cloud.instance_secret,
    )
    proof = getattr(cloud, '_instance_proof', None)
    return epoch, proof.generation if proof else None


def pairing_epoch_for_identity(backend_url, instance_id, instance_secret):
    """Use the same epoch for a persisted config and a sealed pairing receipt."""
    if not instance_id or not instance_secret:
        return None
    identity = [backend_url.rstrip('/'), instance_id, instance_secret]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def dispatch(credentials, reference):
    """Exactly one request, no redirects, no unbounded bodies/errors, no target in URL."""
    if not _REF.fullmatch(reference):
        return None
    return post_once(credentials, '/account-sessions/revoke', {'account_session_ref': reference}, lambda response: response.status)


_WAYS_OUT = threading.BoundedSemaphore(4)  # Also those nobody waits for any more: a line that hangs can hold one for long.


def way_out(credentials, host, *, patience=3.0):
    """Where a browser passes by avibe.bot, so that its own sign-in there ends as well, and comes back to ``host``. None where nobody
    says so in time, as an avibe.bot that does not know the question yet, and where too many are asking already: then the person is
    signed out here only."""
    if not _WAYS_OUT.acquire(blocking=False):
        return None
    url = credentials[0].rstrip('/') + '/oauth/sign-out?'
    said = []

    def read(response):
        answer = json.loads(response.read(4096)) if response.status == 200 else None
        go = answer.get('url') if isinstance(answer, dict) else None
        if isinstance(go, str) and go.startswith(url):
            said.append(go)

    def ask():
        try:
            post_once(credentials, '/sign-out-link', {'host': host}, read)
        finally:
            _WAYS_OUT.release()

    asking = threading.Thread(target=ask, daemon=True)
    try:
        asking.start()
    except RuntimeError:  # No thread to be had.
        _WAYS_OUT.release()
        return None
    asking.join(patience)  # Names and addresses are looked up in there too, and no one of them has a limit of its own.
    return said[0] if said else None


def post_once(credentials, suffix, body, read):
    """One POST of this paired instance to its issuer. Returns what ``read`` takes from the answer, or None when nobody answered."""
    from vibe import remote_access

    base, instance, secret = credentials
    if instance in {'.', '..'}:
        return None
    try:
        target, _ = remote_access._normalize_pairing_backend_url(base)
        if target is None:
            return None  # Local URL/DNS admission is not a refusal from the issuer.
        path = (urlsplit(target.base_url).path.rstrip('/') + '/api/v1/instances/' + quote(instance, safe='')
                + suffix)
        proxy = remote_access._validated_backend_proxy_url(target.base_url)
        if target.requires_proxy and not proxy:
            return None
        for conn in remote_access._validated_backend_connections(target, 5.0, proxy):
            try:
                try:
                    conn.connect()
                except (OSError, http.client.HTTPException):
                    continue  # No revoke bytes sent. Try the next validated address.
                conn.request('POST', path, body=json.dumps(body).encode(),
                             headers={'Host': target.host_header, 'Content-Type': 'application/json',
                                      'X-Vibe-Device-Secret': secret})
                return read(conn.getresponse())
            finally:
                conn.close()
        return None
    except (OSError, ValueError, RuntimeError, http.client.HTTPException):
        return None
