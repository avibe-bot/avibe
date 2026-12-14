use super::{
    connect::Authority,
    offer::{Offer, Verdict},
    path::{class, is_on_link, push_netdev_interface, AddressClass, LocalInterface, TrialRelay},
    AddressFamily::{Ipv4, Ipv6},
    SelectedPath::{Lan, Punched, Relay},
};
use iroh::{RelayMode, SecretKey, TransportAddr};
use serde_json::{json, Value};
use std::time::Duration;

#[test]
fn a_selection_gap_can_recover_once_before_its_original_deadline_but_a_refusal_is_final() {
    use super::transport::{FaultCode, Reselection};
    let at = Duration::from_millis;
    let none = Err(FaultCode::PathUnselected);
    let mut gap = Reselection::default();
    assert_eq!(gap.observe(at(0), Ok(Lan(Ipv4))), Ok(Some(Lan(Ipv4))));
    assert_eq!(gap.observe(at(10), none), Ok(None));
    assert_eq!(gap.observe(at(2999), none), Ok(None));
    assert_eq!(gap.observe(at(3009), Ok(Relay)), Ok(Some(Relay)));
    assert_eq!(gap.observe(at(3100), none), Ok(None));
    assert_eq!(gap.observe(at(6000), none), Ok(None));
    // The first observation after suspend may already see an allowed path.
    // The original deadline still wins, with no monitor tick in between.
    assert_eq!(gap.observe(at(6100), Ok(Relay)), Err(FaultCode::PathUnselected));
    let mut waiting = Reselection::default();
    assert_eq!(waiting.observe(at(1), none), Ok(None));
    assert_eq!(
        waiting.observe(at(2), Err(FaultCode::PathRefusedRelay)),
        Err(FaultCode::PathRefusedRelay)
    );
    assert_eq!(waiting.observe(at(3), Ok(Lan(Ipv4))), Err(FaultCode::PathRefusedRelay));
    assert_eq!(waiting.observe(at(4), none), Err(FaultCode::PathRefusedRelay));
}

fn parse(addresses: Value, relay: Value) -> Option<Offer> {
    parse_relay_json(addresses, &relay.to_string())
}

fn parse_relay_json(addresses: Value, relay_json: &str) -> Option<Offer> {
    let client = SecretKey::from_bytes(&[1; 32]).public();
    let peer = SecretKey::from_bytes(&[2; 32]).public();
    let host = Authority::managed("one-app.avibe.bot").unwrap();
    let raw = json!({"version":1,"status":"ready","hostname":host.host(),"instance_id":"one","generation":"g","issued_at":10,"expires_at":40,"alpn":"avibe-direct/1","endpoint":{"id":peer.to_string(),"addresses":addresses,"relay":"RELAY_JSON"},"client":{"endpoint_id":client.to_string(),"admitted_until":30}});
    let text = raw.to_string().replace("\"RELAY_JSON\"", relay_json);
    Offer::parse(&text, &host, "one", client, Duration::ZERO, Duration::ZERO)
}

#[test]
fn only_exact_trial_policy_and_home_url_enable_the_custom_map() {
    let home = "https://aps1-1.relay.n0.iroh.link./";
    let offer = parse(json!([]), json!({"policy":"public-trial-v1","url":home})).unwrap();
    let relay = offer.relay.as_ref().unwrap();
    let target = offer.bootstrap();
    assert_eq!(target.id, offer.id);
    assert_eq!(target.ip_addrs().count(), 0);
    assert_eq!(target.relay_urls().map(|url| url.as_str()).collect::<Vec<_>>(), [home]);
    let RelayMode::Custom(map) = TrialRelay::mode(Some(relay)) else {
        panic!("not a custom map")
    };
    assert_eq!(map, iroh::defaults::prod::default_relay_map());
    assert_eq!(map.urls::<Vec<_>>().len(), 4);
    for url in map.urls::<Vec<_>>() {
        assert_eq!(
            offer.selected(offer.id, &TransportAddr::Relay(url), |_| false),
            Some(Relay)
        );
    }
    assert_eq!(
        offer.selected(
            offer.id,
            &TransportAddr::Relay("https://other.invalid/".parse().unwrap()),
            |_| false,
        ),
        None
    );
    for bad in [
        Value::Null,
        json!({"url":home}),
        json!({"policy":"unknown","url":home}),
        json!({"policy":"public-trial-v1"}),
        json!({"policy":"public-trial-v1","url":"https://aps1-1.relay.n0.iroh.link/"}),
        json!({"policy":"public-trial-v1","url":"https://localhost/"}),
    ] {
        assert!(parse(json!([]), bad.clone()).is_none());
        let lan = parse(json!([{"kind":"lan","address":"10.1.1.2:123"}]), bad).unwrap();
        assert_eq!(lan.bootstrap().relay_urls().count(), 0);
        assert!(matches!(TrialRelay::mode(lan.relay.as_ref()), RelayMode::Disabled));
        assert_eq!(
            lan.selected(lan.id, &TransportAddr::Relay(home.parse().unwrap()), |_| false),
            None
        );
    }
}

#[test]
fn repeated_relay_grant_fields_do_not_authorize_a_map_or_erase_ips() {
    let policy = r#""policy":"public-trial-v1""#;
    let url = r#""url":"https://aps1-1.relay.n0.iroh.link./""#;
    for fields in [
        format!("{policy},{policy},{url}"),
        format!("{policy},{url},{url}"),
        format!(r#""policy":"unknown",{policy},{url}"#),
        format!(r#"{policy},"policy":"unknown",{url}"#),
        format!(r#"{policy},"url":"https://other.invalid/",{url}"#),
        format!(r#"{policy},{url},"url":"https://other.invalid/""#),
    ] {
        let raw = format!("{{{fields}}}");
        assert!(parse_relay_json(json!([]), &raw).is_none());
        let lan = parse_relay_json(json!([{"kind":"lan","address":"10.1.1.2:123"}]), &raw).unwrap();
        assert!(lan.relay.is_none());
        assert_eq!(
            lan.bootstrap().ip_addrs().copied().collect::<Vec<_>>(),
            ["10.1.1.2:123".parse::<std::net::SocketAddr>().unwrap()]
        );
    }
}

#[test]
fn bootstrap_and_authenticated_migration_have_distinct_authority() {
    let peer = SecretKey::from_bytes(&[2; 32]).public();
    let wrong = SecretKey::from_bytes(&[3; 32]).public();
    let ip = |a: &str| TransportAddr::Ip(a.parse().unwrap());
    let only_lan = parse(json!([{"kind":"lan","address":"10.1.1.2:123"}]), Value::Null).unwrap();
    let wide = parse(json!([{"kind":"ipv6","address":"[2606:4700::1]:123"}]), Value::Null).unwrap();
    for (addr, kind) in [
        ("10.1.1.2:123", Lan(Ipv4)),
        ("[fdab::1]:123", Lan(Ipv6)),
        ("8.8.8.8:123", Punched(Ipv4)),
        ("[2606:4700::2]:123", Punched(Ipv6)),
    ] {
        assert_eq!(wide.selected(peer, &ip(addr), |_| false), Some(kind));
        assert_eq!(wide.selected(wrong, &ip(addr), |_| false), None);
        assert_eq!(
            only_lan.selected(peer, &ip(addr), |_| false),
            (addr == "10.1.1.2:123").then_some(kind)
        );
    }
    for addr in [
        "127.0.0.1:80",
        "169.254.1.2:80",
        "198.18.0.1:80",
        "192.0.2.1:80",
        "224.0.0.1:80",
        "[fe80::1]:80",
        "[2001:db8::1]:80",
        "[2001::1]:80",
        "[3fff::1]:80",
        "[2002::1]:80",
        "[::ffff:8.8.8.8]:80",
        "[64:ff9b::1]:80",
    ] {
        assert_eq!(wide.selected(peer, &ip(addr), |_| false), None);
        assert!(parse(json!([{"kind":"ipv6","address":addr}]), Value::Null).is_none());
    }
    for (kind, addr) in [
        ("ipv4", "8.8.8.8:81"),
        ("lan", "8.8.8.8:81"),
        ("ipv6", "8.8.8.8:81"),
        ("ipv6", "[fd00::1]:81"),
        ("lan", "[2606:4700::1]:81"),
        ("ipv6", "[2606:4700::1%1]:81"),
    ] {
        assert!(parse(json!([{"kind":kind,"address":addr}]), Value::Null).is_none());
    }
}

/// Two computers on one overlay network (a tailnet), or behind one carrier's
/// NAT, reach each other in IPv4 shared address space. iroh selects that
/// path as soon as it answers; the link then names it a local one instead of
/// ending. Nothing there is ever dialled first.
#[test]
fn a_selected_path_in_shared_address_space_is_a_local_one() {
    let peer = SecretKey::from_bytes(&[2; 32]).public();
    let wrong = SecretKey::from_bytes(&[3; 32]).public();
    let ip = |a: &str| TransportAddr::Ip(a.parse().unwrap());
    let home = "https://aps1-1.relay.n0.iroh.link./";
    let relayed = parse(json!([]), json!({"policy":"public-trial-v1","url":home})).unwrap();
    let wide = parse(json!([{"kind":"ipv6","address":"[2606:4700::1]:123"}]), Value::Null).unwrap();
    let only_lan = parse(json!([{"kind":"lan","address":"10.1.1.2:123"}]), Value::Null).unwrap();
    for offer in [&relayed, &wide] {
        // The whole of 100.64.0.0/10 and no more: the addresses on either
        // side of it are public ones, and stay hole-punched.
        for (addr, kind) in [
            ("100.63.255.255:80", Punched(Ipv4)),
            ("100.64.0.0:80", Lan(Ipv4)),
            ("100.100.1.2:4433", Lan(Ipv4)),
            ("100.127.255.255:80", Lan(Ipv4)),
            ("100.128.0.0:80", Punched(Ipv4)),
        ] {
            assert_eq!(offer.selected(peer, &ip(addr), |_| false), Some(kind), "{addr}");
            // Only on the peer the grant names.
            assert_eq!(offer.selected(wrong, &ip(addr), |_| false), None, "{addr}");
        }
        assert_eq!(offer.selected(peer, &ip("100.64.0.1:0"), |_| false), None);
        // The other classes without a name stay refused.
        for addr in [
            "198.18.0.1:80",
            "169.254.1.2:80",
            "[64:ff9b::6440:1]:80",
            "[::ffff:100.64.0.1]:80",
        ] {
            assert_eq!(offer.selected(peer, &ip(addr), |_| false), None, "{addr}");
        }
    }
    // A grant for listed local addresses alone carries only those.
    assert_eq!(only_lan.selected(peer, &ip("100.64.0.1:80"), |_| false), None);
    // No offer makes such an address one to dial: it is not listed under any
    // kind, and an offer of nothing else is no offer.
    for kind in ["lan", "ipv4", "ipv6"] {
        let listed = json!([{"kind":kind,"address":"100.64.0.1:80"}]);
        assert!(parse(listed.clone(), Value::Null).is_none(), "{kind}");
        let offer = parse(listed, json!({"policy":"public-trial-v1","url":home})).unwrap();
        assert_eq!(offer.bootstrap().ip_addrs().count(), 0, "{kind}");
    }
}

/// A link is judged by the path iroh has selected, which is the one that
/// carries its data. A candidate that is open and not selected never ends a
/// link whose selected path is accepted; a selected path the grant does not
/// permit is refused whatever else is open, the relay included.
#[test]
fn a_link_is_judged_by_its_selected_path_alone() {
    let ip = |a: &str| TransportAddr::Ip(a.parse().unwrap());
    let home = "https://aps1-1.relay.n0.iroh.link./";
    let relay = || TransportAddr::Relay(home.parse().unwrap());
    let offer = parse(json!([]), json!({"policy":"public-trial-v1","url":home})).unwrap();
    let judge = |paths: Vec<(bool, TransportAddr)>| offer.judge(offer.id, paths, |_| false);

    assert_eq!(judge(vec![(true, relay())]), Verdict::Accepted(Relay));
    // A refused candidate beside the selected relay, or beside a selected
    // local path: the link stays as it is.
    for (refused, named) in [
        ("198.18.0.1:80", AddressClass::Other),
        ("169.254.1.2:80", AddressClass::Linklocal),
        ("[64:ff9b::1]:80", AddressClass::Nat64),
    ] {
        assert_eq!(
            judge(vec![(false, ip(refused)), (true, relay())]),
            Verdict::Accepted(Relay),
            "{refused}"
        );
        assert_eq!(
            judge(vec![(true, ip("10.1.1.2:80")), (false, ip(refused)), (false, relay())]),
            Verdict::Accepted(Lan(Ipv4)),
            "{refused}"
        );
        // Selected, it carries the data: refused, though the relay is open,
        // and the report can say what class of address it was.
        assert_eq!(
            judge(vec![(false, relay()), (true, ip(refused))]),
            Verdict::Refused(named),
            "{refused}"
        );
    }
    // The selection moves from the relay to a path in shared address space:
    // the link goes on, as a local one.
    assert_eq!(
        judge(vec![(false, relay()), (true, ip("100.100.1.2:4433"))]),
        Verdict::Accepted(Lan(Ipv4))
    );
    // Nothing selected is not a refusal.
    assert_eq!(
        judge(vec![(false, relay()), (false, ip("10.1.1.2:80"))]),
        Verdict::Unselected
    );
    assert_eq!(judge(Vec::new()), Verdict::Unselected);
    // Another peer's path is refused, whatever its address.
    let other = SecretKey::from_bytes(&[3; 32]).public();
    assert_eq!(
        offer.judge(other, vec![(true, relay())], |_| false),
        Verdict::Refused(AddressClass::Relay)
    );
}

/// The reports name a refused path's address by its class and nothing more
/// (the words are the fault codes', `FaultCode::refused`). The class is what
/// was seen; it permits nothing.
#[test]
fn an_address_is_reported_by_its_class_alone() {
    use AddressClass::*;
    let ip = |a: &str| TransportAddr::Ip(a.parse().unwrap());
    let home = "https://aps1-1.relay.n0.iroh.link./";
    assert_eq!(class(&TransportAddr::Relay(home.parse().unwrap())), Relay);
    for (addr, named) in [
        ("10.1.1.2:80", Private),
        ("172.31.255.255:80", Private),
        ("192.168.0.1:80", Private),
        ("100.63.255.255:80", Public),
        ("100.64.0.0:80", Cgnat),
        ("100.127.255.255:0", Cgnat),
        ("100.128.0.0:80", Public),
        ("8.8.8.8:80", Public),
        ("169.254.1.2:80", Linklocal),
        ("127.0.0.1:80", Loopback),
        ("198.18.0.1:80", Other),
        ("192.0.2.1:80", Other),
        ("224.0.0.1:80", Other),
        ("[fdab::1]:80", Ula),
        ("[fe80::1]:80", Linklocal),
        ("[::1]:80", Loopback),
        ("[2606:4700::2]:80", Global),
        ("[64:ff9b::808:808]:80", Nat64),
        ("[::ffff:8.8.8.8]:80", Mapped),
        ("[2001:db8::1]:80", Other),
        ("[2002::1]:80", Other),
    ] {
        assert_eq!(class(&ip(addr)), named, "{addr}");
    }
}

fn iface(name: &str, addr: &str, prefix_len: u8) -> LocalInterface {
    LocalInterface {
        name: name.to_owned(),
        addr: addr.parse().unwrap(),
        prefix_len,
        up: true,
        running: true,
        loopback: false,
        point_to_point: false,
    }
}

#[test]
fn same_on_link_prefix_classifies_global_address_as_lan_and_excludes_tunnels_down_and_short_masks() {
    let peer = SecretKey::from_bytes(&[2; 32]).public();
    let ip = |a: &str| TransportAddr::Ip(a.parse().unwrap());
    let home = "https://aps1-1.relay.n0.iroh.link./";
    let wide = parse(
        json!([{"kind":"ipv6","address":"[2408:8207:1980:abcd::20]:4433"}]),
        json!({"policy":"public-trial-v1","url":home}),
    )
    .unwrap();
    let only_lan = parse(json!([{"kind":"lan","address":"10.1.1.2:123"}]), Value::Null).unwrap();

    // Same /64 on an up, running, non-tunnel, non-point-to-point interface => Lan(Ipv6).
    let lan_v6 = [iface("en0", "2408:8207:1980:abcd::10", 64)];
    assert_eq!(
        wide.selected(peer, &ip("[2408:8207:1980:abcd::20]:4433"), |addr| is_on_link(
            addr, &lan_v6
        )),
        Some(Lan(Ipv6))
    );
    assert_eq!(
        wide.judge(peer, vec![(true, ip("[2408:8207:1980:abcd::20]:4433"))], |addr| {
            is_on_link(addr, &lan_v6)
        },),
        Verdict::Accepted(Lan(Ipv6))
    );

    // Bridge members are fine.
    let bridge = [iface("bridge0", "2408:8207:1980:abcd::10", 64)];
    assert_eq!(
        wide.selected(peer, &ip("[2408:8207:1980:abcd::20]:4433"), |addr| is_on_link(
            addr, &bridge
        )),
        Some(Lan(Ipv6))
    );

    // Another global IPv6 prefix => stays Punched(Ipv6).
    assert_eq!(
        wide.selected(peer, &ip("[2408:8207:1980:ffff::20]:4433"), |addr| is_on_link(
            addr, &lan_v6
        )),
        Some(Punched(Ipv6))
    );

    // Point-to-point interface with matching prefix => stays Punched(Ipv6).
    let mut p2p = iface("en0", "2408:8207:1980:abcd::10", 64);
    p2p.point_to_point = true;
    assert_eq!(
        wide.selected(peer, &ip("[2408:8207:1980:abcd::20]:4433"), |addr| {
            is_on_link(addr, std::slice::from_ref(&p2p))
        }),
        Some(Punched(Ipv6))
    );

    // Tunnel/VPN/relay-named interfaces with matching prefix => stays Punched(Ipv6).
    for name in [
        "utun0", "UTUN3", "ipsec0", "ppp0", "tun0", "tap0", "wg0", "WG1", "gif0", "stf0", "awdl0", "llw0",
    ] {
        let tunnel = [iface(name, "2408:8207:1980:abcd::10", 64)];
        assert_eq!(
            wide.selected(peer, &ip("[2408:8207:1980:abcd::20]:4433"), |addr| is_on_link(
                addr, &tunnel
            )),
            Some(Punched(Ipv6)),
            "{name}"
        );
    }

    // Loopback interface with matching prefix => stays Punched(Ipv6).
    let mut lo = iface("lo0", "2408:8207:1980:abcd::10", 64);
    lo.loopback = true;
    assert_eq!(
        wide.selected(peer, &ip("[2408:8207:1980:abcd::20]:4433"), |addr| {
            is_on_link(addr, std::slice::from_ref(&lo))
        }),
        Some(Punched(Ipv6))
    );

    // Interface that is down or not running => stays Punched(Ipv6).
    let mut not_up = iface("en0", "2408:8207:1980:abcd::10", 64);
    not_up.up = false;
    let mut not_running = iface("en0", "2408:8207:1980:abcd::10", 64);
    not_running.running = false;
    for down in [not_up, not_running] {
        assert_eq!(
            wide.selected(peer, &ip("[2408:8207:1980:abcd::20]:4433"), |addr| {
                is_on_link(addr, std::slice::from_ref(&down))
            }),
            Some(Punched(Ipv6))
        );
    }

    // Minimum IPv6 prefix length is /48; shorter masks (/47, /0) stay Punched(Ipv6).
    let v6_48 = [iface("en0", "2408:8207:1980::1", 48)];
    assert_eq!(
        wide.selected(peer, &ip("[2408:8207:1980:abcd::20]:4433"), |addr| is_on_link(
            addr, &v6_48
        )),
        Some(Lan(Ipv6))
    );
    for short in [47, 32, 0] {
        let short_mask = [iface("en0", "2408:8207:1980:abcd::10", short)];
        assert_eq!(
            wide.selected(peer, &ip("[2408:8207:1980:abcd::20]:4433"), |addr| is_on_link(
                addr,
                &short_mask
            )),
            Some(Punched(Ipv6)),
            "/{short}"
        );
    }

    // IPv4 public on same prefix (/24, /16) => Lan(Ipv4); shorter than /16 or other public IP => Punched(Ipv4).
    let lan_v4_24 = [iface("en0", "93.184.216.10", 24)];
    assert_eq!(
        wide.selected(peer, &ip("93.184.216.20:4433"), |addr| is_on_link(addr, &lan_v4_24)),
        Some(Lan(Ipv4))
    );
    let lan_v4_16 = [iface("en0", "93.184.1.10", 16)];
    assert_eq!(
        wide.selected(peer, &ip("93.184.216.20:4433"), |addr| is_on_link(addr, &lan_v4_16)),
        Some(Lan(Ipv4))
    );
    for short in [15, 8, 0] {
        let short_v4 = [iface("en0", "93.184.216.10", short)];
        assert_eq!(
            wide.selected(peer, &ip("93.184.216.20:4433"), |addr| is_on_link(addr, &short_v4)),
            Some(Punched(Ipv4)),
            "/{short}"
        );
    }
    assert_eq!(
        wide.selected(peer, &ip("8.8.8.8:4433"), |addr| is_on_link(addr, &lan_v4_24)),
        Some(Punched(Ipv4))
    );

    // Existing classifications stay unchanged: ULA/private/CGNAT => Lan, Relay => Relay,
    // link-local still refused by Offer::selected, LAN-only grant still refuses unlisted global IPv6.
    assert_eq!(
        wide.selected(peer, &ip("[fdab::1]:4433"), |addr| is_on_link(addr, &lan_v6)),
        Some(Lan(Ipv6))
    );
    assert_eq!(
        wide.selected(peer, &ip("192.168.1.5:4433"), |addr| is_on_link(addr, &lan_v6)),
        Some(Lan(Ipv4))
    );
    assert_eq!(
        wide.selected(peer, &ip("100.64.0.1:4433"), |addr| is_on_link(addr, &lan_v6)),
        Some(Lan(Ipv4))
    );
    assert_eq!(
        wide.selected(peer, &TransportAddr::Relay(home.parse().unwrap()), |addr| is_on_link(
            addr, &lan_v6
        )),
        Some(Relay)
    );
    assert_eq!(
        wide.selected(peer, &ip("[fe80::1]:4433"), |addr| is_on_link(addr, &lan_v6)),
        None
    );
    assert_eq!(
        wide.selected(peer, &ip("169.254.1.2:4433"), |addr| is_on_link(addr, &lan_v6)),
        None
    );
    assert_eq!(
        only_lan.selected(peer, &ip("[2408:8207:1980:abcd::20]:4433"), |addr| is_on_link(
            addr, &lan_v6
        )),
        None
    );
    // Candidate parsing is unchanged: global IPv6 is never accepted under kind "lan".
    assert!(parse(
        json!([{"kind":"lan","address":"[2408:8207:1980:abcd::20]:4433"}]),
        Value::Null,
    )
    .is_none());
}

#[test]
fn on_link_closure_is_never_called_for_lan_relay_or_refused_paths() {
    use std::cell::Cell;

    let peer = SecretKey::from_bytes(&[2; 32]).public();
    let wrong = SecretKey::from_bytes(&[3; 32]).public();
    let ip = |a: &str| TransportAddr::Ip(a.parse().unwrap());
    let home = "https://aps1-1.relay.n0.iroh.link./";
    let wide = parse(
        json!([{"kind":"ipv6","address":"[2408:8207:1980:abcd::20]:4433"}]),
        json!({"policy":"public-trial-v1","url":home}),
    )
    .unwrap();
    let only_lan = parse(json!([{"kind":"lan","address":"10.1.1.2:123"}]), Value::Null).unwrap();
    let mut loopback_offer = parse(json!([{"kind":"lan","address":"10.1.1.2:123"}]), Value::Null).unwrap();
    loopback_offer.candidates.push("127.0.0.1:4433".parse().unwrap());

    let calls = Cell::new(0usize);
    let count_true = |_: std::net::IpAddr| {
        calls.set(calls.get() + 1);
        true
    };

    // Private IPv4, ULA, CGNAT, listed loopback, Relay, and refused paths never invoke on_link.
    assert_eq!(
        wide.selected(peer, &ip("192.168.1.5:4433"), count_true),
        Some(Lan(Ipv4))
    );
    assert_eq!(wide.selected(peer, &ip("[fdab::1]:4433"), count_true), Some(Lan(Ipv6)));
    assert_eq!(wide.selected(peer, &ip("100.64.0.1:4433"), count_true), Some(Lan(Ipv4)));
    assert_eq!(
        loopback_offer.selected(peer, &ip("127.0.0.1:4433"), count_true),
        Some(Lan(Ipv4))
    );
    assert_eq!(
        wide.selected(peer, &TransportAddr::Relay(home.parse().unwrap()), count_true),
        Some(Relay)
    );
    assert_eq!(wide.selected(peer, &ip("[fe80::1]:4433"), count_true), None);
    assert_eq!(wide.selected(peer, &ip("169.254.1.2:4433"), count_true), None);
    assert_eq!(
        wide.selected(wrong, &ip("[2408:8207:1980:abcd::20]:4433"), count_true),
        None
    );
    assert_eq!(
        only_lan.selected(peer, &ip("[2408:8207:1980:abcd::20]:4433"), count_true),
        None
    );
    assert_eq!(
        wide.judge(peer, vec![(true, ip("[fdab::1]:4433"))], count_true),
        Verdict::Accepted(Lan(Ipv6))
    );
    assert_eq!(calls.get(), 0);

    // Only permitted global unicast IPv6 / public IPv4 paths consult on_link.
    assert_eq!(
        wide.selected(peer, &ip("[2408:8207:1980:abcd::20]:4433"), count_true),
        Some(Lan(Ipv6))
    );
    assert_eq!(calls.get(), 1);
    assert_eq!(
        wide.selected(peer, &ip("93.184.216.20:4433"), count_true),
        Some(Lan(Ipv4))
    );
    assert_eq!(calls.get(), 2);
}

#[test]
fn netdev_interface_mapping_preserves_windows_friendly_tunnel_names_and_tunnel_types() {
    use netdev::{
        interface::{flags, types::InterfaceType},
        ipnet::Ipv6Net,
        Interface,
    };

    #[cfg(unix)]
    let up_flags = (flags::IFF_UP | flags::IFF_RUNNING) as u32;
    #[cfg(not(unix))]
    let up_flags = flags::IFF_UP;
    let net: Ipv6Net = "2408:8207:1980:abcd::10/64".parse().unwrap();
    let remote: std::net::IpAddr = "2408:8207:1980:abcd::20".parse().unwrap();

    // Up non-tunnel Wi-Fi / Ethernet interface matches on-link.
    let mut lan = Interface::dummy();
    lan.name = "{11111111-2222-3333-4444-555555555555}".into();
    lan.friendly_name = Some("Wi-Fi".into());
    lan.if_type = InterfaceType::Wireless80211;
    lan.flags = up_flags;
    lan.ipv6 = vec![net];
    let mut mapped = Vec::new();
    push_netdev_interface(lan, &mut mapped);
    assert!(is_on_link(remote, &mapped));

    // On Windows a GUID adapter with a tunnel friendly name (e.g. `wg0`) is excluded;
    // on Unix/macOS `friendly_name` is a user-defined display name (e.g. `WG Home` / `Tap Office`)
    // and must not exclude a physical LAN interface.
    let mut friendly_named = Interface::dummy();
    friendly_named.name = if cfg!(windows) {
        "{aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee}".into()
    } else {
        "en0".into()
    };
    friendly_named.friendly_name = Some(if cfg!(windows) { "wg0".into() } else { "WG Home".into() });
    friendly_named.if_type = InterfaceType::Ethernet;
    friendly_named.flags = up_flags;
    friendly_named.ipv6 = vec![net];
    let mut mapped = Vec::new();
    push_netdev_interface(friendly_named, &mut mapped);
    assert_eq!(is_on_link(remote, &mapped), !cfg!(windows));

    // Tunnel, PPP, and ProprietaryVirtual (Windows Wintun/Tailscale/WireGuard/WARP) interface
    // types are excluded even without IFF_POINTOPOINT or a matching tunnel name prefix.
    for (if_type, friendly) in [
        (InterfaceType::Tunnel, "Tunnel"),
        (InterfaceType::Ppp, "PPP"),
        (InterfaceType::ProprietaryVirtual, "Tailscale"),
        (InterfaceType::ProprietaryVirtual, "WireGuard"),
    ] {
        let mut typed_tunnel = Interface::dummy();
        typed_tunnel.name = "en9".into();
        typed_tunnel.friendly_name = Some(friendly.into());
        typed_tunnel.if_type = if_type;
        typed_tunnel.flags = up_flags;
        typed_tunnel.ipv6 = vec![net];
        let mut mapped = Vec::new();
        push_netdev_interface(typed_tunnel, &mut mapped);
        assert!(!is_on_link(remote, &mapped), "{if_type:?} ({friendly})");
    }
}
