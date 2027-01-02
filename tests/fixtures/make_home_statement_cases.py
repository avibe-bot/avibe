"""Deterministic v1 vectors, independent of the implementation. Only test keys."""

import base64
import json
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def encode(value):
    return base64.urlsafe_b64encode(value).decode('ascii').rstrip('=')


def cases():
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    other = Ed25519PrivateKey.from_private_bytes(bytes(reversed(range(32))))
    public = encode(key.public_key().public_bytes_raw())
    issued = 1800000000
    fields = dict(instance_id='inst_test', endpoint_id='ab' * 32, tls_spki_sha256=[encode(bytes(range(32)))],
                  issued_at=issued, expires_at=issued + 86400)

    def case(name, result='invalid', *, now=issued, prefix=b'avibe-home-statement-v1\n', signer=key,
             missing=False, changed=False, expected_key=public, **updates):
        body = {**fields, **updates}
        if missing:
            del body['endpoint_id']
        payload = prefix + json.dumps(body, separators=(',', ':')).encode()
        signature = signer.sign(payload)
        if changed:
            payload = payload.replace(b'abab', b'bbab', 1)
        return dict(name=name, now=now, instance_id='inst_test', public_key=expected_key, result=result,
                    statement=dict(payload=encode(payload), signature=encode(signature), public_key=public))

    return [case('valid', 'in_time'), case('expired', 'expired', now=issued + 86400),
            case('future', 'not_yet', now=issued - 1), case('prefix', prefix=b'other-v1\n'),
            case('changed_byte', changed=True), case('other_signature', signer=other),
            case('other_pin', expected_key=encode(other.public_key().public_bytes_raw())),
            case('extra', 'in_time', future=True), case('missing', missing=True),
            case('shorter', 'in_time', expires_at=issued + 1), case('longer', expires_at=issued + 86401),
            case('empty_span', expires_at=issued), case('wrong_instance', instance_id='inst_other'),
            case('bad_endpoint', endpoint_id='AA' * 32), case('no_tls', tls_spki_sha256=[]),
            case('rotation', 'in_time', tls_spki_sha256=[*fields['tls_spki_sha256'], encode(bytes(32))])]


if __name__ == '__main__':
    Path(__file__).with_name('home_statement_cases.json').write_text(json.dumps(cases(), indent=2) + '\n')
