use super::*;
use avibe_system_proxy::Policy;
use std::sync::OnceLock;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
};
use tokio_rustls::{
    rustls::{self, pki_types::PrivatePkcs8KeyDer},
    TlsAcceptor,
};

const HOSTNAME: &str = "unit-app.avibe.bot";

async fn listener() -> TcpListener {
    TcpListener::bind("127.0.0.1:0").await.unwrap()
}

fn login(url: &str) -> Request {
    Request {
        method: Method::POST,
        url: url.parse().unwrap(),
        headers: HeaderMap::new(),
        body: Some(serde_json::json!({"code":"once"})),
    }
}

async fn head(stream: &mut (impl AsyncReadExt + Unpin)) -> String {
    let mut bytes = Vec::new();
    while !bytes.ends_with(b"\r\n\r\n") {
        bytes.push(stream.read_u8().await.unwrap());
    }
    String::from_utf8(bytes).unwrap()
}

async fn connect(proxy: &TcpListener) -> TcpStream {
    let (mut stream, _) = proxy.accept().await.unwrap();
    let request = head(&mut stream).await;
    assert_eq!(
        request,
        "CONNECT unit-app.avibe.bot:443 HTTP/1.1\r\nHost: unit-app.avibe.bot:443\r\n\r\n"
    );
    stream
}

fn fixture() -> (TlsAcceptor, Vec<u8>) {
    static FIXTURE: OnceLock<(TlsAcceptor, Vec<u8>)> = OnceLock::new();
    FIXTURE
        .get_or_init(|| {
            let temp = tempfile::tempdir().unwrap();
            let dir = temp.path();
            let conf = "[req]\nprompt=no\ndistinguished_name=dn\n[dn]\nCN=test-only\n[ca]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\n[leaf]\nbasicConstraints=critical,CA:FALSE\nsubjectAltName=DNS:unit-app.avibe.bot\nextendedKeyUsage=serverAuth\n";
            std::fs::write(dir.join("fixture.cnf"), conf).unwrap();
            let openssl = if cfg!(windows) && std::path::Path::new(r"C:\Program Files\Git\usr\bin\openssl.exe").is_file() {
                r"C:\Program Files\Git\usr\bin\openssl.exe"
            } else {
                "openssl"
            };
            for args in [
                "req -config fixture.cnf -x509 -extensions ca -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 1 -keyout ca.key -out ca.pem",
                "req -config fixture.cnf -subj /CN=unit-app.avibe.bot -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout leaf.key -out leaf.csr",
                "x509 -req -in leaf.csr -CA ca.pem -CAkey ca.key -set_serial 2 -days 1 -extfile fixture.cnf -extensions leaf -outform DER -out leaf.der",
                "x509 -in ca.pem -outform DER -out ca.der",
                "pkcs8 -topk8 -nocrypt -in leaf.key -outform DER -out key.der",
            ] {
                let output = std::process::Command::new(openssl)
                    .env("OPENSSL_CONF", dir.join("fixture.cnf"))
                    .current_dir(dir)
                    .args(args.split_ascii_whitespace())
                    .output()
                    .unwrap();
                assert!(output.status.success(), "{}", String::from_utf8_lossy(&output.stderr));
            }
            let read = |name| std::fs::read(dir.join(name)).unwrap();
            let config = rustls::ServerConfig::builder_with_provider(Arc::new(rustls::crypto::ring::default_provider()))
                .with_safe_default_protocol_versions()
                .unwrap()
                .with_no_client_auth()
                .with_single_cert(
                    vec![read("leaf.der").into()],
                    PrivatePkcs8KeyDer::from(read("key.der")).into(),
                )
                .unwrap();
            (TlsAcceptor::from(Arc::new(config)), read("ca.der"))
        })
        .clone()
}

fn transport(proxy: &TcpListener, origin: &TcpListener) -> (HttpTransport, TlsAcceptor) {
    let (tls, root) = fixture();
    let mut client = HttpTransport::new("test").unwrap();
    client.policy = Policy::Http("127.0.0.1".into(), proxy.local_addr().unwrap().port());
    client.test_root = Some(root.clone().into());
    client.client = HttpTransport::builder(&client.user_agent)
        .resolve(HOSTNAME, origin.local_addr().unwrap())
        .add_root_certificate(reqwest::Certificate::from_der(&root).unwrap())
        .build()
        .unwrap();
    (client, tls)
}

async fn serve_login(tls: TlsAcceptor, stream: TcpStream) {
    let mut stream = tls.accept(stream).await.unwrap();
    check_login(&mut stream).await;
    stream
        .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        .await
        .unwrap();
}

async fn check_login(stream: &mut tokio_rustls::server::TlsStream<TcpStream>) {
    let request = head(stream).await;
    assert!(
        request.starts_with("POST /auth/callback HTTP/1.1\r\n")
            || request.starts_with("POST /auth/callback?code=secret HTTP/1.1\r\n")
    );
    let lower = request.to_ascii_lowercase();
    assert!(lower.contains("host: unit-app.avibe.bot\r\n"));
    assert!(lower.contains("user-agent: avibedesktop/test\r\n"));
    check_login_body(stream).await;
}

async fn check_login_body(stream: &mut (impl AsyncReadExt + Unpin)) {
    let mut body = [0; 15];
    stream.read_exact(&mut body).await.unwrap();
    assert_eq!(&body, br#"{"code":"once"}"#);
}

#[tokio::test]
async fn loopback_never_contacts_proxy() {
    let proxy = listener().await;
    let origin = listener().await;
    let mut client = HttpTransport::new("test").unwrap();
    client.policy = Policy::Http("127.0.0.1".into(), proxy.local_addr().unwrap().port());
    let url = format!("http://{}/auth/callback", origin.local_addr().unwrap());
    let server = async {
        let (mut stream, _) = origin.accept().await.unwrap();
        assert!(head(&mut stream).await.starts_with("POST /auth/callback "));
        // Closing with unread POST bytes can reset the connection before Windows
        // delivers the response. Consume the same body as the TLS fixture.
        check_login_body(&mut stream).await;
        stream
            .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            .await
            .unwrap();
    };
    let (result, ()) = tokio::join!(client.send(login(&url)), bounded(server));
    assert!(result.unwrap().success());
    assert!(!client.attempted.load(Ordering::Relaxed));
    assert_idle(&proxy).await;
}

async fn bounded(future: impl std::future::Future<Output = ()>) {
    // Must exceed proxy.rs's 3 s dial timeout plus debug-mode TLS handshake
    // under parallel CI load while staying below CONNECT_TIMEOUT (20 s).
    tokio::time::timeout(Duration::from_secs(15), future)
        .await
        .expect("fixture did not receive the request");
}

async fn assert_idle(listener: &TcpListener) {
    assert!(tokio::time::timeout(Duration::from_millis(50), listener.accept())
        .await
        .is_err());
}

#[tokio::test]
async fn untrusted_proxy_certificate_receives_zero_application_bytes() {
    let proxy = listener().await;
    let origin = listener().await;
    let (mut client, tls) = transport(&proxy, &origin);
    client.test_root = None;
    let server = async {
        let mut stream = connect(&proxy).await;
        stream.write_all(b"HTTP/1.1 200 OK\r\n\r\n").await.unwrap();
        let err = tls.accept(stream).await.unwrap_err();
        assert!(err.to_string().contains("UnknownCA"), "{err}");
    };
    let (result, ()) = tokio::join!(
        client.send(login("https://unit-app.avibe.bot/auth/callback")),
        bounded(server)
    );
    assert!(result.is_err());
    assert_idle(&origin).await;
}

#[tokio::test]
async fn closed_proxy_falls_back_to_one_direct_login() {
    let proxy = listener().await;
    let origin = listener().await;
    let (client, tls) = transport(&proxy, &origin);
    drop(proxy);
    let url = format!("https://{HOSTNAME}/auth/callback");
    let server = async { serve_login(tls, origin.accept().await.unwrap().0).await };
    let (result, ()) = tokio::join!(client.send(login(&url)), bounded(server));
    assert_eq!(result.unwrap().body, b"ok");
    assert!(client.attempted.load(Ordering::Relaxed));
    assert_idle(&origin).await;
}

#[tokio::test]
async fn disconnect_after_connect_never_replays_login() {
    let proxy = listener().await;
    let origin = listener().await;
    let (client, _) = transport(&proxy, &origin);
    let server = async { drop(connect(&proxy).await) };
    let (result, ()) = tokio::join!(
        client.send(login("https://unit-app.avibe.bot/auth/callback")),
        bounded(server)
    );
    assert!(result.is_err());
    assert_idle(&origin).await;
    assert_idle(&proxy).await;
}

#[tokio::test]
async fn trusted_tunnel_sends_login_once_even_if_response_is_lost() {
    for reply in [true, false] {
        let proxy = listener().await;
        let origin = listener().await;
        let (client, tls) = transport(&proxy, &origin);
        let server = async {
            let mut stream = connect(&proxy).await;
            stream.write_all(b"HTTP/1.1 200 OK\r\n\r\n").await.unwrap();
            if reply {
                serve_login(tls, stream).await;
            } else {
                let mut stream = tls.accept(stream).await.unwrap();
                check_login(&mut stream).await;
            }
        };
        let (result, ()) = tokio::join!(
            client.send(login("https://unit-app.avibe.bot/auth/callback")),
            bounded(server)
        );
        if reply {
            assert_eq!(result.unwrap().body, b"ok");
        } else {
            assert!(result.is_err());
        }
        assert_idle(&origin).await;
        assert_idle(&proxy).await;
    }
}

#[tokio::test]
async fn no_explicit_https_proxy_preserves_direct_login() {
    let proxy = listener().await;
    let origin = listener().await;
    let (mut client, tls) = transport(&proxy, &origin);
    for policy in [Policy::Automatic, Policy::Unsupported, Policy::Direct] {
        client.policy = policy;
        let server = async { serve_login(tls.clone(), origin.accept().await.unwrap().0).await };
        let (result, ()) = tokio::join!(
            client.send(login("https://unit-app.avibe.bot/auth/callback")),
            bounded(server)
        );
        assert_eq!(result.unwrap().body, b"ok");
        assert!(!client.attempted.load(Ordering::Relaxed));
        assert_idle(&proxy).await;
    }
}

#[tokio::test]
async fn stalled_connect_or_tls_respects_connect_timeout_during_upgrade() {
    for stall_tls in [false, true] {
        let proxy = listener().await;
        let origin = listener().await;
        let (client, _) = transport(&proxy, &origin);
        let request = client.send(login("https://unit-app.avibe.bot/api/upgrade"));
        tokio::pin!(request);
        let stalled = async {
            let mut stream = connect(&proxy).await;
            if stall_tls {
                stream.write_all(b"HTTP/1.1 200 OK\r\n\r\n").await.unwrap();
                assert_eq!(stream.read_u8().await.unwrap(), 22);
            }
            stream
        };
        let _stream = tokio::select! {
            stream = stalled => stream,
            _ = &mut request => panic!("request ended before the handshake stalled"),
        };
        tokio::time::pause();
        tokio::time::advance(Duration::from_secs(21)).await;
        let result = tokio::time::timeout(Duration::from_secs(1), request).await.unwrap();
        tokio::time::resume();
        assert_eq!(result.err().unwrap().code, "network_unavailable");
        assert_idle(&origin).await;
        assert_idle(&proxy).await;
    }
}

#[tokio::test]
async fn proxy_rejection_is_terminal() {
    for status in [403, 407] {
        let proxy = listener().await;
        let origin = listener().await;
        let (client, _) = transport(&proxy, &origin);
        let server = async {
            let mut stream = connect(&proxy).await;
            stream
                .write_all(format!("HTTP/1.1 {status} denied\r\n\r\n").as_bytes())
                .await
                .unwrap();
        };
        let (result, ()) = tokio::join!(
            client.send(login("https://unit-app.avibe.bot/auth/callback")),
            bounded(server)
        );
        assert!(result.is_err());
        assert_idle(&origin).await;
        assert_idle(&proxy).await;
    }
}

#[tokio::test]
async fn route_diagnostics_contain_only_fixed_codes() {
    let proxy = listener().await;
    let origin = listener().await;
    let (mut client, tls) = transport(&proxy, &origin);
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("diagnostics.log");
    client.diagnostics = crate::BootstrapLog::at(path.clone());
    for _ in 0..2 {
        let server = async { drop(connect(&proxy).await) };
        let (result, ()) = tokio::join!(
            client.send(login("https://unit-app.avibe.bot/auth/callback?code=secret")),
            bounded(server)
        );
        assert!(result.is_err());
    }
    drop(proxy);
    let server = async { serve_login(tls, origin.accept().await.unwrap().0).await };
    let (result, ()) = tokio::join!(
        client.send(login("https://unit-app.avibe.bot/auth/callback?code=secret")),
        bounded(server)
    );
    assert!(result.unwrap().success());
    let log = std::fs::read_to_string(path).unwrap();
    assert_eq!(log.lines().count(), 2);
    assert!(log.contains("route=\"direct\" reason=\"proxy_connect_fallback\""));
    assert!(log.contains("route=\"proxy\" reason=\"explicit_http_proxy\""));
    assert!(!log.contains("secret") && !log.contains(HOSTNAME) && !log.contains("127.0.0.1"));
}
