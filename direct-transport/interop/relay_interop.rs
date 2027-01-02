// Compiled only in the unit-test executable. Neither the test CA nor the
// loopback relay selector is a feature or an environment input to the binary.
use super::*;
use tokio::io::AsyncBufReadExt;

fn url() -> RelayUrl {
    "https://127.0.0.1:33443/".parse().unwrap()
}
pub(super) fn trust() -> iroh_relay::tls::CaTlsConfig {
    iroh_relay::tls::CaTlsConfig::custom_roots([std::fs::read("ca.der").unwrap().into()])
}

#[tokio::test]
#[ignore = "child of isolated relay interop fixture"]
async fn sidecar() {
    let fixture: TestRelay = (RelayMap::from(url()), |builder| {
        builder.ca_tls_config(trust())
    });
    run(&Control::new(), Some(fixture)).await.unwrap();
    // stdin uses a blocking Tokio reader; same shutdown model as main.
    std::process::exit(0);
}

#[tokio::test]
#[ignore = "child of isolated relay interop fixture"]
async fn client() {
    let mut report = NetReportConfig::minimal();
    report.https_probes = true;
    let ep = Endpoint::builder(presets::Minimal)
        .relay_mode(RelayMode::Custom(RelayMap::from(url())))
        .portmapper_config(PortmapperConfig::Disabled)
        .net_report_config(report)
        .ca_tls_config(trust())
        .bind()
        .await
        .unwrap();
    assert!(ep.address_lookup().unwrap().is_empty());
    println!("CLIENT {}", ep.id());
    let mut input = BufReader::new(tokio::io::stdin()).lines();
    let id = input.next_line().await.unwrap().unwrap().parse().unwrap();
    let conn = ep
        .connect(EndpointAddr::new(id).with_relay_url(url()), ALPN.as_bytes())
        .await
        .unwrap();
    let selected = || {
        let paths = conn.paths();
        let chosen: Vec<_> = paths.iter().filter(|p| p.is_selected()).collect();
        assert_eq!(chosen.len(), 1);
        assert!(chosen[0].is_relay());
    };
    let bridge = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    println!("BRIDGE {}", bridge.local_addr().unwrap().port());
    let (tcp, _) = bridge.accept().await.unwrap();
    let (mut upstream, mut downstream) = conn.open_bi().await.unwrap();
    let (mut read, mut write) = tcp.into_split();
    selected();
    // The driver holds its bridge open until it verifies the response.
    tokio::select! {
        res = tokio::io::copy(&mut read, &mut upstream) => { res.unwrap(); },
        res = tokio::io::copy(&mut downstream, &mut write) => { res.unwrap(); },
    }
    selected();
    println!("PATH local-relay");
    ep.close().await;
}

// PROBE ONLY, never merged: how long a dial takes with a fresh endpoint (as the App
// makes one at each return). First stdin line: the sidecar's ID, and after a space
// its UDP address if the local way is open too.
#[tokio::test]
#[ignore = "child of isolated relay interop fixture"]
async fn dial_timer() {
    let mut input = BufReader::new(tokio::io::stdin()).lines();
    let first = input.next_line().await.unwrap().unwrap();
    let mut words = first.split(' ');
    let remote: iroh::EndpointId = words.next().unwrap().parse().unwrap();
    let local: Option<SocketAddr> = words.next().map(|word| word.parse().unwrap());
    let rounds: u32 = words.next().map(|word| word.parse().unwrap()).unwrap_or(3);
    let mut kept = Vec::new();
    // With the local way open, one key dials every time, as one phone does.
    let one_key = local.map(|_| iroh::SecretKey::generate());
    for round in 0..rounds {
        let key = one_key.clone().unwrap_or_else(iroh::SecretKey::generate);
        println!("KEY {}", key.public());
        assert_eq!(input.next_line().await.unwrap().unwrap(), "GO");
        let t0 = Instant::now();
        let ep = Endpoint::builder(presets::Minimal)
            .secret_key(key)
            .relay_mode(RelayMode::Custom(RelayMap::from(url())))
            .portmapper_config(PortmapperConfig::Disabled)
            .ca_tls_config(trust())
            .bind()
            .await
            .unwrap();
        let mut address = EndpointAddr::new(remote).with_relay_url(url());
        if let Some(local) = local {
            address = address.with_ip_addr(local);
        }
        let dialled = time::timeout(Duration::from_secs(8), ep.connect(address, ALPN.as_bytes())).await;
        let connect_ms = t0.elapsed().as_millis();
        match dialled {
            Ok(Ok(conn)) => {
                let way = |conn: &iroh::endpoint::Connection| {
                    let paths = conn.paths();
                    let chosen: Vec<_> = paths.iter().filter(|p| p.is_selected()).collect();
                    match chosen.first() {
                        Some(path) if path.is_relay() => "relay",
                        Some(path) if path.is_ip() => "ip",
                        _ => "none",
                    }
                };
                let at_once = way(&conn);
                println!("DIAL round={round} connect_ms={connect_ms} way={at_once}");
                if one_key.is_some() {
                    conn.close(VarInt::from_u32(0), b"probe");
                    ep.close().await;
                } else {
                    kept.push((ep, conn));
                }
            }
            Ok(Err(error)) => println!("DIAL round={round} connect_ms={connect_ms} way=failed {error:#}"),
            Err(_) => println!("DIAL round={round} connect_ms={connect_ms} way=timeout"),
        }
    }
    if let Some(key) = one_key.clone() {
        // The same key, by the relay alone, after every copy of its dials at home has arrived.
        time::sleep(Duration::from_millis(800)).await;
        for attempt in 0..2 {
            let t0 = Instant::now();
            let ep = Endpoint::builder(presets::Minimal)
                .secret_key(key.clone())
                .relay_mode(RelayMode::Custom(RelayMap::from(url())))
                .portmapper_config(PortmapperConfig::Disabled)
                .ca_tls_config(trust())
                .bind()
                .await
                .unwrap();
            let dialled = time::timeout(
                Duration::from_secs(8),
                ep.connect(EndpointAddr::new(remote).with_relay_url(url()), ALPN.as_bytes()),
            )
            .await;
            println!(
                "DIAL same_key_by_relay_{attempt} connect_ms={} ok={}",
                t0.elapsed().as_millis(),
                matches!(dialled, Ok(Ok(_)))
            );
            ep.close().await;
        }
    }
    if one_key.is_some() {
        // Another key, at once, by the relay alone: does what the first key left standing hold it up?
        let key = iroh::SecretKey::generate();
        println!("KEY {}", key.public());
        assert_eq!(input.next_line().await.unwrap().unwrap(), "GO");
        let t0 = Instant::now();
        let ep = Endpoint::builder(presets::Minimal)
            .secret_key(key)
            .relay_mode(RelayMode::Custom(RelayMap::from(url())))
            .portmapper_config(PortmapperConfig::Disabled)
            .ca_tls_config(trust())
            .bind()
            .await
            .unwrap();
        let dialled = time::timeout(
            Duration::from_secs(8),
            ep.connect(EndpointAddr::new(remote).with_relay_url(url()), ALPN.as_bytes()),
        )
        .await;
        println!(
            "DIAL another_key_by_relay connect_ms={} ok={}",
            t0.elapsed().as_millis(),
            matches!(dialled, Ok(Ok(_)))
        );
        ep.close().await;
    }
    // Hold the links while home's unfinished handshakes run out, then say which way each has.
    time::sleep(Duration::from_secs(7)).await;
    for (index, (ep, conn)) in kept.into_iter().enumerate() {
        let paths = conn.paths();
        let relay = paths.iter().any(|p| p.is_selected() && p.is_relay());
        println!("DIAL later round={index} way={} closed={}", if relay { "relay" } else { "ip" }, conn.close_reason().is_some());
        conn.close(VarInt::from_u32(0), b"probe");
        ep.close().await;
    }
    println!("DONE");
}
