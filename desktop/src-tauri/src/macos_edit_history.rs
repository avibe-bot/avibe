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
//! first hands the focused page the key press it stands for, as a browser
//! would. A page that handles it (calls `preventDefault`) has undone; for
//! any other the system's `undo:` or `redo:` is sent along the responder
//! chain exactly as the system's item sent it, so a plain text field keeps
//! WebKit's own undo. A window whose keyboard is not held by a web view
//! gets the system's action at once.

use block2::RcBlock;
use objc2::runtime::{AnyObject, Sel};
use objc2::{sel, MainThreadMarker};
use objc2_app_kit::NSApplication;
use objc2_foundation::{NSError, NSNumber, NSString};
use objc2_web_kit::WKWebView;
use tauri::menu::{Menu, MenuItem, MenuItemKind, PredefinedMenuItem};
use tauri::{AppHandle, Runtime};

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

/// Runs Undo (`redo == false`) or Redo for the key window. `page_first`:
/// whether a focused page is handed the key press before the system's
/// action; without it this is exactly the system's item.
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
        .and_then(|responder| responder.downcast::<WKWebView>().ok());
    let Some(page) = page else {
        send_system_action(mtm, action);
        return;
    };
    let block = RcBlock::new(move |result: *mut AnyObject, error: *mut NSError| {
        let handled = error.is_null()
            && !result.is_null()
            // SAFETY: WebKit passes a live object for the duration of the call.
            && unsafe { &*result }
                .downcast_ref::<NSNumber>()
                .is_some_and(|value| value.as_bool());
        if !handled {
            if let Some(mtm) = MainThreadMarker::new() {
                send_system_action(mtm, action);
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
