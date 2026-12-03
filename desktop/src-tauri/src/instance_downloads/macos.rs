//! Downloads use the initiating WKWebView's cookie store. WebKit writes into
//! a private directory; only a completed, quarantined file enters Downloads.
use std::{
    cell::RefCell,
    io,
    ptr::NonNull,
    time::{SystemTime, UNIX_EPOCH},
};

use block2::{DynBlock, RcBlock};
use objc2::{
    define_class, msg_send,
    rc::{Retained, Weak},
    runtime::{NSObject, ProtocolObject},
    DefinedClass, MainThreadOnly,
};
use objc2_foundation::{
    NSData, NSError, NSHTTPURLResponse, NSObjectProtocol, NSString, NSURLRequest, NSURLResponse, NSURL,
};
use objc2_web_kit::{
    WKDownload, WKDownloadDelegate, WKDownloadRedirectPolicy, WKNavigationAction, WKNavigationActionPolicy, WKWebView,
};
use tauri::{AppHandle, Manager, Webview};
use tempfile::TempDir;
use url::Url;

use crate::instance_client::{app_runtime_at, AppRuntime};

thread_local! {
    static VIEWS: RefCell<Vec<(Weak<WKWebView>, AppHandle, String)>> = const { RefCell::new(Vec::new()) };
    // WKDownload.delegate is weak. Keep it alive through its terminal callback.
    static DOWNLOADS: RefCell<Vec<(Retained<WKDownload>, Retained<Delegate>)>> = const { RefCell::new(Vec::new()) };
}

pub(crate) fn register(native: &Retained<WKWebView>, view: &Webview) {
    VIEWS.with_borrow_mut(|views| {
        views.retain(|(weak, _, _)| weak.load().is_some_and(|other| !std::ptr::eq(&*other, &**native)));
        views.push((
            Weak::from_retained(native),
            view.app_handle().clone(),
            view.label().into(),
        ));
    });
}

pub(crate) fn invalidate(app: &AppHandle) {
    let _ = app.run_on_main_thread(|| {
        let stale: Vec<_> = DOWNLOADS.with_borrow(|entries| {
            entries
                .iter()
                .filter(|(_, delegate)| delegate.ivars().owner.current().is_none())
                .cloned()
                .collect()
        });
        for (download, delegate) in stale {
            unsafe { download.cancel(None) };
            delegate.finish(&download, false);
        }
    });
}

fn native_url(url: Option<Retained<NSURL>>) -> Option<Url> {
    Url::parse(&url?.absoluteString()?.to_string()).ok()
}

fn attachment(origin: &Url, target: &Url) -> bool {
    target.origin() == origin.origin()
        && target.username().is_empty()
        && target.password().is_none()
        && target
            .path()
            .strip_prefix("/api/media/")
            .is_some_and(|id| !id.is_empty() && id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-'))
        && target.query_pairs().any(|(k, v)| k == "download" && v == "1")
}

#[derive(Clone)]
struct Owner {
    app: AppHandle,
    runtime: AppRuntime,
    native: Weak<WKWebView>,
}
impl Owner {
    fn current(&self) -> Option<Retained<WKWebView>> {
        let view = self.native.load()?;
        let url = native_url(unsafe { view.URL() })?;
        (self.runtime.receipt_current(&self.app)
            && self.runtime.origin.origin() == url.origin()
            && crate::device_description::workbench_route(url.path()))
        .then_some(view)
    }
    fn report(&self, name: Option<&str>) {
        if let Some(view) = self.current() {
            let name = serde_json::to_string(&name).expect("serializable name");
            let script = format!("window.dispatchEvent(new CustomEvent('avibe:attachment-saved', {{detail:{name}}}))");
            unsafe { view.evaluateJavaScript_completionHandler(&NSString::from_str(&script), None) };
        }
    }
}

fn preview_child(child: bool, target: &Url) -> bool {
    child && target.as_str() == "about:srcdoc"
}

pub(crate) fn action(
    view: &WKWebView,
    action: &WKNavigationAction,
    target: &Url,
    download: bool,
) -> Option<WKNavigationActionPolicy> {
    let (weak, app, label) = VIEWS.with_borrow(|views| {
        views
            .iter()
            .find(|(w, _, _)| w.load().is_some_and(|v| std::ptr::eq(&*v, view)))
            .cloned()
    })?;
    let current = native_url(unsafe { view.URL() })?;
    if !crate::device_description::workbench_route(current.path()) {
        return None;
    }
    let runtime = app_runtime_at(&app, &label, &current)?;
    if !download {
        let child = unsafe { action.targetFrame().is_some_and(|frame| !frame.isMainFrame()) };
        return preview_child(child, target).then_some(WKNavigationActionPolicy::Allow);
    }
    let frame = unsafe { action.sourceFrame()? };
    if !unsafe { frame.isMainFrame() }
        || !attachment(&current, target)
        || native_url(unsafe { frame.request().URL() }).is_none_or(|url| url.origin() != current.origin())
    {
        return None;
    }
    let owner = Owner {
        app,
        runtime,
        native: weak,
    };
    let request = unsafe { action.request() };
    let url = target.clone();
    let callback = RcBlock::new(move |download: NonNull<WKDownload>| unsafe {
        let download = Retained::retain(download.as_ptr()).expect("WebKit download");
        let delegate = Delegate::alloc(download.mtm()).set_ivars(Fields {
            owner: owner.clone(),
            target: url.clone(),
            pending: RefCell::new(None),
        });
        let delegate: Retained<Delegate> = msg_send![super(delegate), init];
        download.setDelegate(Some(ProtocolObject::from_ref(&*delegate)));
        DOWNLOADS.with_borrow_mut(|d| d.push((download, delegate)));
    });
    unsafe { view.startDownloadUsingRequest_completionHandler(&request, &callback) };
    Some(WKNavigationActionPolicy::Cancel)
}

struct Fields {
    owner: Owner,
    target: Url,
    pending: RefCell<Option<(TempDir, String)>>,
}
define_class!(
    #[unsafe(super(NSObject))]
    #[thread_kind = MainThreadOnly]
    #[ivars = Fields]
    struct Delegate;
    unsafe impl NSObjectProtocol for Delegate {}
    unsafe impl WKDownloadDelegate for Delegate {
        #[unsafe(method(download:decideDestinationUsingResponse:suggestedFilename:completionHandler:))]
        unsafe fn destination(
            &self,
            download: &WKDownload,
            response: &NSURLResponse,
            suggested: &NSString,
            done: &DynBlock<dyn Fn(*mut NSURL)>,
        ) {
            let state = self.ivars();
            let destination = (|| {
                state.owner.current()?;
                let response = response.downcast_ref::<NSHTTPURLResponse>()?;
                if response.statusCode() != 200 || native_url(response.URL())? != state.target {
                    return None;
                }
                let downloads = state.owner.app.path().download_dir().ok()?;
                let temp = tempfile::Builder::new()
                    .prefix(".avibe-download-")
                    .tempdir_in(downloads)
                    .ok()?;
                let url = NSURL::from_path(&temp.path().join("attachment"), false, None)?;
                state.pending.replace(Some((temp, safe_name(&suggested.to_string()))));
                Some(url)
            })();
            done.call((destination
                .as_ref()
                .map_or(std::ptr::null_mut(), |v| Retained::as_ptr(v).cast_mut()),));
            if destination.is_none() {
                self.finish(download, false);
            }
        }
        #[unsafe(method(download:willPerformHTTPRedirection:newRequest:decisionHandler:))]
        unsafe fn redirect(
            &self,
            download: &WKDownload,
            _: &NSHTTPURLResponse,
            _: &NSURLRequest,
            done: &DynBlock<dyn Fn(WKDownloadRedirectPolicy)>,
        ) {
            done.call((WKDownloadRedirectPolicy::Cancel,));
            self.finish(download, false);
        }
        #[unsafe(method(downloadDidFinish:))]
        unsafe fn completed(&self, download: &WKDownload) {
            self.finish(download, true);
        }
        #[unsafe(method(download:didFailWithError:resumeData:))]
        unsafe fn failed(&self, download: &WKDownload, _: &NSError, _: Option<&NSData>) {
            self.finish(download, false);
        }
    }
);
impl Delegate {
    fn finish(&self, download: &WKDownload, success: bool) {
        let active = DOWNLOADS.with_borrow_mut(|entries| {
            let i = entries.iter().position(|(d, _)| std::ptr::eq(&**d, download))?;
            Some(entries.swap_remove(i))
        });
        if active.is_none() {
            return;
        }
        let state = self.ivars();
        let name = state.pending.take().and_then(|(temp, name)| {
            if success && state.owner.current().is_some() {
                publish(&temp, &name).ok()
            } else {
                None
            }
        });
        state.owner.report(name.as_deref());
    }
}

fn safe_name(name: &str) -> String {
    let cleaned: String = name
        .chars()
        .map(|c| {
            if c.is_control() || matches!(c, '/' | '\\' | ':') {
                '_'
            } else {
                c
            }
        })
        .collect();
    let cleaned = cleaned.trim_matches(|c: char| c == '.' || c.is_whitespace());
    if cleaned.is_empty() {
        return "attachment".into();
    }
    let (stem, ext) = parts(cleaned);
    let limit = 232 - ext.len(); // reserve room for the collision suffix and filesystem byte limit
    let end = stem.floor_char_boundary(stem.len().min(limit));
    format!("{}{ext}", &stem[..end])
}
fn parts(name: &str) -> (&str, &str) {
    name.rfind('.')
        .filter(|i| name.len() - i <= 20)
        .map_or((name, ""), |i| name.split_at(i))
}
fn publish(temp: &TempDir, name: &str) -> io::Result<String> {
    let source = temp.path().join("attachment");
    let dir = temp.path().parent().expect("staging in Downloads");
    let time = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    if xattr::get(&source, "com.apple.quarantine")?.is_none() {
        xattr::set(
            &source,
            "com.apple.quarantine",
            format!("0081;{time:x};Avibe;").as_bytes(),
        )?;
    }
    let (stem, ext) = parts(name);
    for n in 0..=u32::MAX {
        let candidate = if n == 0 {
            name.to_owned()
        } else {
            format!("{stem} ({n}){ext}")
        };
        match std::fs::hard_link(&source, dir.join(&candidate)) {
            Ok(()) => return Ok(candidate),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error),
        }
    }
    Err(io::Error::other("no available name"))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn preview_exception_is_only_the_exact_child_document() {
        let srcdoc = Url::parse("about:srcdoc").unwrap();
        assert!(preview_child(true, &srcdoc));
        for (child, raw) in [
            (false, "about:srcdoc"),
            (true, "about:srcdoc#page"),
            (true, "about:config"),
            (true, "data:text/plain,example"),
            (true, "file:///example.txt"),
        ] {
            let url = Url::parse(raw).unwrap();
            assert!(!preview_child(child, &url) && !crate::navigation_is_allowed(&url, None));
        }
    }
    #[test]
    fn saves_only_current_origin_media_downloads() {
        let origin = Url::parse("https://one.example/chat/session").unwrap();
        let path = "/api/media/token-a_b?w=200&h=100&download=1";
        assert!(attachment(&origin, &origin.join(path).unwrap()));
        for other in [
            "https://other.example",
            "http://one.example",
            "https://one.example:1234",
        ] {
            assert!(!attachment(&origin, &Url::parse(other).unwrap().join(path).unwrap()));
        }
        for path in [
            "/api/media/token/meta?download=1",
            "/api/media/token",
            "/show/page?download=1",
        ] {
            assert!(!attachment(&origin, &origin.join(path).unwrap()));
        }
    }
    #[test]
    fn quarantine_and_no_replace_apply_before_a_complete_file_becomes_visible() {
        let dir = tempfile::tempdir().unwrap();
        let name = safe_name("..左/右\\图:\n.txt");
        assert_eq!(name, "左_右_图__.txt");
        let long = safe_name(&format!(".{}.html", "文".repeat(300)));
        assert!(long.len() < 250 && long.ends_with(".html"));
        std::fs::write(dir.path().join(&name), b"first").unwrap();
        let temp = tempfile::tempdir_in(dir.path()).unwrap();
        std::fs::write(temp.path().join("attachment"), b"second").unwrap();
        let saved = publish(&temp, &name).unwrap();
        assert_eq!(saved, "左_右_图__ (1).txt");
        assert_eq!(std::fs::read(dir.path().join(&name)).unwrap(), b"first");
        assert_eq!(std::fs::read(dir.path().join(&saved)).unwrap(), b"second");
        assert!(xattr::get(dir.path().join(saved), "com.apple.quarantine")
            .unwrap()
            .is_some());
        let failed = tempfile::tempdir_in(dir.path()).unwrap();
        let path = failed.path().to_owned();
        assert!(publish(&failed, "missing").is_err());
        drop(failed);
        assert!(!path.exists());
    }
}
