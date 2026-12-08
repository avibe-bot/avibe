"""One-off Linux runner entry point. Only wrapped records go to stdout."""
from collections.abc import Mapping
import base64
import hashlib
import json
import os
import re
import sys

from nacl.public import PublicKey, SealedBox
from nacl.secret import SecretBox


FRAME_BYTES = 256 * 1024

# SHA-256 of raw public key bytes, not the non-unique GitHub key ID.
DESTINATIONS = {
    'release-mirror': (b'MIRROR_PUBLIC_KEY', '6ace30ac811068ebeea0c9f91b86c9a4bc0050c95df980c3d6d1ce1387615231', (
        'R2_ACCESS_KEY_ID', 'R2_ACCOUNT_ID', 'R2_SECRET_ACCESS_KEY',
    )),
    'ios-release': (b'IOS_PUBLIC_KEY', 'f98cf2d275cbe57bb4edf047937402ba2a72b6f9ebb0646f474f9b96a607da1f', (
        'IOS_DISTRIBUTION_P12_BASE64', 'IOS_DISTRIBUTION_P12_PASSWORD', 'IOS_APP_STORE_PROFILE_BASE64',
        'IOS_NOTIFICATION_SERVICE_PROFILE_BASE64', 'IOS_LIVE_ACTIVITY_PROFILE_BASE64', 'IOS_APPLE_TEAM_ID',
        'IOS_APP_STORE_CONNECT_KEY_ID', 'IOS_APP_STORE_CONNECT_ISSUER_ID', 'IOS_APP_STORE_CONNECT_PRIVATE_KEY',
    )),
}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


def envelope(env: Mapping[bytes, bytes]) -> dict[str, str]:
    hex_key = env[b'SECRET_MOVE_WRAP_KEY']
    if not re.fullmatch(rb'[0-9a-fA-F]{64}', hex_key) or env[b'RECIPIENT_KEY_ID'] != b'3380204578043523366':
        raise ValueError
    wrapper = SecretBox(bytes.fromhex(hex_key.decode('ascii')))
    result = []
    for target, (key_var, fingerprint, names) in DESTINATIONS.items():
        key = base64.b64decode(env[key_var], validate=True)
        if hashlib.sha256(key).hexdigest() != fingerprint:
            raise ValueError
        recipient = SealedBox(PublicKey(key))
        for name in names:
            value = env[name.encode('ascii')]
            if not value:
                raise ValueError
            # Includes any whitespace, PEM newlines and base64 padding verbatim.
            result.append(dict(name=name, target_environment=target, key_id='3380204578043523366',
                               sealed_b64=b64(recipient.encrypt(value))))
    payload = json.dumps(result, separators=(',', ':')).encode('ascii')
    if len(payload) > FRAME_BYTES - 4:
        raise ValueError
    frame = (len(payload).to_bytes(4, 'big') + payload).ljust(FRAME_BYTES, b'\0')
    wrapped = wrapper.encrypt(frame)
    return dict(nonce_b64=b64(wrapped.nonce), wrapped_b64=b64(wrapped.ciphertext))


def main() -> None:
    try:
        # No read of unrelated credentials; buffer all records before emitting any.
        packet = envelope(os.environb)
        ciphertext = packet['wrapped_b64']
        lines = [ciphertext[i:i + 76] for i in range(0, len(ciphertext), 76)]
        output = '\n'.join([f"nonce_b64: {packet['nonce_b64']}", 'BEGIN SECRET-MOVE-WRAPPED',
                            *lines, 'END SECRET-MOVE-WRAPPED'])
    except Exception:
        sys.exit('Migration failed; no records emitted.')
    print(output)


if __name__ == '__main__':
    main()
