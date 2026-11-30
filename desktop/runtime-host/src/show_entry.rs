//! Nonsecret, durable targets for locally installed macOS Show launchers.
//! Display names and transport ports never participate in instance identity.
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use url::Url;

use crate::instance_client::protocol::ClientTarget;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Instance {
    Local {
        instance_id: Option<String>,
    },
    Remote {
        instance_id: String,
        canonical_origin: String,
    },
}

impl Instance {
    pub fn from_target(target: &ClientTarget) -> Self {
        match target {
            ClientTarget::Local { instance_id, .. } => Self::Local {
                instance_id: instance_id.clone(),
            },
            ClientTarget::Remote {
                instance_id,
                canonical_origin,
                ..
            } => Self::Remote {
                instance_id: instance_id.clone(),
                canonical_origin: canonical_origin.clone(),
            },
        }
    }

    pub fn matches(&self, target: &ClientTarget) -> bool {
        self == &Self::from_target(target)
    }

    pub fn matches_server(&self, instance_id: Option<&str>) -> bool {
        match self {
            Self::Local { instance_id: expected } => expected.as_deref() == instance_id,
            Self::Remote {
                instance_id: expected, ..
            } => Some(expected.as_str()) == instance_id,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Show {
    Owner { session_id: String },
    Shared { share_id: String },
}

impl Show {
    pub fn from_path(path: &str) -> Option<Self> {
        let parts: Vec<_> = path.split('/').collect();
        if parts.len() != 4 || !parts[0].is_empty() || !parts[3].is_empty() || !identifier(parts[2]) {
            return None;
        }
        match parts[1] {
            "show" => Some(Self::Owner {
                session_id: parts[2].into(),
            }),
            "p" => Some(Self::Shared {
                share_id: parts[2].into(),
            }),
            _ => None,
        }
    }

    pub fn path(&self) -> String {
        match self {
            Self::Owner { session_id } => format!("/show/{session_id}/"),
            Self::Shared { share_id } => format!("/p/{share_id}/"),
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Entry {
    pub version: u8,
    pub instance: Instance,
    pub session_id: String,
    pub show: Show,
    pub title: String,
}

impl Entry {
    pub fn validate(&self) -> bool {
        self.version == 1
            && identifier(&self.session_id)
            && match &self.show {
                Show::Owner { session_id } => session_id == &self.session_id,
                Show::Shared { .. } => true,
            }
            && !self.title.trim().is_empty()
            && self.title.len() <= 512
            && !self.title.chars().any(char::is_control)
            && Show::from_path(&self.show.path()).as_ref() == Some(&self.show)
            && match &self.instance {
                Instance::Local { instance_id } => instance_id.as_deref().is_none_or(identifier),
                Instance::Remote {
                    instance_id,
                    canonical_origin,
                } => {
                    identifier(instance_id)
                        && Url::parse(canonical_origin).is_ok_and(|url| {
                            url.scheme() == "https"
                                && url.origin().ascii_serialization() == *canonical_origin
                                && url.username().is_empty()
                                && url.password().is_none()
                                && url.query().is_none()
                                && url.fragment().is_none()
                        })
                }
            }
    }

    /// Title changes cannot create a second installation or hijack a same-name Show.
    pub fn key(&self) -> String {
        let identity = serde_json::to_vec(&(&self.instance, &self.session_id, &self.show)).expect("entry identity");
        crate::hashing::lower_hex(&Sha256::digest(identity))
    }

    pub fn bundle_identifier(&self) -> String {
        format!("bot.avibe.show.{}", self.key())
    }
}

pub fn identifier(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 200
        && !matches!(value, "." | "..")
        && value
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_' | b'.' | b':'))
}

pub fn parse_link(raw: &str) -> Option<&str> {
    let key = raw.strip_prefix("avibe://show-entry/")?;
    (key.len() == 64 && key.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))).then_some(key)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn entry() -> Entry {
        Entry {
            version: 1,
            instance: Instance::Local { instance_id: None },
            session_id: "same-show".into(),
            show: Show::Owner {
                session_id: "same-show".into(),
            },
            title: "My Show".into(),
        }
    }

    #[test]
    fn installation_identity_belongs_to_the_instance_and_target() {
        let a = entry();
        let mut renamed = a.clone();
        renamed.title = "A new name".into();
        assert_eq!(a.key(), renamed.key());
        let mut other = a.clone();
        other.instance = Instance::Remote {
            instance_id: "remote-a".into(),
            canonical_origin: "https://a.avibe.bot".into(),
        };
        assert_ne!(a.key(), other.key());
        let mut recipient = a.clone();
        recipient.show = Show::Shared {
            share_id: "same-show".into(),
        };
        assert_ne!(a.key(), recipient.key());
        assert_eq!(
            parse_link(&format!("avibe://show-entry/{}", a.key())),
            Some(a.key().as_str())
        );
    }

    #[test]
    fn stored_targets_are_bounded_nonsecret_routes() {
        assert!(entry().validate());
        assert_eq!(
            Show::from_path("/show/foo:bar/"),
            Some(Show::Owner {
                session_id: "foo:bar".into(),
            })
        );
        for path in [
            "/show/a/?token=x",
            "/p/a/#x",
            "/p/../",
            "/show/a%2Fb/",
            "/apps/show/a",
            "//p/a/",
            "/show/foo%3Abar/",
            "/show/foo%bar/",
        ] {
            assert!(Show::from_path(path).is_none(), "{path}");
        }
        for origin in [
            "http://remote.test",
            "https://a.test/path",
            "https://u:p@a.test",
            "https://a.test?token=x",
        ] {
            let mut e = entry();
            e.instance = Instance::Remote {
                instance_id: "id".into(),
                canonical_origin: origin.into(),
            };
            assert!(!e.validate(), "{origin}");
        }
        for raw in [
            "avibe://show/a",
            "avibe://show-entry/../x",
            "avibe://show-entry/a?instance=b",
        ] {
            assert!(parse_link(raw).is_none());
        }
    }

    #[test]
    fn a_current_selection_must_match_the_entire_installed_identity() {
        let identity = Instance::Remote {
            instance_id: "one".into(),
            canonical_origin: "https://one.avibe.bot".into(),
        };
        assert!(identity.matches(&ClientTarget::Remote {
            name: "Renamed".into(),
            instance_id: "one".into(),
            canonical_origin: "https://one.avibe.bot".into()
        }));
        assert!(!identity.matches(&ClientTarget::Remote {
            name: "Renamed".into(),
            instance_id: "two".into(),
            canonical_origin: "https://one.avibe.bot".into()
        }));
        assert!(!identity.matches(&ClientTarget::Local {
            name: "Renamed".into(),
            instance_id: Some("one".into())
        }));
    }
}
