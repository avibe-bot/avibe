//! Show hyperlink syntax and current-instance membership. URLs are intent only;
//! the native Runtime receipt and descriptor remain the authority.
use avibe_runtime_host::instance_client::protocol::{ClientState, ClientTarget};
use url::Url;

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Route {
    Private(String),
    Shared(String),
}

pub(crate) fn route(url: &Url) -> Option<Route> {
    if !matches!(url.scheme(), "http" | "https") || !url.username().is_empty() || url.password().is_some() {
        return None;
    }
    let mut segments = url.path().strip_prefix('/')?.split('/');
    let kind = segments.next()?;
    let id = percent_encoding::percent_decode_str(segments.next()?)
        .decode_utf8()
        .ok()?
        .into_owned();
    // A slash after the identifier distinguishes a Show surface from a prefix.
    segments.next()?;
    if id.is_empty()
        || id.len() > 128
        || !id.as_bytes()[0].is_ascii_alphanumeric()
        || !id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
    {
        return None;
    }
    match kind {
        "show" => Some(Route::Private(id)),
        "p" if id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-')) =>
        {
            Some(Route::Shared(id))
        }
        _ => None,
    }
}

pub(crate) fn current_instance(url: &Url, runtime: &Url, state: &ClientState) -> bool {
    if route(url).is_none() {
        return false;
    }
    if url.origin() == runtime.origin() {
        return true;
    }
    // A local public alias comes from the Runtime descriptor, never hostname
    // suffix matching or the account's catalog of other instances.
    matches!(&state.connection.committed, ClientTarget::Local { instance_id, .. }
        if instance_id.is_some() && instance_id == &state.local.instance_id)
        && runtime.scheme() == "http"
        && matches!(runtime.host_str(), Some("127.0.0.1" | "[::1]"))
        && state
            .local
            .remote_access_url
            .as_deref()
            .and_then(|raw| Url::parse(raw).ok())
            .is_some_and(|alias| {
                alias.scheme() == "https"
                    && alias.username().is_empty()
                    && alias.password().is_none()
                    && alias.origin() == url.origin()
            })
}

pub(crate) fn parse_request(url: &Url) -> Option<(Url, String)> {
    if url.scheme() != "avibe-app"
        || url.host_str() != Some("show-link")
        || !url.path().is_empty()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.port().is_some()
        || url.fragment().is_some()
        || url.as_str().len() > 32768
    {
        return None;
    }
    let pairs: Vec<_> = url.query_pairs().collect();
    if pairs.len() != 2 || pairs[0].0 != "url" || pairs[1].0 != "id" {
        return None;
    }
    let target = Url::parse(&pairs[0].1).ok()?;
    if target.as_str() != pairs[0].1
        || !matches!(target.scheme(), "http" | "https")
        || !target.username().is_empty()
        || target.password().is_some()
    {
        return None;
    }
    let id = pairs[1].1.to_string();
    if id.is_empty()
        || id.len() > 128
        || !id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
    {
        return None;
    }
    Some((target, id))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn state() -> ClientState {
        let mut state = ClientState::new("Fixture".into(), "0".into(), json!({}));
        state.local.instance_id = Some("local-one".into());
        state.local.remote_access_url = Some("https://local.example/".into());
        state.connection.committed = ClientTarget::Local {
            name: "Fixture".into(),
            instance_id: state.local.instance_id.clone(),
        };
        state
    }

    #[test]
    fn membership_requires_the_current_origin_or_its_native_local_descriptor() {
        let local = Url::parse("http://127.0.0.1:5123/").unwrap();
        let mut state = state();
        for (raw, expected) in [
            ("http://127.0.0.1:5123/show/ses-one/wake-routing?q=two#faces", true),
            ("https://local.example/show/ses-one/", true),
            ("https://local.example/p/public-one/subpage?view=1#faces", true),
            ("https://local.example/settings", false),
            ("https://local.example/api/show-pages/ses-one", false),
            ("https://other.example/show/ses-one/", false),
            ("https://local.example.evil.test/show/ses-one/", false),
            ("https://local.example:444/show/ses-one/", false),
            ("http://127.0.0.1:5124/show/ses-one/", false),
            ("https://user@local.example/show/ses-one/", false),
            ("https://local.example/show/ses-one%2Fother/", false),
        ] {
            assert_eq!(
                current_instance(&Url::parse(raw).unwrap(), &local, &state),
                expected,
                "{raw}"
            );
        }
        let remote = Url::parse("https://remote.example/").unwrap();
        state.connection.committed = ClientTarget::Remote {
            name: "Remote".into(),
            instance_id: "remote-one".into(),
            canonical_origin: "https://remote.example".into(),
        };
        assert!(current_instance(
            &remote.join("/show/ses-one/").unwrap(),
            &remote,
            &state
        ));
        assert!(!current_instance(
            &Url::parse("https://local.example/show/ses-one/").unwrap(),
            &remote,
            &state
        ));
        state.connection.committed = ClientTarget::Local {
            name: "Changed".into(),
            instance_id: Some("different".into()),
        };
        assert!(!current_instance(
            &Url::parse("https://local.example/show/ses-one/").unwrap(),
            &local,
            &state
        ));
    }

    #[test]
    fn the_navigation_envelope_preserves_the_whole_canonical_link() {
        for path in [
            "/show/ses-one/wake-routing?q=two%20words#faces",
            "/show/legacy%3Asession/subpage",
            "/p/share-one/path?invite=abc#faces",
        ] {
            let raw = format!("https://local.example{path}");
            let mut envelope = Url::parse("avibe-app://show-link").unwrap();
            envelope
                .query_pairs_mut()
                .append_pair("url", &raw)
                .append_pair("id", "click-1");
            let (parsed, id) = parse_request(&envelope).unwrap();
            assert_eq!(parsed.as_str(), raw);
            assert_eq!(id, "click-1");
            assert!(route(&parsed).is_some());
        }
        for raw in [
            "https://local.example/show/ses-one/../other/",
            "https://local.example/show/ses-one/%2e%2e/other/",
            "javascript:alert(1)",
        ] {
            let mut envelope = Url::parse("avibe-app://show-link").unwrap();
            envelope
                .query_pairs_mut()
                .append_pair("url", raw)
                .append_pair("id", "click-1");
            assert!(parse_request(&envelope).is_none());
        }
    }

    #[test]
    fn encoded_identifiers_keep_the_same_route_and_character_boundary() {
        // Equivalent percent-escaped bytes have the same identity, regardless
        // of hex case. Decode exactly once before applying the ID boundary.
        for byte in 0_u8..=127 {
            for escaped in [format!("%{byte:02X}"), format!("%{byte:02x}")] {
                let url = Url::parse(&format!("https://local.example/show/a{escaped}z/sub?q=2#faces")).unwrap();
                let allowed = byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'.' | b':' | b'-');
                let expected = allowed.then(|| Route::Private(format!("a{}z", char::from(byte))));
                assert_eq!(route(&url), expected, "{url}");
                let shared = Url::parse(&format!("https://local.example/p/a{escaped}z/sub")).unwrap();
                let allowed = byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-');
                let expected = allowed.then(|| Route::Shared(format!("a{}z", char::from(byte))));
                assert_eq!(route(&shared), expected, "{shared}");
            }
        }
        for id in ["bad%", "bad%GG", "bad%FF", "bad%253a", "bad%C3%A9"] {
            assert!(route(&Url::parse(&format!("https://local.example/show/{id}/")).unwrap()).is_none());
        }
    }
}
