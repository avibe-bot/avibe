//! Short-lived, document-bound receipts for files this WebView actually saved.
use std::{
    cell::{Cell, RefCell},
    collections::VecDeque,
    fs::{self, File, Metadata},
    path::{Component, Path, PathBuf},
    time::{Duration, Instant},
};

use tauri::{AppHandle, Manager, Webview};
use url::Url;

use crate::{
    app_windows::DownloadDocument,
    instance_client::{app_runtime_at, AppRuntime},
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Action {
    Open,
    Reveal,
}

const TTL: Duration = Duration::from_secs(60);
const CAPACITY: usize = 32;

pub(crate) fn action_url(url: &Url) -> bool {
    url.scheme() == "avibe-app" && url.host_str() == Some("attachment-action")
}

fn parse(url: &Url) -> Option<(Action, &str)> {
    if !action_url(url)
        || !url.username().is_empty()
        || url.password().is_some()
        || url.port().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return None;
    }
    let (action, id) = url.path().strip_prefix('/')?.split_once('/')?;
    let action = match action {
        "open" => Action::Open,
        "reveal" => Action::Reveal,
        _ => return None,
    };
    (id.len() == 32 && id.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))).then_some((action, id))
}

// Open is a positive list of ordinary file associations, never executables,
// scripts, installers, macro-enabled documents, shortcuts or unknown binaries.
// A visible executable suffix before the last suffix also makes a name ambiguous.
fn open_extension(path: &Path) -> bool {
    let Some(name) = path.file_name().and_then(|name| name.to_str()) else {
        return false;
    };
    let name = name.to_ascii_lowercase();
    let mut parts = name.split('.');
    if parts.next().is_none_or(str::is_empty) {
        return false;
    }
    let Some(ext) = parts.next_back() else { return false };
    !parts.any(|part| {
        matches!(
            part.trim(),
            "app"
                | "pkg"
                | "dmg"
                | "mpkg"
                | "command"
                | "sh"
                | "bash"
                | "zsh"
                | "fish"
                | "ksh"
                | "csh"
                | "exe"
                | "bat"
                | "cmd"
                | "com"
                | "msi"
                | "msp"
                | "msix"
                | "msixbundle"
                | "appx"
                | "appxbundle"
                | "ps1"
                | "psm1"
                | "psd1"
                | "lnk"
                | "url"
                | "scpt"
                | "scptd"
                | "workflow"
                | "jar"
                | "vbs"
                | "vbe"
                | "js"
                | "mjs"
                | "cjs"
                | "jse"
                | "wsf"
                | "wsh"
                | "scr"
                | "hta"
                | "cpl"
                | "py"
                | "pyw"
                | "rb"
                | "pl"
                | "dll"
                | "reg"
                | "desktop"
                | "webloc"
                | "terminal"
                | "service"
                | "application"
                | "bundle"
                | "apk"
                | "deb"
                | "rpm"
                | "run"
                | "pif"
                | "sct"
                | "shb"
                | "shs"
        )
    }) && matches!(
        ext,
        "pdf"
            | "txt"
            | "md"
            | "csv"
            | "tsv"
            | "log"
            | "rtf"
            | "json"
            | "png"
            | "jpg"
            | "jpeg"
            | "gif"
            | "webp"
            | "heic"
            | "tif"
            | "tiff"
            | "bmp"
            | "mp3"
            | "wav"
            | "flac"
            | "m4a"
            | "aac"
            | "ogg"
            | "mp4"
            | "mov"
            | "webm"
            | "mkv"
            | "docx"
            | "xlsx"
            | "pptx"
            | "odt"
            | "ods"
            | "odp"
            | "zip"
            | "7z"
            | "rar"
            | "tar"
            | "gz"
            | "bz2"
            | "xz"
            | "tgz"
    )
}

#[cfg(target_os = "macos")]
fn local_absolute(path: &Path) -> bool {
    use objc2_foundation::{NSNumber, NSURLVolumeIsLocalKey, NSURL};
    if !path.is_absolute() {
        return false;
    }
    let Some(url) = NSURL::from_path(path, false, None) else {
        return false;
    };
    let mut value = None;
    // Foundation declares this volume property as an NSNumber boolean.
    unsafe { url.getResourceValue_forKey_error(&mut value, NSURLVolumeIsLocalKey) }.is_ok()
        && value
            .and_then(|value| value.downcast::<NSNumber>().ok())
            .is_some_and(|value| value.boolValue())
}

#[cfg(windows)]
fn local_absolute(path: &Path) -> bool {
    use windows::{core::PCWSTR, Win32::Storage::FileSystem::GetDriveTypeW};
    let Some(raw) = path.to_str() else { return false };
    let bytes = raw.as_bytes();
    if bytes.len() < 4 || !bytes[0].is_ascii_alphabetic() || &bytes[1..3] != b":\\" || raw.contains('/') {
        return false; // No UNC, device/extended prefixes, drive-relative names or alternate streams.
    }
    let root = [u16::from(bytes[0]), b':' as u16, b'\\' as u16, 0];
    // DRIVE_FIXED. Exclude network-mapped drives as well as UNC.
    unsafe { GetDriveTypeW(PCWSTR(root.as_ptr())) == 3 }
}

fn clean_component(name: &std::ffi::OsStr) -> bool {
    let Some(name) = name.to_str() else { return false };
    if name.is_empty()
        || name.ends_with(['.', ' '])
        || name
            .chars()
            .any(|c| c.is_control() || matches!(c, ':' | '\\' | '<' | '>' | '"' | '|' | '?' | '*'))
    {
        return false;
    }
    #[cfg(windows)]
    {
        let stem = name
            .split('.')
            .next()
            .unwrap_or_default()
            .trim_end()
            .to_ascii_uppercase();
        if matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$")
            || ["COM", "LPT"].iter().any(|prefix| {
                stem.strip_prefix(prefix).is_some_and(|tail| {
                    tail.chars().count() == 1
                        && tail.chars().all(|c| c.is_ascii_digit() || matches!(c, '¹' | '²' | '³'))
                })
            })
        {
            return false;
        }
    }
    true
}

fn is_link(meta: &Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        use windows::Win32::Storage::FileSystem::FILE_ATTRIBUTE_REPARSE_POINT;
        if meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT.0 != 0 {
            return true;
        }
    }
    meta.file_type().is_symlink()
}

fn checked_path(path: &Path) -> Option<Metadata> {
    if !path.is_absolute() || !path.file_name().is_some_and(clean_component) {
        return None;
    }
    #[cfg(windows)]
    if !local_absolute(path) {
        return None;
    }
    let mut prefix = PathBuf::new();
    let mut parts = path.components().peekable();
    while let Some(part) = parts.next() {
        prefix.push(part.as_os_str());
        match part {
            Component::RootDir | Component::Prefix(_) => continue,
            Component::Normal(name) if clean_component(name) => {}
            _ => return None,
        }
        let meta = fs::symlink_metadata(&prefix).ok()?;
        if is_link(&meta) {
            return None;
        }
        if parts.peek().is_none() {
            #[cfg(target_os = "macos")]
            if !local_absolute(path) {
                return None;
            }
            return meta.is_file().then_some(meta);
        }
        if !meta.is_dir() {
            return None;
        }
    }
    None
}

// Windows' completion line is display metadata, never an action input. The
// comparison is against the Known Folder lookup, not a name heuristic.
#[cfg(any(windows, test))]
fn directory_label<'path>(path: &'path Path, downloads: Option<&Path>) -> (bool, Option<&'path str>) {
    let Some(parent) = path.is_absolute().then(|| path.parent()).flatten() else {
        return (false, None);
    };
    let known = downloads
        .filter(|dir| local_absolute(dir) && local_absolute(parent))
        .and_then(|dir| Some((dir.canonicalize().ok()?, parent.canonicalize().ok()?)))
        .is_some_and(|(known, parent)| known == parent);
    let name = parent
        .file_name()
        .filter(|name| clean_component(name))
        .and_then(|name| name.to_str());
    (known, if known { None } else { name })
}

#[cfg(windows)]
pub(super) fn windows_saved_fields(result: Option<&Path>, actions: serde_json::Value) -> serde_json::Value {
    // dirs::download_dir uses SHGetKnownFolderPath(FOLDERID_Downloads).
    let downloads = dirs::download_dir();
    let (in_downloads, directory) = result
        .map(|path| directory_label(path, downloads.as_deref()))
        .unwrap_or_default();
    // Older consumers know location, but not directory. Let them show the
    // basename too; no form of the event contains the full Windows path.
    serde_json::json!({"inDownloads": in_downloads, "directory": directory, "location": directory, "actions": actions})
}

#[cfg(target_os = "macos")]
fn open_verified(path: &Path, _: bool) -> Option<File> {
    use std::os::unix::fs::OpenOptionsExt;
    // Darwin <sys/fcntl.h>: reject symlinks anywhere in the path at open,
    // and do not wait if a local file was replaced by a FIFO.
    const O_NOFOLLOW_ANY: i32 = 0x2000_0000;
    const O_NONBLOCK: i32 = 0x0000_0004;
    fs::OpenOptions::new()
        .read(true)
        .custom_flags(O_NOFOLLOW_ANY | O_NONBLOCK)
        .open(path)
        .ok()
}

#[cfg(windows)]
fn open_verified(path: &Path, lock: bool) -> Option<File> {
    use std::os::windows::fs::OpenOptionsExt;
    use windows::Win32::Storage::FileSystem::{FILE_FLAG_OPEN_REPARSE_POINT, FILE_SHARE_READ};
    let mut options = fs::OpenOptions::new();
    options.read(true).custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0);
    if lock {
        options.share_mode(FILE_SHARE_READ.0);
    }
    options.open(path).ok()
}

#[cfg(target_os = "macos")]
fn identity(file: &File) -> Option<(u64, u64)> {
    use std::os::unix::fs::MetadataExt;
    let meta = file.metadata().ok()?;
    Some((meta.dev(), meta.ino()))
}

#[cfg(windows)]
fn identity(file: &File) -> Option<(u64, u64)> {
    use std::os::windows::io::AsRawHandle;
    use windows::Win32::{
        Foundation::HANDLE,
        Storage::FileSystem::{GetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION},
    };
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    unsafe { GetFileInformationByHandle(HANDLE(file.as_raw_handle()), &mut info).ok()? };
    Some((
        u64::from(info.dwVolumeSerialNumber),
        (u64::from(info.nFileIndexHigh) << 32) | u64::from(info.nFileIndexLow),
    ))
}

fn can_open(path: &Path, metadata: &Metadata) -> bool {
    #[cfg(target_os = "macos")]
    {
        use std::os::unix::fs::MetadataExt;
        if metadata.mode() & 0o111 != 0 {
            return false;
        }
    }
    let _ = metadata;
    open_extension(path)
}

struct SavedFile {
    path: PathBuf,
    // Pin the object, so an unlinked file's identity cannot be recycled.
    pin: File,
    metadata: Metadata,
    open: bool,
}

impl SavedFile {
    fn capture(path: PathBuf, published_source: Option<&File>) -> Option<Self> {
        checked_path(&path)?;
        let pin = open_verified(&path, false)?;
        let metadata = pin.metadata().ok()?;
        if !metadata.is_file() || is_link(&metadata) {
            return None;
        }
        let key = identity(&pin)?;
        if published_source.is_some_and(|source| identity(source) != Some(key)) {
            return None;
        }
        let file = Self {
            open: can_open(&path, &metadata),
            path,
            pin,
            metadata,
        };
        file.recheck(&file.path, false)?;
        Some(file)
    }

    fn recheck(&self, path: &Path, lock: bool) -> Option<File> {
        checked_path(path)?;
        let file = open_verified(path, lock)?;
        let meta = file.metadata().ok()?;
        (meta.is_file()
            && !is_link(&meta)
            && identity(&file)? == identity(&self.pin)?
            && meta.len() == self.metadata.len()
            && meta.modified().ok()? == self.metadata.modified().ok()?
            && (!self.open || can_open(path, &meta)))
        .then_some(file)
    }

    fn dispatch(&self, action: Action, shell: impl FnOnce(Action, &Self) -> bool) -> bool {
        if action == Action::Open && !self.open {
            return false;
        }
        // Hold the second check's handle through dispatch (denies delete/write on Windows).
        let Some(_checked) = self.recheck(&self.path, true) else {
            return false;
        };
        shell(action, self)
    }
}

#[derive(Clone)]
struct Owner {
    document: DownloadDocument,
    runtime: AppRuntime,
}

impl Owner {
    fn same(&self, other: &Self) -> bool {
        self.document.same(&other.document) && self.runtime.same_document(&other.runtime)
    }

    fn current(&self, app: &AppHandle) -> bool {
        self.document.current() && self.runtime.receipt_current(app)
    }
}

struct Receipt<O> {
    id: String,
    owner: O,
    expires: Instant,
    file: SavedFile,
}

struct Receipts<O>(VecDeque<Receipt<O>>);

impl<O> Receipts<O> {
    fn insert(&mut self, owner: O, file: SavedFile, now: Instant) -> String {
        self.0.retain(|receipt| receipt.expires > now);
        if self.0.len() >= CAPACITY {
            self.0.pop_front();
        }
        let id = uuid::Uuid::new_v4().simple().to_string();
        self.0.push_back(Receipt {
            id: id.clone(),
            owner,
            expires: now + TTL,
            file,
        });
        id
    }

    fn take(&mut self, id: &str, now: Instant, owner_matches: impl FnOnce(&O) -> bool) -> Option<Receipt<O>> {
        self.0.retain(|receipt| receipt.expires > now);
        let index = self.0.iter().position(|receipt| receipt.id == id)?;
        owner_matches(&self.0[index].owner)
            .then(|| self.0.remove(index))
            .flatten()
    }
}

thread_local! {
    static SAVED: RefCell<Receipts<Owner>> = const { RefCell::new(Receipts(VecDeque::new())) };
    static EXPIRY_ARMED: Cell<bool> = const { Cell::new(false) };
}

fn schedule_expiry(app: &AppHandle) {
    let next = SAVED.with_borrow(|saved| saved.0.front().map(|entry| entry.expires));
    let Some(next) = next else { return };
    if EXPIRY_ARMED.replace(true) {
        return;
    }
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        tokio::time::sleep(next.saturating_duration_since(Instant::now())).await;
        let owner = app.clone();
        let _ = app.run_on_main_thread(move || {
            EXPIRY_ARMED.set(false);
            let now = Instant::now();
            SAVED.with_borrow_mut(|saved| saved.0.retain(|entry| entry.expires > now));
            schedule_expiry(&owner);
        });
    });
}

pub(super) fn remember(
    attempt: &super::Attempt,
    view: &Webview,
    path: PathBuf,
    source: Option<&File>,
) -> serde_json::Value {
    let Some(runtime) = attempt.action_runtime.clone() else {
        return serde_json::Value::Null;
    };
    let owner = Owner {
        document: attempt.document.clone(),
        runtime,
    };
    if !owner.current(view.app_handle()) {
        return serde_json::Value::Null;
    }
    let Some(file) = SavedFile::capture(path, source) else {
        return serde_json::Value::Null;
    };
    let open = file.open;
    let id = SAVED.with_borrow_mut(|saved| saved.insert(owner, file, Instant::now()));
    schedule_expiry(view.app_handle());
    let platform = if cfg!(target_os = "macos") { "macos" } else { "windows" };
    serde_json::json!({"id": id, "platform": platform, "open": open})
}

pub(crate) fn document_changed(view: &Webview) {
    SAVED.with_borrow_mut(|saved| {
        saved
            .0
            .retain(|entry| entry.owner.document.label() != view.label() || entry.owner.document.current())
    });
}

pub(crate) fn view_destroyed(label: &str) {
    SAVED.with_borrow_mut(|saved| saved.0.retain(|entry| entry.owner.document.label() != label));
}

pub(super) fn invalidate(app: &AppHandle) {
    SAVED.with_borrow_mut(|saved| saved.0.retain(|entry| entry.owner.current(app)));
}

/// Only called by the native navigation hook, after it has cancelled the URL.
pub(super) fn request(view: &Webview, current: &Url, target: &Url, user: bool) {
    let Some((action, id)) = parse(target) else { return };
    if !crate::device_description::workbench_route(current.path()) {
        return;
    }
    let Some(runtime) = app_runtime_at(view.app_handle(), view.label(), current) else {
        return;
    };
    let Some(document) = DownloadDocument::capture(view) else {
        return;
    };
    let owner = Owner { document, runtime };
    let now = Instant::now();
    let receipt = user
        .then(|| SAVED.with_borrow_mut(|saved| saved.take(id, now, |saved| saved.same(&owner))))
        .flatten();
    let success = receipt.is_some_and(|receipt| {
        receipt.owner.current(view.app_handle()) && receipt.file.dispatch(action, platform_action)
    });
    // Only an in-page pending action with this id will display a failure.
    // Opening is single-use, so a replay cannot produce another native launch.
    if owner.current(view.app_handle()) {
        let origin = serde_json::json!(current.origin().ascii_serialization());
        let detail = serde_json::json!({"id": id, "ok": success});
        let _ = view.eval(format!(
            "if (window.self === window.top && location.origin === {origin}) \
             window.dispatchEvent(new CustomEvent('avibe:attachment-action-result', {{detail:{detail}}}));"
        ));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_file(root: &Path, name: &str) -> SavedFile {
        let path = root.join(name);
        fs::write(&path, b"fixture").unwrap();
        SavedFile::capture(path, None).unwrap()
    }

    #[test]
    fn navigation_payload_is_a_finite_action_and_an_opaque_receipt_only() {
        let id = "1234567890abcdef1234567890abcdef";
        let prefix = "avibe-app://attachment-action";
        let open = format!("{prefix}/open/{id}");
        let reveal = format!("{prefix}/reveal/{id}");
        assert_eq!(parse(&Url::parse(&open).unwrap()), Some((Action::Open, id)));
        assert_eq!(parse(&Url::parse(&reveal).unwrap()), Some((Action::Reveal, id)));
        for input in [
            format!("{open}?path=%2Ftmp%2Ftest.txt"),
            format!("{reveal}?args=x"),
            format!("{open}#x"),
            format!("{open}/extra"),
            format!("{prefix}/execute/{id}"),
            format!("{prefix}/open/not-a-receipt"),
            format!("avibe-app://owner@attachment-action/open/{id}"),
        ] {
            assert!(parse(&Url::parse(&input).unwrap()).is_none(), "{input}");
        }
    }

    #[test]
    fn receipts_only_dispatch_once_for_the_same_view_document_runtime_before_expiry() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap();
        #[cfg(windows)]
        let root = PathBuf::from(root.to_str().unwrap().strip_prefix(r"\\?\").unwrap());
        let now = Instant::now();
        let mut records = Receipts(VecDeque::new());
        let owner = (1, 2, 3);
        let file = make_file(&root, "resume.PDF");
        let expected = file.path.clone();
        let id = records.insert(owner, file, now);
        for other in [(7, 2, 3), (1, 7, 3), (1, 2, 7)] {
            assert!(records.take(&id, now, |value| *value == other).is_none());
        }
        assert!(records.take("unknown", now, |_| true).is_none());
        let record = records.take(&id, now, |value| *value == owner).unwrap();
        assert!(record.file.dispatch(Action::Open, |action, file| {
            assert_eq!(action, Action::Open);
            assert_eq!(file.path, expected);
            true
        }));
        assert!(records.take(&id, now, |_| true).is_none());
        let id = records.insert(owner, make_file(&root, "test.txt"), now);
        assert!(records.take(&id, now + TTL, |_| true).is_none());
        assert!(records.0.is_empty());
    }

    #[test]
    fn only_ordinary_suffixes_open_and_replaced_files_never_dispatch() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap();
        #[cfg(windows)]
        let root = PathBuf::from(root.to_str().unwrap().strip_prefix(r"\\?\").unwrap());
        for name in ["notes.txt", "photo.JPG", "slides.pptx", "archive.tar.gz", "report.PDF"] {
            assert!(open_extension(Path::new(name)));
        }
        for ext in [
            "app", "PKG", "command", "sh", "exe", "bat", "cmd", "com", "msi", "ps1", "lnk", "url", "scpt", "workflow",
            "jar", "vbs", "js", "wsf", "scr", "hta", "cpl", "bin", "unknown",
        ] {
            let file = make_file(&root, &format!("fixture.{ext}"));
            assert!(!file.dispatch(Action::Open, |_, _| panic!("privileged launch for {ext}")));
            assert!(file.dispatch(Action::Reveal, |action, observed| {
                assert_eq!(action, Action::Reveal);
                assert_eq!(observed.path, root.join(format!("fixture.{ext}")));
                true
            }));
        }
        assert!(!open_extension(Path::new("fixture.exe.pdf")));
        let file = make_file(&root, "replace.txt");
        fs::rename(&file.path, root.join("old.txt")).unwrap();
        fs::write(&file.path, b"fixture").unwrap();
        assert!(!file.dispatch(Action::Reveal, |_, _| panic!("replacement must not reach the OS")));
        #[cfg(target_os = "macos")]
        {
            fs::remove_file(&file.path).unwrap();
            std::os::unix::fs::symlink(root.join("old.txt"), &file.path).unwrap();
            assert!(!file.dispatch(Action::Open, |_, _| panic!("link must not reach the OS")));
            assert!(SavedFile::capture(file.path.clone(), None).is_none());
        }
    }

    #[test]
    fn completion_label_uses_known_directory_identity_and_never_guesses_from_the_basename() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap();
        #[cfg(windows)]
        let root = PathBuf::from(root.to_str().unwrap().strip_prefix(r"\\?\").unwrap());
        let known = root.join("Redirected Downloads");
        let custom = root.join("评审材料");
        let misleading = root.join("Downloads");
        for dir in [&known, &custom, &misleading] {
            fs::create_dir(dir).unwrap();
            fs::write(dir.join("never in the UI.pdf"), b"fixture").unwrap();
        }
        assert_eq!(
            directory_label(&known.join("never in the UI.pdf"), Some(&known)),
            (true, None)
        );
        assert_eq!(
            directory_label(&custom.join("never in the UI.pdf"), Some(&known)),
            (false, Some("评审材料"))
        );
        assert_eq!(
            directory_label(&misleading.join("never in the UI.pdf"), None),
            (false, Some("Downloads"))
        );
        assert_eq!(
            directory_label(Path::new("never in the UI.pdf"), Some(&known)),
            (false, None)
        );
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn appkit_receives_a_valid_file_reference_without_launching_an_app() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap();
        let file = make_file(&root, "Review notes.txt");
        for requested in [Action::Open, Action::Reveal] {
            assert!(file.dispatch(requested, |selected, retained| {
                assert_eq!(selected, requested);
                let url = macos_file_reference(retained).expect("AppKit file reference");
                assert!(url.isFileReferenceURL());
                assert_eq!(
                    url.filePathURL().unwrap().path().unwrap().to_string(),
                    file.path.to_str().unwrap()
                );
                true
            }));
        }
    }
}

#[cfg(target_os = "macos")]
fn macos_file_reference(file: &SavedFile) -> Option<objc2::rc::Retained<objc2_foundation::NSURL>> {
    use objc2_foundation::NSURL;
    let reference = NSURL::from_path(&file.path, false, None)?.fileReferenceURL()?;
    // Finder/Launch Services receive a file identity URL, not a lookup of an
    // unchecked replacement at the original pathname.
    let resolved = reference.filePathURL()?.path()?;
    if Path::new(&resolved.to_string()) != file.path || file.recheck(&file.path, false).is_none() {
        return None;
    }
    Some(reference)
}

#[cfg(target_os = "macos")]
fn platform_action(action: Action, file: &SavedFile) -> bool {
    use objc2_app_kit::NSWorkspace;
    use objc2_foundation::NSArray;
    let Some(reference) = macos_file_reference(file) else {
        return false;
    };
    let workspace = NSWorkspace::sharedWorkspace();
    match action {
        Action::Open => workspace.openURL(&reference),
        Action::Reveal => {
            workspace.activateFileViewerSelectingURLs(&NSArray::from_slice(&[&*reference]));
            true // AppKit does not report whether Finder selected it.
        }
    }
}

#[cfg(windows)]
fn platform_action(action: Action, file: &SavedFile) -> bool {
    use std::os::windows::ffi::OsStrExt;
    use windows::{
        core::{w, PCWSTR},
        Win32::UI::{
            Shell::{ILCreateFromPathW, ILFree, SHOpenFolderAndSelectItems, ShellExecuteW},
            WindowsAndMessaging::SW_SHOWNORMAL,
        },
    };
    let path: Vec<u16> = file.path.as_os_str().encode_wide().chain([0]).collect();
    let path = PCWSTR(path.as_ptr());
    unsafe {
        match action {
            Action::Open => {
                ShellExecuteW(None, w!("open"), path, PCWSTR::null(), PCWSTR::null(), SW_SHOWNORMAL).0 as isize > 32
            }
            Action::Reveal => {
                let item = ILCreateFromPathW(path);
                if item.is_null() {
                    return false;
                }
                let selected = SHOpenFolderAndSelectItems(item, None, 0).is_ok();
                ILFree(Some(item));
                selected
            }
        }
    }
}
