//! Undo and Redo of the Edit menu, given to the page before the system.
//!
//! wry keeps every Command chord away from a child web view's page: its
//! `performKeyEquivalent:` answers NO so that menu shortcuts still work
//! (tauri-apps/tauri#9426). Every Workbench view the shell puts into the
//! main window after the first is such a child: another computer's
//! instance, and this Mac's after a switch back. A chord the menu has no
//! item for still reaches the page as an ordinary key press, so ⌘K and the
//! like work. ⌘Z and ⇧⌘Z match Undo and Redo, and the system's items send
//! `undo:` and `redo:` to WebKit's own undo stack. The page's editors keep
//! their history themselves (the composer's Lexical does), and WebKit's
//! stack holds only the few edits the page let the browser make, such as an
//! input method's committed text. So ⌘Z did nothing, or undid something the
//! editor never recorded, depending on what that stack happened to hold.
//!
//! The Edit menu therefore carries this app's own Undo and Redo, with the
//! same titles and shortcuts. Chosen from the menu or by their chord, each
//! first hands a focused Workbench child the key press it stands for, as a
//! browser would. A page that handles it (calls `preventDefault`) has
//! undone; for any other the system's `undo:` or `redo:` is sent along the
//! responder chain exactly as the system's item sent it, so a plain text
//! field keeps WebKit's own undo.
//!
//! Only the children the shell built for the Workbench ([`adopt`]) are
//! handed the press. Every other holder gets the system's action at once, as
//! before: a top-level page has already seen the real press, and a second
//! one would act twice; the Vault sandbox's card and the account page are
//! never given a key press by the shell.

use block2::RcBlock;
use objc2::rc::{Retained, Weak};
use objc2::runtime::{AnyObject, Sel};
use objc2::{sel, MainThreadMarker, Message};
use objc2_app_kit::NSApplication;
use objc2_foundation::{NSError, NSNumber, NSString};
use objc2_web_kit::WKWebView;
use std::cell::RefCell;
use tauri::menu::{Menu, MenuItem, MenuItemKind, PredefinedMenuItem};
use tauri::{AppHandle, Runtime, Webview};

thread_local! {
    /// The Workbench views the shell put into the main window as children.
    static CHILDREN: RefCell<Vec<Weak<WKWebView>>> = const { RefCell::new(Vec::new()) };
}

pub const UNDO_MENU_ID: &str = "desktop-edit-undo";
pub const REDO_MENU_ID: &str = "desktop-edit-redo";

/// `Some(redo)` for this module's two items.
pub fn command(id: &str) -> Option<bool> {
    match id {
        UNDO_MENU_ID => Some(false),
        REDO_MENU_ID => Some(true),
        _ => None,
    }
}

/// Puts this app's Undo and Redo where `Menu::default` put the system's,
/// under the same titles.
pub fn replace_items<R: Runtime>(app: &AppHandle<R>, menu: &Menu<R>) -> tauri::Result<()> {
    let undo_title = PredefinedMenuItem::undo(app, None)?.text()?;
    let redo_title = PredefinedMenuItem::redo(app, None)?.text()?;
    for item in menu.items()? {
        let MenuItemKind::Submenu(submenu) = item else { continue };
        for (position, item) in submenu.items()?.into_iter().enumerate() {
            let MenuItemKind::Predefined(predefined) = &item else {
                continue;
            };
            let title = predefined.text()?;
            let (id, accelerator) = if title == undo_title {
                (UNDO_MENU_ID, "CmdOrCtrl+Z")
            } else if title == redo_title {
                (REDO_MENU_ID, "CmdOrCtrl+Shift+Z")
            } else {
                continue;
            };
            submenu.remove(predefined)?;
            let own = MenuItem::with_id(app, id, &title, true, Some(accelerator))?;
            submenu.insert(&own, position)?;
        }
    }
    Ok(())
}

/// Records `view`, a Workbench view just added to the main window as a
/// child, as one whose page is handed Undo and Redo first.
pub fn adopt(view: &Webview) {
    let _ = view.with_webview(|platform| {
        // SAFETY: Tauri hands out the live WKWebView, on the main thread, for
        // the duration of this closure.
        let Some(page) = (unsafe { Retained::retain(platform.inner().cast::<WKWebView>()) }) else {
            return;
        };
        CHILDREN.with_borrow_mut(|children| {
            children.retain(|child| child.load().is_some());
            children.push(Weak::from_retained(&page));
        });
    });
}

/// Whether `view` is one of `children` and still alive: a view that has gone
/// matches nothing, even one later made at its address.
fn listed<T: Message>(children: &[Weak<T>], view: &T) -> bool {
    children
        .iter()
        .any(|entry| entry.load().is_some_and(|entry| std::ptr::eq(&*entry, view)))
}

/// Runs Undo (`redo == false`) or Redo for the key window. `page_first`:
/// whether a focused Workbench child is handed the key press before the
/// system's action; without it this is exactly the system's item.
pub fn perform<R: Runtime>(app: &AppHandle<R>, redo: bool, page_first: bool) {
    if let Some(mtm) = MainThreadMarker::new() {
        perform_on_main(mtm, redo, page_first);
    } else {
        let _ = app.run_on_main_thread(move || {
            if let Some(mtm) = MainThreadMarker::new() {
                perform_on_main(mtm, redo, page_first);
            }
        });
    }
}

fn perform_on_main(mtm: MainThreadMarker, redo: bool, page_first: bool) {
    let action = if redo { sel!(redo:) } else { sel!(undo:) };
    let application = NSApplication::sharedApplication(mtm);
    let page = page_first
        .then(|| application.keyWindow())
        .flatten()
        .and_then(|window| window.firstResponder())
        .and_then(|responder| responder.downcast::<WKWebView>().ok())
        .filter(|page| CHILDREN.with_borrow(|children| listed(children, &**page)));
    let Some(page) = page else {
        send_system_action(mtm, action);
        return;
    };
    let page_target = page.clone();
    let block = RcBlock::new(move |result: *mut AnyObject, error: *mut NSError| {
        let handled = error.is_null()
            && !result.is_null()
            // SAFETY: WebKit passes a live object for the duration of the call.
            && unsafe { &*result }
                .downcast_ref::<NSNumber>()
                .is_some_and(|value| value.as_bool());
        if !handled {
            if let Some(mtm) = MainThreadMarker::new() {
                let still_focused = NSApplication::sharedApplication(mtm)
                    .keyWindow()
                    .and_then(|window| window.firstResponder())
                    .and_then(|responder| responder.downcast::<WKWebView>().ok())
                    .is_some_and(|current| std::ptr::eq(&*current, &*page_target));
                if still_focused {
                    send_system_action(mtm, action);
                }
            }
        }
    });
    // SAFETY: Main thread; the script is a fixed string and the web view is
    // the key window's live first responder.
    unsafe {
        page.evaluateJavaScript_completionHandler(&NSString::from_str(page_script(redo)), Some(&block));
    }
}

/// What the system's Undo or Redo item does: the action, along the key
/// window's responder chain.
fn send_system_action(mtm: MainThreadMarker, action: Sel) {
    // SAFETY: A nil target sends the standard edit action along the
    // responder chain, with no sender, as AppKit's own menu item does.
    unsafe {
        NSApplication::sharedApplication(mtm).sendAction_to_from(action, None, None);
    }
}

/// Dispatches ⌘Z (or ⇧⌘Z) at the focused element, inside a same-origin
/// frame when focus is there, and answers whether the page handled it.
fn page_script(redo: bool) -> &'static str {
    if redo {
        concat!("(", include_str!("macos_edit_history.js"), ")(true)")
    } else {
        concat!("(", include_str!("macos_edit_history.js"), ")(false)")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use objc2::runtime::NSObject;

    /// Only a recorded view that is still alive is handed the press: never
    /// another view, and never one recorded once and gone since.
    #[test]
    fn only_a_live_recorded_child_is_handed_the_press() {
        let child = NSObject::new();
        let other = NSObject::new();
        let gone = NSObject::new();
        let children = vec![Weak::from_retained(&child), Weak::from_retained(&gone)];
        assert!(listed(&children, &*child));
        assert!(!listed(&children, &*other));
        drop(gone);
        let successor = NSObject::new();
        assert!(!listed(&children, &*successor));
        assert!(!listed(&[], &*child));
    }

    #[test]
    fn command_maps_undo_and_redo_ids_only() {
        assert_eq!(command(UNDO_MENU_ID), Some(false));
        assert_eq!(command(REDO_MENU_ID), Some(true));
        assert_eq!(command("quit"), None);
        assert_eq!(command(""), None);
    }

    #[test]
    fn page_script_carries_monaco_and_lexical_key_fields() {
        let undo = page_script(false);
        let redo = page_script(true);
        assert!(undo.ends_with(")(false)"));
        assert!(redo.ends_with(")(true)"));
        for script in [undo, redo] {
            assert!(script.contains("code: 'KeyZ'"));
            assert!(script.contains("keyCode: 90"));
            assert!(script.contains("which: 90"));
            assert!(script.contains("metaKey: true"));
        }
    }
}
