//! Optional device credentials, never session cookies. One serial worker per
//! profile: a stuck store can't stall sign-in or accumulate blocking threads.
//! A retirement follows every outstanding write, even on cancellation.
use super::{protocol::*, storage::Credentials};
use crate::hashing::lower_hex;
use sha2::{Digest, Sha256};
use std::{
    fs,
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{sync_channel, SyncSender},
        Arc, Mutex, OnceLock,
    },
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
type Snapshot = Arc<OnceLock<Entries>>;
enum Job {
    Catalog(String, Snapshot, Vec<String>, Option<(String, String)>),
    Forget(String),
}

pub(super) struct Proofs {
    credentials: Option<Arc<dyn Credentials>>,
    debt: PathBuf,
    worker: OnceLock<Option<SyncSender<Job>>>,
    disabled: Arc<AtomicBool>,
    active: Mutex<Option<(String, Snapshot)>>,
}
impl Proofs {
    pub fn new(credentials: Option<Arc<dyn Credentials>>, debt: PathBuf) -> Self {
        Self {
            credentials,
            debt,
            worker: OnceLock::new(),
            disabled: Arc::default(),
            active: Mutex::default(),
        }
    }

    // Only after the account's own quick, successful restore (or first save).
    // Refusal, absence or a slow unlock never initiates another read this run.
    pub fn account_access(&self, ok: bool, start: Instant) {
        self.worker.get_or_init(|| {
            let store = self.credentials.clone().filter(|_| ok && start.elapsed() <= BUDGET)?;
            let (tx, rx) = sync_channel(8);
            let disabled = self.disabled.clone();
            let debt = self.debt.clone();
            let pending = match fs::read_dir(&debt) {
                Ok(files) => Some(files.collect::<Result<Vec<_>, _>>().ok()?),
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
                Err(_) => return None,
            };
            std::thread::Builder::new()
                .spawn(move || {
                    let retry = pending.into_iter().flatten().filter_map(|file| {
                        let key = file.file_name().into_string().ok()?;
                        (key.len() == 64 && key.bytes().all(|b| b.is_ascii_hexdigit())).then_some(Job::Forget(key))
                    });
                    let mut book = Book::default();
                    for job in retry.chain(rx) {
                        let ok = match job {
                            Job::Forget(key) => {
                                if book.key == key {
                                    book = Book::default();
                                }
                                store.erase(&key).is_ok() && fs::remove_file(debt.join(key)).is_ok()
                            }
                            Job::Catalog(key, snapshot, ids, fresh) => {
                                disabled.load(Ordering::Relaxed)
                                    || book.update(&*store, key, snapshot, ids, fresh).is_some()
                            }
                        };
                        if !ok {
                            disabled.store(true, Ordering::Relaxed);
                        }
                    }
                })
                .ok()?;
            Some(tx)
        });
    }

    fn send(&self, job: Job) {
        if let Some(Some(worker)) = self.worker.get() {
            if worker.try_send(job).is_err() {
                self.disabled.store(true, Ordering::Relaxed);
            }
        }
    }

    // Called on the blocking credential owner, before retiring the account.
    // Only empty markers named by opaque credential IDs ever touch disk.
    pub fn forget(&self, account: &str) {
        if self.credentials.is_none() {
            return;
        }
        let key = slot(account);
        if let Ok(mut active) = self.active.lock() {
            active.take_if(|(id, _)| *id == key);
        }
        let _ = fs::create_dir_all(&self.debt).and_then(|_| fs::File::create_new(self.debt.join(&key)));
        self.send(Job::Forget(key));
    }

    pub fn catalog(&self, state: &ClientState, fresh: Option<(String, String)>) {
        let Some(account) = &state.account.identity else { return };
        if state.catalog.status != CatalogStatus::Ready
            || self.disabled.load(Ordering::Relaxed)
            || !matches!(self.worker.get(), Some(Some(_)))
        {
            return;
        }
        let key = slot(&account.id);
        let snapshot = Snapshot::default();
        let Ok(mut active) = self.active.lock() else { return };
        *active = Some((key.clone(), snapshot.clone()));
        let ids = state.catalog.instances.iter().map(|i| i.id.clone()).collect();
        self.send(Job::Catalog(key, snapshot, ids, fresh));
    }

    // Never wait for I/O. Distinguish a completed miss from an unread store:
    // a late or failed read must not let a new cookie overwrite a known one.
    pub fn callback(&self, state: &ClientState, instance: &Instance) -> Option<Option<String>> {
        // A pending consent can outlive the catalog that selected its origin.
        if self.disabled.load(Ordering::Relaxed)
            || !state
                .catalog
                .instances
                .iter()
                .any(|current| current.id == instance.id && current.host == instance.host)
        {
            return None;
        }
        let active = self.active.lock().ok()?;
        let (key, snapshot) = active.as_ref()?;
        if *key != slot(&state.account.identity.as_ref()?.id) {
            return None;
        }
        let Some(entries) = snapshot.get() else {
            self.disabled.store(true, Ordering::Relaxed);
            return None;
        };
        Some(entries.iter().find(|(k, _)| *k == instance.id).map(|(_, v)| v.clone()))
    }
}

#[derive(Default)]
struct Book {
    key: String,
    entries: Entries,
}
impl Book {
    fn update(
        &mut self,
        store: &dyn Credentials,
        key: String,
        snapshot: Snapshot,
        ids: Vec<String>,
        fresh: Option<(String, String)>,
    ) -> Option<()> {
        let start = Instant::now();
        if self.key != key {
            self.entries = match store.read(&key).ok()? {
                None => vec![],
                Some(bytes) => serde_json::from_slice(&bytes).ok()?,
            };
            if start.elapsed() > BUDGET
                || self.entries.len() > 64
                || self.entries.iter().any(|(_, value)| !valid(value))
            {
                return None;
            }
            self.key = key;
        }
        let before = self.entries.clone();
        self.apply(ids, fresh);
        if self.entries != before {
            store.write(&self.key, &serde_json::to_vec(&self.entries).ok()?).ok()?;
        }
        if start.elapsed() > BUDGET {
            return None;
        }
        snapshot.set(self.entries.clone()).ok()
    }

    fn apply(&mut self, ids: Vec<String>, fresh: Option<(String, String)>) {
        if let Some(pair) = fresh {
            self.entries.retain(|(id, _)| *id != pair.0);
            self.entries.insert(0, pair);
        }
        self.entries.retain(|(id, _)| ids.contains(id));
        self.entries.truncate(64);
    }
}

// An unchanged proof still counts as used. A FIFO implementation would evict
// 0, not 1; the two-instance coordinator tests never fill the entry.
#[test]
fn least_recently_used_instance_leaves_first() {
    let mut book = Book::default();
    let ids: Vec<_> = (0..65).map(|n| n.to_string()).collect();
    for i in (0..64).chain([0, 64]) {
        book.apply(ids.clone(), Some((ids[i].clone(), "x".repeat(43))));
    }
    assert_eq!(book.entries.len(), 64);
    assert!(!book.entries.iter().any(|(id, _)| id == "1"));
}
