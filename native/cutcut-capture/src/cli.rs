#![cfg_attr(not(windows), allow(dead_code))]
//! CLI argument parsing, crop math, FFmpeg command construction, and JSON event formatting.

use std::path::{Path, PathBuf};

pub const MIN_WGC_BUILD: u32 = 18362;
pub const MIN_CURSOR_BUILD: u32 = 19041;
pub const MIN_PROCESS_LOOPBACK_BUILD: u32 = 20348;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AudioMode {
    ProcessLoopback,
    None,
}

impl AudioMode {
    pub fn parse(raw: &str) -> Result<Self, String> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "process_loopback" | "process-loopback" => Ok(Self::ProcessLoopback),
            "none" | "off" | "disabled" => Ok(Self::None),
            other => Err(format!(
                "unsupported --audio-mode '{other}' (expected process_loopback or none)"
            )),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::ProcessLoopback => "process_loopback",
            Self::None => "none",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CheckArgs {
    pub audio_mode: AudioMode,
    pub pid: Option<u32>,
    pub process_name: Option<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct RecordArgs {
    pub output: PathBuf,
    pub ffmpeg: String,
    pub pid: Option<u32>,
    pub process_name: String,
    pub fps: u32,
    pub encoder: String,
    pub nvenc_preset: String,
    pub cq: u32,
    pub crf: u32,
    pub audio_mode: AudioMode,
    pub audio_bitrate: String,
    pub capture_cursor: bool,
    pub hide_border: bool,
    pub crop_client_area: bool,
    pub max_duration_sec: Option<f64>,
    pub raw_smoke_test: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub enum Command {
    Check(CheckArgs),
    Record(RecordArgs),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CropRegion {
    pub x: u32,
    pub y: u32,
    pub width: u32,
    pub height: u32,
}

fn parse_bool(flag: &str, raw: &str) -> Result<bool, String> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "1" | "true" | "yes" | "on" => Ok(true),
        "0" | "false" | "no" | "off" => Ok(false),
        other => Err(format!("invalid boolean for {flag}: '{other}'")),
    }
}

fn next_value(args: &[String], idx: &mut usize, flag: &str) -> Result<String, String> {
    *idx += 1;
    args.get(*idx)
        .cloned()
        .ok_or_else(|| format!("missing value for {flag}"))
}

pub fn parse_cli(args: &[String]) -> Result<Command, String> {
    let sub = args
        .first()
        .map(String::as_str)
        .ok_or_else(|| "usage: cutcut-capture <check|record> [options]".to_string())?;

    match sub {
        "check" => {
            let mut audio_mode = AudioMode::ProcessLoopback;
            let mut pid = None;
            let mut process_name = None;
            let mut i = 1;
            while i < args.len() {
                match args[i].as_str() {
                    "--audio-mode" => {
                        let v = next_value(args, &mut i, "--audio-mode")?;
                        audio_mode = AudioMode::parse(&v)?;
                    }
                    "--pid" => {
                        let v = next_value(args, &mut i, "--pid")?;
                        pid = Some(
                            v.parse::<u32>()
                                .map_err(|_| format!("invalid --pid: '{v}'"))?,
                        );
                    }
                    "--process-name" => {
                        process_name = Some(next_value(args, &mut i, "--process-name")?);
                    }
                    other => return Err(format!("unknown check option: {other}")),
                }
                i += 1;
            }
            Ok(Command::Check(CheckArgs {
                audio_mode,
                pid,
                process_name,
            }))
        }
        "record" => {
            let mut output: Option<PathBuf> = None;
            let mut ffmpeg = "ffmpeg".to_string();
            let mut pid = None;
            let mut process_name = "cs2.exe".to_string();
            let mut fps = 60u32;
            let mut encoder = "h264_nvenc".to_string();
            let mut nvenc_preset = "p6".to_string();
            let mut cq = 19u32;
            let mut crf = 18u32;
            let mut audio_mode = AudioMode::ProcessLoopback;
            let mut audio_bitrate = "256k".to_string();
            let mut capture_cursor = false;
            let mut hide_border = true;
            let mut crop_client_area = true;
            let mut max_duration_sec: Option<f64> = None;
            let mut raw_smoke_test = false;

            let mut i = 1;
            while i < args.len() {
                let flag = args[i].as_str();
                match flag {
                    "--output" => output = Some(PathBuf::from(next_value(args, &mut i, flag)?)),
                    "--ffmpeg" => ffmpeg = next_value(args, &mut i, flag)?,
                    "--pid" => {
                        let v = next_value(args, &mut i, flag)?;
                        pid = Some(
                            v.parse::<u32>()
                                .map_err(|_| format!("invalid --pid: '{v}'"))?,
                        );
                    }
                    "--process-name" => process_name = next_value(args, &mut i, flag)?,
                    "--fps" => {
                        let v = next_value(args, &mut i, flag)?;
                        fps = v
                            .parse::<u32>()
                            .map_err(|_| format!("invalid --fps: '{v}'"))?;
                        if fps == 0 || fps > 240 {
                            return Err(format!("--fps must be 1..=240, got {fps}"));
                        }
                    }
                    "--encoder" => encoder = next_value(args, &mut i, flag)?,
                    "--nvenc-preset" => nvenc_preset = next_value(args, &mut i, flag)?,
                    "--cq" => {
                        let v = next_value(args, &mut i, flag)?;
                        cq = v.parse::<u32>().map_err(|_| format!("invalid --cq: '{v}'"))?;
                    }
                    "--crf" => {
                        let v = next_value(args, &mut i, flag)?;
                        crf = v
                            .parse::<u32>()
                            .map_err(|_| format!("invalid --crf: '{v}'"))?;
                    }
                    "--audio-mode" => {
                        let v = next_value(args, &mut i, flag)?;
                        audio_mode = AudioMode::parse(&v)?;
                    }
                    "--audio-bitrate" => audio_bitrate = next_value(args, &mut i, flag)?,
                    "--cursor" => {
                        let v = next_value(args, &mut i, flag)?;
                        capture_cursor = parse_bool(flag, &v)?;
                    }
                    "--hide-border" => {
                        let v = next_value(args, &mut i, flag)?;
                        hide_border = parse_bool(flag, &v)?;
                    }
                    "--crop-client-area" => {
                        let v = next_value(args, &mut i, flag)?;
                        crop_client_area = parse_bool(flag, &v)?;
                    }
                    "--max-duration-sec" => {
                        let v = next_value(args, &mut i, flag)?;
                        let parsed = v
                            .parse::<f64>()
                            .map_err(|_| format!("invalid --max-duration-sec: '{v}'"))?;
                        if parsed > 0.0 {
                            max_duration_sec = Some(parsed);
                        }
                    }
                    "--smoke-no-ffmpeg" => {
                        raw_smoke_test = true;
                    }
                    other => return Err(format!("unknown record option: {other}")),
                }
                i += 1;
            }

            let output = output.ok_or_else(|| "missing required --output <path>".to_string())?;
            Ok(Command::Record(RecordArgs {
                output,
                ffmpeg,
                pid,
                process_name,
                fps,
                encoder,
                nvenc_preset,
                cq,
                crf,
                audio_mode,
                audio_bitrate,
                capture_cursor,
                hide_border,
                crop_client_area,
                max_duration_sec,
                raw_smoke_test,
            }))
        }
        other => Err(format!("unknown subcommand '{other}' (expected check or record)")),
    }
}

/// Compute an even-dimension crop region clamped within `(tex_w, tex_h)`.
pub fn compute_crop_region(
    tex_w: u32,
    tex_h: u32,
    offset_x: i32,
    offset_y: i32,
    client_w: u32,
    client_h: u32,
    crop_client_area: bool,
) -> Result<CropRegion, String> {
    if tex_w < 2 || tex_h < 2 {
        return Err(format!("captured texture too small: {tex_w}x{tex_h}"));
    }

    let (x, y, raw_w, raw_h) = if crop_client_area && client_w >= 2 && client_h >= 2 {
        let cx = offset_x.max(0) as u32;
        let cy = offset_y.max(0) as u32;
        let x = cx.min(tex_w.saturating_sub(2));
        let y = cy.min(tex_h.saturating_sub(2));
        let w = client_w.min(tex_w.saturating_sub(x));
        let h = client_h.min(tex_h.saturating_sub(y));
        (x, y, w, h)
    } else {
        (0, 0, tex_w, tex_h)
    };

    // yuv420p / NVENC require even width and height.
    let width = raw_w & !1;
    let height = raw_h & !1;
    if width < 2 || height < 2 {
        return Err(format!("cropped dimensions too small: {width}x{height}"));
    }

    Ok(CropRegion {
        x,
        y,
        width,
        height,
    })
}

pub fn make_part_path(output: &Path) -> PathBuf {
    let fname = output
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("clip.mp4");
    output.with_file_name(format!(".{fname}.part"))
}

pub fn build_ffmpeg_args(
    args: &RecordArgs,
    width: u32,
    height: u32,
    video_pipe: &str,
    audio_pipe: Option<&str>,
    part_output: &Path,
) -> Vec<String> {
    let fps_str = args.fps.to_string();
    let mut cmd = vec![
        "-hide_banner".to_string(),
        "-loglevel".to_string(),
        "warning".to_string(),
        "-y".to_string(),
        "-f".to_string(),
        "rawvideo".to_string(),
        "-pix_fmt".to_string(),
        "bgra".to_string(),
        "-video_size".to_string(),
        format!("{width}x{height}"),
        "-framerate".to_string(),
        fps_str.clone(),
        "-i".to_string(),
        video_pipe.to_string(),
    ];

    if let Some(ap) = audio_pipe {
        cmd.extend([
            "-f".to_string(),
            "s16le".to_string(),
            "-ar".to_string(),
            "48000".to_string(),
            "-ac".to_string(),
            "2".to_string(),
            "-i".to_string(),
            ap.to_string(),
        ]);
    }

    cmd.extend(["-map".to_string(), "0:v:0".to_string()]);
    if audio_pipe.is_some() {
        cmd.extend(["-map".to_string(), "1:a:0".to_string()]);
    }

    if args.encoder.ends_with("_nvenc") {
        cmd.extend([
            "-c:v".to_string(),
            args.encoder.clone(),
            "-preset".to_string(),
            args.nvenc_preset.clone(),
            "-rc".to_string(),
            "vbr".to_string(),
            "-cq".to_string(),
            args.cq.to_string(),
            "-b:v".to_string(),
            "0".to_string(),
            "-pix_fmt".to_string(),
            "yuv420p".to_string(),
        ]);
    } else {
        cmd.extend([
            "-c:v".to_string(),
            args.encoder.clone(),
            "-preset".to_string(),
            "veryfast".to_string(),
            "-crf".to_string(),
            args.crf.to_string(),
            "-pix_fmt".to_string(),
            "yuv420p".to_string(),
        ]);
    }

    cmd.extend(["-r".to_string(), fps_str]);

    if audio_pipe.is_some() {
        cmd.extend([
            "-c:a".to_string(),
            "aac".to_string(),
            "-b:a".to_string(),
            args.audio_bitrate.clone(),
        ]);
    }

    cmd.extend([
        "-movflags".to_string(),
        "+faststart".to_string(),
        "-f".to_string(),
        "mp4".to_string(),
        part_output.to_string_lossy().into_owned(),
    ]);

    cmd
}

pub fn json_escape(input: &str) -> String {
    let mut out = String::with_capacity(input.len() + 4);
    for ch in input.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn vec_s(items: &[&str]) -> Vec<String> {
        items.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn parse_check_and_record_args() {
        let cmd = parse_cli(&vec_s(&[
            "check",
            "--audio-mode",
            "process_loopback",
            "--pid",
            "1234",
        ]))
        .unwrap();
        assert_eq!(
            cmd,
            Command::Check(CheckArgs {
                audio_mode: AudioMode::ProcessLoopback,
                pid: Some(1234),
                process_name: None,
            })
        );

        let rec = parse_cli(&vec_s(&[
            "record",
            "--output",
            r"D:\video\clip01.mp4",
            "--ffmpeg",
            "ffmpeg.exe",
            "--fps",
            "60",
            "--encoder",
            "h264_nvenc",
            "--cursor",
            "false",
            "--hide-border",
            "true",
            "--crop-client-area",
            "true",
            "--audio-mode",
            "process_loopback",
        ]))
        .unwrap();
        match rec {
            Command::Record(r) => {
                assert_eq!(r.output, PathBuf::from(r"D:\video\clip01.mp4"));
                assert_eq!(r.fps, 60);
                assert!(!r.capture_cursor);
                assert!(r.hide_border);
                assert!(r.crop_client_area);
                assert_eq!(r.audio_mode, AudioMode::ProcessLoopback);
            }
            _ => panic!("expected Record"),
        }
    }

    #[test]
    fn crop_clamps_and_enforces_even_size() {
        let crop = compute_crop_region(1936, 1119, 8, 31, 1920, 1080, true).unwrap();
        assert_eq!(
            crop,
            CropRegion {
                x: 8,
                y: 31,
                width: 1920,
                height: 1080,
            }
        );

        let odd = compute_crop_region(801, 601, 0, 0, 801, 601, false).unwrap();
        assert_eq!(odd.width, 800);
        assert_eq!(odd.height, 600);
    }

    #[test]
    fn ffmpeg_args_wire_nvenc_and_pipes() {
        let rec = RecordArgs {
            output: PathBuf::from("clip01.mp4"),
            ffmpeg: "ffmpeg".to_string(),
            pid: Some(42),
            process_name: "cs2.exe".to_string(),
            fps: 60,
            encoder: "h264_nvenc".to_string(),
            nvenc_preset: "p6".to_string(),
            cq: 19,
            crf: 18,
            audio_mode: AudioMode::ProcessLoopback,
            audio_bitrate: "256k".to_string(),
            capture_cursor: false,
            hide_border: true,
            crop_client_area: true,
            max_duration_sec: None,
            raw_smoke_test: false,
        };
        let args = build_ffmpeg_args(
            &rec,
            1920,
            1080,
            r"\\.\pipe\v",
            Some(r"\\.\pipe\a"),
            Path::new(".clip01.mp4.part"),
        );
        assert!(args.contains(&"h264_nvenc".to_string()));
        assert!(args.contains(&r"\\.\pipe\v".to_string()));
        assert!(args.contains(&r"\\.\pipe\a".to_string()));
        assert!(args.contains(&"s16le".to_string()));
        assert!(args.contains(&"+faststart".to_string()));
    }

    #[test]
    fn json_escape_handles_windows_paths() {
        assert_eq!(
            json_escape(r#"D:\video\clip01.mp4 "ok""#),
            r#"D:\\video\\clip01.mp4 \"ok\""#
        );
    }
}
