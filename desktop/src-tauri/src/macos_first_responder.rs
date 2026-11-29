//! Gives a window that was built without focus its web view as first
//! responder, once, when the window is created.
//!
//! Keys go to a window's first responder. Up to wry 0.57.0 every new web view
//! was made its window's first responder as it was built, whatever it was
//! built with. From 0.57.1 one built without focus is not (and no longer
//! activates the app, which is what the shell builds it that way for). Such a
//! window, brought forward later, is the key window with tao's old content
//! view as first responder: a view that is no longer in the window, so typing
//! does nothing until a click in the page.
//!
//! The shell builds its app windows and the Mini window without focus, and
//! calls this once for each, right after the window is built: an app window is
//! still hidden then, the Mini window is on screen and not key. Nothing is
//! activated, ordered or made key here.
//!
//! A view that is in the window and already holds its keyboard keeps it. That
//! is the App Lock cover of a window built while the app is locked (the cover
//! is put into a window as its content is set, and takes the keyboard on
//! purpose), and anything else that was given it deliberately.

use objc2::rc::Retained;
use objc2_app_kit::{NSView, NSWindow};
use tauri::WebviewWindow;

/// Call once, right after `window` was built without focus.
pub fn give_to_page(window: &WebviewWindow) {
    // Runs on the main thread: at once when called there, otherwise in the
    // order of the calls that later show the window.
    let _ = window.with_webview(|platform| {
        // SAFETY: Tauri hands out the live WKWebView and its NSWindow on the
        // main thread; both are retained for this closure only.
        let page = unsafe { Retained::retain(platform.inner().cast::<NSView>()) };
        let window = unsafe { Retained::retain(platform.ns_window().cast::<NSWindow>()) };
        if let (Some(page), Some(window)) = (page, window) {
            give(&window, &page);
        }
    });
}

fn give(window: &NSWindow, page: &NSView) {
    if !held_by_a_view_in(window) {
        window.makeFirstResponder(Some(page));
    }
}

/// Whether the window's first responder is a view that is in the window now.
/// The window itself, nothing, and a view that was taken out of it are not.
fn held_by_a_view_in(window: &NSWindow) -> bool {
    let Some(content) = window.contentView() else {
        return false;
    };
    window
        .firstResponder()
        .and_then(|responder| responder.downcast::<NSView>().ok())
        .is_some_and(|view| view.isDescendantOf(&content))
}
