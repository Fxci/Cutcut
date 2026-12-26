//! Win32 helpers: true Windows build lookup, DPI awareness, PID/HWND discovery, named pipes.

use std::ffi::OsStr;
use std::os::windows::ffi::OsStrExt;
use std::path::Path;

use windows::core::{PCWSTR, s};
use windows::Win32::Foundation::{
    CloseHandle, BOOL, ERROR_PIPE_CONNECTED, HANDLE, HWND, INVALID_HANDLE_VALUE, LPARAM, POINT,
    RECT, TRUE,
};
use windows::Win32::Graphics::Dwm::{DwmGetWindowAttribute, DWMWA_EXTENDED_FRAME_BOUNDS};
use windows::Win32::Graphics::Gdi::ClientToScreen;
use windows::Win32::Media::{timeBeginPeriod, timeEndPeriod};
use windows::Win32::Storage::FileSystem::{
    FlushFileBuffers, MoveFileExW, WriteFile, FILE_FLAG_FIRST_PIPE_INSTANCE,
    MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH, PIPE_ACCESS_OUTBOUND,
};
use windows::Win32::System::Diagnostics::ToolHelp::{
    CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W, TH32CS_SNAPPROCESS,
};
use windows::Win32::System::LibraryLoader::{GetModuleHandleW, GetProcAddress};
use windows::Win32::System::Pipes::{
    ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, PIPE_REJECT_REMOTE_CLIENTS,
    PIPE_TYPE_BYTE, PIPE_WAIT,
};
use windows::Win32::UI::HiDpi::{
    SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumWindows, GetClientRect, GetWindow, GetWindowRect, GetWindowThreadProcessId, IsIconic,
    IsWindowVisible, GW_OWNER,
};

#[repr(C)]
struct RtlOsVersionInfoW {
    dw_os_version_info_size: u32,
    dw_major_version: u32,
    dw_minor_version: u32,
    dw_build_number: u32,
    dw_platform_id: u32,
    sz_csd_version: [u16; 128],
}

pub fn to_wide_null(s: impl AsRef<OsStr>) -> Vec<u16> {
    s.as_ref().encode_wide().chain(std::iter::once(0)).collect()
}

/// Enable Per-Monitor V2 DPI awareness so window/client rects match physical WGC texture pixels.
pub fn init_dpi_awareness() {
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
}

/// Query true Windows build number via `ntdll!RtlGetVersion` (unaffected by app manifest shim).
pub fn get_windows_build() -> u32 {
    unsafe {
        let module_name = to_wide_null("ntdll.dll");
        let Ok(hmod) = GetModuleHandleW(PCWSTR(module_name.as_ptr())) else {
            return 0;
        };
        let Some(proc_fn) = GetProcAddress(hmod, s!("RtlGetVersion")) else {
            return 0;
        };
        type RtlGetVersionFn = unsafe extern "system" fn(*mut RtlOsVersionInfoW) -> i32;
        let rtl_get_version: RtlGetVersionFn = std::mem::transmute(proc_fn);
        let mut info = RtlOsVersionInfoW {
            dw_os_version_info_size: std::mem::size_of::<RtlOsVersionInfoW>() as u32,
            dw_major_version: 0,
            dw_minor_version: 0,
            dw_build_number: 0,
            dw_platform_id: 0,
            sz_csd_version: [0u16; 128],
        };
        if rtl_get_version(&mut info) == 0 {
            info.dw_build_number
        } else {
            0
        }
    }
}

/// RAII guard for 1ms Windows multimedia timer resolution during CFR frame pacing.
pub struct HighResTimerGuard {
    active: bool,
}

impl HighResTimerGuard {
    pub fn new() -> Self {
        let res = unsafe { timeBeginPeriod(1) };
        Self { active: res == 0 }
    }
}

impl Drop for HighResTimerGuard {
    fn drop(&mut self) {
        if self.active {
            unsafe {
                timeEndPeriod(1);
            }
        }
    }
}

/// Find the first process matching `process_name` (case-insensitive, e.g. `cs2.exe`).
pub fn find_pid_by_name(process_name: &str) -> Result<u32, String> {
    let target = process_name.trim().to_ascii_lowercase();
    if target.is_empty() {
        return Err("process name is empty".to_string());
    }

    unsafe {
        let snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
            .map_err(|e| format!("CreateToolhelp32Snapshot failed: {e}"))?;
        let mut entry = PROCESSENTRY32W {
            dwSize: std::mem::size_of::<PROCESSENTRY32W>() as u32,
            ..Default::default()
        };

        let mut found: Option<u32> = None;
        if Process32FirstW(snap, &mut entry).is_ok() {
            loop {
                let len = entry
                    .szExeFile
                    .iter()
                    .position(|&c| c == 0)
                    .unwrap_or(entry.szExeFile.len());
                let exe_name = String::from_utf16_lossy(&entry.szExeFile[..len])
                    .to_ascii_lowercase();
                if exe_name == target {
                    found = Some(entry.th32ProcessID);
                    break;
                }
                if Process32NextW(snap, &mut entry).is_err() {
                    break;
                }
            }
        }
        let _ = CloseHandle(snap);

        found.ok_or_else(|| format!("未找到目标进程: {process_name}"))
    }
}

struct WindowSearchState {
    target_pid: u32,
    best_hwnd: Option<HWND>,
    best_area: i64,
}

unsafe extern "system" fn enum_windows_cb(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let state = &mut *(lparam.0 as *mut WindowSearchState);
    let mut pid = 0u32;
    GetWindowThreadProcessId(hwnd, Some(&mut pid));
    if pid != state.target_pid {
        return TRUE;
    }
    if !IsWindowVisible(hwnd).as_bool() {
        return TRUE;
    }
    if let Ok(owner) = GetWindow(hwnd, GW_OWNER) {
        if !owner.is_invalid() {
            return TRUE;
        }
    }
    let mut rect = RECT::default();
    if GetClientRect(hwnd, &mut rect).is_err() {
        return TRUE;
    }
    let w = (rect.right - rect.left) as i64;
    let h = (rect.bottom - rect.top) as i64;
    if w < 64 || h < 64 {
        return TRUE;
    }
    let area = w * h;
    if area > state.best_area {
        state.best_area = area;
        state.best_hwnd = Some(hwnd);
    }
    TRUE
}

/// Find the primary visible top-level window belonging to `pid`.
pub fn find_main_window_for_pid(pid: u32) -> Result<HWND, String> {
    let mut state = WindowSearchState {
        target_pid: pid,
        best_hwnd: None,
        best_area: 0,
    };
    unsafe {
        let _ = EnumWindows(
            Some(enum_windows_cb),
            LPARAM(&mut state as *mut WindowSearchState as isize),
        );
    }
    let hwnd = state
        .best_hwnd
        .ok_or_else(|| format!("未找到 PID={pid} 的可见主窗口"))?;
    if unsafe { IsIconic(hwnd).as_bool() } {
        return Err(format!("目标窗口 (PID={pid}) 当前处于最小化状态，WGC 无法采集最小化窗口"));
    }
    Ok(hwnd)
}

/// Compute client-area offset relative to the DWM extended frame bounds that WGC captures.
pub fn query_client_area_metrics(hwnd: HWND) -> Result<(i32, i32, u32, u32), String> {
    unsafe {
        let mut client_rect = RECT::default();
        GetClientRect(hwnd, &mut client_rect)
            .map_err(|e| format!("GetClientRect failed: {e}"))?;
        let cw = (client_rect.right - client_rect.left).max(0) as u32;
        let ch = (client_rect.bottom - client_rect.top).max(0) as u32;

        let mut origin = POINT { x: 0, y: 0 };
        if !ClientToScreen(hwnd, &mut origin).as_bool() {
            return Err("ClientToScreen failed".to_string());
        }

        let mut frame_rect = RECT::default();
        let dwm_ok = DwmGetWindowAttribute(
            hwnd,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            (&mut frame_rect as *mut RECT).cast(),
            std::mem::size_of::<RECT>() as u32,
        )
        .is_ok();
        if !dwm_ok {
            GetWindowRect(hwnd, &mut frame_rect)
                .map_err(|e| format!("GetWindowRect failed: {e}"))?;
        }

        let offset_x = origin.x - frame_rect.left;
        let offset_y = origin.y - frame_rect.top;
        Ok((offset_x, offset_y, cw, ch))
    }
}

/// Outbound Windows named pipe server feeding raw video/audio bytes into FFmpeg.
pub struct NamedPipeWriter {
    handle: HANDLE,
    connected: bool,
}

unsafe impl Send for NamedPipeWriter {}

impl NamedPipeWriter {
    pub fn create(pipe_name: &str, out_buffer_bytes: u32) -> Result<Self, String> {
        let wide = to_wide_null(pipe_name);
        let handle = unsafe {
            CreateNamedPipeW(
                PCWSTR(wide.as_ptr()),
                PIPE_ACCESS_OUTBOUND | FILE_FLAG_FIRST_PIPE_INSTANCE,
                PIPE_TYPE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                1,
                out_buffer_bytes,
                65536,
                0,
                None,
            )
        };
        if handle == INVALID_HANDLE_VALUE {
            return Err(format!(
                "CreateNamedPipeW({pipe_name}) failed: {}",
                std::io::Error::last_os_error()
            ));
        }
        Ok(Self {
            handle,
            connected: false,
        })
    }

    pub fn wait_for_client(&mut self) -> Result<(), String> {
        let res = unsafe { ConnectNamedPipe(self.handle, None) };
        match res {
            Ok(()) => {
                self.connected = true;
                Ok(())
            }
            Err(e) if e.code() == ERROR_PIPE_CONNECTED.to_hresult() => {
                self.connected = true;
                Ok(())
            }
            Err(e) => Err(format!("ConnectNamedPipe failed: {e}")),
        }
    }

    pub fn write_all(&mut self, mut buf: &[u8]) -> Result<(), String> {
        while !buf.is_empty() {
            let mut written = 0u32;
            unsafe {
                WriteFile(self.handle, Some(buf), Some(&mut written), None)
                    .map_err(|e| format!("WriteFile to pipe failed: {e}"))?;
            }
            if written == 0 {
                return Err("WriteFile wrote 0 bytes to pipe".to_string());
            }
            buf = &buf[written as usize..];
        }
        Ok(())
    }

    pub fn finish(mut self) {
        self.close_inner();
    }

    fn close_inner(&mut self) {
        if self.handle != INVALID_HANDLE_VALUE && !self.handle.is_invalid() {
            unsafe {
                if self.connected {
                    let _ = FlushFileBuffers(self.handle);
                    let _ = DisconnectNamedPipe(self.handle);
                }
                let _ = CloseHandle(self.handle);
            }
            self.handle = INVALID_HANDLE_VALUE;
            self.connected = false;
        }
    }
}

impl Drop for NamedPipeWriter {
    fn drop(&mut self) {
        self.close_inner();
    }
}

/// Atomically overwrite `dest` with `src` on Windows.
pub fn replace_file_atomic(src: &Path, dest: &Path) -> Result<(), String> {
    let src_w = to_wide_null(src);
    let dest_w = to_wide_null(dest);
    unsafe {
        MoveFileExW(
            PCWSTR(src_w.as_ptr()),
            PCWSTR(dest_w.as_ptr()),
            MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
        )
        .map_err(|e| format!("MoveFileExW failed ({:?} -> {:?}): {e}", src, dest))
    }
}
