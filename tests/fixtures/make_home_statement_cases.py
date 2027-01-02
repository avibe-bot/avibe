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
    prefix = b'avibe-home-statement-v1\n'
    tls = [encode(bytes(range(32))), encode(bytes(32)), encode(bytes([255]) * 32)]
    fields = dict(instance_id='inst_test', endpoint_id='ab' * 32, tls_spki_sha256=tls[:1],
                  issued_at=issued, expires_at=issued + 86400)

    def case(name, result='invalid', *, now=issued, header=prefix, signer=key, raw=None,
             missing=False, changed=False, expected_key=public, expected_id='inst_test', **updates):
        body = {**fields, **updates}
        if missing:
            del body['endpoint_id']
        payload = header + (raw if raw is not None else json.dumps(body, separators=(',', ':')).encode())
        signature = signer.sign(payload)
        if changed:
            payload = payload.replace(b'abab', b'bbab', 1)
        return dict(name=name, now=now, instance_id=expected_id, public_key=expected_key, result=result,
                    statement=dict(payload=encode(payload), signature=encode(signature), public_key=public))

    body = json.dumps(fields).encode()
    rows = [
        case('valid', 'in_time'), case('expired', 'expired', now=issued + 86400),
        case('future', 'not_yet', now=issued - 1), case('prefix', header=b'other-v1\n'),
        case('changed_byte', changed=True), case('other_signature', signer=other),
        case('other_pin', expected_key=encode(other.public_key().public_bytes_raw())),
        case('extra', 'in_time', future=True), case('missing', missing=True),
        case('shorter', 'in_time', expires_at=issued + 1), case('longer', expires_at=issued + 86401),
        case('empty_span', expires_at=issued), case('wrong_instance', instance_id='inst_other'),
        case('bad_endpoint', endpoint_id='AA' * 32), case('no_tls', tls_spki_sha256=[]),
        case('rotation', 'in_time', tls_spki_sha256=tls[:2]),
        case('duplicate', raw=b'{"instance_id":"inst_test",' + body[1:]),
        case('nan', extra=float('nan')), case('infinity', extra=[float('inf')]),
        case('negative_infinity', extra={'number': -float('inf')}),
        case('float_time', issued_at=float(issued)), case('bool_time', issued_at=True, expires_at=100),
        case('negative_time', issued_at=-1, expires_at=1),
        case('large_time', issued_at=2**53 - 1, expires_at=2**53),
        case('backwards', expires_at=issued - 1), case('double_prefix', header=prefix * 2),
        case('three_tls', tls_spki_sha256=tls), case('equal_tls', tls_spki_sha256=tls[:1] * 2),
        case('short_tls', tls_spki_sha256=[encode(bytes(31))]), case('non_list_tls', tls_spki_sha256=tls[0]),
        case('invalid_utf8', raw=b'{"unknown":"\xff",' + body[1:]), case('not_object', raw=b'[]'),
        case('blank_id', instance_id='  ', expected_id='  '), case('whitespace', 'in_time', raw=body),
        case('now_string', now=str(issued)), case('now_float', now=issued + 0.5),
    ]
    for field in ('payload', 'signature', 'public_key'):
        for kind in ('padding', 'alphabet'):
            row = case(f'{field}_{kind}', extra='>>>???')
            original = row['statement'][field]
            bad = original + '=' if kind == 'padding' else original.replace('-', '+').replace('_', '/')
            assert bad != original
            row['statement'][field] = bad
            if field == 'public_key':
                row['public_key'] = bad
            rows.append(row)
    return rows


if __name__ == '__main__':
    Path(__file__).with_name('home_statement_cases.json').write_text(json.dumps(cases(), indent=2) + '\n')
