//! System credentials scoped to this application, profile and account.
//! Only isolated, hosted CI fixtures use the real adapter, with throwaway targets.
#[cfg(windows)]
mod windows;
use avibe_runtime_host::instance_client::{protocol::ClientError, storage::Credentials};

pub struct NativeCredentials {
    service: String,
}
impl NativeCredentials {
    pub fn new(app_id: &str, profile: &str) -> Self {
        Self {
            service: format!("{app_id}.instance-client.{profile}"),
        }
    }
    #[cfg(any(target_os = "macos", windows))]
    fn entry(&self, id: &str) -> Result<keyring::Entry, ClientError> {
        if id.is_empty() || id.len() > 256 {
            return Err(ClientError::new("credentials_unavailable"));
        }
        keyring::Entry::new(&self.service, id).map_err(|_| ClientError::new("credentials_unavailable"))
    }
}
#[cfg(target_os = "macos")]
impl Credentials for NativeCredentials {
    fn device_proofs(&self) -> Option<std::sync::Arc<dyn Credentials>> {
        Some(std::sync::Arc::new(Self {
            service: format!("{}.device-proofs-v1", self.service),
        }))
    }
    fn read(&self, id: &str) -> Result<Option<Vec<u8>>, ClientError> {
        match self.entry(id)?.get_secret() {
            Ok(bytes) => Ok(Some(bytes)),
            Err(keyring::Error::NoEntry) => Ok(None),
            Err(_) => Err(ClientError::new("credentials_unavailable")),
        }
    }
    fn write(&self, id: &str, bytes: &[u8]) -> Result<(), ClientError> {
        self.entry(id)?
            .set_secret(bytes)
            .map_err(|_| ClientError::new("credentials_unavailable"))
    }
    fn erase(&self, id: &str) -> Result<(), ClientError> {
        match self.entry(id)?.delete_credential() {
            Ok(()) | Err(keyring::Error::NoEntry) => Ok(()),
            Err(_) => Err(ClientError::new("credentials_unavailable")),
        }
    }
}
#[cfg(all(test, any(target_os = "macos", windows)))]
fn hosted_proof_roundtrip() {
    // The Windows caller is already isolated by the native account test.
    if std::env::var("GITHUB_ACTIONS").as_deref() != Ok("true")
        || std::env::var("RUNNER_ENVIRONMENT").as_deref() != Ok("github-hosted")
    {
        return;
    }
    let profile = uuid::Uuid::new_v4().to_string();
    let owner = || NativeCredentials::new("org.avibe.test.deviceproof", &profile);
    let sibling = || owner().device_proofs().unwrap();
    let id = "synthetic-account";
    let bytes = vec![b'p'; 5_120]; // Exercise Windows' banked representation too.
    owner().write(id, b"account").unwrap();
    let result = sibling().write(id, &bytes).and_then(|_| sibling().read(id));
    sibling().erase(id).unwrap();
    let account = owner().read(id);
    owner().erase(id).unwrap();
    assert!(result.unwrap() == Some(bytes));
    assert!(account.unwrap().as_deref() == Some(b"account".as_slice()));
    assert!(sibling().read(id).unwrap().is_none());
}

#[cfg(all(test, target_os = "macos"))]
#[test]
fn hosted_macos_proof_credential() {
    // One of the two hosted Mac jobs; never on a developer's login Keychain.
    if std::env::var("DEVELOPER_DIR").is_ok_and(|path| path.contains("Xcode_26")) {
        hosted_proof_roundtrip();
    }
}

#[cfg(not(any(target_os = "macos", windows)))]
impl Credentials for NativeCredentials {
    fn read(&self, _: &str) -> Result<Option<Vec<u8>>, ClientError> {
        Err(ClientError::new("credentials_unavailable"))
    }
    fn write(&self, _: &str, _: &[u8]) -> Result<(), ClientError> {
        Err(ClientError::new("credentials_unavailable"))
    }
    fn erase(&self, _: &str) -> Result<(), ClientError> {
        Err(ClientError::new("credentials_unavailable"))
    }
}
