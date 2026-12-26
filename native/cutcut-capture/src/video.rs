//! Windows Graphics Capture (WGC) window video pipeline with GPU client-area crop and CFR pacer.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use windows::core::Interface;
use windows::Foundation::TypedEventHandler;
use windows::Graphics::Capture::{
    Direct3D11CaptureFramePool, GraphicsCaptureItem, GraphicsCaptureSession,
};
use windows::Graphics::DirectX::DirectXPixelFormat;
use windows::Graphics::DirectX::Direct3D11::IDirect3DDevice;
use windows::Win32::Foundation::HWND;
use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_HARDWARE, D3D_FEATURE_LEVEL_11_0};
use windows::Win32::Graphics::Direct3D11::{
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Texture2D, D3D11_BOX,
    D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAPPED_SUBRESOURCE,
    D3D11_MAP_READ, D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING,
};
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_SAMPLE_DESC};
use windows::Win32::Graphics::Dxgi::IDXGIDevice;
use windows::Win32::System::WinRT::Direct3D11::{
    CreateDirect3D11DeviceFromDXGIDevice, IDirect3DDxgiInterfaceAccess,
};
use windows::Win32::System::WinRT::Graphics::Capture::IGraphicsCaptureItemInterop;

use crate::cli::{compute_crop_region, CropRegion};
use crate::win_util::{query_client_area_metrics, NamedPipeWriter};

pub struct FrameSlot {
    pub bytes: Vec<u8>,
    pub frame_seq: u64,
}

/// Wrapper allowing COM/WinRT MTA interfaces to move into the serialized WGC callback.
struct SendCom<T>(T);
unsafe impl<T> Send for SendCom<T> {}

struct CallbackGpuState {
    winrt_device: IDirect3DDevice,
    d3d_context: ID3D11DeviceContext,
    staging_tex: ID3D11Texture2D,
    pool_size: windows::Graphics::SizeInt32,
    scratch: Vec<u8>,
}

pub struct WgcVideoSession {
    pub width: u32,
    pub height: u32,
    pub frame_slot: Arc<(Mutex<FrameSlot>, Condvar)>,
    frame_pool: Direct3D11CaptureFramePool,
    session: GraphicsCaptureSession,
    _item: GraphicsCaptureItem,
    event_token: i64,
}

impl WgcVideoSession {
    pub fn start(
        hwnd: HWND,
        capture_cursor: bool,
        hide_border: bool,
        crop_client_area: bool,
    ) -> Result<Self, String> {
        let mut d3d_device: Option<ID3D11Device> = None;
        let mut d3d_context: Option<ID3D11DeviceContext> = None;
        let feature_levels = [D3D_FEATURE_LEVEL_11_0];

        unsafe {
            D3D11CreateDevice(
                None,
                D3D_DRIVER_TYPE_HARDWARE,
                None,
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                Some(&feature_levels),
                D3D11_SDK_VERSION,
                Some(&mut d3d_device),
                None,
                Some(&mut d3d_context),
            )
            .map_err(|e| format!("D3D11CreateDevice failed: {e}"))?;
        }

        let d3d_device = d3d_device.ok_or_else(|| "D3D11 device is null".to_string())?;
        let d3d_context = d3d_context.ok_or_else(|| "D3D11 context is null".to_string())?;
        let dxgi_device: IDXGIDevice = d3d_device
            .cast()
            .map_err(|e| format!("Cast IDXGIDevice failed: {e}"))?;

        let inspectable = unsafe {
            CreateDirect3D11DeviceFromDXGIDevice(&dxgi_device)
                .map_err(|e| format!("CreateDirect3D11DeviceFromDXGIDevice failed: {e}"))?
        };
        let winrt_device: IDirect3DDevice = inspectable
            .cast()
            .map_err(|e| format!("Cast IDirect3DDevice failed: {e}"))?;

        let interop =
            windows::core::factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>()
                .map_err(|e| format!("GraphicsCaptureItem interop factory failed: {e}"))?;
        let item: GraphicsCaptureItem = unsafe {
            interop
                .CreateForWindow(hwnd)
                .map_err(|e| format!("CreateForWindow(HWND) failed: {e}"))?
        };

        let initial_size = item
            .Size()
            .map_err(|e| format!("GraphicsCaptureItem::Size failed: {e}"))?;
        if initial_size.Width < 2 || initial_size.Height < 2 {
            return Err(format!(
                "目标窗口尺寸过小: {}x{}",
                initial_size.Width, initial_size.Height
            ));
        }

        let (off_x, off_y, cw, ch) = query_client_area_metrics(hwnd).unwrap_or((
            0,
            0,
            initial_size.Width as u32,
            initial_size.Height as u32,
        ));
        let crop: CropRegion = compute_crop_region(
            initial_size.Width as u32,
            initial_size.Height as u32,
            off_x,
            off_y,
            cw,
            ch,
            crop_client_area,
        )?;

        let staging_desc = D3D11_TEXTURE2D_DESC {
            Width: crop.width,
            Height: crop.height,
            MipLevels: 1,
            ArraySize: 1,
            Format: DXGI_FORMAT_B8G8R8A8_UNORM,
            SampleDesc: DXGI_SAMPLE_DESC {
                Count: 1,
                Quality: 0,
            },
            Usage: D3D11_USAGE_STAGING,
            BindFlags: 0,
            CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
            MiscFlags: 0,
        };
        let mut staging_tex: Option<ID3D11Texture2D> = None;
        unsafe {
            d3d_device
                .CreateTexture2D(&staging_desc, None, Some(&mut staging_tex))
                .map_err(|e| format!("CreateTexture2D(staging) failed: {e}"))?;
        }
        let staging_tex = staging_tex.ok_or_else(|| "staging texture is null".to_string())?;

        let frame_pool = Direct3D11CaptureFramePool::CreateFreeThreaded(
            &winrt_device,
            DirectXPixelFormat::B8G8R8A8UIntNormalized,
            2,
            initial_size,
        )
        .map_err(|e| format!("CreateFreeThreaded failed: {e}"))?;

        let byte_len = (crop.width as usize) * (crop.height as usize) * 4;
        let frame_slot = Arc::new((
            Mutex::new(FrameSlot {
                bytes: vec![0u8; byte_len],
                frame_seq: 0,
            }),
            Condvar::new(),
        ));

        let cb_slot = Arc::clone(&frame_slot);
        let cb_gpu = Mutex::new(SendCom(CallbackGpuState {
            winrt_device: winrt_device.clone(),
            d3d_context,
            staging_tex,
            pool_size: initial_size,
            scratch: vec![0u8; byte_len],
        }));

        let token = frame_pool
            .FrameArrived(&TypedEventHandler::<
                Direct3D11CaptureFramePool,
                windows::core::IInspectable,
            >::new(move |sender, _| {
                let Some(pool) = sender.as_ref() else {
                    return Ok(());
                };
                let Ok(frame) = pool.TryGetNextFrame() else {
                    return Ok(());
                };
                let Ok(mut gpu_guard) = cb_gpu.lock() else {
                    let _ = frame.Close();
                    return Ok(());
                };
                let gpu = &mut gpu_guard.0;

                if let Ok(content_size) = frame.ContentSize() {
                    if (content_size.Width != gpu.pool_size.Width
                        || content_size.Height != gpu.pool_size.Height)
                        && content_size.Width >= 2
                        && content_size.Height >= 2
                    {
                        let _ = pool.Recreate(
                            &gpu.winrt_device,
                            DirectXPixelFormat::B8G8R8A8UIntNormalized,
                            2,
                            content_size,
                        );
                        gpu.pool_size = content_size;
                    }
                }

                let Ok(surface) = frame.Surface() else {
                    let _ = frame.Close();
                    return Ok(());
                };
                let Ok(access) = surface.cast::<IDirect3DDxgiInterfaceAccess>() else {
                    let _ = frame.Close();
                    return Ok(());
                };
                let Ok(src_tex) = (unsafe { access.GetInterface::<ID3D11Texture2D>() }) else {
                    let _ = frame.Close();
                    return Ok(());
                };

                let mut src_desc = D3D11_TEXTURE2D_DESC::default();
                unsafe {
                    src_tex.GetDesc(&mut src_desc);
                }
                if src_desc.Width == 0 || src_desc.Height == 0 {
                    let _ = frame.Close();
                    return Ok(());
                }

                let src_left = crop.x.min(src_desc.Width.saturating_sub(1));
                let src_top = crop.y.min(src_desc.Height.saturating_sub(1));
                let copy_w = crop.width.min(src_desc.Width.saturating_sub(src_left));
                let copy_h = crop.height.min(src_desc.Height.saturating_sub(src_top));
                if copy_w == 0 || copy_h == 0 {
                    let _ = frame.Close();
                    return Ok(());
                }

                let src_box = D3D11_BOX {
                    left: src_left,
                    top: src_top,
                    front: 0,
                    right: src_left + copy_w,
                    bottom: src_top + copy_h,
                    back: 1,
                };

                unsafe {
                    gpu.d3d_context.CopySubresourceRegion(
                        &gpu.staging_tex,
                        0,
                        0,
                        0,
                        0,
                        &src_tex,
                        0,
                        Some(&src_box),
                    );

                    let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
                    if gpu
                        .d3d_context
                        .Map(&gpu.staging_tex, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                        .is_ok()
                    {
                        let dst_stride = (crop.width as usize) * 4;
                        let copy_bytes = (copy_w as usize) * 4;
                        if copy_w < crop.width || copy_h < crop.height {
                            gpu.scratch.fill(0);
                        }
                        let src_pitch = mapped.RowPitch as usize;
                        let src_base = mapped.pData as *const u8;
                        for row in 0..(copy_h as usize) {
                            let src_row = std::slice::from_raw_parts(
                                src_base.add(row * src_pitch),
                                copy_bytes,
                            );
                            let dst_off = row * dst_stride;
                            gpu.scratch[dst_off..dst_off + copy_bytes].copy_from_slice(src_row);
                        }

                        let (lock, cvar) = &*cb_slot;
                        if let Ok(mut slot) = lock.lock() {
                            std::mem::swap(&mut slot.bytes, &mut gpu.scratch);
                            slot.frame_seq = slot.frame_seq.wrapping_add(1);
                            cvar.notify_all();
                        }
                        gpu.d3d_context.Unmap(&gpu.staging_tex, 0);
                    }
                }

                let _ = frame.Close();
                Ok(())
            }))
            .map_err(|e| format!("FrameArrived registration failed: {e}"))?;

        let session = frame_pool
            .CreateCaptureSession(&item)
            .map_err(|e| format!("CreateCaptureSession failed: {e}"))?;

        if let Err(e) = session.SetIsCursorCaptureEnabled(capture_cursor) {
            eprintln!("[cutcut-capture] warning: SetIsCursorCaptureEnabled failed: {e}");
        }
        if hide_border {
            if let Err(e) = session.SetIsBorderRequired(false) {
                eprintln!("[cutcut-capture] warning: SetIsBorderRequired(false) failed: {e}");
            }
        }

        session
            .StartCapture()
            .map_err(|e| format!("GraphicsCaptureSession::StartCapture failed: {e}"))?;

        // Wait up to 5s for the first real WGC frame before starting FFmpeg / emitting ready.
        let (lock, cvar) = &*frame_slot;
        let guard = lock
            .lock()
            .map_err(|_| "frame slot mutex poisoned".to_string())?;
        let (guard, timeout_res) = cvar
            .wait_timeout_while(guard, Duration::from_secs(5), |slot| slot.frame_seq == 0)
            .map_err(|_| "frame slot condvar poisoned".to_string())?;
        if guard.frame_seq == 0 || timeout_res.timed_out() {
            let _ = session.Close();
            let _ = frame_pool.Close();
            return Err("WGC 启动后 5 秒内未收到首帧画面（窗口可能已最小化或被遮挡）".to_string());
        }
        drop(guard);

        Ok(Self {
            width: crop.width,
            height: crop.height,
            frame_slot,
            frame_pool,
            session,
            _item: item,
            event_token: token.Value,
        })
    }

    pub fn close(self) {
        let _ = self.frame_pool.RemoveFrameArrived(windows::Foundation::EventRegistrationToken {
            Value: self.event_token,
        });
        let _ = self.session.Close();
        let _ = self.frame_pool.Close();
    }
}

pub enum VideoSink {
    Pipe(NamedPipeWriter),
    NullCounter,
}

impl VideoSink {
    fn connect(&mut self) -> Result<(), String> {
        match self {
            Self::Pipe(p) => p.wait_for_client(),
            Self::NullCounter => Ok(()),
        }
    }

    fn write_all(&mut self, data: &[u8]) -> Result<(), String> {
        match self {
            Self::Pipe(p) => p.write_all(data),
            Self::NullCounter => Ok(()),
        }
    }

    fn finish(self) {
        if let Self::Pipe(p) = self {
            p.finish();
        }
    }
}

pub struct VideoCaptureStats {
    pub frames_written: u64,
    pub unique_wgc_frames: u64,
}

/// Pace latest WGC BGRA frames at exact CFR `fps` anchored to shared epoch `t0`.
pub fn run_cfr_video_writer(
    frame_slot: Arc<(Mutex<FrameSlot>, Condvar)>,
    frame_bytes: usize,
    fps: u32,
    mut sink: VideoSink,
    t0: Instant,
    connected_flag: Arc<AtomicBool>,
    stop_flag: Arc<AtomicBool>,
    stop_at: Arc<Mutex<Option<Instant>>>,
) -> Result<VideoCaptureStats, String> {
    sink.connect()?;
    connected_flag.store(true, Ordering::Release);
    if stop_flag.load(Ordering::Acquire) {
        sink.finish();
        return Ok(VideoCaptureStats {
            frames_written: 0,
            unique_wgc_frames: 0,
        });
    }

    let mut local_buf = vec![0u8; frame_bytes];
    let mut frames_written: u64 = 0;
    let mut last_seq: u64 = 0;
    let mut unique_frames: u64 = 0;
    let frame_period_sec = 1.0 / (fps.max(1) as f64);

    loop {
        let target_time = t0 + Duration::from_secs_f64((frames_written as f64) * frame_period_sec);

        loop {
            let now = Instant::now();
            if stop_flag.load(Ordering::Acquire) {
                let end_t = stop_at
                    .lock()
                    .ok()
                    .and_then(|g| *g)
                    .unwrap_or(now);
                if target_time > end_t {
                    sink.finish();
                    return Ok(VideoCaptureStats {
                        frames_written,
                        unique_wgc_frames: unique_frames,
                    });
                }
            }
            if now >= target_time {
                break;
            }
            let remaining = target_time.saturating_duration_since(now);
            if remaining > Duration::from_millis(2) {
                thread::sleep(remaining.min(Duration::from_millis(5)) - Duration::from_millis(1));
            } else {
                thread::yield_now();
            }
        }

        {
            let (lock, _) = &*frame_slot;
            let guard = lock
                .lock()
                .map_err(|_| "frame slot mutex poisoned".to_string())?;
            local_buf.copy_from_slice(&guard.bytes);
            if guard.frame_seq != last_seq {
                last_seq = guard.frame_seq;
                unique_frames += 1;
            }
        }

        sink.write_all(&local_buf)?;
        frames_written += 1;
    }
}
