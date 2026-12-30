//! Windows-only style updates for the pet. Both tao flag changes and the
//! direct click-through path must leave the same borderless window behind.
use std::io;

use windows_sys::Win32::Foundation::{SetLastError, ERROR_SUCCESS, HWND};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    GetWindowLongPtrW, SetWindowLongPtrW, SetWindowPos, GWL_EXSTYLE, GWL_STYLE, SWP_FRAMECHANGED,
    SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, WS_CAPTION, WS_EX_LAYERED,
    WS_EX_TRANSPARENT, WS_SYSMENU,
};

const CHROME: u32 = WS_CAPTION | WS_SYSMENU;
const CLICK_THROUGH: u32 = WS_EX_TRANSPARENT | WS_EX_LAYERED;

pub(super) fn apply(window: &tauri::WebviewWindow, ignore: Option<bool>) -> Result<(), String> {
    let hwnd = window.hwnd().map_err(|error| error.to_string())?;
    apply_to_hwnd(hwnd.0 as HWND, ignore).map_err(|error| error.to_string())
}

fn apply_to_hwnd(hwnd: HWND, ignore: Option<bool>) -> io::Result<()> {
    // tao restores the caption on some flag changes, including show/topmost.
    // Recalculate the frame only when the caption bits actually came back.
    if update_bits(hwnd, GWL_STYLE, CHROME, false)? {
        let flags = SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE;
        if unsafe { SetWindowPos(hwnd, std::ptr::null_mut(), 0, 0, 0, 0, flags) } == 0 {
            return Err(io::Error::last_os_error());
        }
    }
    if let Some(ignore) = ignore {
        update_bits(hwnd, GWL_EXSTYLE, CLICK_THROUGH, ignore)?;
    }
    Ok(())
}

fn update_bits(hwnd: HWND, index: i32, mask: u32, enable: bool) -> io::Result<bool> {
    // Both APIs can return zero on success if the previous style was empty.
    unsafe {
        SetLastError(ERROR_SUCCESS);
        let current = GetWindowLongPtrW(hwnd, index) as u32;
        if current == 0 {
            check_error()?;
        }
        let next = if enable {
            current | mask
        } else {
            current & !mask
        };
        if current == next {
            return Ok(false);
        }
        SetLastError(ERROR_SUCCESS);
        if SetWindowLongPtrW(hwnd, index, next as isize) == 0 {
            check_error()?;
        }
        Ok(true)
    }
}

fn check_error() -> io::Result<()> {
    let error = io::Error::last_os_error();
    if error.raw_os_error() == Some(0) {
        Ok(())
    } else {
        Err(error)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ptr::null_mut;
    use windows_sys::Win32::Foundation::RECT;
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DestroyWindow, GetWindowRect, IsWindowVisible, WS_CLIPSIBLINGS,
        WS_EX_TOOLWINDOW, WS_POPUP,
    };

    struct HiddenWindow(HWND);

    impl Drop for HiddenWindow {
        fn drop(&mut self) {
            unsafe { DestroyWindow(self.0) };
        }
    }

    #[test]
    fn real_hwnd_stays_borderless_after_style_rewrites_and_click_through_changes() {
        // A private, hidden system-class window. No WebView, focus or desktop input.
        let window = HiddenWindow(unsafe {
            CreateWindowExW(
                WS_EX_TOOLWINDOW,
                windows_sys::w!("STATIC"),
                std::ptr::null(),
                WS_POPUP | WS_CLIPSIBLINGS | CHROME,
                10,
                20,
                420,
                620,
                null_mut(),
                null_mut(),
                null_mut(),
                std::ptr::null(),
            )
        });
        let hwnd = window.0;
        assert!(!hwnd.is_null(), "{}", io::Error::last_os_error());
        let style = |index| unsafe { GetWindowLongPtrW(hwnd, index) as u32 };
        let bounds = || {
            let mut rect = RECT::default();
            assert_ne!(unsafe { GetWindowRect(hwnd, &mut rect) }, 0);
            (rect.left, rect.top, rect.right, rect.bottom)
        };
        let original = bounds();
        assert_eq!(style(GWL_STYLE) & CHROME, CHROME);
        apply_to_hwnd(hwnd, None).unwrap();
        assert_eq!(style(GWL_STYLE) & CHROME, 0);
        for ignore in [true, true, false, false, true, false] {
            // Mimic tao rebuilding the normal style while the pet is alive.
            unsafe { SetWindowLongPtrW(hwnd, GWL_STYLE, (style(GWL_STYLE) | CHROME) as isize) };
            assert_eq!(style(GWL_STYLE) & CHROME, CHROME);
            apply_to_hwnd(hwnd, Some(ignore)).unwrap();
            assert_eq!(style(GWL_STYLE) & CHROME, 0);
            assert_ne!(style(GWL_STYLE) & WS_CLIPSIBLINGS, 0);
            assert_ne!(style(GWL_EXSTYLE) & WS_EX_TOOLWINDOW, 0);
            assert_eq!(
                style(GWL_EXSTYLE) & CLICK_THROUGH,
                if ignore { CLICK_THROUGH } else { 0 }
            );
            assert_eq!(bounds(), original);
            assert_eq!(unsafe { IsWindowVisible(hwnd) }, 0);
        }
    }

    #[test]
    fn invalid_handle_is_reported_to_the_caller() {
        assert!(apply_to_hwnd(null_mut(), Some(true)).is_err());
    }
}
