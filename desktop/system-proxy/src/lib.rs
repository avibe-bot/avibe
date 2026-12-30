//! System HTTPS proxy selection and credential-free HTTP CONNECT for Desktop.
#[cfg(any(windows, target_os = "macos", test))]
use std::net::IpAddr;
use std::net::SocketAddr;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{lookup_host, TcpStream},
    task::JoinSet,
};

#[derive(Clone, PartialEq, Eq)]
pub enum Policy {
    Direct,
    Http(String, u16),
    Automatic,
    // A proxy exists for at least one scheme. Environment-wide Windows
    // inspection does not select a proxy for a particular destination.
    Configured,
    Unsupported,
}

pub async fn inspect(host: Option<&str>) -> Policy {
    let host = host.map(str::to_owned);
    tokio::task::spawn_blocking(move || native(host.as_deref()).unwrap_or(Policy::Unsupported))
        .await
        .unwrap_or(Policy::Unsupported)
}
#[cfg(not(any(windows, target_os = "macos")))]
fn native(_: Option<&str>) -> Option<Policy> {
    None
}

#[cfg(target_os = "macos")]
type MacSettings = objc2_foundation::NSDictionary<objc2_foundation::NSString, objc2::runtime::AnyObject>;

#[cfg(target_os = "macos")]
fn native(host: Option<&str>) -> Option<Policy> {
    #[link(name = "CFNetwork", kind = "framework")]
    extern "C" {
        fn CFNetworkCopySystemProxySettings() -> *mut MacSettings;
    }
    // The Copy function transfers a retained, toll-free bridged NSDictionary.
    let settings = unsafe { objc2::rc::Retained::from_raw(CFNetworkCopySystemProxySettings()) }?;
    mac_policy(host, &settings)
}

#[cfg(target_os = "macos")]
fn mac_policy(host: Option<&str>, d: &MacSettings) -> Option<Policy> {
    use objc2::rc::Retained;
    use objc2_foundation::{NSArray, NSNumber, NSString, NSURL};
    #[link(name = "CFNetwork", kind = "framework")]
    extern "C" {
        fn CFNetworkCopyProxiesForURL(u: *const NSURL, d: *const MacSettings) -> *mut NSArray<MacSettings>;
        static kCFNetworkProxiesHTTPSEnable: *const NSString;
        static kCFNetworkProxiesHTTPSProxy: *const NSString;
        static kCFNetworkProxiesHTTPSPort: *const NSString;
        static kCFNetworkProxiesSOCKSEnable: *const NSString;
        static kCFNetworkProxiesSOCKSProxy: *const NSString;
        static kCFNetworkProxiesSOCKSPort: *const NSString;
        static kCFProxyTypeKey: *const NSString;
        static kCFProxyTypeNone: *const NSString;
        static kCFProxyTypeHTTP: *const NSString;
        static kCFProxyTypeHTTPS: *const NSString;
        static kCFProxyTypeAutoConfigurationURL: *const NSString;
        static kCFProxyTypeAutoConfigurationJavaScript: *const NSString;
        static kCFProxyHostNameKey: *const NSString;
        static kCFProxyPortNumberKey: *const NSString;
        static kCFNetworkProxiesProxyAutoConfigEnable: *const NSString;
        static kCFNetworkProxiesProxyAutoDiscoveryEnable: *const NSString;
    }
    // CF containers, URL, strings and numbers are toll-free bridged. Copy
    // functions transfer +1 ownership. No script evaluation or credential API.
    unsafe {
        for key in [
            kCFNetworkProxiesProxyAutoConfigEnable,
            kCFNetworkProxiesProxyAutoDiscoveryEnable,
        ] {
            if let Some(flag) = d.objectForKey(&*key) {
                if flag.downcast::<NSNumber>().ok()?.boolValue() {
                    return Some(Policy::Automatic);
                }
            }
        }
        let Some(host) = host else { return Some(Policy::Direct) };
        let url = NSURL::URLWithString(&NSString::from_str(&format!("https://{host}/")))?;
        let list = Retained::from_raw(CFNetworkCopyProxiesForURL(&*url, d))?;
        if list.count() == 0 {
            return None;
        }
        let proxy = list.objectAtIndex(0);
        let kind = proxy.objectForKey(&*kCFProxyTypeKey)?.downcast::<NSString>().ok()?;
        if *kind == *kCFProxyTypeNone {
            // CFNetwork also returns None for an enabled but incomplete proxy.
            // Trust its bypass decision only after checking the applicable endpoints.
            for (enabled, name, port) in [
                (
                    kCFNetworkProxiesHTTPSEnable,
                    kCFNetworkProxiesHTTPSProxy,
                    kCFNetworkProxiesHTTPSPort,
                ),
                (
                    kCFNetworkProxiesSOCKSEnable,
                    kCFNetworkProxiesSOCKSProxy,
                    kCFNetworkProxiesSOCKSPort,
                ),
            ] {
                if let Some(flag) = d.objectForKey(&*enabled) {
                    if flag.downcast::<NSNumber>().ok()?.boolValue() {
                        let h = d.objectForKey(&*name)?.downcast::<NSString>().ok()?;
                        let p = d.objectForKey(&*port)?.downcast::<NSNumber>().ok()?;
                        endpoint(&h.to_string(), u16::try_from(p.longLongValue()).ok()?)?;
                    }
                }
            }
            return Some(Policy::Direct);
        }
        if *kind == *kCFProxyTypeAutoConfigurationURL || *kind == *kCFProxyTypeAutoConfigurationJavaScript {
            return Some(Policy::Automatic);
        }
        if *kind != *kCFProxyTypeHTTP && *kind != *kCFProxyTypeHTTPS {
            return None;
        }
        let addr = proxy
            .objectForKey(&*kCFProxyHostNameKey)?
            .downcast::<NSString>()
            .ok()?
            .to_string();
        let port = u16::try_from(
            proxy
                .objectForKey(&*kCFProxyPortNumberKey)?
                .downcast::<NSNumber>()
                .ok()?
                .longLongValue(),
        )
        .ok()?;
        endpoint(&addr, port)
    }
}

#[cfg(any(windows, target_os = "macos", test))]
fn endpoint(host: &str, port: u16) -> Option<Policy> {
    if port == 0
        || host.is_empty()
        || !(host.parse::<IpAddr>().is_ok()
            || host
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'_')))
    {
        return None;
    }
    Some(Policy::Http(host.to_owned(), port))
}

#[cfg(windows)]
fn native(host: Option<&str>) -> Option<Policy> {
    #[repr(C)]
    struct Config {
        auto: i32,
        pac: *mut u16,
        proxy: *mut u16,
        bypass: *mut u16,
    }
    #[link(name = "winhttp")]
    extern "system" {
        fn WinHttpGetIEProxyConfigForCurrentUser(c: *mut Config) -> i32;
    }
    #[link(name = "kernel32")]
    extern "system" {
        fn GlobalFree(p: *mut std::ffi::c_void) -> *mut std::ffi::c_void;
    }
    impl Drop for Config {
        fn drop(&mut self) {
            for p in [self.pac, self.proxy, self.bypass] {
                if !p.is_null() {
                    unsafe {
                        GlobalFree(p.cast());
                    }
                }
            }
        }
    }
    // On success WinHTTP owns the null-terminated allocations until the caller
    // frees them with GlobalFree. Copy the strings before dropping the snapshot.
    unsafe fn string(p: *mut u16) -> Option<String> {
        if p.is_null() {
            return Some(String::new());
        }
        let n = (0..32768).find(|n| *p.add(*n) == 0)?;
        String::from_utf16(std::slice::from_raw_parts(p, n)).ok()
    }
    unsafe {
        let mut c: Config = std::mem::zeroed();
        if WinHttpGetIEProxyConfigForCurrentUser(&mut c) == 0 {
            return None;
        }
        windows_policy(
            host,
            c.auto != 0,
            &string(c.pac)?,
            &string(c.proxy)?,
            &string(c.bypass)?,
        )
    }
}
#[cfg(any(windows, test))]
/// Parse a WinHTTP settings snapshot without reading or changing user settings.
fn windows_policy(host: Option<&str>, auto: bool, pac: &str, proxy: &str, bypass: &str) -> Option<Policy> {
    if auto || !pac.is_empty() {
        return Some(Policy::Automatic);
    }
    if proxy.trim().is_empty() {
        return Some(Policy::Direct);
    }
    // No host means environment-wide inspection: even a bypass or proxy for
    // a different scheme needs the system configuration left in place.
    let Some(host) = host else {
        return Some(Policy::Configured);
    };
    for rule in bypass.split(';').map(str::trim).filter(|s| !s.is_empty()) {
        if rule.eq_ignore_ascii_case("<local>") {
            continue;
        } // managed origins are FQDNs
        let rule = rule.to_ascii_lowercase();
        if rule == "*"
            || rule == host
            || rule
                .strip_prefix("*.")
                .is_some_and(|suffix| host.strip_suffix(suffix).is_some_and(|s| s.ends_with('.')))
        {
            return Some(Policy::Direct);
        }
        if !rule
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-'))
            && !rule.starts_with("*.")
        {
            return None;
        }
    }
    let mut chosen = None;
    for part in proxy
        .split(|c: char| c == ';' || c.is_ascii_whitespace())
        .filter(|s| !s.is_empty())
    {
        let v = if let Some((scheme, v)) = part.split_once('=') {
            if !scheme.eq_ignore_ascii_case("https") {
                if !["http", "ftp"].iter().any(|s| scheme.eq_ignore_ascii_case(s)) {
                    return None;
                }
                continue;
            }
            v
        } else {
            part
        };
        if chosen.replace(v).is_some() {
            return None;
        }
    }
    let Some(v) = chosen else { return Some(Policy::Direct) };
    let v = v.strip_prefix("http://").unwrap_or(v);
    let (name, port) = if let Some(rest) = v.strip_prefix('[') {
        let (ip, t) = rest.split_once(']')?;
        (
            ip,
            if t.is_empty() {
                80
            } else {
                t.strip_prefix(':')?.parse().ok()?
            },
        )
    } else if let Some((h, p)) = v.split_once(':') {
        (h, p.parse().ok()?)
    } else {
        (v, 80)
    };
    endpoint(name, port)
}

/// Race only TCP establishment. The caller writes to the winning socket alone.
pub async fn dial(host: &str, port: u16, allowed: impl Fn(SocketAddr) -> bool) -> Option<TcpStream> {
    let answers = lookup_host((host, port)).await.ok()?;
    let mut dials = JoinSet::new();
    for addr in answers.filter(|addr| allowed(*addr)).take(16) {
        dials.spawn(TcpStream::connect(addr));
    }
    first_connected(dials).await
}

async fn first_connected(mut dials: JoinSet<std::io::Result<TcpStream>>) -> Option<TcpStream> {
    while let Some(result) = dials.join_next().await {
        if let Ok(Ok(stream)) = result {
            return Some(stream);
        }
    }
    None
}

#[derive(Debug)]
pub enum ConnectError {
    Io,
    Rejected,
}

/// The caller owns the deadline and must decide its fallback policy before writing.
pub async fn connect(mut s: TcpStream, head_bytes: &[u8]) -> Result<TcpStream, ConnectError> {
    s.write_all(head_bytes).await.map_err(|_| ConnectError::Io)?;
    // Consume just the HTTP head; do not lose any opaque bytes following it.
    // The caller's establishment deadline also bounds this handshake.
    let mut head = Vec::new();
    let mut accepted_status = false;
    while head.len() < 8192 {
        head.push(s.read_u8().await.map_err(|_| ConnectError::Io)?);
        if !accepted_status && head.ends_with(b"\r\n") {
            let mut words = head[..head.len() - 2].split(|&b| b == b' ');
            if !matches!(words.next(), Some(b"HTTP/1.0" | b"HTTP/1.1"))
                || !matches!(words.next(), Some([b'2', b'0'..=b'9', b'0'..=b'9']))
            {
                return Err(ConnectError::Rejected);
            }
            accepted_status = true;
        }
        if head.ends_with(b"\r\n\r\n") {
            return Ok(s);
        }
    }
    Err(ConnectError::Rejected)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn a_silent_first_address_does_not_block_or_duplicate_connect() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let mut dials = JoinSet::new();
        dials.spawn(std::future::pending());
        let (one, two) = tokio::join!(TcpStream::connect(addr), TcpStream::connect(addr));
        dials.spawn(std::future::ready(one));
        dials.spawn(std::future::ready(two));
        let head = b"CONNECT unit-app.avibe.bot:443 HTTP/1.1\r\n\r\n";
        let client = async {
            let stream = first_connected(dials).await.unwrap();
            connect(stream, head).await.unwrap();
        };
        let server = async {
            let (mut first, _) = listener.accept().await.unwrap();
            let (mut second, _) = listener.accept().await.unwrap();
            let mut a = vec![0; head.len()];
            let mut b = vec![0; head.len()];
            let (winner, loser, received) = tokio::select! {
                Ok(_) = first.read_exact(&mut a) => (&mut first, &mut second, a),
                Ok(_) = second.read_exact(&mut b) => (&mut second, &mut first, b),
            };
            assert_eq!(received, head);
            winner.write_all(b"HTTP/1.1 200 OK\r\n\r\n").await.unwrap();
            assert_eq!(loser.read(&mut [0; 1]).await.unwrap(), 0);
        };
        tokio::time::timeout(std::time::Duration::from_secs(2), async {
            tokio::join!(client, server)
        })
        .await
        .unwrap();
    }

    #[test]
    fn windows_auto_detect_wins_with_or_without_explicit_https_proxy() {
        for proxy in ["", "https=127.0.0.1:8080"] {
            assert!(matches!(
                windows_policy(Some("unit-app.avibe.bot"), true, "", proxy, ""),
                Some(Policy::Automatic)
            ));
        }
    }

    #[test]
    fn automatic_and_explicit_windows_settings_are_not_no_proxy() {
        let h = Some("desk-app.avibe.bot");
        for (auto, pac) in [(true, ""), (false, "https://pac.test/rules")] {
            assert!(matches!(windows_policy(h, auto, pac, "", "*"), Some(Policy::Automatic)));
        }
        let proxy = "http=work.test:80;https=127.0.0.1:8080";
        assert!(matches!(
            windows_policy(h, false, "", proxy, "<local>;*.example.test"),
            Some(Policy::Http(_, 8080))
        ));
        assert!(matches!(
            windows_policy(h, false, "", proxy, "*.avibe.bot"),
            Some(Policy::Direct)
        ));
        assert!(!matches!(
            windows_policy(None, false, "", proxy, "*"),
            Some(Policy::Direct)
        ));
        for v in [
            "https=https://work.test:443",
            "socks=127.0.0.1:1000",
            "http://user:pw@work.test:80",
        ] {
            assert!(windows_policy(h, false, "", v, "").is_none());
        }
    }
    #[cfg(target_os = "macos")]
    #[test]
    fn mac_incomplete_proxy_is_not_a_bypass() {
        use objc2::runtime::AnyObject;
        use objc2_foundation::{NSArray, NSMutableDictionary, NSNumber, NSString};
        let host = "desk-app.avibe.bot";
        let h = Some(host);
        let keys = ["HTTPSEnable", "HTTPSProxy", "HTTPSPort", "ExceptionsList"].map(NSString::from_str);
        let on = NSNumber::new_i32(1);
        let port = NSNumber::new_i32(8080);
        let name = NSString::from_str("proxy.test");
        let bypass = NSArray::from_slice(&[&*NSString::from_str(host)]);
        let settings = NSMutableDictionary::<NSString, AnyObject>::new();
        let set = |key: &NSString, value: &AnyObject| {
            // Fixture owns the mutable dictionary; NSString implements NSCopying.
            unsafe {
                let _: () = objc2::msg_send![&*settings, setObject: value, forKey: key];
            }
        };
        assert!(matches!(mac_policy(h, &settings), Some(Policy::Direct)));
        set(&keys[0], &on);
        assert!(mac_policy(h, &settings).is_none());
        set(&keys[1], &name);
        set(&keys[2], &port);
        assert!(matches!(mac_policy(h, &settings), Some(Policy::Http(_, 8080))));
        set(&keys[3], &bypass);
        assert!(matches!(mac_policy(h, &settings), Some(Policy::Direct)));
    }
}
