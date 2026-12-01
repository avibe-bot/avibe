//! Tells the page whether macOS has already granted this app the microphone.
//!
//! A page that Desktop shows in a disposable WebView (another computer's
//! instance) starts with an empty site store each time, so it cannot remember
//! that the microphone was opened before, and its first hold-to-talk after a
//! reopen would open the microphone late. The page cannot ask macOS itself:
//! its own website permission is not a TCC answer. This module reads TCC's
//! answer for the app (`AVCaptureDevice.authorizationStatus(for: .audio)`) when
//! a window is built and hands it to the page as one read-only value,
//! `window.__AVIBE_DESKTOP_MIC__`, exactly one of `authorized`, `denied`,
//! `restricted` or `notDetermined`.
//!
//! Only a status this module recognizes becomes a marker; anything else, a
//! read that is not possible, and every platform other than macOS define
//! nothing, and the page then behaves as it did before the marker existed. The
//! value is a snapshot from when the window was built: a page whose microphone
//! is refused afterwards treats it as stale (the page's rule, not this one).

/// `AVAuthorizationStatus` raw values, as `AVFoundation` documents them.
fn status_name(raw: isize) -> Option<&'static str> {
    match raw {
        0 => Some("notDetermined"),
        1 => Some("restricted"),
        2 => Some("denied"),
        3 => Some("authorized"),
        _ => None,
    }
}

/// The document-start script for a status, or an empty script for none.
///
/// The value is only ever one of the four literals of [`status_name`], never
/// text from outside, so nothing in it can break out of the quotes.
fn script_for(raw: Option<isize>) -> String {
    match raw.and_then(status_name) {
        Some(name) => format!(
            "if (window.self === window.top) Object.defineProperty(window, '__AVIBE_DESKTOP_MIC__', {{ value: '{name}' }});"
        ),
        None => String::new(),
    }
}

#[cfg(target_os = "macos")]
fn read_status() -> Option<isize> {
    use objc2::runtime::AnyClass;
    use objc2::{msg_send, sel};
    use objc2_foundation::NSString;

    // AVFoundation's own framework is linked here: nothing else in the app
    // may have loaded it by the time the first window is built.
    #[link(name = "AVFoundation", kind = "framework")]
    unsafe extern "C" {}

    let device = AnyClass::get(c"AVCaptureDevice")?;
    let selector = sel!(authorizationStatusForMediaType:);
    device.class_method(selector)?;
    // `AVMediaTypeAudio`.
    let media_type = NSString::from_str("soun");
    // SAFETY: the class answers the selector (checked above), which takes one
    // object and returns an `NSInteger`; the argument outlives the call.
    let raw: isize = unsafe { msg_send![device, authorizationStatusForMediaType: &*media_type] };
    Some(raw)
}

#[cfg(not(target_os = "macos"))]
fn read_status() -> Option<isize> {
    None
}

/// The script to inject into a main window as it is built.
pub fn marker_script() -> String {
    script_for(read_status())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn maps_each_documented_status() {
        assert_eq!(status_name(0), Some("notDetermined"));
        assert_eq!(status_name(1), Some("restricted"));
        assert_eq!(status_name(2), Some("denied"));
        assert_eq!(status_name(3), Some("authorized"));
    }

    #[test]
    fn unknown_status_has_no_name() {
        for raw in [-1, 4, 99, isize::MIN, isize::MAX] {
            assert_eq!(status_name(raw), None);
        }
    }

    #[test]
    fn script_carries_exactly_one_of_the_four_values() {
        let names = ["authorized", "denied", "restricted", "notDetermined"];
        for raw in 0..=3 {
            let script = script_for(Some(raw));
            let present: Vec<_> = names
                .iter()
                .filter(|name| script.contains(&format!("'{name}'")))
                .collect();
            assert_eq!(present.len(), 1, "{script}");
            assert_eq!(script.matches("__AVIBE_DESKTOP_MIC__").count(), 1);
        }
    }

    #[test]
    fn script_is_read_only_top_frame_only() {
        let script = script_for(Some(3));
        assert_eq!(
            script,
            "if (window.self === window.top) Object.defineProperty(window, '__AVIBE_DESKTOP_MIC__', { value: 'authorized' });"
        );
        // `defineProperty` with only `value` is non-writable and non-configurable.
        assert!(!script.contains("writable") && !script.contains("configurable"));
    }

    #[test]
    fn unknown_or_unreadable_status_defines_nothing() {
        assert_eq!(script_for(None), "");
        assert_eq!(script_for(Some(4)), "");
        assert_eq!(script_for(Some(-1)), "");
    }

    #[test]
    fn script_never_contains_input_derived_text() {
        // Every possible input is an integer; only four produce text, all literals.
        for raw in -300..300 {
            let script = script_for(Some(raw));
            if !script.is_empty() {
                assert!(script.matches('\'').count() == 4, "{script}");
                assert!(!script.contains('"') && !script.contains('\\') && !script.contains('`'));
            }
        }
    }
}
