"""Offline fixture only: never import the real process environment into the test."""
import base64
import hashlib
import io
import json
from contextlib import redirect_stdout
import os
import runpy
import unittest
from pathlib import Path
from unittest.mock import patch

from nacl.exceptions import CryptoError
from nacl.public import PrivateKey, SealedBox
from nacl.secret import SecretBox

MODULE = runpy.run_path(str(Path(__file__).with_name('move.py')))


class Canaries(unittest.TestCase):
    def setUp(self):
        self.targets = {
            'release-mirror': 'R2_ACCESS_KEY_ID R2_ACCOUNT_ID R2_SECRET_ACCESS_KEY'.split(),
            'ios-release': ('IOS_APP_STORE_CONNECT_PRIVATE_KEY IOS_APP_STORE_CONNECT_KEY_ID IOS_APP_STORE_CONNECT_ISSUER_ID '
                            'IOS_APP_STORE_PROFILE_BASE64 IOS_NOTIFICATION_SERVICE_PROFILE_BASE64 IOS_LIVE_ACTIVITY_PROFILE_BASE64 '
                            'IOS_APPLE_TEAM_ID IOS_DISTRIBUTION_P12_BASE64 IOS_DISTRIBUTION_P12_PASSWORD').split(),
        }
        self.keys = {target: PrivateKey.generate() for target in self.targets}
        self.wrap = os.urandom(32)
        self.env = {b'SECRET_MOVE_WRAP_KEY': self.wrap.hex().encode(), b'RECIPIENT_KEY_ID': b'3380204578043523366',
                    b'UNRELATED': b'unrelated-canary-never-printed'}
        pins = {}
        for target, (var, _, names) in MODULE['DESTINATIONS'].items():
            public = bytes(self.keys[target].public_key)
            self.env[var] = base64.b64encode(public)
            pins[target] = (var, hashlib.sha256(public).hexdigest(), names)
            for name in self.targets[target]:
                self.env[name.encode()] = b' canary-first:' + name.encode() + b'\r\ncanary-second-with-padding==\n'
        replace = patch.dict(MODULE['DESTINATIONS'], pins)
        replace.start()
        self.addCleanup(replace.stop)

    def emit(self, env):
        out = io.StringIO()
        with patch.object(os, 'environb', env), redirect_stdout(out):
            MODULE['main']()
        return out.getvalue().encode('ascii')

    def unwrap(self, output):
        nonce_line, begin, *lines, end = output.splitlines()
        label, nonce_text = nonce_line.split(b': ')
        self.assertEqual(label, b'nonce_b64')
        self.assertEqual((begin, end), (b'BEGIN SECRET-MOVE-WRAPPED', b'END SECRET-MOVE-WRAPPED'))
        self.assertTrue(lines and all(len(s) == 76 for s in lines[:-1]) and 0 < len(lines[-1]) <= 76)
        nonce = base64.b64decode(nonce_text, validate=True)
        cipher = base64.b64decode(b''.join(lines), validate=True)
        self.assertEqual(len(cipher), 262160)
        self.assertEqual(len(nonce), 24)
        with self.assertRaises(CryptoError):
            SecretBox(os.urandom(32)).decrypt(cipher, nonce)
        frame = SecretBox(self.wrap).decrypt(cipher, nonce)
        self.assertEqual(len(frame), 262144)
        n = int.from_bytes(frame[:4], 'big')
        self.assertTrue(0 < n <= 262140)
        self.assertEqual(frame[4+n:], bytes(262140-n))
        return json.loads(frame[4:4+n])

    def test_envelope(self):
        output = self.emit(self.env)
        records = self.unwrap(output)
        self.assertEqual(len(records), 12)
        self.assertNotIn(self.env[b'UNRELATED'], output)
        self.assertNotIn(self.env[b'SECRET_MOVE_WRAP_KEY'], output)
        observed = set()
        for r in records:
            self.assertEqual(set(r), {'name', 'target_environment', 'key_id', 'sealed_b64'})
            target, name = r['target_environment'], r['name']
            self.assertIn(name, self.targets[target])
            self.assertEqual(r['key_id'], '3380204578043523366')
            observed.add(name)
            inner = base64.b64decode(r['sealed_b64'], validate=True)
            self.assertNotIn(inner, output)
            self.assertNotIn(r['sealed_b64'].encode(), output)
            self.assertEqual(SealedBox(self.keys[target]).decrypt(inner), self.env[name.encode()])
            for line in self.env[name.encode()].splitlines():
                self.assertNotIn(line, output)
            other, = (k for k in self.keys if k != target)
            with self.assertRaises(CryptoError):
                SealedBox(self.keys[other]).decrypt(inner)
        self.assertEqual(len(observed), 12)

    def test_fixed_size(self):
        small = self.emit(self.env)
        large = self.emit({**self.env, **{name.encode(): b'x' * 15000 for group in self.targets.values() for name in group}})
        self.assertEqual(len(self.unwrap(large)), 12)
        self.assertEqual(len(small), len(large))
        self.assertNotEqual(small.splitlines()[0], large.splitlines()[0])
        out = io.StringIO()
        env = {**self.env, **{name.encode(): b'x' * 49152 for group in self.targets.values() for name in group}}
        with patch.object(os, 'environb', env), redirect_stdout(out), self.assertRaises(SystemExit):
            MODULE['main']()
        self.assertEqual(out.getvalue(), '')

    def test_fail_closed(self):
        for key in self.env.keys() - {b'UNRELATED'}:
            for delete in (True, False):
                env = self.env.copy()
                if delete:
                    del env[key]
                else:
                    env[key] = b''
                output = io.StringIO()
                with patch.object(os, 'environb', env), redirect_stdout(output), self.assertRaises(SystemExit):
                    MODULE['main']()
                self.assertEqual(output.getvalue(), '')
        for bad in (b'aa' * 31, b'aa' * 33, b'g' * 64, b'00' * 31 + b'  '):
            with self.assertRaises(ValueError):
                MODULE['envelope']({**self.env, b'SECRET_MOVE_WRAP_KEY': bad})
        with self.assertRaises(ValueError):
            MODULE['envelope']({**self.env, b'IOS_PUBLIC_KEY': self.env[b'MIRROR_PUBLIC_KEY']})


if __name__ == '__main__':
    unittest.main()
