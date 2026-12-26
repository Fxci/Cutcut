//! cutcut-capture: Native Windows WGC + WASAPI Process Loopback capture CLI.

mod cli;

#[cfg(windows)]
mod audio;
#[cfg(windows)]
mod video;
#[cfg(windows)]
mod win_util;

use std::io::Write;
use std::process::ExitCode;

use crate::cli::{json_escape, parse_cli};
#[cfg(windows)]
use crate::cli::Command;

fn emit_json_line(line: &str) {
    let mut out = std::io::stdout().lock();
    let _ = writeln!(out, "{line}");
    let _ = out.flush();
}

fn emit_error(msg: &str) {
    emit_json_line(&format!(
        "{{\"event\":\"error\",\"message\":\"{}\"}}",
        json_escape(msg)
    ));
}

#[cfg(not(windows))]
fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match parse_cli(&args) {
        Ok(_) => {
            emit_error("cutcut-capture requires Windows (WGC + WASAPI)");
            ExitCode::from(1)
        }
        Err(err) => {
            emit_error(&err);
            ExitCode::from(2)
        }
    }
}

#[cfg(windows)]
fn main() -> ExitCode {
    win_util::init_dpi_awareness();
    let args: Vec<String> = std::env::args().skip(1).collect();
    let cmd = match parse_cli(&args) {
        Ok(c) => c,
        Err(err) => {
            emit_error(&err);
            return ExitCode::from(2);
        }
    };

    match cmd {
        Command::Check(chk) => run_check(chk),
        Command::Record(rec) => match run_record(rec) {
            Ok(()) => ExitCode::SUCCESS,
            Err(err) => {
                emit_error(&err);
                ExitCode::from(1)
            }
        },
    }
}

#[cfg(windows)]
fn run_check(chk: cli::CheckArgs) -> ExitCode {
    let build = win_util::get_windows_build();
    let wgc_ok = build >= cli::MIN_WGC_BUILD;
    let cursor_ok = build >= cli::MIN_CURSOR_BUILD;
    let loopback_ok = build >= cli::MIN_PROCESS_LOOPBACK_BUILD;
    let border_ok = build >= cli::MIN_PROCESS_LOOPBACK_BUILD;

    let resolved_pid = chk
        .pid
        .or_else(|| chk.process_name.as_deref().and_then(|n| win_util::find_pid_by_name(n).ok()));
    let resolved_hwnd = resolved_pid.and_then(|pid| win_util::find_main_window_for_pid(pid).ok());

    let audio_ok = match chk.audio_mode {
        cli::AudioMode::ProcessLoopback => loopback_ok,
        cli::AudioMode::None => true,
    };
    let ok = wgc_ok && audio_ok;

    let pid_json = resolved_pid
        .map(|p| p.to_string())
        .unwrap_or_else(|| "null".to_string());
    let hwnd_json = resolved_hwnd
        .map(|h| (h.0 as usize).to_string())
        .unwrap_or_else(|| "null".to_string());

    emit_json_line(&format!(
        "{{\"ok\":{ok},\"windows_build\":{build},\"wgc_supported\":{wgc_ok},\
\"cursor_toggle_supported\":{cursor_ok},\"border_toggle_supported\":{border_ok},\
\"process_loopback_supported\":{loopback_ok},\"target_pid\":{pid_json},\"target_hwnd\":{hwnd_json}}}"
    ));

    if ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

#[cfg(windows)]
fn run_record(rec: cli::RecordArgs) -> Result<(), String> {
    use std::io::BufRead;
    use std::os::windows::process::CommandExt;
    use std::process::{Command as ProcCommand, Stdio};
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::{mpsc, Arc, Mutex};
    use std::thread;
    use std::time::{Duration, Instant};

    use windows::Win32::System::WinRT::{RoInitialize, RoUninitialize, RO_INIT_MULTITHREADED};

    const CREATE_NO_WINDOW: u32 = 0x0800_0000;

    let build = win_util::get_windows_build();
    if build < cli::MIN_WGC_BUILD {
        return Err(format!(
            "当前 Windows Build {build} 不支持 Windows Graphics Capture（需要 >= {}）",
            cli::MIN_WGC_BUILD
        ));
    }
    if rec.audio_mode == cli::AudioMode::ProcessLoopback && build < cli::MIN_PROCESS_LOOPBACK_BUILD
    {
        return Err(format!(
            "当前 Windows Build {build} 不支持 WASAPI 进程回环音频（需要 >= {}）",
            cli::MIN_PROCESS_LOOPBACK_BUILD
        ));
    }

    let pid = match rec.pid {
        Some(p) => p,
        None => win_util::find_pid_by_name(&rec.process_name)?,
    };
    let hwnd = win_util::find_main_window_for_pid(pid)?;

    if let Some(parent) = rec.output.parent() {
        if !parent.as_os_str().is_empty() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("无法创建输出目录 {:?}: {e}", parent))?;
        }
    }

    let ro_ok = unsafe { RoInitialize(RO_INIT_MULTITHREADED).is_ok() };
    let _timer_guard = win_util::HighResTimerGuard::new();

    let result = (|| -> Result<(), String> {
        let wgc = video::WgcVideoSession::start(
            hwnd,
            rec.capture_cursor,
            rec.hide_border,
            rec.crop_client_area,
        )?;
        let out_w = wgc.width;
        let out_h = wgc.height;
        let frame_bytes = (out_w as usize) * (out_h as usize) * 4;

        let nonce = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let self_pid = std::process::id();
        let vid_pipe_name = format!(r"\\.\pipe\cutcut_vid_{self_pid}_{nonce}");
        let aud_pipe_name = format!(r"\\.\pipe\cutcut_aud_{self_pid}_{nonce}");

        let part_path = cli::make_part_path(&rec.output);
        if !rec.raw_smoke_test && part_path.exists() {
            let _ = std::fs::remove_file(&part_path);
        }

        let use_audio = rec.audio_mode == cli::AudioMode::ProcessLoopback;

        let (vid_sink, aud_sink, mut ffmpeg_child) = if rec.raw_smoke_test {
            (
                video::VideoSink::NullCounter,
                if use_audio {
                    Some(audio::AudioSink::NullCounter)
                } else {
                    None
                },
                None,
            )
        } else {
            let vid_pipe = win_util::NamedPipeWriter::create(&vid_pipe_name, 16 * 1024 * 1024)?;
            let aud_pipe = if use_audio {
                Some(win_util::NamedPipeWriter::create(
                    &aud_pipe_name,
                    1024 * 1024,
                )?)
            } else {
                None
            };

            let ff_args = cli::build_ffmpeg_args(
                &rec,
                out_w,
                out_h,
                &vid_pipe_name,
                if use_audio {
                    Some(aud_pipe_name.as_str())
                } else {
                    None
                },
                &part_path,
            );

            let child = ProcCommand::new(&rec.ffmpeg)
                .args(&ff_args)
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::inherit())
                .creation_flags(CREATE_NO_WINDOW)
                .spawn()
                .map_err(|e| format!("启动 FFmpeg ({}) 失败: {e}", rec.ffmpeg))?;

            (
                video::VideoSink::Pipe(vid_pipe),
                aud_pipe.map(audio::AudioSink::Pipe),
                Some(child),
            )
        };

        let t0 = Instant::now();
        let stop_flag = Arc::new(AtomicBool::new(false));
        let stop_at: Arc<Mutex<Option<Instant>>> = Arc::new(Mutex::new(None));
        let vid_connected = Arc::new(AtomicBool::new(false));
        let aud_connected = Arc::new(AtomicBool::new(false));

        let audio_handle = if let Some(sink) = aud_sink {
            let (ready_tx, ready_rx) = mpsc::channel();
            let conn_c = Arc::clone(&aud_connected);
            let stop_c = Arc::clone(&stop_flag);
            let stop_at_c = Arc::clone(&stop_at);
            let handle = thread::spawn(move || {
                audio::run_process_loopback_thread(
                    pid, sink, t0, conn_c, stop_c, stop_at_c, ready_tx,
                )
            });

            match ready_rx.recv_timeout(Duration::from_secs(6)) {
                Ok(Ok(())) => Some(handle),
                Ok(Err(e)) => {
                    stop_flag.store(true, Ordering::Release);
                    if let Some(mut c) = ffmpeg_child.take() {
                        let _ = c.kill();
                        let _ = c.wait();
                    }
                    let _ = std::fs::remove_file(&part_path);
                    wgc.close();
                    return Err(e);
                }
                Err(_) => {
                    stop_flag.store(true, Ordering::Release);
                    if let Some(mut c) = ffmpeg_child.take() {
                        let _ = c.kill();
                        let _ = c.wait();
                    }
                    let _ = std::fs::remove_file(&part_path);
                    wgc.close();
                    return Err("WASAPI 进程音频回环初始化超时".to_string());
                }
            }
        } else {
            None
        };

        let video_slot = Arc::clone(&wgc.frame_slot);
        let vid_conn = Arc::clone(&vid_connected);
        let vid_stop = Arc::clone(&stop_flag);
        let vid_stop_at = Arc::clone(&stop_at);
        let fps = rec.fps;
        let video_handle = thread::spawn(move || {
            video::run_cfr_video_writer(
                video_slot,
                frame_bytes,
                fps,
                vid_sink,
                t0,
                vid_conn,
                vid_stop,
                vid_stop_at,
            )
        });

        let hwnd_val = hwnd.0 as usize;
        emit_json_line(&format!(
            "{{\"event\":\"ready\",\"pid\":{pid},\"hwnd\":{hwnd_val},\"width\":{out_w},\
\"height\":{out_h},\"audio\":\"{}\",\"sample_rate\":{},\"channels\":{}}}",
            rec.audio_mode.as_str(),
            audio::AUDIO_SAMPLE_RATE,
            audio::AUDIO_CHANNELS
        ));

        // Watch stdin for "stop" / EOF in a background thread so max_duration_sec also works.
        let stdin_stop = Arc::clone(&stop_flag);
        let stdin_stop_at = Arc::clone(&stop_at);
        thread::spawn(move || {
            let stdin = std::io::stdin();
            let mut line = String::new();
            let mut reader = stdin.lock();
            loop {
                line.clear();
                match reader.read_line(&mut line) {
                    Ok(0) => break, // EOF
                    Ok(_) => {
                        if line.trim().eq_ignore_ascii_case("stop")
                            || line.trim().eq_ignore_ascii_case("quit")
                        {
                            break;
                        }
                    }
                    Err(_) => break,
                }
            }
            if let Ok(mut g) = stdin_stop_at.lock() {
                g.get_or_insert_with(Instant::now);
            }
            stdin_stop.store(true, Ordering::Release);
        });

        // Wait until stop is triggered (by stdin or max_duration_sec) or FFmpeg dies unexpectedly.
        loop {
            if stop_flag.load(Ordering::Acquire) {
                break;
            }
            if let Some(max_sec) = rec.max_duration_sec {
                if t0.elapsed().as_secs_f64() >= max_sec {
                    if let Ok(mut g) = stop_at.lock() {
                        g.get_or_insert_with(Instant::now);
                    }
                    stop_flag.store(true, Ordering::Release);
                    break;
                }
            }
            if let Some(child) = ffmpeg_child.as_mut() {
                if let Ok(Some(status)) = child.try_wait() {
                    if let Ok(mut g) = stop_at.lock() {
                        g.get_or_insert_with(Instant::now);
                    }
                    stop_flag.store(true, Ordering::Release);
                    eprintln!("[cutcut-capture] FFmpeg exited early with {status}");
                    break;
                }
            }
            thread::sleep(Duration::from_millis(15));
        }

        // Unblock any ConnectNamedPipe wait if FFmpeg crashed before opening both pipes.
        if !rec.raw_smoke_test {
            if !vid_connected.load(Ordering::Acquire) {
                let _ = std::fs::OpenOptions::new().read(true).open(&vid_pipe_name);
            }
            if use_audio && !aud_connected.load(Ordering::Acquire) {
                let _ = std::fs::OpenOptions::new().read(true).open(&aud_pipe_name);
            }
        }

        let vid_res = video_handle
            .join()
            .map_err(|_| "video writer thread panicked".to_string())?;
        let aud_res = match audio_handle {
            Some(h) => Some(
                h.join()
                    .map_err(|_| "audio writer thread panicked".to_string())?,
            ),
            None => None,
        };

        wgc.close();

        if let Some(mut child) = ffmpeg_child {
            let status = child
                .wait()
                .map_err(|e| format!("等待 FFmpeg 退出失败: {e}"))?;
            if !status.success() {
                let _ = std::fs::remove_file(&part_path);
                return Err(format!("FFmpeg 编码退出失败: {status}"));
            }
            let vid_stats = match vid_res {
                Ok(s) => s,
                Err(e) => {
                    let _ = std::fs::remove_file(&part_path);
                    return Err(e);
                }
            };
            let aud_bytes = match aud_res {
                Some(Ok(s)) => s.total_bytes,
                Some(Err(e)) => {
                    let _ = std::fs::remove_file(&part_path);
                    return Err(e);
                }
                None => 0,
            };
            win_util::replace_file_atomic(&part_path, &rec.output)?;
            let duration_sec = t0.elapsed().as_secs_f64();
            let out_str = json_escape(&rec.output.to_string_lossy());
            emit_json_line(&format!(
                "{{\"event\":\"stopped\",\"output\":\"{out_str}\",\"frames\":{},\
\"unique_wgc_frames\":{},\"audio_bytes\":{},\"duration_sec\":{:.3}}}",
                vid_stats.frames_written, vid_stats.unique_wgc_frames, aud_bytes, duration_sec
            ));
            return Ok(());
        }

        let vid_stats = vid_res?;
        let aud_bytes = match aud_res {
            Some(Ok(s)) => s.total_bytes,
            Some(Err(e)) => return Err(e),
            None => 0,
        };

        let duration_sec = t0.elapsed().as_secs_f64();
        let out_str = json_escape(&rec.output.to_string_lossy());
        emit_json_line(&format!(
            "{{\"event\":\"stopped\",\"output\":\"{out_str}\",\"frames\":{},\
\"unique_wgc_frames\":{},\"audio_bytes\":{},\"duration_sec\":{:.3}}}",
            vid_stats.frames_written, vid_stats.unique_wgc_frames, aud_bytes, duration_sec
        ));
        Ok(())
    })();

    if ro_ok {
        unsafe {
            RoUninitialize();
        }
    }

    result
}
