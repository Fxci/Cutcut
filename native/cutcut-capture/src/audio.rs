//! WASAPI Process Loopback audio capture with QPC wall-clock silence pacing.

use std::mem::size_of;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use windows::core::{implement, IUnknown, Interface, HRESULT, PROPVARIANT};
use windows::Win32::Media::Audio::{
    ActivateAudioInterfaceAsync, IActivateAudioInterfaceAsyncOperation,
    IActivateAudioInterfaceCompletionHandler, IActivateAudioInterfaceCompletionHandler_Impl,
    IAudioCaptureClient, IAudioClient, AUDCLNT_BUFFERFLAGS_SILENT, AUDCLNT_SHAREMODE_SHARED,
    AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM, AUDCLNT_STREAMFLAGS_LOOPBACK,
    AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY, AUDIOCLIENT_ACTIVATION_PARAMS,
    AUDIOCLIENT_ACTIVATION_PARAMS_0, AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
    AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS, PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE,
    VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK, WAVEFORMATEX, WAVE_FORMAT_PCM,
};
use windows::Win32::System::Com::{CoInitializeEx, CoUninitialize, COINIT_MULTITHREADED};
use windows::Win32::System::Variant::VT_BLOB;

use crate::win_util::NamedPipeWriter;

pub const AUDIO_SAMPLE_RATE: u32 = 48_000;
pub const AUDIO_CHANNELS: u16 = 2;
pub const AUDIO_BITS_PER_SAMPLE: u16 = 16;
pub const AUDIO_BYTES_PER_FRAME: usize =
    (AUDIO_CHANNELS as usize) * ((AUDIO_BITS_PER_SAMPLE as usize) / 8);

const SILENCE_GAP_THRESHOLD_FRAMES: u64 = 960; // 20ms at 48kHz
const SILENCE_CHUNK_FRAMES: usize = 4800; // 100ms chunk

#[implement(IActivateAudioInterfaceCompletionHandler)]
struct ActivationHandler {
    sender: Mutex<Option<mpsc::Sender<windows::core::Result<IUnknown>>>>,
}

impl IActivateAudioInterfaceCompletionHandler_Impl for ActivationHandler_Impl {
    fn ActivateCompleted(
        &self,
        operation: Option<&IActivateAudioInterfaceAsyncOperation>,
    ) -> windows::core::Result<()> {
        let sender = self
            .sender
            .lock()
            .ok()
            .and_then(|mut g| g.take());
        let Some(tx) = sender else {
            return Ok(());
        };

        let Some(op) = operation else {
            let _ = tx.send(Err(windows::core::Error::from(HRESULT(-1))));
            return Ok(());
        };

        let mut hr = HRESULT(0);
        let mut unknown: Option<IUnknown> = None;
        let call_res = unsafe { op.GetActivateResult(&mut hr, &mut unknown) };
        if let Err(e) = call_res {
            let _ = tx.send(Err(e));
            return Ok(());
        }
        if let Err(e) = hr.ok() {
            let _ = tx.send(Err(e));
            return Ok(());
        }
        match unknown {
            Some(unk) => {
                let _ = tx.send(Ok(unk));
            }
            None => {
                let _ = tx.send(Err(windows::core::Error::from(HRESULT(-1))));
            }
        }
        Ok(())
    }
}

fn activate_process_loopback_client(target_pid: u32) -> Result<IAudioClient, String> {
    let mut activation_params = AUDIOCLIENT_ACTIVATION_PARAMS {
        ActivationType: AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
        Anonymous: AUDIOCLIENT_ACTIVATION_PARAMS_0 {
            ProcessLoopbackParams: AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS {
                TargetProcessId: target_pid,
                ProcessLoopbackMode: PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE,
            },
        },
    };

    #[repr(C)]
    struct RawBlobPropVariant {
        vt: u16,
        w_reserved1: u16,
        w_reserved2: u16,
        w_reserved3: u16,
        cb_size: u32,
        _pad: u32,
        p_blob_data: *mut u8,
    }
    const _: () = assert!(size_of::<RawBlobPropVariant>() == size_of::<PROPVARIANT>());

    // Non-owning VT_BLOB PROPVARIANT layout so PropVariantClear never frees stack memory.
    let raw_propvar = RawBlobPropVariant {
        vt: VT_BLOB.0,
        w_reserved1: 0,
        w_reserved2: 0,
        w_reserved3: 0,
        cb_size: size_of::<AUDIOCLIENT_ACTIVATION_PARAMS>() as u32,
        _pad: 0,
        p_blob_data: (&mut activation_params as *mut AUDIOCLIENT_ACTIVATION_PARAMS).cast(),
    };

    let (tx, rx) = mpsc::channel();
    let handler: IActivateAudioInterfaceCompletionHandler = ActivationHandler {
        sender: Mutex::new(Some(tx)),
    }
    .into();

    let _async_op = unsafe {
        ActivateAudioInterfaceAsync(
            VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
            &IAudioClient::IID,
            Some((&raw_propvar as *const RawBlobPropVariant).cast::<PROPVARIANT>()),
            &handler,
        )
        .map_err(|e| format!("ActivateAudioInterfaceAsync failed: {e}"))?
    };

    let unknown = rx
        .recv_timeout(Duration::from_secs(5))
        .map_err(|_| "WASAPI Process Loopback activation timed out".to_string())?
        .map_err(|e| format!("WASAPI Process Loopback activation error: {e}"))?;

    unknown
        .cast::<IAudioClient>()
        .map_err(|e| format!("Failed to cast IAudioClient: {e}"))
}

pub enum AudioSink {
    Pipe(NamedPipeWriter),
    NullCounter,
}

impl AudioSink {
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

pub struct AudioCaptureStats {
    pub total_bytes: u64,
}

/// Run WASAPI Process Loopback capture for `target_pid`, synchronized to shared epoch `t0`.
pub fn run_process_loopback_thread(
    target_pid: u32,
    mut sink: AudioSink,
    t0: Instant,
    connected_flag: Arc<AtomicBool>,
    stop_flag: Arc<AtomicBool>,
    stop_at: Arc<Mutex<Option<Instant>>>,
    ready_tx: mpsc::Sender<Result<(), String>>,
) -> Result<AudioCaptureStats, String> {
    let com_ok = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED).is_ok() };

    let run_result = (|| -> Result<AudioCaptureStats, String> {
        let client = match activate_process_loopback_client(target_pid) {
            Ok(c) => c,
            Err(e) => {
                let _ = ready_tx.send(Err(e.clone()));
                return Err(e);
            }
        };

        let wfx = WAVEFORMATEX {
            wFormatTag: WAVE_FORMAT_PCM as u16,
            nChannels: AUDIO_CHANNELS,
            nSamplesPerSec: AUDIO_SAMPLE_RATE,
            nAvgBytesPerSec: AUDIO_SAMPLE_RATE * (AUDIO_BYTES_PER_FRAME as u32),
            nBlockAlign: AUDIO_BYTES_PER_FRAME as u16,
            wBitsPerSample: AUDIO_BITS_PER_SAMPLE,
            cbSize: 0,
        };

        let stream_flags = AUDCLNT_STREAMFLAGS_LOOPBACK
            | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
            | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY;
        let buffer_duration_hns: i64 = 1_000_000; // 100 ms

        if let Err(e) = unsafe {
            client.Initialize(
                AUDCLNT_SHAREMODE_SHARED,
                stream_flags,
                buffer_duration_hns,
                0,
                &wfx,
                None,
            )
        } {
            let msg = format!("IAudioClient::Initialize failed: {e}");
            let _ = ready_tx.send(Err(msg.clone()));
            return Err(msg);
        }

        let capture: IAudioCaptureClient = match unsafe { client.GetService() } {
            Ok(c) => c,
            Err(e) => {
                let msg = format!("IAudioClient::GetService(IAudioCaptureClient) failed: {e}");
                let _ = ready_tx.send(Err(msg.clone()));
                return Err(msg);
            }
        };

        if let Err(e) = unsafe { client.Start() } {
            let msg = format!("IAudioClient::Start failed: {e}");
            let _ = ready_tx.send(Err(msg.clone()));
            return Err(msg);
        }

        // Notify main thread that WASAPI process loopback initialized cleanly before connecting pipe.
        let _ = ready_tx.send(Ok(()));

        sink.connect()?;
        connected_flag.store(true, Ordering::Release);
        if stop_flag.load(Ordering::Acquire) {
            let _ = unsafe { client.Stop() };
            sink.finish();
            return Ok(AudioCaptureStats { total_bytes: 0 });
        }

        let silence_buf = vec![0u8; SILENCE_CHUNK_FRAMES * AUDIO_BYTES_PER_FRAME];
        let mut written_frames: u64 = 0;

        let write_silence = |sink: &mut AudioSink, mut frames: u64, written: &mut u64| -> Result<(), String> {
            while frames > 0 {
                let chunk = (frames as usize).min(SILENCE_CHUNK_FRAMES);
                sink.write_all(&silence_buf[..chunk * AUDIO_BYTES_PER_FRAME])?;
                *written += chunk as u64;
                frames -= chunk as u64;
            }
            Ok(())
        };

        loop {
            let mut read_any = false;
            loop {
                let packet_len = unsafe {
                    capture
                        .GetNextPacketSize()
                        .map_err(|e| format!("GetNextPacketSize failed: {e}"))?
                };
                if packet_len == 0 {
                    break;
                }
                read_any = true;

                let mut data_ptr: *mut u8 = std::ptr::null_mut();
                let mut num_frames: u32 = 0;
                let mut flags: u32 = 0;
                unsafe {
                    capture
                        .GetBuffer(&mut data_ptr, &mut num_frames, &mut flags, None, None)
                        .map_err(|e| format!("IAudioCaptureClient::GetBuffer failed: {e}"))?;
                }

                let frames_u64 = num_frames as u64;
                let write_res = if num_frames == 0 {
                    Ok(())
                } else if (flags & (AUDCLNT_BUFFERFLAGS_SILENT.0 as u32)) != 0 || data_ptr.is_null() {
                    write_silence(&mut sink, frames_u64, &mut written_frames)
                } else {
                    let byte_len = (num_frames as usize) * AUDIO_BYTES_PER_FRAME;
                    let slice = unsafe { std::slice::from_raw_parts(data_ptr, byte_len) };
                    let r = sink.write_all(slice);
                    if r.is_ok() {
                        written_frames += frames_u64;
                    }
                    r
                };

                let _ = unsafe { capture.ReleaseBuffer(num_frames) };
                write_res?;
            }

            let now = Instant::now();
            let elapsed_sec = now.saturating_duration_since(t0).as_secs_f64();
            let expected_frames = (elapsed_sec * (AUDIO_SAMPLE_RATE as f64)).round() as u64;

            if expected_frames > written_frames.saturating_add(SILENCE_GAP_THRESHOLD_FRAMES) {
                let gap = expected_frames - written_frames;
                write_silence(&mut sink, gap, &mut written_frames)?;
            }

            if stop_flag.load(Ordering::Acquire) {
                let end_t = stop_at
                    .lock()
                    .ok()
                    .and_then(|g| *g)
                    .unwrap_or_else(Instant::now);
                let final_sec = end_t.saturating_duration_since(t0).as_secs_f64();
                let final_frames = (final_sec * (AUDIO_SAMPLE_RATE as f64)).round() as u64;
                if final_frames > written_frames {
                    let _ = write_silence(&mut sink, final_frames - written_frames, &mut written_frames);
                }
                break;
            }

            if !read_any {
                thread::sleep(Duration::from_millis(8));
            }
        }

        let _ = unsafe { client.Stop() };
        sink.finish();

        Ok(AudioCaptureStats {
            total_bytes: written_frames * (AUDIO_BYTES_PER_FRAME as u64),
        })
    })();

    if com_ok {
        unsafe {
            CoUninitialize();
        }
    }

    run_result
}
