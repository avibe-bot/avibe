//! Gives a window that was built without focus its page as first responder,
//! once, when the window is created.
//!
//! Keys go to a window's first responder. Every window's web view is a child
//! of tao's content view here (Tauri builds them so with its `unstable`
//! feature), and nothing makes a child web view the first responder: wry does
//! not on that path, and Tauri does not on macOS. A window that comes forward
//! with nobody chosen gets tao's content view, so typing does nothing until a
//! click in the page. The shell gives the Workbench views of its main window
//! the keyboard itself as it shows them; this is the same for a window with a
//! page of its own.
//!
//! The shell builds its app windows and the Mini window without focus, and
//! calls [`give_to_page`] once for each, right after the window is built: an
//! app window is still hidden then, the Mini window is on screen and not key.
//! Nothing is activated, ordered or made key here.
//!
//! A view that was put into the window and already holds its keyboard keeps
//! it. That is the App Lock cover of a window built while the app is locked
//! (the lock puts its cover into a window's content as soon as the window has
//! one, and takes the keyboard on purpose), and anything else that was given
//! it deliberately. The window itself and tao's content view are nobody in
//! particular: they are what a window has before anyone is chosen. This is
//! the cautious form of "only a page or the lock's cover holds the keyboard":
//! any other view of the window that holds it is left alone too, as today.
//!
//! One thing can undo it: setting a window's style mask. A page that was
//! first responder before the Show window's native title bar was installed
//! (which sets the style mask) heard no typed key afterwards, although the
//! window still named it and its document had focus (hosted probe); tao's
//! own code says key handling breaks after `setStyleMask:` and makes its
//! content view the first responder again whenever it sets one (resizable,
//! minimizable, closable, decorations, simple fullscreen). The Show title bar
//! is the one place where the shell sets a style mask, and this is called
//! after it. Anything else that starts to set one on a window must give the
//! page the keyboard again afterwards.
//!
//! The cover remembers who held the keyboard before it, and gives it back at
//! unlock. For a window covered before its page was given the keyboard, that
//! is the window itself or tao's content view, and giving it back would leave
//! typing dead in the same way. [`restored`] is the lock's answer to "back to
//! whom".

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
    let chosen = window
        .firstResponder()
        .is_some_and(|holder| chosen_holder(window, &holder));
    if !chosen {
        window.makeFirstResponder(Some(page));
    }
}

/// Whether `holder` is somebody in particular: a view of this window other
/// than its content view. A page, the App Lock cover and a title-bar control
/// are; the window itself, tao's content view, and a view that has left the
/// window are not.
fn chosen_holder(window: &NSWindow, holder: &NSResponder) -> bool {
    let Some(view) = holder.downcast_ref::<NSView>() else {
        return false;
    };
    let in_this_window = view.window().is_some_and(|theirs| std::ptr::eq(&*theirs, window));
    let content_itself = window
        .contentView()
        .is_some_and(|content| std::ptr::eq(&*content, view));
    in_this_window && !content_itself
}

/// Whom a window's keyboard goes back to when a view that held it for a while
/// (the App Lock cover) is taken out.
///
/// - Whoever held it before, if that is somebody in particular (see
///   [`chosen_holder`]): as it always was.
/// - Otherwise the window's page, if exactly one is on show.
/// - Otherwise whoever held it before, as it always was; `None` if that is
///   gone, which leaves the window as AppKit has it.
///
/// This decides the receiver only. It is asked once the cover is out of the
/// window and what it hid is on show again.
pub fn restored(window: &NSWindow, before: Option<Retained<NSResponder>>) -> Option<Retained<NSResponder>> {
    if before.as_ref().is_some_and(|before| chosen_holder(window, before)) {
        return before;
    }
    let mut pages = Vec::new();
    if let Some(content) = window.contentView() {
        pages_on_show(&content, &mut pages);
    }
    match <[_; 1]>::try_from(pages) {
        Ok([page]) => Some(Retained::into_super(page)),
        Err(_) => before,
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
