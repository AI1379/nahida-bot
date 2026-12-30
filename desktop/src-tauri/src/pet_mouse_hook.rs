//! Double-click detection for the click-through pet window.
//!
//! When the pet window is click-through (`WS_EX_TRANSPARENT`), the WebView
//! never sees pointer events. A low-level mouse hook watches global left-button
//! presses, recognizes a double-click inside the visible character hit region
//! while the window is visible and click-through, and brings the main window
//! up. The hook only posts a message (low-level hooks must return fast); the
//! subclass procedure does the actual window management. When the window is
//! interactive, the hook stands down and the WebView handles clicks directly.

use std::sync::atomic::{AtomicBool, AtomicI32, AtomicI64, AtomicUsize, Ordering};
use std::sync::OnceLock;
use std::time::{SystemTime, UNIX_EPOCH};

use tauri::Manager;

use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, RECT, WPARAM};
use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
use windows_sys::Win32::UI::Input::KeyboardAndMouse::GetDoubleClickTime;
use windows_sys::Win32::UI::Shell::{DefSubclassProc, SetWindowSubclass};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    CallNextHookEx, GetSystemMetrics, GetWindowLongPtrW, GetWindowRect, IsWindowVisible,
    PostMessageW, SetWindowsHookExW, UnhookWindowsHookEx, GWL_EXSTYLE, HHOOK, MSLLHOOKSTRUCT,
    SM_CXDOUBLECLK, SM_CYDOUBLECLK, WH_MOUSE_LL, WM_LBUTTONDOWN, WS_EX_TRANSPARENT,
};

const WM_OPEN_MAIN_FROM_PET: u32 = 0x8001; // WM_APP + 1
const SUBCLASS_ID: usize = 0x4e41_4850; // "NAHP"

static PET_HWND: AtomicUsize = AtomicUsize::new(0);
static APP_HANDLE: OnceLock<tauri::AppHandle> = OnceLock::new();
static HOOK: AtomicUsize = AtomicUsize::new(0);
static LAST_CLICK_MS: AtomicI64 = AtomicI64::new(0);
static LAST_CLICK_X: AtomicI32 = AtomicI32::new(i32::MIN);
static LAST_CLICK_Y: AtomicI32 = AtomicI32::new(i32::MIN);

// Tight character hit region reported by the frontend in physical screen px.
// When set, double-clicks on empty transparent margins around the character
// are ignored so clicks on underlying apps never accidentally pop up the app.
static HAS_HIT_RECT: AtomicBool = AtomicBool::new(false);
static HIT_LEFT: AtomicI32 = AtomicI32::new(0);
static HIT_TOP: AtomicI32 = AtomicI32::new(0);
static HIT_RIGHT: AtomicI32 = AtomicI32::new(0);
static HIT_BOTTOM: AtomicI32 = AtomicI32::new(0);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct ScreenRect {
    pub left: i32,
    pub top: i32,
    pub right: i32,
    pub bottom: i32,
}

impl ScreenRect {
    pub(crate) fn contains(self, x: i32, y: i32) -> bool {
        self.right > self.left
            && self.bottom > self.top
            && x >= self.left
            && x < self.right
            && y >= self.top
            && y < self.bottom
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct ClickSample {
    pub at_ms: i64,
    pub x: i32,
    pub y: i32,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct DoubleClickThresholds {
    pub max_time_ms: i64,
    pub max_dx: i32,
    pub max_dy: i32,
}

pub(crate) fn is_double_click_within(
    current: ClickSample,
    previous: ClickSample,
    thresholds: DoubleClickThresholds,
) -> bool {
    if previous.at_ms <= 0 {
        return false;
    }
    let dt = current.at_ms.saturating_sub(previous.at_ms);
    let dx = current.x.saturating_sub(previous.x).abs();
    let dy = current.y.saturating_sub(previous.y).abs();
    dt <= thresholds.max_time_ms && dx <= thresholds.max_dx && dy <= thresholds.max_dy
}

pub(crate) fn point_hits_pet(
    x: i32,
    y: i32,
    window_rect: ScreenRect,
    hit_rect: Option<ScreenRect>,
) -> bool {
    // The WebView clears the region while hidden, peeking or loading a model.
    window_rect.contains(x, y) && hit_rect.is_some_and(|bounds| bounds.contains(x, y))
}

pub fn set_hit_rect(left: i32, top: i32, right: i32, bottom: i32) {
    if right > left && bottom > top {
        HIT_LEFT.store(left, Ordering::Relaxed);
        HIT_TOP.store(top, Ordering::Relaxed);
        HIT_RIGHT.store(right, Ordering::Relaxed);
        HIT_BOTTOM.store(bottom, Ordering::Relaxed);
        HAS_HIT_RECT.store(true, Ordering::Release);
    } else {
        HAS_HIT_RECT.store(false, Ordering::Release);
    }
}

pub fn clear_hit_rect() {
    HAS_HIT_RECT.store(false, Ordering::Release);
}

fn current_hit_rect() -> Option<ScreenRect> {
    if !HAS_HIT_RECT.load(Ordering::Acquire) {
        return None;
    }
    Some(ScreenRect {
        left: HIT_LEFT.load(Ordering::Relaxed),
        top: HIT_TOP.load(Ordering::Relaxed),
        right: HIT_RIGHT.load(Ordering::Relaxed),
        bottom: HIT_BOTTOM.load(Ordering::Relaxed),
    })
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_millis() as i64)
        .unwrap_or(0)
}

unsafe extern "system" fn subclass_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
    _id: usize,
    _data: usize,
) -> LRESULT {
    if msg == WM_OPEN_MAIN_FROM_PET {
        if let Some(app) = APP_HANDLE.get() {
            crate::show_main_window(app);
        }
        return 0;
    }
    unsafe { DefSubclassProc(hwnd, msg, wparam, lparam) }
}

unsafe fn maybe_open_main_on_double_click(pt_x: i32, pt_y: i32) {
    let pet = PET_HWND.load(Ordering::Relaxed) as HWND;
    if pet.is_null() || unsafe { IsWindowVisible(pet) } == 0 {
        return;
    }
    let ex_style = unsafe { GetWindowLongPtrW(pet, GWL_EXSTYLE) } as u32;
    // Interactive windows receive double-clicks in the WebView;
    // the hook must not trigger a second time.
    if ex_style & WS_EX_TRANSPARENT == 0 {
        return;
    }
    let mut rect = RECT {
        left: 0,
        top: 0,
        right: 0,
        bottom: 0,
    };
    if unsafe { GetWindowRect(pet, &mut rect) } == 0 {
        return;
    }
    let window_rect = ScreenRect {
        left: rect.left,
        top: rect.top,
        right: rect.right,
        bottom: rect.bottom,
    };
    if point_hits_pet(pt_x, pt_y, window_rect, current_hit_rect()) {
        unsafe { PostMessageW(pet, WM_OPEN_MAIN_FROM_PET, 0, 0) };
    }
}

unsafe extern "system" fn mouse_hook_proc(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code >= 0 && wparam as u32 == WM_LBUTTONDOWN {
        unsafe {
            let info = &*(lparam as *const MSLLHOOKSTRUCT);
            let current = ClickSample {
                at_ms: now_ms(),
                x: info.pt.x,
                y: info.pt.y,
            };
            let previous = ClickSample {
                at_ms: LAST_CLICK_MS.load(Ordering::Relaxed),
                x: LAST_CLICK_X.load(Ordering::Relaxed),
                y: LAST_CLICK_Y.load(Ordering::Relaxed),
            };
            let thresholds = DoubleClickThresholds {
                max_time_ms: GetDoubleClickTime() as i64,
                max_dx: GetSystemMetrics(SM_CXDOUBLECLK),
                max_dy: GetSystemMetrics(SM_CYDOUBLECLK),
            };

            if is_double_click_within(current, previous, thresholds) {
                // Reset the click timestamp so a triple-click does not trigger
                // a second consecutive double-click.
                LAST_CLICK_MS.store(0, Ordering::Relaxed);
                LAST_CLICK_X.store(i32::MIN, Ordering::Relaxed);
                LAST_CLICK_Y.store(i32::MIN, Ordering::Relaxed);
                maybe_open_main_on_double_click(current.x, current.y);
            } else {
                LAST_CLICK_MS.store(current.at_ms, Ordering::Relaxed);
                LAST_CLICK_X.store(current.x, Ordering::Relaxed);
                LAST_CLICK_Y.store(current.y, Ordering::Relaxed);
            }
        }
    }
    unsafe { CallNextHookEx(HOOK.load(Ordering::Relaxed) as HHOOK, code, wparam, lparam) }
}

/// Install the hook and the subclass. Must run on the thread that pumps
/// messages (Tauri's setup runs there).
pub fn install(app: &tauri::App) {
    let Some(pet) = app.get_webview_window("pet") else {
        return;
    };
    let Ok(pet_hwnd) = pet.hwnd() else {
        return;
    };

    let _ = APP_HANDLE.set(app.handle().clone());
    PET_HWND.store(pet_hwnd.0 as usize, Ordering::Relaxed);

    unsafe {
        SetWindowSubclass(pet_hwnd.0 as HWND, Some(subclass_proc), SUBCLASS_ID, 0);
        let module = GetModuleHandleW(std::ptr::null());
        let hook = SetWindowsHookExW(WH_MOUSE_LL, Some(mouse_hook_proc), module, 0);
        if !hook.is_null() {
            HOOK.store(hook as usize, Ordering::Relaxed);
        }
    }
}

pub fn uninstall() {
    clear_hit_rect();
    let hook = HOOK.swap(0, Ordering::Relaxed) as HHOOK;
    if !hook.is_null() {
        unsafe { UnhookWindowsHookEx(hook) };
    }
}

#[cfg(test)]
mod tests {
    use super::{
        is_double_click_within, point_hits_pet, ClickSample, DoubleClickThresholds, ScreenRect,
    };

    #[test]
    fn recognizes_double_click_and_ignores_reset_state() {
        let thresholds = DoubleClickThresholds {
            max_time_ms: 500,
            max_dx: 4,
            max_dy: 4,
        };
        let first = ClickSample {
            at_ms: 1000,
            x: 100,
            y: 100,
        };
        let reset = ClickSample {
            at_ms: 0,
            x: 100,
            y: 100,
        };
        assert!(!is_double_click_within(first, reset, thresholds));
        assert!(is_double_click_within(
            ClickSample {
                at_ms: 1200,
                x: 102,
                y: 99
            },
            first,
            thresholds,
        ));
        assert!(!is_double_click_within(
            ClickSample {
                at_ms: 1600,
                x: 100,
                y: 100
            },
            first,
            thresholds,
        ));
        assert!(!is_double_click_within(
            ClickSample {
                at_ms: 1200,
                x: 120,
                y: 100
            },
            first,
            thresholds,
        ));
    }

    #[test]
    fn no_window_fallback_when_hit_region_is_empty_or_cleared() {
        let window = super::ScreenRect {
            left: 1878,
            top: 460,
            right: 2298,
            bottom: 1080,
        };
        super::set_hit_rect(1878, 460, 1920, 1080);
        assert!(point_hits_pet(1900, 500, window, super::current_hit_rect()));
        super::set_hit_rect(0, 0, 0, 0);
        assert!(!point_hits_pet(
            1900,
            500,
            window,
            super::current_hit_rect()
        ));
        super::clear_hit_rect();
        assert!(!point_hits_pet(
            1900,
            500,
            window,
            super::current_hit_rect()
        ));
    }

    #[test]
    fn rejects_clicks_on_transparent_margins_outside_character_hit_rect() {
        let window_rect = ScreenRect {
            left: 1500,
            top: 460,
            right: 1920,
            bottom: 1080,
        };
        let char_rect = ScreenRect {
            left: 1610,
            top: 560,
            right: 1840,
            bottom: 1060,
        };
        // Transparent margin inside window_rect must not match.
        assert!(!point_hits_pet(1520, 500, window_rect, Some(char_rect)));
        // Character torso inside both rects matches.
        assert!(point_hits_pet(1720, 800, window_rect, Some(char_rect)));
        // Empty hit rect (e.g. completely tucked off-screen) rejects everything.
        let empty = ScreenRect {
            left: 0,
            top: 0,
            right: 0,
            bottom: 0,
        };
        assert!(!point_hits_pet(1720, 800, window_rect, Some(empty)));
    }
}
