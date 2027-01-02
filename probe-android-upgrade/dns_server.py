#!/usr/bin/env python3
"""Minimal local UDP DNS responder for the Android emulator upgrade walk.

Resolves avibe.bot and *.avibe.bot A queries to 10.0.2.2 (QEMU host loopback),
returns empty NOERROR for AAAA queries on those hosts, and NXDOMAIN for every
other domain so the emulator never reaches production or the public internet.
"""

from __future__ import annotations

import socket
import struct
import sys

BIND_HOST = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.2"
BIND_PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 53
ANSWER_IP = sys.argv[3] if len(sys.argv) > 3 else "10.0.2.2"
ALLOWED_SUFFIX = "avibe.bot"


def parse_qname(packet: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    while offset < len(packet):
        length = packet[offset]
        offset += 1
        if length == 0:
            break
        labels.append(packet[offset : offset + length].decode("ascii", errors="replace"))
        offset += length
    return ".".join(labels).lower(), offset


def build_response(packet: bytes) -> bytes:
    if len(packet) < 12:
        return b""
    txid, flags, qdcount, _, _, _ = struct.unpack("!HHHHHH", packet[:12])
    if qdcount < 1:
        return b""
    qname, end_qname = parse_qname(packet, 12)
    if end_qname + 4 > len(packet):
        return b""
    qtype, qclass = struct.unpack("!HH", packet[end_qname : end_qname + 4])
    question = packet[12 : end_qname + 4]
    rd = flags & 0x0100

    matched = qname == ALLOWED_SUFFIX or qname.endswith(f".{ALLOWED_SUFFIX}")
    if not matched:
        # QR=1, AA=1, RCODE=3 (NXDOMAIN)
        header = struct.pack("!HHHHHH", txid, 0x8403 | rd, 1, 0, 0, 0)
        return header + question

    if qtype == 1 and qclass == 1:  # A IN
        header = struct.pack("!HHHHHH", txid, 0x8400 | rd, 1, 1, 0, 0)
        rdata = socket.inet_aton(ANSWER_IP)
        answer = struct.pack("!HHHLH", 0xC00C, 1, 1, 60, len(rdata)) + rdata
        return header + question + answer

    # NOERROR empty answer (e.g. AAAA, HTTPS/SVCB) so clients use A cleanly.
    header = struct.pack("!HHHHHH", txid, 0x8400 | rd, 1, 0, 0, 0)
    return header + question


def main() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((BIND_HOST, BIND_PORT))
    print(f"DNS responder listening on {BIND_HOST}:{BIND_PORT} -> {ANSWER_IP} for {ALLOWED_SUFFIX}", flush=True)
    while True:
        data, addr = sock.recvfrom(4096)
        reply = build_response(data)
        if reply:
            sock.sendto(reply, addr)


if __name__ == "__main__":
    main()
