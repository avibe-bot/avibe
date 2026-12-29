//! System routing for the already authenticated, exact-authority public leg.
//! Never pass WebView headers or credentials to the machine's proxy.
use super::connect::Authority;
use std::net::SocketAddr;
use tokio::net::{lookup_host, TcpStream};

use avibe_system_proxy::{self as system_proxy, ConnectError, Policy};

impl super::Client {
    /// Includes unknown settings: callers must leave the original route untouched.
    pub async fn system_proxy_is_automatic() -> bool {
        matches!(
            system_proxy::inspect(None).await,
            Policy::Automatic | Policy::Unsupported
        )
    }
    /// Call before installing a native route. Windows' PAC replaces settings for
    /// the entire environment, even if this particular origin has a bypass.
    pub async fn system_proxy_allows_route(host: &str) -> bool {
        let Some(h) = Authority::managed(host) else {
            return false;
        };
        if cfg!(windows) {
            matches!(system_proxy::inspect(None).await, Policy::Direct)
        } else {
            matches!(
                system_proxy::inspect(Some(h.host())).await,
                Policy::Direct | Policy::Http(..)
            )
        }
    }
}
fn allowed(addr: SocketAddr, proxy: bool, port: u16) -> bool {
    let ip = addr.ip().to_canonical();
    !ip.is_unspecified() && (!ip.is_loopback() || proxy && addr.port() != port)
}
async fn dial(host: &str, port: u16, proxy: bool, listener: u16) -> Option<TcpStream> {
    let answers = lookup_host((host, port)).await.ok()?;
    let mut dials = tokio::task::JoinSet::new();
    for addr in answers.filter(|a| allowed(*a, proxy, listener)).take(16) {
        dials.spawn(TcpStream::connect(addr));
    }
    while let Some(result) = dials.join_next().await {
        if let Ok(Ok(s)) = result {
            return Some(s);
        }
    }
    None
}
#[derive(Debug, PartialEq, Eq)]
pub(super) enum OpenError {
    Unreachable,
    Terminal,
}

pub(super) async fn open(a: &Authority, listener: u16) -> Result<TcpStream, OpenError> {
    open_via(system_proxy::inspect(Some(a.host())).await, a, listener).await
}
async fn open_via(policy: Policy, a: &Authority, listener: u16) -> Result<TcpStream, OpenError> {
    use OpenError::{Terminal, Unreachable};
    match policy {
        Policy::Direct => dial(a.host(), 443, false, listener).await.ok_or(Unreachable),
        Policy::Http(host, port) => {
            let s = dial(&host, port, true, listener).await.ok_or(Unreachable)?;
            system_proxy::connect(s, &a.direct_head()).await.map_err(|e| match e {
                ConnectError::Io => Unreachable,
                ConnectError::Rejected => Terminal,
            })
        }
        Policy::Configured => Err(Terminal),
        Policy::Automatic | Policy::Unsupported => Err(Terminal),
    }
}

#[cfg(test)]
#[path = "../../tests/direct/public_fallback.rs"]
mod tests;
