//! Physical monitor geometry and per-display keys for the pet and preferences.
use serde::Serialize;

#[derive(Serialize)]
pub(crate) struct PetDisplay {
    id: String,
    primary: bool,
    #[serde(flatten)]
    monitor: tauri::Monitor,
}

// A Windows DISPLAY number can change when a dock is unplugged. Use the
// monitor interface path when available, keeping the numbered name for the UI.
#[cfg(windows)]
fn interface_id(name: &str) -> Option<String> {
    use windows_sys::Win32::Graphics::Gdi::{EnumDisplayDevicesW, DISPLAY_DEVICEW};
    use windows_sys::Win32::UI::WindowsAndMessaging::EDD_GET_DEVICE_INTERFACE_NAME;

    let name: Vec<_> = name.encode_utf16().chain(Some(0)).collect();
    let mut device = DISPLAY_DEVICEW {
        cb: std::mem::size_of::<DISPLAY_DEVICEW>() as u32,
        ..Default::default()
    };
    // Both buffers remain alive for the synchronous system call.
    if unsafe { EnumDisplayDevicesW(name.as_ptr(), 0, &mut device, EDD_GET_DEVICE_INTERFACE_NAME) }
        == 0
    {
        return None;
    }
    let end = device.DeviceID.iter().position(|c| *c == 0)?;
    (end > 0).then(|| String::from_utf16_lossy(&device.DeviceID[..end]))
}

#[cfg(not(windows))]
fn interface_id(_name: &str) -> Option<String> {
    None
}

#[tauri::command]
pub(crate) fn pet_displays(window: tauri::WebviewWindow) -> Result<Vec<PetDisplay>, String> {
    let primary = window.primary_monitor().ok().flatten();
    let monitors = window
        .available_monitors()
        .map_err(|error| error.to_string())?;
    Ok(monitors
        .into_iter()
        .map(|monitor| {
            let origin = monitor.position();
            let id = monitor
                .name()
                .filter(|name| !name.is_empty())
                .map(|name| interface_id(name).unwrap_or_else(|| name.clone()))
                .unwrap_or_else(|| format!("origin:{},{}", origin.x, origin.y));
            PetDisplay {
                id,
                primary: primary
                    .as_ref()
                    .is_some_and(|screen| screen.position() == origin),
                monitor,
            }
        })
        .collect())
}

#[cfg(all(test, windows))]
mod tests {
    #[test]
    fn missing_monitor_uses_the_name_fallback() {
        assert!(super::interface_id(r"\\.\DISPLAY999999").is_none());
    }
}
