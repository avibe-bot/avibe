//! Native plain-text paste for an explicitly invoked account action.

pub(crate) fn code(raw: Option<&str>) -> Option<String> {
    // Match the Web consumer's String.trim() (BOM is whitespace; NEL isn't).
    let text = raw?.trim_matches(|c: char| (c.is_whitespace() && c != '\u{85}') || c == '\u{feff}');
    (text.len() == 6 && text.bytes().all(|b| b.is_ascii_digit())).then(|| text.to_owned())
}

#[cfg(target_os = "macos")]
pub(crate) fn read() -> Result<Option<String>, ()> {
    // AppKit may raise NSPasteboardCommunicationException on a server error.
    objc2::exception::catch(std::panic::AssertUnwindSafe(|| {
        read_board(&objc2_app_kit::NSPasteboard::generalPasteboard())
    }))
    .map_err(|_| ())?
}

#[cfg(target_os = "macos")]
fn read_board(board: &objc2_app_kit::NSPasteboard) -> Result<Option<String>, ()> {
    let text = unsafe { objc2_app_kit::NSPasteboardTypeString };
    if !board.types().ok_or(())?.containsObject(text) {
        return Ok(None);
    }
    // A declared text flavor that can't be provided is a failed read.
    board.stringForType(text).map(|s| Some(s.to_string())).ok_or(())
}

#[cfg(windows)]
pub(crate) fn read() -> Result<Option<String>, ()> {
    use windows::Win32::{
        Foundation::HGLOBAL,
        System::{
            DataExchange::{CloseClipboard, GetClipboardData, IsClipboardFormatAvailable, OpenClipboard},
            Memory::{GlobalLock, GlobalSize, GlobalUnlock},
            Ole::CF_UNICODETEXT,
        },
    };
    struct Open;
    impl Drop for Open {
        fn drop(&mut self) {
            unsafe {
                let _ = CloseClipboard();
            }
        }
    }
    struct Locked(HGLOBAL);
    impl Drop for Locked {
        fn drop(&mut self) {
            unsafe {
                let _ = GlobalUnlock(self.0);
            }
        }
    }
    unsafe {
        OpenClipboard(None).map_err(|_| ())?;
        let _open = Open;
        let format = u32::from(CF_UNICODETEXT.0);
        // The Win32 BOOL is availability, not a read error. Open first so a
        // busy clipboard is rejected rather than reported as empty.
        if IsClipboardFormatAvailable(format).is_err() {
            return Ok(None);
        }
        let handle = HGLOBAL(GetClipboardData(format).map_err(|_| ())?.0);
        let count = GlobalSize(handle) / size_of::<u16>();
        let ptr = GlobalLock(handle).cast::<u16>();
        if ptr.is_null() {
            return Err(());
        }
        let _locked = Locked(handle);
        // CF_UNICODETEXT ends at its first NUL. Never read beyond the native
        // allocation, including when another application published bad data.
        let end = (0..count).find(|&i| *ptr.add(i) == 0).ok_or(())?;
        Ok(Some(String::from_utf16_lossy(std::slice::from_raw_parts(ptr, end))))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paste_code_only_accepts_an_entire_six_ascii_digit_string() {
        for (input, expected) in [
            (Some("012345"), Some("012345")),
            (Some(" \t012345\n"), Some("012345")),
            (Some("\u{feff}012345\u{a0}"), Some("012345")),
            (Some("\u{85}012345"), None),
            (Some("12345"), None),
            (Some("1234567"), None),
            (Some("12 3456"), None),
            (Some("code: 123456"), None),
            (Some("１２３４５６"), None),
            (Some(""), None),
            (None, None),
        ] {
            assert_eq!(code(input).as_deref(), expected);
        }
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn paste_code_appkit_reader_distinguishes_plain_text_from_an_image() {
        use objc2_app_kit::{NSPasteboard, NSPasteboardTypePNG, NSPasteboardTypeString};
        use objc2_foundation::{NSData, NSString};
        let board = NSPasteboard::pasteboardWithUniqueName();
        // Release only the private board we created, even if an assertion fails.
        struct Private<'a>(&'a NSPasteboard);
        impl Drop for Private<'_> {
            fn drop(&mut self) {
                let _: () = unsafe { objc2::msg_send![self.0, releaseGlobally] };
            }
        }
        let _private = Private(&board);
        board.clearContents();
        assert_eq!(read_board(&board), Ok(None));
        assert!(board.setString_forType(&NSString::from_str(" 012345\n"), unsafe { NSPasteboardTypeString }));
        assert_eq!(code(read_board(&board).unwrap().as_deref()).as_deref(), Some("012345"));
        board.clearContents();
        assert!(board.setData_forType(Some(&NSData::new()), unsafe { NSPasteboardTypePNG }));
        assert_eq!(read_board(&board), Ok(None));
    }
}
