use std::path::Path;
use std::process::Command;

use serde::{Deserialize, Serialize};
use thiserror::Error;

#[derive(Debug, Error)]
pub enum ProbeError {
    #[error("ffprobe failed: {0}")]
    Failed(String),
    #[error("invalid media stream: {0}")]
    InvalidMedia(String),
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MediaStreamInfo {
    pub codec_type: String,
    pub codec_name: String,
    pub width: Option<u32>,
    pub height: Option<u32>,
    pub pix_fmt: Option<String>,
    pub r_frame_rate: Option<String>,
    pub color_space: Option<String>,
    pub time_base: Option<String>,
    pub duration_ms: Option<u64>,
    pub nb_read_packets: Option<u64>,
    pub sample_rate: Option<u32>,
    pub channels: Option<u32>,
    pub attached_pic: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MediaProbe {
    pub format_name: String,
    pub duration_ms: u64,
    pub video: Option<MediaStreamInfo>,
    pub audio: Option<MediaStreamInfo>,
    pub subtitle_streams: usize,
}

fn parse_duration_ms(raw: Option<&str>) -> Option<u64> {
    let s = raw?.trim();
    let val: f64 = s.parse().ok()?;
    if val.is_finite() && val > 0.0 {
        Some((val * 1000.0).round() as u64)
    } else {
        None
    }
}

/// Runs `ffprobe` via argv (no shell interpolation) and validates primary streams.
pub fn probe_media_sync(ffprobe_bin: &str, path: &Path) -> Result<MediaProbe, ProbeError> {
    probe_streams(ffprobe_bin, path, true)
}

// Rendering needs stream metadata, not a linear scan of every source packet per chunk.
pub(crate) fn probe_header(ffprobe_bin: &str, path: &Path) -> Result<MediaProbe, ProbeError> {
    probe_streams(ffprobe_bin, path, false)
}

fn probe_streams(ffprobe_bin: &str, path: &Path, count_packets: bool) -> Result<MediaProbe, ProbeError> {
    let mut cmd = Command::new(ffprobe_bin);
    if count_packets {
        cmd.arg("-count_packets");
    }
    let out = cmd
        .args([
            "-v",
            "error",
            "-show_entries",
            "format=format_name,duration:stream=codec_type,codec_name,width,height,pix_fmt,r_frame_rate,color_space,time_base,duration,nb_read_packets,sample_rate,channels:stream_disposition=attached_pic",
            "-of",
            "json",
        ])
        .arg(path)
        .output()
        .map_err(|e| ProbeError::Failed(format!("spawn ffprobe: {e}")))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr);
        return Err(ProbeError::Failed(err.chars().take(500).collect()));
    }
    let json: serde_json::Value =
        serde_json::from_slice(&out.stdout).map_err(|e| ProbeError::Failed(e.to_string()))?;
    let format_name = json["format"]["format_name"]
        .as_str()
        .unwrap_or("")
        .to_string();
    let format_dur = parse_duration_ms(json["format"]["duration"].as_str());
    let streams = json["streams"]
        .as_array()
        .ok_or_else(|| ProbeError::InvalidMedia("missing streams array".into()))?;

    let mut video: Option<MediaStreamInfo> = None;
    let mut audio: Option<MediaStreamInfo> = None;
    let mut subtitle_streams = 0usize;

    for s in streams {
        let codec_type = s["codec_type"].as_str().unwrap_or("").to_string();
        let attached_pic = s["disposition"]["attached_pic"].as_i64().unwrap_or(0) != 0;
        let info = MediaStreamInfo {
            codec_type: codec_type.clone(),
            codec_name: s["codec_name"].as_str().unwrap_or("").to_string(),
            width: s["width"].as_u64().map(|v| v as u32),
            height: s["height"].as_u64().map(|v| v as u32),
            pix_fmt: s["pix_fmt"].as_str().map(str::to_string),
            r_frame_rate: s["r_frame_rate"].as_str().map(str::to_string),
            color_space: s["color_space"].as_str().map(str::to_owned),
            time_base: s["time_base"].as_str().map(str::to_string),
            duration_ms: parse_duration_ms(s["duration"].as_str()),
            nb_read_packets: s["nb_read_packets"]
                .as_str()
                .and_then(|v| v.parse::<u64>().ok())
                .or_else(|| s["nb_read_packets"].as_u64()),
            sample_rate: s["sample_rate"]
                .as_str()
                .and_then(|v| v.parse::<u32>().ok())
                .or_else(|| s["sample_rate"].as_u64().map(|v| v as u32)),
            channels: s["channels"].as_u64().map(|v| v as u32),
            attached_pic,
        };
        match codec_type.as_str() {
            "video" if !attached_pic && video.is_none() => video = Some(info),
            "audio" if audio.is_none() => audio = Some(info),
            "subtitle" => subtitle_streams += 1,
            _ => {}
        }
    }

    let duration_ms = video
        .as_ref()
        .and_then(|v| v.duration_ms)
        .or(format_dur)
        .ok_or_else(|| ProbeError::InvalidMedia("missing positive duration".into()))?;

    Ok(MediaProbe {
        format_name,
        duration_ms,
        video,
        audio,
        subtitle_streams,
    })
}

/// Full decode check (`ffmpeg -v error -i <path> -f null -`) ensuring no corrupt packets exist.
pub fn validate_full_decode_sync(ffmpeg_bin: &str, path: &Path) -> Result<(), ProbeError> {
    let out = Command::new(ffmpeg_bin)
        .args(["-v", "error", "-nostdin", "-xerror", "-i"])
        .arg(path)
        .args(["-f", "null", "-"])
        .output()
        .map_err(|e| ProbeError::Failed(format!("spawn ffmpeg decode check: {e}")))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr);
        return Err(ProbeError::InvalidMedia(format!(
            "decode error (exit {}): {}",
            out.status,
            err.chars().take(500).collect::<String>()
        )));
    }
    Ok(())
}

/// Checks whether all chunk MP4s share identical stream geometry, pixel format,
/// frame rate, and audio codec/rate/channels so FFmpeg concat `-c copy` is safe (`T09`).
pub fn verify_stream_copy_compatible(
    ffprobe_bin: &str,
    chunks: &[&Path],
) -> Result<bool, ProbeError> {
    if chunks.is_empty() {
        return Err(ProbeError::InvalidMedia("no chunks to verify".into()));
    }
    let first = probe_media_sync(ffprobe_bin, chunks[0])?;
    let sig = |p: &MediaProbe| {
        let v = p.video.as_ref().map(|v| {
            (
                v.codec_name.clone(),
                v.width,
                v.height,
                v.pix_fmt.clone(),
                v.r_frame_rate.clone(),
            )
        });
        let a = p
            .audio
            .as_ref()
            .map(|a| (a.codec_name.clone(), a.sample_rate, a.channels));
        (v, a)
    };
    let expected = sig(&first);
    for path in &chunks[1..] {
        let probe = probe_media_sync(ffprobe_bin, path)?;
        if sig(&probe) != expected {
            return Ok(false);
        }
    }
    Ok(true)
}
