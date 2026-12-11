#!/usr/bin/env python3
"""Run only loopback fixtures in a fresh user-owned Linux network namespace."""
import ctypes
import errno
import fcntl
import json
import os
import socket
import struct
import sys
from pathlib import Path

PROC = Path('/proc/self')


def proved(label, condition):
    if not condition:
        raise RuntimeError(label)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == '--inside':
        uid, gid = map(int, sys.argv[2:4])
        host_net = sys.argv[4]
        proof = Path(sys.argv[5])
        proved('changed identity', os.getresuid() == (uid,) * 3 and os.getresgid() == (gid,) * 3 and uid != 0)
        status = dict(line.split(':', 1) for line in (PROC / 'status').read_text().splitlines() if ':' in line)
        proved('retained capabilities', all(int(status[v], 16) == 0 for v in ('CapEff', 'CapPrm', 'CapInh', 'CapAmb')))
        proved('no_new_privs not set', status['NoNewPrivs'].strip() == '1')
        net = os.readlink(PROC / 'ns' / 'net')
        names = [name for _, name in socket.if_nameindex()]
        proved('not an isolated namespace', net != host_net and names == ['lo'])
        with socket.socket() as peer, socket.socket() as caller:
            peer.bind(('127.0.0.1', 0))
            peer.listen(1)
            caller.settimeout(1)
            caller.connect(peer.getsockname())
            match, _ = peer.accept()
            match.close()
        denied = {}
        for family, addr in ((socket.AF_INET, '192.0.2.1'), (socket.AF_INET6, '2001:db8::1')):
            try:
                with socket.socket(family) as sock:
                    sock.settimeout(1)
                    sock.connect((addr, 443))
            except OSError as exc:
                proved('non-loopback route exists', exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH,
                                                                errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT))
                denied[family.name] = errno.errorcode[exc.errno]
            else:
                raise RuntimeError('non-loopback route reachable')
        proof.write_text(json.dumps({'uid': uid, 'gid': gid, 'capabilities_at_runtime': 'none', 'no_new_privs': True,
                                     'separate_net_ns': True, 'interfaces': names, 'loopback': True,
                                     'non_loopback': denied}, sort_keys=True) + '\n')
        os.execve(sys.argv[6], sys.argv[6:], os.environ)

    uid, gid = os.getuid(), os.getgid()
    proved('root or set-ID invocation refused', uid != 0 and os.getresuid() == (uid,) * 3 and os.getresgid() == (gid,) * 3)
    host_net = os.readlink(PROC / 'ns' / 'net')
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.unshare(0x10000000 | 0x40000000) != 0:  # CLONE_NEWUSER | CLONE_NEWNET
        raise OSError(ctypes.get_errno(), 'cannot create unprivileged user/network namespace')
    (PROC / 'uid_map').write_text(f'{uid} {uid} 1\n')
    (PROC / 'setgroups').write_text('deny\n')
    (PROC / 'gid_map').write_text(f'{gid} {gid} 1\n')
    # Same nonzero UID is mapped; only the new namespace's loopback is configured.
    with socket.socket() as sock:
        req = bytearray(40)  # amd64 struct ifreq
        req[:2] = b'lo'
        fcntl.ioctl(sock, 0x8913, req)  # SIOCGIFFLAGS
        flags, = struct.unpack_from('H', req, 16)
        struct.pack_into('H', req, 16, flags | 0x1)  # IFF_UP
        fcntl.ioctl(sock, 0x8914, req)  # SIOCSIFFLAGS
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), 'cannot set no_new_privs')
    # An ordinary exec under a nonzero UID drops the temporary namespace caps.
    # The verifier refuses to start any fixture unless it observes the drop.
    os.execve(sys.executable, [sys.executable, __file__, '--inside', str(uid), str(gid), host_net, *sys.argv[1:]], os.environ)


if __name__ == '__main__':
    main()
