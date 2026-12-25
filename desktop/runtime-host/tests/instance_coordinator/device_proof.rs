//! AUTH-SETUP-176/177. The existing launcher proves a fresh instance session,
//! but could not tell a returning device from another account or inspect custody.
use super::*;
use std::{sync::atomic::AtomicUsize, time::Duration};

#[derive(Default)]
pub(super) struct Store {
    memory: Private,
    reads: AtomicUsize,
    refused: AtomicBool,
    failed_erases: AtomicUsize,
}
impl Credentials for Store {
    fn read(&self, id: &str) -> Result<Option<Vec<u8>>, ClientError> {
        self.reads.fetch_add(1, Ordering::SeqCst);
        if self.refused.load(Ordering::SeqCst) {
            return Err(ClientError::new("credentials_unavailable"));
        }
        self.memory.read(id)
    }
    fn write(&self, id: &str, bytes: &[u8]) -> Result<(), ClientError> {
        self.memory.write(id, bytes)
    }
    fn erase(&self, id: &str) -> Result<(), ClientError> {
        self.memory.erase(id).inspect_err(|_| {
            self.failed_erases.fetch_add(1, Ordering::SeqCst);
        })
    }
}

fn devices() -> (Fixture, Arc<Store>) {
    let mut f = fixture(vec![]);
    let proofs = Arc::new(Store::default());
    assert!(f.private.5.set(proofs.clone()).is_ok());
    f.client = relaunched(&f);
    (f, proofs)
}

async fn until(mut done: impl FnMut() -> bool) {
    tokio::time::timeout(Duration::from_secs(5), async {
        while !done() {
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
    })
    .await
    .expect("credential worker did not settle");
}

fn contains(store: &Private, value: &str) -> bool {
    store
        .0
        .lock()
        .unwrap()
        .values()
        .any(|bytes| String::from_utf8_lossy(bytes).contains(value))
}

fn opening(session: &Value, host: &str, id: &str, value: &str) -> Vec<(&'static str, Reply)> {
    let mut replies = selection_at(session, host, Reply::Ready(ready("account-a", id)));
    let Reply::Ready(callback) = &mut replies[3].1 else {
        unreachable!()
    };
    callback.headers.append(
        SET_COOKIE,
        format!("__Host-avibe_device_proof={value}; Secure; HttpOnly; Path=/")
            .parse()
            .unwrap(),
    );
    replies
}

// Give the worker its real network overlap even though the fixture's replies
// normally complete synchronously. A held store still cannot block the callback.
async fn restore(f: &Fixture, proofs: &Store, list: &Value, mut opening: Vec<(&'static str, Reply)>) {
    let (send, receive) = oneshot::channel();
    let entered = Arc::new(Notify::new());
    let Reply::Ready(login) = std::mem::replace(&mut opening[1].1, Reply::Held(receive, entered.clone())) else {
        unreachable!()
    };
    let count = proofs.reads.load(Ordering::SeqCst);
    f.http
        .replies
        .lock()
        .unwrap()
        .push_back(("/api/mobile/session", ok(list.clone())));
    f.http.replies.lock().unwrap().extend(opening);
    let (result, _) = tokio::time::timeout(Duration::from_secs(12), async {
        tokio::join!(f.client.restore_account(), async {
            entered.notified().await;
            until(|| proofs.reads.load(Ordering::SeqCst) > count).await;
            tokio::time::sleep(Duration::from_millis(20)).await;
            assert!(send.send(login).is_ok());
        })
    })
    .await
    .unwrap();
    result.unwrap();
}

fn presented(f: &Fixture, value: Option<&str>) {
    let i = f
        .http
        .calls
        .lock()
        .unwrap()
        .iter()
        .rposition(|p| p == "/auth/callback")
        .unwrap();
    let headers = f.http.cookies.lock().unwrap();
    let prefix = "__Host-avibe_device_proof=";
    assert!(headers[i].split("; ").find_map(|p| p.strip_prefix(prefix)) == value);
}

#[tokio::test]
async fn restart_update_rename_and_rotation_keep_only_the_right_native_witness() {
    let (mut f, proofs) = devices();
    let mut list = catalog("account-a", &["one", "two"]);
    let (a, b, next) = ("A".repeat(43), "B".repeat(43), "C".repeat(43));
    sign_in(&f, list.clone()).await;
    until(|| proofs.reads.load(Ordering::SeqCst) == 1).await;
    for (id, value) in [("one", &a), ("two", &b)] {
        f.http.replies.lock().unwrap().extend(opening(&list, id, id, value));
        assert!(select(&f, id).await.ok);
        presented(&f, None);
        until(|| contains(&proofs.memory, value)).await;
        assert!(!contains(&f.private, value));
        assert!(!serde_json::to_string(&*f.view.states.lock().unwrap())
            .unwrap()
            .contains(value));
        for file in std::fs::read_dir(f._root.path())
            .unwrap()
            .flatten()
            .filter(|f| f.path().is_file())
        {
            assert!(!String::from_utf8_lossy(&std::fs::read(file.path()).unwrap()).contains(value));
        }
    }
    assert_eq!(proofs.memory.0.lock().unwrap().len(), 1);
    for version in ["0.1.0", "0.2.0"] {
        f.client = relaunched_version(&f, version);
        // No new proof cookie on a successful match.
        restore(
            &f,
            &proofs,
            &list,
            selection(&list, "two", Reply::Ready(ready("account-a", "two"))),
        )
        .await;
        presented(&f, Some(&b));
    }
    list["instances"][1]["host"] = json!("renamed.avibe.bot");
    list["instances"][1]["url"] = json!("https://renamed.avibe.bot");
    f.http
        .replies
        .lock()
        .unwrap()
        .extend(opening(&list, "renamed", "two", &next));
    assert!(select(&f, "two").await.ok);
    presented(&f, Some(&b));
    assert_eq!(
        f.http.proof_callbacks.lock().unwrap().last().unwrap(),
        "renamed.avibe.bot"
    );
    until(|| contains(&proofs.memory, &next)).await;
    assert!(!contains(&proofs.memory, &b));
    f.http
        .replies
        .lock()
        .unwrap()
        .push_back(("/api/mobile/session", Reply::Failure));
    assert!(!action(&f.client, ClientAction::RefreshInstances).await.ok);
    assert!(contains(&proofs.memory, &a));
    list["instances"].as_array_mut().unwrap().remove(0);
    f.http
        .replies
        .lock()
        .unwrap()
        .push_back(("/api/mobile/session", ok(list)));
    assert!(action(&f.client, ClientAction::RefreshInstances).await.ok);
    until(|| !contains(&proofs.memory, &a)).await;
    assert!(contains(&proofs.memory, &next));
    assert!(action(&f.client, ClientAction::SignOut { intent_id: None }).await.ok);
    until(|| proofs.memory.0.lock().unwrap().is_empty()).await;
}

async fn signed_in_device() -> (Fixture, Arc<Store>, Value, String) {
    let (f, proofs) = devices();
    let list = catalog("account-a", &["one"]);
    let old = "d".repeat(43);
    sign_in(&f, list.clone()).await;
    until(|| proofs.reads.load(Ordering::SeqCst) == 1).await;
    f.http
        .replies
        .lock()
        .unwrap()
        .extend(opening(&list, "one", "one", &old));
    assert!(select(&f, "one").await.ok);
    until(|| contains(&proofs.memory, &old)).await;
    (f, proofs, list, old)
}

#[tokio::test]
async fn delayed_read_skips_one_callback_and_failed_erase_precedes_next_read() {
    let (mut f, proofs, mut list, old) = signed_in_device().await;
    let (entered, started) = oneshot::channel();
    let (release, wait) = std::sync::mpsc::channel();
    *proofs.memory.3.lock().unwrap() = Some((entered, wait));
    f.client = relaunched(&f);
    restore(&f, &proofs, &list, opening(&list, "one", "one", &"E".repeat(43))).await;
    tokio::time::timeout(Duration::from_secs(5), started)
        .await
        .unwrap()
        .unwrap();
    presented(&f, None);
    assert_eq!(proofs.reads.load(Ordering::SeqCst), 2);
    release.send(()).unwrap();
    // A successful read that lost the race to the first callback still counts
    // on this run. The next address must receive the original, not E.
    tokio::time::sleep(Duration::from_millis(20)).await;
    list["instances"][0]["host"] = json!("changed.avibe.bot");
    list["instances"][0]["url"] = json!("https://changed.avibe.bot");
    f.http
        .replies
        .lock()
        .unwrap()
        .extend(selection_at(&list, "changed", Reply::Ready(ready("account-a", "one"))));
    assert!(select(&f, "one").await.ok);
    presented(&f, Some(&old));
    assert_eq!(proofs.reads.load(Ordering::SeqCst), 2);
    proofs.memory.2.store(true, Ordering::SeqCst);
    assert!(action(&f.client, ClientAction::SignOut { intent_id: None }).await.ok);
    assert!(contains(&proofs.memory, &old));
    until(|| proofs.failed_erases.load(Ordering::SeqCst) == 1).await;
    let pending = f._root.path().join("device-proof-retirements");
    let note = std::fs::read_dir(&pending).unwrap().next().unwrap().unwrap();
    assert_eq!(note.metadata().unwrap().len(), 0);
    assert!(!note.path().to_string_lossy().contains("account-a"));
    // A different account signs in after restart. Its first proof read must
    // not get ahead of the previous account's owed erase.
    f.client = relaunched(&f);
    proofs.memory.2.store(false, Ordering::SeqCst);
    sign_in(&f, catalog("account-b", &["one"])).await;
    until(|| proofs.reads.load(Ordering::SeqCst) == 3).await;
    assert!(!contains(&proofs.memory, &old) && !note.path().exists());
}

// Only the optional entry is on a deadline. A person unlocking the ordinary
// account must not lose a returning-device proof.
#[tokio::test]
async fn five_second_account_unlock_is_still_a_success() {
    let (mut f, proofs, list, old) = signed_in_device().await;
    let (entered, started) = oneshot::channel();
    let (release, wait) = std::sync::mpsc::channel();
    *f.private.3.lock().unwrap() = Some((entered, wait));
    f.client = relaunched(&f);
    let unlock = async {
        started.await.unwrap();
        tokio::time::sleep(Duration::from_secs(5)).await;
        assert_eq!(proofs.reads.load(Ordering::SeqCst), 1);
        release.send(()).unwrap();
    };
    let replies = selection(&list, "one", Reply::Ready(ready("account-a", "one")));
    tokio::join!(unlock, restore(&f, &proofs, &list, replies));
    presented(&f, Some(&old));
}

#[tokio::test]
async fn sign_out_erases_even_when_the_expected_account_credential_was_missing() {
    let (mut f, proofs, list, old) = signed_in_device().await;
    f.private.0.lock().unwrap().clear();
    f.client = relaunched(&f);
    assert!(f.client.restore_account().await.is_err());
    assert_eq!(proofs.reads.load(Ordering::SeqCst), 1);
    assert!(action(&f.client, ClientAction::SignOut { intent_id: None }).await.ok);
    until(|| !contains(&proofs.memory, &old)).await;
    f.client = relaunched(&f);
    sign_in(&f, list.clone()).await;
    until(|| proofs.reads.load(Ordering::SeqCst) == 2).await;
    f.http
        .replies
        .lock()
        .unwrap()
        .extend(selection(&list, "one", Reply::Ready(ready("account-a", "one"))));
    assert!(select(&f, "one").await.ok);
    presented(&f, None);
}

#[tokio::test]
async fn replacing_an_account_ends_its_kept_session_without_keep() {
    let (f, proofs, _, old) = signed_in_device().await;
    f.http.replies.lock().unwrap().push_back((
        "/api/mobile/session",
        Reply::Ready(response(
            403,
            json!({
                "error":"two_factor_required", "email":"account-a@example.test", "gate":"challenge", "methods":["totp"]
            }),
            None,
        )),
    ));
    assert!(action(&f.client, ClientAction::RefreshInstances).await.ok);
    assert!(action(&f.client, ClientAction::ReturnLocal).await.ok);
    sign_in(&f, catalog("account-b", &["one"])).await;
    let ended = logouts(&f, 1).await;
    assert_eq!(ended.len(), 1);
    assert!(ended[0][4].is_empty());
    until(|| !contains(&proofs.memory, &old)).await;
}

#[tokio::test]
async fn refused_proof_store_does_not_retry_or_become_a_sign_in_error() {
    let (f, proofs) = devices();
    proofs.refused.store(true, Ordering::SeqCst);
    let list = catalog("account-a", &["one", "two"]);
    sign_in(&f, list.clone()).await;
    until(|| proofs.reads.load(Ordering::SeqCst) == 1).await;
    for id in ["one", "two"] {
        f.http
            .replies
            .lock()
            .unwrap()
            .extend(opening(&list, id, id, &"F".repeat(43)));
        let reply = select(&f, id).await;
        assert!(reply.ok && reply.error.is_none());
        presented(&f, None);
    }
    assert_eq!(proofs.reads.load(Ordering::SeqCst), 1);
    assert!(proofs.memory.0.lock().unwrap().is_empty());
}
