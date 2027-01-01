mod computer_use;
mod desktop_context;
mod gateway_node;
mod global_hotkeys;
mod motion_dataset;
mod pet_displays;
#[cfg(windows)]
mod pet_mouse_hook;
mod remote_control;
mod secure_storage;

use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{Emitter, Manager, RunEvent, WindowEvent};

#[derive(Debug, Clone, PartialEq, Eq)]
struct TrayLabels {
    pomodoro_toggle: &'static str,
    pomodoro_pause: &'static str,
    pomodoro_pause_enabled: bool,
    quiet: &'static str,
}

fn format_tray_labels(
    pomodoro_phase: Option<&str>,
    pomodoro_paused: bool,
    quiet: bool,
) -> TrayLabels {
    let active = matches!(pomodoro_phase, Some("working" | "breaking"));
    let pomodoro_toggle = match pomodoro_phase {
        Some("working") => "停止专注",
        Some("breaking") => "停止计时",
        _ => "开始专注",
    };
    let pomodoro_pause = match (pomodoro_phase, pomodoro_paused) {
        (Some("breaking"), true) => "继续休息",
        (Some("breaking"), false) => "暂停休息",
        (Some("working"), true) => "继续专注",
        _ => "暂停专注",
    };
    let quiet_label = if quiet {
        "通知勿扰：开启"
    } else {
        "通知勿扰：关闭"
    };
    TrayLabels {
        pomodoro_toggle,
        pomodoro_pause,
        pomodoro_pause_enabled: active,
        quiet: quiet_label,
    }
}

struct TrayMenuState {
    pomodoro: MenuItem<tauri::Wry>,
    pomodoro_pause: MenuItem<tauri::Wry>,
    quiet: MenuItem<tauri::Wry>,
}

impl TrayMenuState {
    fn apply(
        &self,
        pomodoro_phase: Option<&str>,
        pomodoro_paused: Option<bool>,
        quiet: Option<bool>,
    ) {
        if let Some(phase) = pomodoro_phase {
            let labels = format_tray_labels(
                Some(phase),
                pomodoro_paused.unwrap_or(false),
                quiet.unwrap_or(false),
            );
            let _ = self.pomodoro.set_text(labels.pomodoro_toggle);
            let _ = self.pomodoro_pause.set_text(labels.pomodoro_pause);
            let _ = self.pomodoro_pause.set_enabled(labels.pomodoro_pause_enabled);
        }
        if let Some(is_quiet) = quiet {
            let labels = format_tray_labels(None, false, is_quiet);
            let _ = self.quiet.set_text(labels.quiet);
        }
    }
}

#[tauri::command]
fn runtime_mode() -> &'static str {
    "mock"
}

#[tauri::command]
fn update_tray_state(
    state: tauri::State<'_, TrayMenuState>,
    pomodoro_phase: Option<String>,
    pomodoro_paused: Option<bool>,
    quiet: Option<bool>,
) {
    state.apply(pomodoro_phase.as_deref(), pomodoro_paused, quiet);
}

/// Remove the latent caption styles from the pet window.
///
/// tao keeps `WS_CAPTION | WS_SYSMENU` on every window even with
/// `decorations: false` (it hides the frame via WM_NCCALCSIZE instead of
/// dropping the styles), and it re-applies them whenever a window flag
/// changes (e.g. `setIgnoreCursorEvents`). When the pet window gets
/// activated for chat input, `DefWindowProc(WM_NCACTIVATE)` then paints a
/// legacy classic title bar from those styles. Stripping the styles leaves
/// the legacy path with nothing to draw.
#[cfg(windows)]
fn strip_window_chrome(window: &tauri::WebviewWindow) {
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        GetWindowLongPtrW, SetWindowLongPtrW, SetWindowPos, GWL_STYLE, SWP_FRAMECHANGED,
        SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, WS_CAPTION, WS_SYSMENU,
    };

    let Ok(hwnd) = window.hwnd() else {
        return;
    };
    let hwnd = hwnd.0 as windows_sys::Win32::Foundation::HWND;

    unsafe {
        let style = GetWindowLongPtrW(hwnd, GWL_STYLE) as u32;
        let cleaned = style & !(WS_CAPTION | WS_SYSMENU);
        if cleaned != style {
            SetWindowLongPtrW(hwnd, GWL_STYLE, cleaned as isize);
            SetWindowPos(
                hwnd,
                std::ptr::null_mut(),
                0,
                0,
                0,
                0,
                SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
            );
        }
    }
}

#[cfg(not(windows))]
fn strip_window_chrome(_window: &tauri::WebviewWindow) {}

/// Swallow every legacy non-client paint message on the pet window.
///
/// Stripping the styles is not enough: activation (`WM_NCACTIVATE`) can
/// paint a classic caption strip before the styles are re-stripped, and
/// those pixels stick. Subclassing the window lets us forward
/// `WM_NCACTIVATE` with `lParam = -1` (documented to suppress the repaint)
/// and drop `WM_NCPAINT` plus the undocumented themed-caption messages
/// (0x00AE/0x00AF) entirely, so the legacy frame is never drawn.
#[cfg(windows)]
fn suppress_nc_paint(window: &tauri::WebviewWindow) {
    use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, WPARAM};
    use windows_sys::Win32::UI::Shell::{DefSubclassProc, SetWindowSubclass};
    use windows_sys::Win32::UI::WindowsAndMessaging::{WM_NCACTIVATE, WM_NCPAINT};

    const WM_NCUAHDRAWCAPTION: u32 = 0x00AE;
    const WM_NCUAHDRAWFRAME: u32 = 0x00AF;
    const SUBCLASS_ID: usize = 0x4e41_4849; // "NAHI"

    unsafe extern "system" fn pet_subclass_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
        _id: usize,
        _data: usize,
    ) -> LRESULT {
        match msg {
            WM_NCPAINT | WM_NCUAHDRAWCAPTION | WM_NCUAHDRAWFRAME => 0,
            WM_NCACTIVATE => unsafe { DefSubclassProc(hwnd, msg, wparam, -1) },
            _ => unsafe { DefSubclassProc(hwnd, msg, wparam, lparam) },
        }
    }

    let Ok(hwnd) = window.hwnd() else {
        return;
    };
    let hwnd = hwnd.0 as HWND;

    unsafe {
        SetWindowSubclass(hwnd, Some(pet_subclass_proc), SUBCLASS_ID, 0);
    }
}

#[cfg(not(windows))]
fn suppress_nc_paint(_window: &tauri::WebviewWindow) {}

/// Bring the main window back from the tray. Must go through the Tauri
/// APIs (not raw ShowWindow) so tao's visibility bookkeeping stays in
/// sync; a raw show would leave tao believing the window is hidden and
/// a later `hide()` would be diffed away into a no-op.
pub(crate) fn show_main_window(app: &tauri::AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

pub(crate) fn emit_pet_command(app: &tauri::AppHandle, command_type: &str) {
    emit_pet_command_payload(app, serde_json::json!({ "type": command_type }));
}

fn emit_pet_command_payload(app: &tauri::AppHandle, payload: serde_json::Value) {
    let _ = app.emit_to("main", "nahida://desktop/pet-command", payload);
}

/// Match tao's pair of click-through flags without triggering its
/// latent caption style re-application, eliminating flicker during dynamic
/// hover hit-testing.
#[cfg(windows)]
fn apply_pet_click_through(window: &tauri::WebviewWindow, ignore: bool) {
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        GetWindowLongPtrW, SetWindowLongPtrW, GWL_EXSTYLE, WS_EX_LAYERED, WS_EX_TRANSPARENT,
    };

    let Ok(hwnd) = window.hwnd() else {
        let _ = window.set_ignore_cursor_events(ignore);
        return;
    };
    let hwnd = hwnd.0 as windows_sys::Win32::Foundation::HWND;

    unsafe {
        let current = GetWindowLongPtrW(hwnd, GWL_EXSTYLE) as u32;
        let flags = WS_EX_TRANSPARENT | WS_EX_LAYERED;
        let next = if ignore {
            current | flags
        } else {
            current & !flags
        };
        if next != current {
            SetWindowLongPtrW(hwnd, GWL_EXSTYLE, next as isize);
        }
    }
}

#[cfg(not(windows))]
fn apply_pet_click_through(window: &tauri::WebviewWindow, ignore: bool) {
    let _ = window.set_ignore_cursor_events(ignore);
}

/// Clip the pet window to a local rectangle (window-relative physical pixels)
/// so the tucked-away portion never bleeds into an adjacent monitor.
#[cfg(windows)]
fn apply_pet_window_clip(window: &tauri::WebviewWindow, rect: Option<(i32, i32, i32, i32)>) {
    use windows_sys::Win32::Graphics::Gdi::{CreateRectRgn, DeleteObject, SetWindowRgn};

    let Ok(hwnd) = window.hwnd() else {
        return;
    };
    let hwnd = hwnd.0 as windows_sys::Win32::Foundation::HWND;

    unsafe {
        match rect {
            Some((left, top, right, bottom)) if right > left && bottom > top => {
                let rgn = CreateRectRgn(left, top, right, bottom);
                if !rgn.is_null() {
                    // On success Windows owns the region handle; only delete on failure.
                    if SetWindowRgn(hwnd, rgn, 1) == 0 {
                        DeleteObject(rgn);
                    }
                }
            }
            _ => {
                let _ = SetWindowRgn(hwnd, std::ptr::null_mut(), 1);
            }
        }
    }
}

#[cfg(not(windows))]
fn apply_pet_window_clip(_window: &tauri::WebviewWindow, _rect: Option<(i32, i32, i32, i32)>) {}

/// Invoked by the frontend right after toggling click-through, because tao
/// re-applies the caption styles on that change.
#[tauri::command]
fn polish_pet_window(window: tauri::WebviewWindow) {
    if window.label() == "pet" {
        strip_window_chrome(&window);
    }
}

#[tauri::command]
fn set_pet_click_through(window: tauri::WebviewWindow, ignore: bool) {
    if window.label() == "pet" {
        apply_pet_click_through(&window, ignore);
    }
}

#[tauri::command]
fn clip_pet_window_to_rect(
    window: tauri::WebviewWindow,
    left: Option<i32>,
    top: Option<i32>,
    right: Option<i32>,
    bottom: Option<i32>,
) {
    if window.label() != "pet" {
        return;
    }
    let rect = match (left, top, right, bottom) {
        (Some(l), Some(t), Some(r), Some(b)) => Some((l, t, r, b)),
        _ => None,
    };
    apply_pet_window_clip(&window, rect);
}

#[tauri::command]
fn set_pet_hit_rect(
    window: tauri::WebviewWindow,
    left: Option<i32>,
    top: Option<i32>,
    right: Option<i32>,
    bottom: Option<i32>,
) {
    if window.label() != "pet" {
        return;
    }
    #[cfg(windows)]
    match (left, top, right, bottom) {
        (Some(l), Some(t), Some(r), Some(b)) => pet_mouse_hook::set_hit_rect(l, t, r, b),
        _ => pet_mouse_hook::clear_hit_rect(),
    }
    #[cfg(not(windows))]
    let _ = (left, top, right, bottom);
}

fn toggle_tray_quiet(app: &tauri::AppHandle) {
    let next = !desktop_context::is_quiet(app);
    if let Err(error) = desktop_context::set_quiet(app, next) {
        eprintln!("Failed to save notification quiet mode: {error}");
        return;
    }
    if let Some(tray_state) = app.try_state::<TrayMenuState>() {
        tray_state.apply(None, None, Some(next));
    }
    emit_pet_command_payload(
        app,
        serde_json::json!({ "type": "sync_quiet", "quiet": next }),
    );
}

fn handle_tray_menu_event(app: &tauri::AppHandle, id: &str) {
    match id {
        "show-main" => show_main_window(app),
        "show-pet" => emit_pet_command(app, "emerge"),
        "chat" => emit_pet_command(app, "enter_chat"),
        "hide-pet" => emit_pet_command(app, "retreat"),
        "pomodoro" => emit_pet_command(app, "toggle_pomodoro"),
        "pomodoro-pause" => emit_pet_command(app, "toggle_pomodoro_pause"),
        "toggle-quiet" => toggle_tray_quiet(app),
        "quit" => app.exit(0),
        _ => {}
    }
}

fn setup_tray(app: &tauri::App) -> tauri::Result<()> {
    let initial_quiet = desktop_context::is_quiet(app.handle());
    let initial_labels = format_tray_labels(None, false, initial_quiet);
    let show_main = MenuItem::with_id(app, "show-main", "打开主窗口", true, None::<&str>)?;
    let show_pet = MenuItem::with_id(app, "show-pet", "唤出桌宠", true, None::<&str>)?;
    let chat = MenuItem::with_id(app, "chat", "打开对话", true, None::<&str>)?;
    let hide_pet = MenuItem::with_id(app, "hide-pet", "收起桌宠", true, None::<&str>)?;
    let sep_pet = PredefinedMenuItem::separator(app)?;
    let pomodoro = MenuItem::with_id(
        app,
        "pomodoro",
        initial_labels.pomodoro_toggle,
        true,
        None::<&str>,
    )?;
    let pomodoro_pause = MenuItem::with_id(
        app,
        "pomodoro-pause",
        initial_labels.pomodoro_pause,
        initial_labels.pomodoro_pause_enabled,
        None::<&str>,
    )?;
    let toggle_quiet = MenuItem::with_id(
        app,
        "toggle-quiet",
        initial_labels.quiet,
        true,
        None::<&str>,
    )?;
    let sep_quit = PredefinedMenuItem::separator(app)?;
    let quit = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;

    app.manage(TrayMenuState {
        pomodoro: pomodoro.clone(),
        pomodoro_pause: pomodoro_pause.clone(),
        quiet: toggle_quiet.clone(),
    });

    let menu = Menu::with_items(
        app,
        &[
            &show_main,
            &show_pet,
            &chat,
            &hide_pet,
            &sep_pet,
            &pomodoro,
            &pomodoro_pause,
            &toggle_quiet,
            &sep_quit,
            &quit,
        ],
    )?;
    let mut tray = TrayIconBuilder::with_id("nahida-tray")
        .tooltip("Nahida Desktop")
        .menu(&menu)
        // Right click opens the menu; left click reopens the main window.
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| handle_tray_menu_event(app, event.id.as_ref()))
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main_window(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        tray = tray.icon(icon.clone());
    }
    tray.build(app)?;
    Ok(())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    // tokio-tungstenite pulls rustls without a default crypto provider;
    // select ring up front so the first TLS connect doesn't panic on
    // provider resolution.
    let _ = rustls::crypto::ring::default_provider().install_default();

    tauri::Builder::default()
        .plugin(tauri_plugin_store::Builder::new().build())
        .plugin(tauri_plugin_notification::init())
        .manage(desktop_context::DesktopContext::default())
        .manage(gateway_node::GatewayNodeManager::default())
        .invoke_handler(tauri::generate_handler![
            runtime_mode,
            update_tray_state,
            desktop_context::desktop_context_read,
            desktop_context::desktop_context_set_quiet,
            gateway_node::gateway_node_plugin_call,
            gateway_node::gateway_node_plugin_page_fetch,
            polish_pet_window,
            pet_displays::pet_displays,
            set_pet_click_through,
            clip_pet_window_to_rect,
            set_pet_hit_rect,
            gateway_node::gateway_node_connect,
            gateway_node::gateway_node_disconnect,
            gateway_node::gateway_node_status,
            gateway_node::gateway_node_submit_input,
            gateway_node::gateway_node_complete_capability,
            motion_dataset::motion_dataset_append,
            motion_dataset::motion_dataset_read,
            motion_dataset::motion_dataset_export,
            motion_dataset::motion_dataset_clear,
            remote_control::remote_control_policy_read,
            remote_control::remote_control_policy_save,
            secure_storage::secure_tokens_read,
            secure_storage::secure_tokens_write,
        ])
        .setup(|app| {
            desktop_context::restore(app.handle()).map_err(std::io::Error::other)?;
            let remote_control = remote_control::RemoteControlManager::load(app.handle())
                .map_err(std::io::Error::other)?;
            app.manage(remote_control);
            let motion_dataset = motion_dataset::MotionDatasetManager::load(app.handle())
                .map_err(std::io::Error::other)?;
            app.manage(motion_dataset);
            if let Some(pet) = app.get_webview_window("pet") {
                suppress_nc_paint(&pet);
                strip_window_chrome(&pet);
            }
            #[cfg(windows)]
            pet_mouse_hook::install(app);
            global_hotkeys::install(app);
            setup_tray(app)?;
            Ok(())
        })
        .on_window_event(|window, event| {
            // Activation repaints the non-client area; keep the pet window
            // chrome-free even if a style refresh slipped past the command.
            if window.label() == "pet" && matches!(event, WindowEvent::Focused(_)) {
                if let Some(pet) = window.get_webview_window("pet") {
                    strip_window_chrome(&pet);
                }
            }
            // Closing hides to the tray so the gateway node and pet runtime
            // keep running; quitting goes through the tray menu instead.
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .build(tauri::generate_context!())
        .expect("failed to run Nahida Desktop")
        .run(|_app, event| {
            // The last window going away requests an uncoded exit; stay
            // resident in the tray. The tray quit item calls app.exit(0),
            // which carries a code and is allowed through.
            match event {
                RunEvent::ExitRequested {
                    code: None, api, ..
                } => api.prevent_exit(),
                RunEvent::Exit => {
                    global_hotkeys::uninstall();
                    #[cfg(windows)]
                    pet_mouse_hook::uninstall();
                }
                _ => {}
            }
        });
}

#[cfg(test)]
mod tests {
    use super::format_tray_labels;

    #[test]
    fn tray_labels_reflect_idle_working_paused_break_and_quiet_states() {
        let idle = format_tray_labels(Some("idle"), false, false);
        assert_eq!(idle.pomodoro_toggle, "开始专注");
        assert_eq!(idle.pomodoro_pause, "暂停专注");
        assert!(!idle.pomodoro_pause_enabled);
        assert_eq!(idle.quiet, "通知勿扰：关闭");

        let working = format_tray_labels(Some("working"), false, true);
        assert_eq!(working.pomodoro_toggle, "停止专注");
        assert_eq!(working.pomodoro_pause, "暂停专注");
        assert!(working.pomodoro_pause_enabled);
        assert_eq!(working.quiet, "通知勿扰：开启");

        let paused = format_tray_labels(Some("working"), true, false);
        assert_eq!(paused.pomodoro_toggle, "停止专注");
        assert_eq!(paused.pomodoro_pause, "继续专注");
        assert!(paused.pomodoro_pause_enabled);

        let resting = format_tray_labels(Some("breaking"), false, false);
        assert_eq!(resting.pomodoro_toggle, "停止计时");
        assert_eq!(resting.pomodoro_pause, "暂停休息");
        assert!(resting.pomodoro_pause_enabled);

        let paused_break = format_tray_labels(Some("breaking"), true, true);
        assert_eq!(paused_break.pomodoro_pause, "继续休息");
        assert!(paused_break.pomodoro_pause_enabled);
        assert_eq!(paused_break.quiet, "通知勿扰：开启");
    }
}
