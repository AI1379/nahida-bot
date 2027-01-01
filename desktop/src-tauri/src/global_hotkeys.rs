//! Non-fatal global hotkeys for quick access to Nahida Desktop.
//!
//! Registers two system-wide shortcuts on Windows via `RegisterHotKey` on the
//! main window HWND and dispatches `WM_HOTKEY` through a window subclass:
//! - `Ctrl+Alt+N`: bring up the main workspace window
//! - `Ctrl+Alt+Space`: open the desktop pet chat composer
//!
//! Registration failures (e.g. another app already owns the binding) are
//! ignored so startup is never blocked.

#[cfg(windows)]
mod imp {
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::sync::OnceLock;

    use tauri::Manager;
    use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, WPARAM};
    use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
        RegisterHotKey, UnregisterHotKey, MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, VK_SPACE,
    };
    use windows_sys::Win32::UI::Shell::{
        DefSubclassProc, RemoveWindowSubclass, SetWindowSubclass,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::WM_HOTKEY;

    pub(crate) const HOTKEY_SHOW_MAIN: i32 = 0x4E01;
    pub(crate) const HOTKEY_ENTER_CHAT: i32 = 0x4E02;
    const VK_KEY_N: u32 = 0x4E;
    const SUBCLASS_ID: usize = 0x4e41_484b; // "NAHK"

    static MAIN_HWND: AtomicUsize = AtomicUsize::new(0);
    static APP_HANDLE: OnceLock<tauri::AppHandle> = OnceLock::new();
    static REGISTERED_SHOW_MAIN: AtomicBool = AtomicBool::new(false);
    static REGISTERED_ENTER_CHAT: AtomicBool = AtomicBool::new(false);

    unsafe extern "system" fn hotkey_subclass_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
        _id: usize,
        _data: usize,
    ) -> LRESULT {
        if msg == WM_HOTKEY {
            if let Some(app) = APP_HANDLE.get() {
                match wparam as i32 {
                    HOTKEY_SHOW_MAIN => crate::show_main_window(app),
                    HOTKEY_ENTER_CHAT => crate::emit_pet_command(app, "enter_chat"),
                    _ => return unsafe { DefSubclassProc(hwnd, msg, wparam, lparam) },
                }
                return 0;
            }
        }
        unsafe { DefSubclassProc(hwnd, msg, wparam, lparam) }
    }

    pub fn install(app: &tauri::App) {
        let Some(main_window) = app.get_webview_window("main") else {
            return;
        };
        let Ok(hwnd) = main_window.hwnd() else {
            return;
        };
        let hwnd = hwnd.0 as HWND;
        let modifiers = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT;
        unsafe {
            if SetWindowSubclass(hwnd, Some(hotkey_subclass_proc), SUBCLASS_ID, 0) == 0 {
                return;
            }
            let _ = APP_HANDLE.set(app.handle().clone());
            MAIN_HWND.store(hwnd as usize, Ordering::Relaxed);
            if RegisterHotKey(hwnd, HOTKEY_SHOW_MAIN, modifiers, VK_KEY_N) != 0 {
                REGISTERED_SHOW_MAIN.store(true, Ordering::Relaxed);
            }
            if RegisterHotKey(hwnd, HOTKEY_ENTER_CHAT, modifiers, VK_SPACE as u32) != 0 {
                REGISTERED_ENTER_CHAT.store(true, Ordering::Relaxed);
            }
        }
    }

    pub fn uninstall() {
        let hwnd = MAIN_HWND.swap(0, Ordering::Relaxed) as HWND;
        if hwnd.is_null() {
            return;
        }
        unsafe {
            if REGISTERED_SHOW_MAIN.swap(false, Ordering::Relaxed) {
                let _ = UnregisterHotKey(hwnd, HOTKEY_SHOW_MAIN);
            }
            if REGISTERED_ENTER_CHAT.swap(false, Ordering::Relaxed) {
                let _ = UnregisterHotKey(hwnd, HOTKEY_ENTER_CHAT);
            }
            let _ = RemoveWindowSubclass(hwnd, Some(hotkey_subclass_proc), SUBCLASS_ID);
        }
    }
}

#[cfg(not(windows))]
mod imp {
    pub fn install(_app: &tauri::App) {}
    pub fn uninstall() {}
}

pub use imp::{install, uninstall};
