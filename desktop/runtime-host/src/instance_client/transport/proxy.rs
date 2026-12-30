use super::*;
use avibe_system_proxy::{self as system_proxy, Policy};
use hyper::client::conn::http1;
use hyper_util::rt::TokioIo;
use tokio::{net::TcpStream, time::timeout};
use tokio_rustls::{client::TlsStream, rustls, TlsConnector};

fn network_error() -> ClientError {
    ClientError::new("network_unavailable")
}

fn eligible(url: &Url) -> Option<&str> {
    let host = url.domain()?;
    (url.scheme() == "https"
        && (host == "avibe.bot" || host.strip_suffix(".avibe.bot").is_some_and(|prefix| !prefix.is_empty())))
    .then_some(host)
}

async fn bounded_policy(lookup: impl std::future::Future<Output = Policy>) -> Policy {
    timeout(Duration::from_secs(1), lookup)
        .await
        .unwrap_or(Policy::Unsupported)
}

impl HttpTransport {
    // Only fixed reason codes reach the shell's bounded diagnostics log.
    fn route(&self, route: &'static str, reason: &'static str) {
        // Repeated status polls must not evict the previous startup's diagnostics.
        let mut last = self.last_route.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        if *last == Some(reason) {
            return;
        }
        *last = Some(reason);
        self.diagnostics.record(
            "native_http.route",
            &[("route", route.into()), ("reason", reason.into())],
        );
    }

    fn direct(&self, reason: &'static str) -> Result<Option<TlsStream<TcpStream>>, ClientError> {
        self.route("direct", reason);
        Ok(None)
    }

    pub(super) async fn tunnel(&self, url: &Url) -> Result<Option<TlsStream<TcpStream>>, ClientError> {
        let Some(host) = eligible(url) else {
            return Ok(None);
        };
        #[cfg(test)]
        let lookup = std::future::ready(self.policy.clone());
        #[cfg(not(test))]
        let lookup = system_proxy::inspect(Some(host));
        let policy = bounded_policy(lookup).await;
        let (proxy, port) = match policy {
            Policy::Http(proxy, port) => (proxy, port),
            // Without an explicit HTTPS endpoint, preserve the original route.
            Policy::Direct => return self.direct("system_direct"),
            Policy::Automatic => return self.direct("automatic_direct"),
            Policy::Unsupported => return self.direct("unsupported_direct"),
            Policy::Configured => return self.direct("no_https_endpoint"),
        };
        #[cfg(test)]
        self.attempted.store(true, Ordering::Relaxed);
        // Only a failed TCP dial is eligible for direct fallback. From this
        // point on, even a partial CONNECT write makes the attempt terminal.
        let dial = system_proxy::dial(&proxy, port, |addr| !addr.ip().to_canonical().is_unspecified());
        let Ok(Some(stream)) = timeout(Duration::from_secs(3), dial).await else {
            return self.direct("proxy_connect_fallback");
        };
        self.route("proxy", "explicit_http_proxy");
        let authority = format!("{host}:{}", url.port_or_known_default().ok_or_else(network_error)?);
        let head = format!("CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n");
        let stream = system_proxy::connect(stream, head.as_bytes())
            .await
            .map_err(|_| network_error())?;
        let name = rustls::pki_types::ServerName::try_from(host.to_owned()).map_err(|_| network_error())?;
        // Match reqwest's rustls-tls WebPKI roots and verify the target, never the proxy.
        let roots = rustls::RootCertStore::from_iter(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
        #[cfg(test)]
        let roots = {
            let mut roots = roots;
            if let Some(root) = &self.test_root {
                roots.add(root.clone()).unwrap();
            }
            roots
        };
        let config = rustls::ClientConfig::builder_with_provider(Arc::new(rustls::crypto::ring::default_provider()))
            .with_safe_default_protocol_versions()
            .map_err(|_| network_error())?
            .with_root_certificates(roots)
            .with_no_client_auth();
        let tls = TlsConnector::from(Arc::new(config))
            .connect(name, stream)
            .await
            .map_err(|_| network_error())?;
        Ok(Some(tls))
    }

    pub(super) async fn exchange(
        &self,
        tls: TlsStream<TcpStream>,
        mut request: reqwest::Request,
        limit: usize,
    ) -> Result<Response, ClientError> {
        let url = request.url();
        let authority = &url[url::Position::BeforeHost..url::Position::AfterPort];
        let target = url[url::Position::BeforePath..url::Position::AfterQuery]
            .parse()
            .map_err(|_| network_error())?;
        let host_header = HeaderValue::from_str(authority).map_err(|_| network_error())?;
        let headers = request.headers_mut();
        headers.insert(HOST, host_header);
        headers
            .entry(reqwest::header::USER_AGENT)
            .or_insert(HeaderValue::from_str(&self.user_agent).map_err(|_| network_error())?);
        let mut request = hyper::Request::try_from(request)?;
        *request.uri_mut() = target;
        let (mut sender, driver) = http1::handshake(TokioIo::new(tls)).await.map_err(|_| network_error())?;
        // Drive the connection within the request's own cancellation scope.
        let exchange = async move {
            let response = sender.send_request(request).await.map_err(|_| network_error())?;
            read_response(response.map(reqwest::Body::wrap).into(), limit).await
        };
        tokio::pin!(exchange);
        tokio::select! {
            result = &mut exchange => result,
            _ = driver => exchange.await,
        }
    }
}

#[test]
fn only_https_avibe_domains_are_eligible() {
    for host in ["avibe.bot", "milly.avibe.bot", "nested.milly.avibe.bot"] {
        assert!(eligible(&format!("https://{host}/").parse().unwrap()).is_some());
    }
    for url in [
        "http://avibe.bot",
        "https://localhost",
        "https://127.0.0.1",
        "https://[::1]",
        "https://evilavibe.bot",
        "https://avibe.bot.example.org",
        "https://avibe.bot@evil.test",
    ] {
        assert!(eligible(&url.parse().unwrap()).is_none());
    }
}

#[tokio::test(start_paused = true)]
async fn stalled_settings_lookup_becomes_unsupported_before_connect_deadline() {
    let start = tokio::time::Instant::now();
    let policy = bounded_policy(std::future::pending()).await;
    assert!(matches!(policy, Policy::Unsupported));
    assert!(start.elapsed() < CONNECT_TIMEOUT);
}
