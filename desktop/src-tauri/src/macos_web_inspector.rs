//! Safari inspection for macOS acceptance apps.

use objc2::sel;
use objc2_foundation::NSObjectProtocol;
use objc2_web_kit::WKWebView;
use tauri::Webview;

pub(crate) fn enable_workbench(view: &Webview) {
    let _ = view.with_webview(|platform| {
        // SAFETY: Tauri passes the live WKWebView on the main thread for
        // the duration of this closure.
        let webview = unsafe { &*platform.inner().cast::<WKWebView>() };
        enable(webview);
    });
}

pub(crate) fn enable(webview: &WKWebView) {
    if webview.respondsToSelector(sel!(setInspectable:)) {
        // SAFETY: The selector checks availability on this version of WebKit.
        unsafe { webview.setInspectable(true) };
    }
}
