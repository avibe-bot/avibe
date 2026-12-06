"""Verify Tauri's base64-wrapped minisign envelopes. No signer or runtime dependencies."""
from __future__ import annotations

import base64
import hashlib


# Verify-only Ed25519, following RFC 8032 sections 5.1.3, 5.1.7 and 6.
# All operands are public. Use extended Edwards coordinates (X,Y,Z,T).
_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, -1, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)
_ID = (0, 1, 1, 0)


def _point(encoded: bytes):
    n = int.from_bytes(encoded, 'little')
    y, sign = n % 2**255, n >> 255
    if y >= _P:
        raise ValueError('Noncanonical Ed25519 point')
    xx = (y*y - 1) * pow(_D*y*y + 1, -1, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if x*x % _P != xx:
        x = x * _I % _P
    if x*x % _P != xx or (not x and sign):
        raise ValueError('Invalid Ed25519 point')
    if x % 2 != sign:
        x = _P - x
    return (x, y, 1, x*y % _P)


_BASE = _point(bytes.fromhex('58' + '66' * 31))


def _add(p, q):
    x, y, z, t = p
    u, v, w, s = q
    a, b = (y-x)*(v-u), (y+x)*(v+u)
    c, d = 2*_D*t*s, 2*z*w
    e, f, g, h = (b-a) % _P, (d-c) % _P, (d+c) % _P, (b+a) % _P
    return (e*f % _P, g*h % _P, f*g % _P, e*h % _P)


def _mul(n, p):
    result = _ID
    while n:
        if n & 1:
            result = _add(result, p)
        p = _add(p, p)
        n >>= 1
    return result


def _equal(p, q):
    return all((p[i]*q[2] - q[i]*p[2]) % _P == 0 for i in (0, 1))


def _verify(message: bytes, signature: bytes, key: bytes, a) -> None:
    r = _point(signature[:32])
    s = int.from_bytes(signature[32:], 'little')
    k = int.from_bytes(hashlib.sha512(signature[:32] + key + message).digest(), 'little') % _L
    if s >= _L or not _equal(_mul(s, _BASE), _add(r, _mul(k, a))):
        raise ValueError('Invalid Ed25519 signature')


def _lines(text: str, count: int) -> list[bytes]:
    if len(text) > 16384:
        raise ValueError('Oversized minisign envelope')
    raw = base64.b64decode(text.removesuffix('\n'), validate=True)
    lines = raw.removesuffix(b'\n').split(b'\n')
    if len(lines) != count or not lines[0].startswith(b'untrusted comment: '):
        raise ValueError('Malformed minisign envelope')
    return lines


def verify_minisign(data: bytes, sig_text: str, pubkey_text: str) -> str:
    """Return the authenticated comment (without its label), or raise ValueError.

    This authenticates bytes, not release policy: the caller must bind the
    returned filename, expected release identity, and the checksum entries.
    """
    _, pk = _lines(pubkey_text, 2)
    _, sig, comment, global_sig = _lines(sig_text, 4)
    pk, sig, global_sig = (base64.b64decode(field, validate=True) for field in (pk, sig, global_sig))
    if (len(pk) != 42 or pk[:2] != b'Ed' or len(sig) != 74 or sig[:2] != b'ED'
            or sig[2:10] != pk[2:10] or len(global_sig) != 64 or not comment.startswith(b'trusted comment: ')):
        raise ValueError('Invalid minisign packet, key ID, or signature algorithm')
    key, signature, comment = pk[10:], sig[10:], comment[len(b'trusted comment: '):]
    a = _point(key)
    if _equal(a, _ID) or not _equal(_mul(_L, a), _ID):
        raise ValueError('Invalid Ed25519 public key subgroup')
    _verify(hashlib.blake2b(data).digest(), signature, key, a)
    _verify(signature + comment, global_sig, key, a)
    return comment.decode('utf-8')
