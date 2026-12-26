//! One memory owner. Callbacks only borrow from the loaded map. A single
//! blocking pass drains erasures, then loads, then writes; no lock covers I/O.
use super::{protocol::*, storage::Credentials};
use crate::hashing::lower_hex;
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeSet,
    fs,
    path::PathBuf,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

pub(super) const COOKIE: &str = "__Host-avibe_device_proof";
pub(super) const HEADER: &str = "x-avibe-device-proof";
const BUDGET: Duration = Duration::from_millis(500);
pub(super) fn valid(value: &str) -> bool {
    value.len() == 43
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
}
fn slot(account: &str) -> String {
    lower_hex(&Sha256::digest(account.as_bytes()))
}

type Entries = Vec<(String, String)>; // Most recently used first.
#[derive(Default)]
struct State {
    running: bool,
    started: bool,
    failed: bool,
    erase: BTreeSet<String>,
    key: String,
    loaded: Option<Entries>,
    listed: Option<Vec<String>>,
    dirty: bool,
}
impl State {
    fn apply(&mut self, fresh: Option<(String, String)>) {
        let Some(entries) = &mut self.loaded else { return };
        if let Some(pair) = fresh.filter(|pair| entries.first() != Some(pair)) {
            entries.retain(|(id, _)| *id != pair.0);
            entries.insert(0, pair);
            self.dirty = true;
        }
        if let Some(ids) = self.listed.take() {
            let before = entries.len();
            entries.retain(|(id, _)| ids.contains(id));
            self.dirty |= entries.len() != before;
        }
        entries.truncate(64);
    }
}

pub(super) struct Proofs {
    credentials: Option<Arc<dyn Credentials>>,
    debt: PathBuf,
    state: Mutex<State>,
}
impl Proofs {
    pub fn new(credentials: Option<Arc<dyn Credentials>>, debt: PathBuf) -> Self {
        Self {
            credentials,
            debt,
            state: Mutex::default(),
        }
    }

    // Empty, opaque write-ahead note. A successful account erase itself opens
    // the gate for cleanup even if restore failed and no reads were enabled.
    pub fn note(&self, account: &str) {
        if self.credentials.is_some() {
            let _ = fs::create_dir_all(&self.debt).and_then(|_| fs::File::create_new(self.debt.join(slot(account))));
        }
    }
    pub fn retire(self: &Arc<Self>, account: &str, erased: bool) {
        let mut s = self.state.lock().unwrap();
        let key = slot(account);
        if s.key == key {
            s.key.clear();
            s.loaded = None;
            s.dirty = false;
        }
        s.erase.insert(key);
        if erased || s.started {
            self.run(&mut s);
        }
    }

    // Only after a successful account read or commit. The time the person
    // took unlocking the account is not part of the proof's own budget.
    pub fn open(self: &Arc<Self>, account: &str, list: Option<&CatalogState>, fresh: Option<(String, String)>) {
        let mut s = self.state.lock().unwrap();
        let key = slot(account);
        if s.key != key {
            s.key = key;
            s.loaded = None;
            s.dirty = false;
            s.listed = None;
        }
        if let Some(list) = list.filter(|c| c.status == CatalogStatus::Ready) {
            let ids: Vec<_> = list.instances.iter().map(|i| i.id.clone()).collect();
            // While loading, a later re-addition must not undo a removal.
            if let Some(previous) = &mut s.listed {
                previous.retain(|id| ids.contains(id));
            } else {
                s.listed = Some(ids);
            }
        }
        s.apply(fresh);
        if s.loaded.is_none() || s.dirty {
            self.run(&mut s);
        }
    }

    pub fn callback(&self, state: &ClientState, instance: &Instance) -> Option<Option<String>> {
        let s = self.state.lock().ok()?;
        // Pending consent can outlive the catalog that selected its origin.
        if s.failed
            || s.key != slot(&state.account.identity.as_ref()?.id)
            || !state
                .catalog
                .instances
                .iter()
                .any(|i| i.id == instance.id && i.host == instance.host)
        {
            return None;
        }
        // Not loaded yet: omit this once, never replace an unread value.
        Some(
            s.loaded
                .as_ref()?
                .iter()
                .find(|(id, _)| *id == instance.id)
                .map(|(_, v)| v.clone()),
        )
    }

    fn run(self: &Arc<Self>, s: &mut State) {
        let Some(store) = self.credentials.clone() else { return };
        if !s.running {
            s.running = true;
            let owner = self.clone();
            tokio::task::spawn_blocking(move || owner.drain(&*store));
        }
    }
    fn drain(&self, store: &dyn Credentials) {
        let mut s = self.state.lock().unwrap();
        if !s.started {
            s.started = true;
            drop(s);
            let pending = self.pending();
            s = self.state.lock().unwrap();
            match pending {
                Ok(keys) => s.erase.extend(keys),
                Err(_) => s.failed = true,
            }
        }
        loop {
            let key = s.key.clone();
            if let Some(old) = s.erase.pop_first() {
                drop(s);
                let erased = store.erase(&old).is_ok();
                if erased {
                    let _ = fs::remove_file(self.debt.join(old));
                }
                s = self.state.lock().unwrap();
                s.failed |= !erased;
            } else if s.failed || key.is_empty() || (s.loaded.is_some() && !s.dirty) {
                s.running = false;
                return;
            } else if let Some(entries) = s.loaded.clone() {
                s.dirty = false;
                drop(s);
                let start = Instant::now();
                let written = serde_json::to_vec(&entries)
                    .ok()
                    .and_then(|data| store.write(&key, &data).ok());
                s = self.state.lock().unwrap();
                s.failed |= written.is_none() || start.elapsed() > BUDGET;
            } else {
                drop(s);
                let start = Instant::now();
                let loaded: Option<Entries> = match store.read(&key) {
                    Ok(None) => Some(vec![]),
                    Ok(Some(bytes)) => serde_json::from_slice(&bytes).ok(),
                    Err(_) => None,
                };
                s = self.state.lock().unwrap();
                if start.elapsed() > BUDGET
                    || loaded
                        .as_ref()
                        .is_none_or(|e| e.len() > 64 || e.iter().any(|(_, v)| !valid(v)))
                {
                    s.failed = true;
                } else if s.key == key && !s.erase.contains(&key) {
                    s.loaded = loaded;
                    s.apply(None);
                }
            }
        }
    }
    fn pending(&self) -> std::io::Result<Vec<String>> {
        let mut keys = vec![];
        match fs::read_dir(&self.debt) {
            Ok(files) => {
                for file in files {
                    let key = file?.file_name().to_string_lossy().into_owned();
                    if key.len() == 64 && key.bytes().all(|b| b.is_ascii_hexdigit()) {
                        keys.push(key);
                    }
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
            Err(e) => return Err(e),
        }
        Ok(keys)
    }
}

#[test]
fn least_recently_used_instance_leaves_first() {
    let mut state = State {
        loaded: Some(vec![]),
        ..State::default()
    };
    for i in (0..64).chain([0, 64]) {
        state.apply(Some((i.to_string(), "x".repeat(43))));
    }
    let entries = state.loaded.unwrap();
    assert_eq!(entries.len(), 64);
    assert!(!entries.iter().any(|(id, _)| id == "1"));
}
