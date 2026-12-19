"""Select directly attached private IPv4 addresses for the browser listener."""

import re
import socket
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from typing import TypedDict

import psutil

PRIVATE_V4 = tuple(IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_PHYSICAL = re.compile(r"(?:en[a-z0-9]+|eth[0-9]+|wl[a-z0-9]+|em[0-9]+|p[0-9]+p[0-9]+)\Z", re.ASCII)


class LanCandidate(TypedDict):
    host: str
    port: int


def private_ipv4(value: str) -> IPv4Address:
    address = IPv4Address(value)
    if str(address) != value or not any(address in network for network in PRIVATE_V4):
        raise ValueError("Expected a private IPv4 address")
    return address


def direct_peer(host: str, network: IPv4Network) -> bool:
    try:
        peer = private_ipv4(host)
    except ValueError:
        return False
    return peer in network and peer not in (network.network_address, network.broadcast_address)


def _default_source() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # Route selection only; no datagram is sent.
            return probe.getsockname()[0]
    except OSError:
        return None


def lan_interfaces() -> list[IPv4Interface]:
    try:
        stats = psutil.net_if_stats()
        addresses = psutil.net_if_addrs()
    except (OSError, psutil.Error):
        return []
    result: list[IPv4Interface] = []
    for name, entries in sorted(addresses.items()):
        if not _PHYSICAL.fullmatch(name) or name not in stats or not stats[name].isup:
            continue
        flags = getattr(stats[name], "flags", "").split(",")
        if "loopback" in flags or "pointopoint" in flags:
            continue
        for entry in entries:
            if entry.family != socket.AF_INET or not entry.netmask or getattr(entry, "ptp", None):
                continue
            try:
                private_ipv4(entry.address)
                candidate = IPv4Interface(f"{entry.address}/{entry.netmask}")
            except ValueError:
                continue
            if not any(candidate.network.subnet_of(net) for net in PRIVATE_V4):
                continue
            if direct_peer(entry.address, candidate.network):
                result.append(candidate)
    default = _default_source()
    ordered = sorted(result, key=lambda entry: (str(entry.ip) != default, int(entry.ip), -entry.network.prefixlen))
    by_host = {}
    for entry in ordered:
        by_host.setdefault(entry.ip, entry)
    return list(by_host.values())[:2]
