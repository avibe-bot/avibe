//! Use a single private address on this host for both fixture peers. Browser
//! requests enter the production authenticated loopback listener.
use super::{
    credential_tests::connect_at,
    handover_tests::echo_socket,
    listener::Listener,
    offer::ALPN,
    shell::{wait_for_opening_route, OPENING_BUDGET},
    Client, PreferredPath, SelectedPath,
};
use iroh::{
    dns::{FallbackMode, NameserverConfig},
    endpoint::presets,
    Endpoint, RelayMode, RelayUrl, TransportAddr,
};
use serde_json::json;
use std::{
    net::IpAddr,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::UdpSocket,
    sync::oneshot,
    time::{timeout, Instant},
};

const HOST: &str = "opening-fixture-app.avibe.bot";
const RELAY_HOME: &str = "https://aps1-1.relay.n0.iroh.link./";

#[tokio::test]
#[ignore = "requires a private IPv4 interface; run on a native LAN fixture"]
async fn cold_lan_first_navigation() {
    scenario(false, false).await;
}

#[tokio::test]
#[ignore = "requires a private IPv4 interface; run on a native LAN fixture"]
async fn route_deadline_and_late_direct() {
    scenario(true, false).await;
}

#[tokio::test]
#[ignore = "requires a private IPv4 interface; run on a native LAN fixture"]
async fn unchanged_renewal_keeps_the_lan_link_and_its_relay_grant() {
    scenario(false, true).await;
}

async fn scenario(late: bool, with_relay: bool) {
    timeout(Duration::from_secs(15), async {
        let ip = super::path::local_interfaces()
            .into_iter()
            .find_map(|interface| match interface.addr {
                IpAddr::V4(ip) if interface.up && !interface.loopback && ip.is_private() => Some(ip),
                _ => None,
            })
            .expect("native LAN fixture needs a private IPv4 address");
        let server = Endpoint::builder(presets::Minimal)
            .relay_mode(RelayMode::Disabled)
            .alpns(vec![ALPN.to_vec()])
            .clear_ip_transports()
            .bind_addr((ip, 0))
            .unwrap()
            .bind()
            .await
            .unwrap();
        let address = server.bound_sockets()[0];
        let peer_id = server.id().to_string();
        let mut client = Client::new(HOST, "fixture".into()).await.unwrap();
        // Blackhole relay DNS on a fixture-owned socket. Neither peer should
        // contact the production relay, even though the grant permits it.
        let dns = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        client.fixture_dns = Some(
            iroh::dns::DnsResolver::builder()
                .add_nameserver_config(
                    NameserverConfig::udp(dns.local_addr().unwrap().ip()).with_port(dns.local_addr().unwrap().port()),
                )
                .with_fallback_mode(FallbackMode::Never)
                .build(),
        );
        let publics = Arc::new(AtomicUsize::new(0));
        let counted = publics.clone();
        client.listener = Listener::bind_via(
            client.host.clone(),
            client.links.subscribe(),
            client.status.clone(),
            move |_| {
                let counted = counted.clone();
                async move {
                    counted.fetch_add(1, Ordering::SeqCst);
                    echo_socket().await
                }
            },
        )
        .await
        .unwrap();
        let proxy = client.route().unwrap().proxy;
        let window = client.handover().window_credential("first-workbench").unwrap();
        let head = client.host.direct_head();
        let peer = tokio::spawn(async move {
            let connection = server.accept().await.unwrap().await.unwrap();
            // One health CONNECT followed by the very first document, then assets and API.
            for route in [
                None,
                Some("/"),
                Some("/workbench.js"),
                Some("/workbench.css"),
                Some("/api/session"),
            ] {
                let (mut send, mut recv) = connection.accept_bi().await.unwrap();
                let mut connect = vec![0; head.len()];
                recv.read_exact(&mut connect).await.unwrap();
                assert_eq!(connect, head);
                send.write_all(b"HTTP/1.1 200 OK\r\n\r\n").await.unwrap();
                if let Some(route) = route {
                    let request = format!("GET {route} HTTP/1.1\r\n\r\n");
                    let mut got = vec![0; request.len()];
                    recv.read_exact(&mut got).await.unwrap();
                    assert_eq!(got, request.as_bytes());
                    send.write_all(b"LAN").await.unwrap();
                }
                let _ = send.finish();
            }
            connection.closed().await;
            server.close().await;
        });
        let (attached, attach_ack) = oneshot::channel();
        attached.send(true).unwrap();
        let (release, released) = oneshot::channel();
        let (settled, settled_ack) = oneshot::channel();
        let deadline = Instant::now() + OPENING_BUDGET;
        let endpoint = client.key.public().to_string();
        let relay = if with_relay {
            json!({"policy":"public-trial-v1","url":RELAY_HOME})
        } else {
            serde_json::Value::Null
        };
        let answer = json!({"version":1,"status":"ready","hostname":HOST,"instance_id":"fixture",
            "generation":"fixture","issued_at":100,"expires_at":130,"alpn":"avibe-direct/1",
            "endpoint":{"id":peer_id,"addresses":[{"kind":"lan","address":address.to_string()}],"relay":relay},
            "client":{"endpoint_id":endpoint,"admitted_until":130}})
        .to_string();
        let opening = answer.clone();
        let worker = tokio::spawn(async move {
            let ok = client
                .prepare_lan(|_| async move {
                    released.await.unwrap();
                    Some(opening)
                })
                .await;
            let _ = settled.send(());
            assert!(ok, "validated LAN probe should succeed");
            client
        });
        // Leave one authenticated public flow open across the late promotion.
        let mut existing = if late {
            assert!(wait_for_opening_route(deadline, attach_ack, settled_ack).await);
            assert!(Instant::now() >= deadline);
            let mut stream = connect_at(proxy, HOST, &window, 200).await;
            stream.write_all(b"first-document").await.unwrap();
            let mut echo = [0; 14];
            stream.read_exact(&mut echo).await.unwrap();
            assert_eq!(&echo, b"first-document");
            release.send(()).unwrap();
            Some(stream)
        } else {
            release.send(()).unwrap();
            assert!(wait_for_opening_route(deadline, attach_ack, settled_ack).await);
            assert!(worker.is_finished() || Instant::now() < deadline);
            None
        };
        let mut client = worker.await.unwrap();
        if with_relay {
            let first = client.links.borrow().as_ref().unwrap().clone();
            assert_eq!(
                client
                    .refresh_reply(|_| async { super::rendezvous::Reply::Ready(answer) })
                    .await,
                super::RefreshOutcome::Renewed
            );
            let renewed = client.links.borrow().as_ref().unwrap().clone();
            assert!(
                Arc::ptr_eq(&first, &renewed),
                "the unchanged grant keeps the established link"
            );
            let relay: RelayUrl = RELAY_HOME.parse().unwrap();
            let endpoint = &renewed.fixture_endpoint;
            let peer = endpoint.remote_info(renewed.offer.id).await.unwrap();
            assert!(
                peer.addrs()
                    .any(|path| path.addr() == &TransportAddr::Relay(relay.clone())),
                "the same connection knows the permitted relay path"
            );
            assert!(
                endpoint.remove_relay(&relay).await.is_some(),
                "the same endpoint supports the permitted relay transport"
            );
        }
        assert!(matches!(
            client.path_changes().borrow().preferred,
            PreferredPath::Direct(SelectedPath::Lan(_))
        ));
        assert_eq!(client.route().unwrap().proxy, proxy);
        for route in ["/", "/workbench.js", "/workbench.css", "/api/session"] {
            let mut stream = connect_at(proxy, HOST, &window, 200).await;
            stream
                .write_all(format!("GET {route} HTTP/1.1\r\n\r\n").as_bytes())
                .await
                .unwrap();
            let mut data = [0; 3];
            stream.read_exact(&mut data).await.unwrap();
            assert_eq!(&data, b"LAN");
        }
        if let Some(stream) = existing.as_mut() {
            stream.write_all(b"still-here").await.unwrap();
            let mut echo = [0; 10];
            stream.read_exact(&mut echo).await.unwrap();
            assert_eq!(&echo, b"still-here");
        }
        assert_eq!(publics.load(Ordering::SeqCst), usize::from(late));
        drop(client);
        peer.await.unwrap();
    })
    .await
    .expect("bounded LAN opening fixture");
}

#[tokio::test(start_paused = true)]
async fn a_lost_platform_callback_cannot_hold_the_opening_past_its_route_budget() {
    let (_attached, attach_ack) = oneshot::channel();
    let (_settled, settled_ack) = oneshot::channel();
    let start = Instant::now();
    assert!(!wait_for_opening_route(start + OPENING_BUDGET, attach_ack, settled_ack).await);
    assert_eq!(start.elapsed(), OPENING_BUDGET);
}
