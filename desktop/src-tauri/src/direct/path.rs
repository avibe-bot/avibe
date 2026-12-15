//! The wire grants an identity, not arbitrary UDP destinations or relay URLs.
//! Before authentication only the offer's `lan` and `ipv6` sockets are dialled.
use iroh::{RelayMap, RelayMode, RelayUrl, TransportAddr};
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum AddressFamily {
    Ipv4,
    Ipv6,
}

/// Observed selected iroh path. A relay URL doesn't identify the IP family of
/// the relay connection. `Punched` describes a selected cross-network IP path,
/// not proof of the NAT topology or which packet established reachability.
/// No peer, interface, address, or URL leaves the core.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum SelectedPath {
    Lan(AddressFamily),
    Punched(AddressFamily),
    Relay,
}

const TRIAL: [&str; 4] = [
    "https://use1-1.relay.n0.iroh.link./",
    "https://usw1-1.relay.n0.iroh.link./",
    "https://euc1-1.relay.n0.iroh.link./",
    "https://aps1-1.relay.n0.iroh.link./",
];

#[derive(Clone, PartialEq, Eq)]
pub(super) struct TrialRelay(RelayUrl);
impl TrialRelay {
    pub fn offered(policy: &str, url: &str) -> Option<Self> {
        (policy == "public-trial-v1" && TRIAL.contains(&url)).then(|| Self(url.parse().expect("static trial URL")))
    }
    pub fn home(&self) -> RelayUrl {
        self.0.clone()
    }
    pub fn permits(&self, url: &RelayUrl) -> bool {
        TRIAL.contains(&url.as_str())
    }
    pub fn mode(relay: Option<&Self>) -> RelayMode {
        match relay {
            Some(_) => RelayMode::Custom(
                TRIAL
                    .iter()
                    .map(|url| url.parse::<RelayUrl>().expect("static trial URL"))
                    .collect::<RelayMap>(),
            ),
            None => RelayMode::Disabled,
        }
    }
}

pub(super) fn global_v6(a: SocketAddr) -> bool {
    let SocketAddr::V6(v) = a else { return false };
    let [hi, next, ..] = v.ip().segments();
    v.port() != 0
        && v.scope_id() == 0
        && hi & 0xe000 == 0x2000
        && !(hi == 0x2001 && (next < 0x200 || next == 0xdb8))
        && hi != 0x2002
        && !(hi == 0x3fff && next < 0x1000)
}

// Public IPv4 may be *observed* after peer authentication, never bootstrapped.
fn global_v4(ip: Ipv4Addr) -> bool {
    let [a, b, c, _] = ip.octets();
    !ip.is_private()
        && !ip.is_loopback()
        && !ip.is_link_local()
        && !ip.is_documentation()
        && a != 0
        && a < 224
        && !(a == 100 && (64..128).contains(&b))
        && !(a == 192 && ((b == 0 && c == 0) || (b == 88 && c == 99)))
        && !(a == 198 && matches!(b, 18 | 19))
}

/// IPv4 shared address space, 100.64.0.0/10 (RFC 6598): a carrier's NAT, or
/// an overlay network such as a tailnet. A selected path there is a local
/// one (`Offer::selected`), as the phone App and the instance's own report
/// have it. Never a destination to dial first: no offer lists such an
/// address.
pub(super) fn shared_v4(a: SocketAddr) -> bool {
    matches!(a.ip(), IpAddr::V4(ip) if a.port() != 0 && ip.octets()[0] == 100 && ip.octets()[1] & 0xc0 == 64)
}

/// The class of the address a path runs to, for the reports: a fixed word,
/// never the address. It names what was seen and decides nothing; what a
/// grant permits is `Offer::selected`'s to say.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum AddressClass {
    Relay,
    /// 10/8, 172.16/12, 192.168/16.
    Private,
    /// 100.64/10, shared address space.
    Cgnat,
    /// fc00::/7.
    Ula,
    /// 169.254/16, fe80::/10.
    Linklocal,
    Loopback,
    /// A public IPv4 address.
    Public,
    /// A global unicast IPv6 address.
    Global,
    /// 64:ff9b::/96.
    Nat64,
    /// An IPv4 address written as an IPv6 one.
    Mapped,
    Other,
}

pub(super) fn class(remote: &TransportAddr) -> AddressClass {
    use AddressClass::*;
    let ip = match remote {
        TransportAddr::Relay(_) => return Relay,
        TransportAddr::Ip(a) => a.ip(),
        _ => return Other,
    };
    match ip {
        IpAddr::V4(ip) if ip.is_loopback() => Loopback,
        IpAddr::V4(ip) if ip.is_private() => Private,
        IpAddr::V4(ip) if ip.is_link_local() => Linklocal,
        IpAddr::V4(ip) if shared_v4(SocketAddr::new(ip.into(), 1)) => Cgnat,
        IpAddr::V4(ip) if global_v4(ip) => Public,
        IpAddr::V4(_) => Other,
        IpAddr::V6(ip) if ip.to_ipv4_mapped().is_some() => Mapped,
        IpAddr::V6(ip) if ip.segments()[..6] == [0x64, 0xff9b, 0, 0, 0, 0] => Nat64,
        IpAddr::V6(ip) if ip.is_loopback() => Loopback,
        IpAddr::V6(ip) if ip.is_unicast_link_local() => Linklocal,
        IpAddr::V6(ip) if ip.is_unique_local() => Ula,
        IpAddr::V6(ip) if global_v6(SocketAddr::new(ip.into(), 1)) => Global,
        IpAddr::V6(_) => Other,
    }
}

pub(super) fn punched_family(a: SocketAddr) -> Option<AddressFamily> {
    match a.ip() {
        IpAddr::V4(ip) if a.port() != 0 && global_v4(ip) => Some(AddressFamily::Ipv4),
        IpAddr::V6(_) if global_v6(a) => Some(AddressFamily::Ipv6),
        _ => None,
    }
}

/// Snapshot of one local host interface address used to test whether a global
/// remote address shares an on-link prefix with this machine.
#[derive(Clone, Debug, Eq, PartialEq)]
pub(super) struct LocalInterface {
    pub name: String,
    pub addr: IpAddr,
    pub prefix_len: u8,
    pub up: bool,
    pub running: bool,
    pub loopback: bool,
    pub point_to_point: bool,
}

const TUNNEL_PREFIXES: [&str; 10] = ["utun", "ipsec", "ppp", "tun", "tap", "wg", "gif", "stf", "awdl", "llw"];
const MIN_V6_PREFIX_LEN: u8 = 48;
const MIN_V4_PREFIX_LEN: u8 = 16;

fn is_tunnel_name(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    TUNNEL_PREFIXES.iter().any(|prefix| lower.starts_with(prefix))
}

fn same_prefix_v6(remote: Ipv6Addr, local: Ipv6Addr, prefix_len: u8) -> bool {
    if !(MIN_V6_PREFIX_LEN..=128).contains(&prefix_len) {
        return false;
    }
    let mask = u128::MAX.checked_shl(128 - u32::from(prefix_len)).unwrap_or(0);
    (u128::from(remote) & mask) == (u128::from(local) & mask)
}

fn same_prefix_v4(remote: Ipv4Addr, local: Ipv4Addr, prefix_len: u8) -> bool {
    if !(MIN_V4_PREFIX_LEN..=32).contains(&prefix_len) {
        return false;
    }
    let mask = u32::MAX.checked_shl(32 - u32::from(prefix_len)).unwrap_or(0);
    (u32::from(remote) & mask) == (u32::from(local) & mask)
}

/// Returns `true` when `remote` is a global unicast address on the same
/// on-link prefix as one of this machine's up, running, non-loopback,
/// non-tunnel, non-point-to-point local interface global unicast addresses.
pub(super) fn is_on_link(remote: IpAddr, interfaces: &[LocalInterface]) -> bool {
    interfaces.iter().any(|iface| {
        if !iface.up || !iface.running || iface.loopback || iface.point_to_point || is_tunnel_name(&iface.name) {
            return false;
        }
        match (remote, iface.addr) {
            (IpAddr::V6(r), IpAddr::V6(l)) => {
                global_v6(SocketAddr::new(IpAddr::V6(r), 1))
                    && global_v6(SocketAddr::new(IpAddr::V6(l), 1))
                    && same_prefix_v6(r, l, iface.prefix_len)
            }
            (IpAddr::V4(r), IpAddr::V4(l)) => global_v4(r) && global_v4(l) && same_prefix_v4(r, l, iface.prefix_len),
            _ => false,
        }
    })
}

pub(super) fn push_netdev_interface(iface: netdev::Interface, out: &mut Vec<LocalInterface>) {
    use netdev::interface::types::InterfaceType;

    let up = iface.is_up();
    let running = iface.is_running();
    let loopback = iface.is_loopback();
    // Exclude PPP/Tunnel adapters and Windows Wintun/VPN adapters (`ProprietaryVirtual`,
    // if_type 53: WireGuard, Tailscale, WARP, OpenVPN Wintun). Physical NICs are Ethernet
    // or Wireless80211 and Hyper-V/WSL switches are Ethernet; Unix/Apple never emit
    // `ProprietaryVirtual`.
    let point_to_point = iface.is_point_to_point()
        || matches!(
            iface.if_type,
            InterfaceType::Ppp | InterfaceType::Tunnel | InterfaceType::ProprietaryVirtual
        );
    // On Unix `name` is the kernel name (`en0`, `utun0`, `bridge0`) while `friendly_name`
    // is a user-defined display name (e.g. a macOS service name) and must not exclude a
    // LAN interface. On Windows `name` is a GUID and `friendly_name` holds the connection
    // name (`Wi-Fi`, `wg0`). Gate the `friendly_name` check on Windows to match the sidecar.
    let name = if is_tunnel_name(&iface.name) {
        iface.name
    } else if cfg!(windows) {
        match iface.friendly_name {
            Some(friendly) if is_tunnel_name(&friendly) => friendly,
            _ => iface.name,
        }
    } else {
        iface.name
    };
    for net in iface.ipv4 {
        out.push(LocalInterface {
            name: name.clone(),
            addr: IpAddr::V4(net.addr()),
            prefix_len: net.prefix_len(),
            up,
            running,
            loopback,
            point_to_point,
        });
    }
    for net in iface.ipv6 {
        out.push(LocalInterface {
            name: name.clone(),
            addr: IpAddr::V6(net.addr()),
            prefix_len: net.prefix_len(),
            up,
            running,
            loopback,
            point_to_point,
        });
    }
}

pub(super) fn local_interfaces() -> Vec<LocalInterface> {
    let mut out = Vec::new();
    for iface in netdev::get_interfaces() {
        push_netdev_interface(iface, &mut out);
    }
    out
}
