use std::ptr::copy_nonoverlapping;
use std::thread::sleep;
use std::time::Duration;

use windows::Win32::Foundation::{GlobalFree, HANDLE, HGLOBAL};
use windows::Win32::System::DataExchange::{
    CloseClipboard, EmptyClipboard, GetClipboardData, OpenClipboard, SetClipboardData,
};
use windows::Win32::System::Memory::{
    GlobalAlloc, GlobalLock, GlobalSize, GlobalUnlock, GMEM_MOVEABLE,
};
use windows::Win32::System::Ole::CF_UNICODETEXT;

use crate::protocol::ErrorInfo;
use crate::windows::input::{self, parse};

const CLIPBOARD_RETRIES: usize = 5;
const CLIPBOARD_RETRY_DELAY: Duration = Duration::from_millis(10);
const PASTE_SETTLE_DELAY: Duration = Duration::from_millis(80);

struct ClipboardGuard;

impl Drop for ClipboardGuard {
    fn drop(&mut self) {
        unsafe {
            let _ = CloseClipboard();
        }
    }
}

fn open_clipboard_with_retry() -> Option<ClipboardGuard> {
    for attempt in 0..CLIPBOARD_RETRIES {
        let opened = unsafe { OpenClipboard(None) };

        if opened.is_ok() {
            return Some(ClipboardGuard);
        }

        if attempt + 1 < CLIPBOARD_RETRIES {
            sleep(CLIPBOARD_RETRY_DELAY);
        }
    }

    None
}

fn read_clipboard_unicode() -> Option<Vec<u16>> {
    unsafe {
        let handle = GetClipboardData(u32::from(CF_UNICODETEXT.0)).ok()?;

        if handle.0.is_null() {
            return None;
        }

        let memory = HGLOBAL(handle.0);
        let size_bytes = GlobalSize(memory);

        if size_bytes < 2 {
            return None;
        }

        let ptr = GlobalLock(memory) as *const u16;

        if ptr.is_null() {
            return None;
        }

        let units = std::slice::from_raw_parts(ptr, size_bytes / 2).to_vec();
        let _ = GlobalUnlock(memory);
        Some(units)
    }
}

fn write_clipboard_unicode(utf16_with_nul: &[u16]) -> bool {
    let byte_len = match utf16_with_nul.len().checked_mul(std::mem::size_of::<u16>()) {
        Some(len) if len > 0 => len,
        _ => return false,
    };

    unsafe {
        let Ok(memory) = GlobalAlloc(GMEM_MOVEABLE, byte_len) else {
            return false;
        };
        let ptr = GlobalLock(memory) as *mut u16;

        if ptr.is_null() {
            let _ = GlobalFree(Some(memory));
            return false;
        }

        copy_nonoverlapping(utf16_with_nul.as_ptr(), ptr, utf16_with_nul.len());
        let _ = GlobalUnlock(memory);

        if EmptyClipboard().is_err() {
            let _ = GlobalFree(Some(memory));
            return false;
        }

        // Once SetClipboardData succeeds the system owns the HGLOBAL allocation.
        if SetClipboardData(u32::from(CF_UNICODETEXT.0), Some(HANDLE(memory.0))).is_err() {
            let _ = GlobalFree(Some(memory));
            return false;
        }

        true
    }
}

fn normalize_clipboard_utf16(text: &str) -> Vec<u16> {
    let mut normalized = String::with_capacity(text.len());
    let mut chars = text.chars().peekable();

    while let Some(ch) = chars.next() {
        match ch {
            '\r' if chars.peek() == Some(&'\n') => {
                normalized.push_str("\r\n");
                let _ = chars.next();
            }
            '\r' | '\n' => normalized.push_str("\r\n"),
            other => normalized.push(other),
        }
    }

    normalized
        .encode_utf16()
        .chain(std::iter::once(0))
        .collect()
}

pub(super) fn paste_text_via_clipboard(text: &str) -> Result<bool, ErrorInfo> {
    let payload = normalize_clipboard_utf16(text);
    let previous = {
        let Some(_guard) = open_clipboard_with_retry() else {
            return Ok(false);
        };
        let saved = read_clipboard_unicode();

        if !write_clipboard_unicode(&payload) {
            return Ok(false);
        }

        saved
    };

    let paste_step = parse::KeyStep {
        modifiers: parse::Modifiers {
            control: true,
            ..parse::Modifiers::default()
        },
        base: parse::KeyBase::Character('v'),
    };
    let mut events = Vec::new();
    let send_result = (|| -> Result<(), ErrorInfo> {
        input::push_step(&mut events, &paste_step)?;
        input::send_global(&events)?;
        Ok(())
    })();

    if send_result.is_ok() {
        sleep(PASTE_SETTLE_DELAY);
    }

    restore_clipboard(previous);
    send_result?;

    Ok(true)
}

fn restore_clipboard(previous: Option<Vec<u16>>) {
    let Some(_guard) = open_clipboard_with_retry() else {
        return;
    };

    if let Some(saved) = previous {
        let _ = write_clipboard_unicode(&saved);
    } else {
        unsafe {
            let _ = EmptyClipboard();
        }
    }
}
