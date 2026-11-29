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
//!
//! The cover remembers who held the keyboard before it, and gives it back at
//! unlock. For a window covered before this step ran, that is the window
//! itself or tao's old view, and giving it back would leave typing dead in
//! the same way. [`restored`] is the lock's answer to "back to whom".

use objc2::rc::Retained;
use objc2::{ClassType, Message};
use objc2_app_kit::{NSResponder, NSView, NSWindow};
use objc2_foundation::NSObjectProtocol;
use objc2_web_kit::WKWebView;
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

/// Whom a window's keyboard goes back to when a view that held it for a while
/// (the App Lock cover) is taken out: whoever held it before, if that is
/// still a view in this window; otherwise the window's page, if exactly one
/// is on show. `None` leaves the window as AppKit has it.
///
/// This decides the receiver only. It is asked once the cover is out of the
/// window and what it hid is on show again.
pub fn restored(window: &NSWindow, before: Option<Retained<NSResponder>>) -> Option<Retained<NSResponder>> {
    if let Some(before) = before {
        let still_here = before
            .downcast_ref::<NSView>()
            .and_then(|view| view.window())
            .is_some_and(|holder| std::ptr::eq(&*holder, window));
        if still_here {
            return Some(before);
        }
    }
    let mut pages = Vec::new();
    if let Some(content) = window.contentView() {
        pages_on_show(&content, &mut pages);
    }
    match <[_; 1]>::try_from(pages) {
        Ok([page]) => Some(Retained::into_super(page)),
        Err(_) => None,
    }
}

/// The web views under `view` that are not hidden, nor inside a hidden view.
fn pages_on_show(view: &NSView, pages: &mut Vec<Retained<NSView>>) {
    if view.isHidden() {
        return;
    }
    if view.isKindOfClass(WKWebView::class()) {
        pages.push(view.retain());
        return;
    }
    for child in view.subviews().iter() {
        pages_on_show(&child, pages);
    }
}
