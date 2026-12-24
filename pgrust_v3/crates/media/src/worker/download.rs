use std::fs;
use std::path::Path;

use serde_json::{json, Value};
use worker_sdk::TaskContext;

use super::{MediaWorkerExecutor, WorkerExecError};
use crate::probe_media_sync;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum DownloadEngine {
    Aria2,
    Bbdown,
    Ytdlp,
}

impl DownloadEngine {
    fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "aria2" | "aria2c" => Some(Self::Aria2),
            "bbdown" => Some(Self::Bbdown),
            "ytdlp" | "yt-dlp" => Some(Self::Ytdlp),
            _ => None,
        }
    }
}

/// Selects the ordered download-tier chain for a source URL.
/// - Bilibili: `bbdown` (tier 1) -> `yt-dlp` (tier 2)
/// - Direct file URL: `aria2c` (tier 1) -> `yt-dlp` (tier 2)
/// - Other signed/streaming providers: `yt-dlp`
fn cookie_header_from_file(path: &Path) -> Option<String> {
    let raw = fs::read_to_string(path).ok()?;
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    if let Ok(value) = serde_json::from_str::<Value>(trimmed) {
        let mut pairs: Vec<(String, String)> = Vec::new();
        let mut push = |k: &str, v: &str| {
            if !k.trim().is_empty() && !v.is_empty() {
                pairs.push((k.trim().to_string(), v.to_string()));
            }
        };
        match value {
            Value::Object(map) => {
                for (k, v) in map {
                    if let Some(text) = v.as_str() {
                        push(&k, text);
                    }
                }
            }
            Value::Array(items) => {
                for item in items {
                    if let (Some(name), Some(val)) = (
                        item.get("name").and_then(Value::as_str),
                        item.get("value").and_then(Value::as_str),
                    ) {
                        push(name, val);
                    }
                }
            }
            _ => {}
        }
        if !pairs.is_empty() {
            return Some(
                pairs
                    .into_iter()
                    .map(|(k, v)| format!("{k}={v}"))
                    .collect::<Vec<_>>()
                    .join("; "),
            );
        }
    }
    let mut pairs = Vec::new();
    for line in trimmed.lines() {
        let text = line.trim();
        if text.is_empty() || text.starts_with('#') {
            continue;
        }
        let parts: Vec<&str> = text.split('\t').collect();
        if parts.len() >= 7 && !parts[5].trim().is_empty() && !parts[6].is_empty() {
            pairs.push((parts[5].trim().to_string(), parts[6].to_string()));
        }
    }
    if pairs.is_empty() {
        None
    } else {
        Some(
            pairs
                .into_iter()
                .map(|(k, v)| format!("{k}={v}"))
                .collect::<Vec<_>>()
                .join("; "),
        )
    }
}

fn bilibili_select_page(source_url: &str) -> Option<String> {
    let low = source_url.to_ascii_lowercase();
    if !(low.contains("bilibili.com") || low.contains("b23.tv")) {
        return None;
    }
    if !low.contains("/video/") && !low.contains("/bv") {
        return None;
    }
    if let Some((_, query)) = source_url.split_once('?') {
        for pair in query.split('&') {
            if let Some((key, value)) = pair.split_once('=') {
                if matches!(key, "p" | "page")
                    && !value.is_empty()
                    && value.bytes().all(|b| b.is_ascii_digit())
                {
                    return Some(value.to_string());
                }
            }
        }
    }
    Some("1".into())
}

pub(super) fn select_engines(
    requested: &str,
    source_url: &str,
) -> Result<Vec<DownloadEngine>, WorkerExecError> {
    if let Some(engine) = DownloadEngine::parse(requested) {
        return Ok(vec![engine]);
    }
    if !requested.trim().eq_ignore_ascii_case("auto") {
        return Err(WorkerExecError::Permanent {
            code: "download_engine_invalid",
            msg: format!("unknown download engine: {requested}"),
        });
    }
    let low = source_url.to_ascii_lowercase();
    if low.contains("bilibili.com") || low.contains("b23.tv") {
        return Ok(vec![DownloadEngine::Bbdown, DownloadEngine::Ytdlp]);
    }
    let path = low.split(['?', '#']).next().unwrap_or(&low);
    if [".mp4", ".mkv", ".mov", ".webm", ".m4v", ".avi"]
        .iter()
        .any(|ext| path.ends_with(ext))
    {
        return Ok(vec![DownloadEngine::Aria2, DownloadEngine::Ytdlp]);
    }
    Ok(vec![DownloadEngine::Ytdlp])
}

fn parse_download_speed(raw: Option<&str>) -> f64 {
    raw.and_then(|v| v.trim().parse::<f64>().ok())
        .filter(|v| v.is_finite() && *v > 0.0)
        .map(|v| v.clamp(0.5, 1.0))
        .unwrap_or(0.85)
}

fn download_baseline_speed() -> f64 {
    parse_download_speed(std::env::var("SEVER_DOWNLOAD_SPEED").ok().as_deref())
}

fn cleanup_download_staging(staging: &Path, pending: &Path) {
    let _ = fs::remove_file(pending);
    if let Ok(entries) = fs::read_dir(staging) {
        for entry in entries.flatten() {
            let path = entry.path();
            if path == pending || !path.is_file() {
                continue;
            }
            let name = path
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or_default()
                .to_ascii_lowercase();
            if name.ends_with(".part")
                || name.ends_with(".ytdl")
                || [".mp4", ".mkv", ".mov", ".webm", ".m4v", ".flv", ".ts"]
                    .iter()
                    .any(|ext| name.ends_with(ext))
            {
                let _ = fs::remove_file(path);
            }
        }
    }
}

pub(super) fn validate_download_url(
    url: &str,
    allow_loopback: bool,
) -> Result<(), WorkerExecError> {
    domain::security::validate_outbound_url(url, allow_loopback).map_err(|e| {
        WorkerExecError::Permanent {
            code: "download_url_invalid",
            msg: e.to_string(),
        }
    })?;
    let low = url.to_ascii_lowercase();
    if low.contains("iqiyi.com") || low.contains("iq.com") || low.contains("hongguoduanju.com") {
        return Err(WorkerExecError::Permanent {
            code: "download_policy_denied",
            msg: "source is DRM/paywall protected and unsupported for automated download".into(),
        });
    }
    Ok(())
}

pub(super) fn payload_intro_trim_seconds(payload: &Value) -> f64 {
    payload
        .get("intro_trim_seconds")
        .and_then(|v| {
            v.as_f64()
                .or_else(|| v.as_str().and_then(|s| s.trim().parse::<f64>().ok()))
        })
        .filter(|v| v.is_finite() && *v > 0.0)
        .unwrap_or(0.0)
}

fn find_downloaded_media(staging: &Path, pending: &Path) -> Option<std::path::PathBuf> {
    if pending.is_file() {
        return Some(pending.to_path_buf());
    }
    let mut best: Option<(u64, std::path::PathBuf)> = None;
    let entries = fs::read_dir(staging).ok()?;
    for entry in entries.flatten() {
        let path = entry.path();
        if !path.is_file() {
            continue;
        }
        let name = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or_default()
            .to_ascii_lowercase();
        if name.ends_with(".part")
            || name.ends_with(".tmp")
            || !["mp4", "mkv", "mov", "webm", "m4v", "flv", "ts"]
                .iter()
                .any(|ext| name.ends_with(&format!(".{ext}")))
        {
            continue;
        }
        let size = entry.metadata().map(|m| m.len()).unwrap_or(0);
        if size > 0 && best.as_ref().is_none_or(|(cur, _)| size > *cur) {
            best = Some((size, path));
        }
    }
    best.map(|(_, p)| p)
}

impl MediaWorkerExecutor {
    pub(super) async fn run_download(
        &self,
        ctx: &TaskContext,
        out_rel: Option<&str>,
    ) -> Result<Value, WorkerExecError> {
        let source_url = ctx.task.payload["source_url"]
            .as_str()
            .ok_or_else(|| WorkerExecError::Permanent {
                code: "missing_source_url",
                msg: "download task requires source_url".into(),
            })?
            .trim()
            .to_string();
        validate_download_url(&source_url, self.cfg.allow_loopback_providers)?;

        let requested = ctx.task.payload["download_engine"]
            .as_str()
            .unwrap_or(self.cfg.download_engine.as_str());
        let engines = select_engines(requested, &source_url)?;

        let (rel, final_path, staging) = self.prepare_attempt_output(out_rel)?;
        let pending = staging.join("output.mp4");
        let pending_s = pending.to_string_lossy().into_owned();
        let staging_s = staging.to_string_lossy().into_owned();
        let url_s = source_url.as_str();
        let is_bilibili = url_s.to_ascii_lowercase().contains("bilibili.com")
            || url_s.to_ascii_lowercase().contains("b23.tv");
        let cookie_path_owned = ctx.task.payload["cookie_path"]
            .as_str()
            .map(str::to_string)
            .or_else(|| {
                if is_bilibili {
                    self.cfg
                        .bilibili_cookie_file
                        .as_ref()
                        .map(|p| p.to_string_lossy().into_owned())
                } else {
                    None
                }
            });
        let cookie_path = cookie_path_owned.as_deref();

        let mut selected = None;
        let mut failures: Vec<String> = Vec::new();
        for (idx, &engine) in engines.iter().enumerate() {
            if idx > 0 {
                cleanup_download_staging(&staging, &pending);
            }
            let run_res = match engine {
                DownloadEngine::Aria2 => {
                    let mut args = vec![
                        "-x",
                        "8",
                        "-s",
                        "8",
                        "--dir",
                        staging_s.as_str(),
                        "-o",
                        "output.mp4",
                        "--allow-overwrite=true",
                        "--auto-file-renaming=false",
                        "--console-log-level=error",
                        "--summary-interval=0",
                        url_s,
                    ];
                    if let Some(cookie) = cookie_path {
                        args.push("--load-cookies");
                        args.push(cookie);
                    }
                    let bin = self.cfg.aria2_bin.clone();
                    spawn_tool(ctx, &bin, &args, &staging).await
                }
                DownloadEngine::Ytdlp => {
                    let mut args = vec![
                        url_s,
                        "-o",
                        pending_s.as_str(),
                        "--no-playlist",
                        "--merge-output-format",
                        "mp4",
                        "--no-progress",
                        "--newline",
                        "--force-overwrites",
                    ];
                    if let Some(cookie) = cookie_path {
                        args.push("--cookies");
                        args.push(cookie);
                    }
                    let bin = self.cfg.ytdlp_bin.clone();
                    spawn_tool(ctx, &bin, &args, &staging).await
                }
                DownloadEngine::Bbdown => {
                    let mut args = vec![
                        url_s.to_string(),
                        "--work-dir".to_string(),
                        staging_s.clone(),
                        "--file-pattern".to_string(),
                        "output".to_string(),
                        "--skip-ai".to_string(),
                        "--ffmpeg-path".to_string(),
                        self.cfg.ffmpeg_bin.clone(),
                    ];
                    if let Some(page) = bilibili_select_page(url_s) {
                        args.push("--select-page".into());
                        args.push(page);
                    }
                    if let Some(header) =
                        cookie_path.and_then(|p| cookie_header_from_file(Path::new(p)))
                    {
                        args.push("-c".into());
                        args.push(header);
                    }
                    let bin = self.cfg.bbdown_bin.clone();
                    let arg_refs: Vec<&str> = args.iter().map(String::as_str).collect();
                    spawn_tool(ctx, &bin, &arg_refs, &staging).await
                }
            };
            match run_res {
                Ok(()) => {
                    if find_downloaded_media(&staging, &pending).is_some() {
                        selected = Some(engine);
                        break;
                    }
                    failures.push(format!("{engine:?}: no output media produced"));
                }
                Err(e) => {
                    let mapped = match e {
                        WorkerExecError::Transient { code, msg } => WorkerExecError::Transient {
                            code: if code == "command_failed" || code == "subprocess_failed" {
                                "download_tool_failed"
                            } else {
                                code
                            },
                            msg,
                        },
                        other => other,
                    };
                    failures.push(format!(
                        "{engine:?}: {}: {}",
                        mapped.code_str(),
                        mapped.message()
                    ));
                }
            }
        }
        let Some(engine) = selected else {
            return Err(WorkerExecError::Transient {
                code: "download_all_engines_failed",
                msg: failures.join(" | "),
            });
        };

        let found = find_downloaded_media(&staging, &pending).ok_or_else(|| {
            WorkerExecError::Transient {
                code: "download_no_output",
                msg: format!("{engine:?} did not produce a media file"),
            }
        })?;
        if found != pending {
            if pending.exists() {
                fs::remove_file(&pending).map_err(|e| WorkerExecError::Permanent {
                    code: "io_error",
                    msg: e.to_string(),
                })?;
            }
            fs::rename(&found, &pending).map_err(|e| WorkerExecError::Permanent {
                code: "io_error",
                msg: e.to_string(),
            })?;
        }
        let download_speed = download_baseline_speed();
        let intro_trim = payload_intro_trim_seconds(&ctx.task.payload);
        if intro_trim > 0.0 {
            let trimmed = staging.join("trimmed.mp4");
            let trimmed_s = trimmed.to_string_lossy().into_owned();
            let trim_s = format!("{intro_trim:.3}");
            let threads_s = self.cfg.threads.max(1).to_string();
            let args = [
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-xerror",
                "-ss",
                trim_s.as_str(),
                "-i",
                pending_s.as_str(),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-pix_fmt",
                "yuv420p",
                "-threads:v",
                threads_s.as_str(),
                "-c:a",
                "aac",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                "-y",
                trimmed_s.as_str(),
            ];
            let run = ctx
                .run_with_heartbeat(
                    std::time::Duration::from_secs(5),
                    ctx.run_command_guarded(
                        &self.cfg.ffmpeg_bin,
                        &args,
                        &staging,
                        64 * 1024,
                    ),
                )
                .await;
            let trim_err = match run {
                Ok(Ok(_)) => None,
                Ok(Err(e)) => Some(e.to_string()),
                Err(e) => Some(e.to_string()),
            };
            if let Some(msg) = trim_err {
                let _ = fs::remove_file(&trimmed);
                return Err(WorkerExecError::Permanent {
                    code: "intro_trim_failed",
                    msg,
                });
            }
            let trimmed_len = match fs::metadata(&trimmed) {
                Ok(meta) => meta.len(),
                Err(e) => {
                    let _ = fs::remove_file(&trimmed);
                    return Err(WorkerExecError::Permanent {
                        code: "intro_trim_failed",
                        msg: format!("trimmed output missing: {e}"),
                    });
                }
            };
            if trimmed_len == 0 {
                let _ = fs::remove_file(&trimmed);
                return Err(WorkerExecError::Permanent {
                    code: "intro_trim_failed",
                    msg: "ffmpeg produced empty trimmed output".into(),
                });
            }
            if pending.exists() {
                fs::remove_file(&pending).map_err(|e| WorkerExecError::Permanent {
                    code: "intro_trim_failed",
                    msg: format!("replace pending output: {e}"),
                })?;
            }
            fs::rename(&trimmed, &pending).map_err(|e| WorkerExecError::Permanent {
                code: "intro_trim_failed",
                msg: format!("install trimmed output: {e}"),
            })?;
        }
        if download_speed < 0.999 {
            // Legacy baseline slowdown (default 0.85x) after download: gives
            // STT/TTS headroom so dubbed speech does not need extreme atempo.
            let slowed = staging.join("slowed.mp4");
            let slowed_s = slowed.to_string_lossy().into_owned();
            let vf = format!("setpts=(PTS-STARTPTS)*{:.9}", 1.0 / download_speed);
            let af = format!("atempo={download_speed:.6}");
            let threads_s = self.cfg.threads.max(1).to_string();
            let args = [
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-xerror",
                "-i",
                pending_s.as_str(),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-vf",
                vf.as_str(),
                "-af",
                af.as_str(),
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-pix_fmt",
                "yuv420p",
                "-threads:v",
                threads_s.as_str(),
                "-c:a",
                "aac",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                "-y",
                slowed_s.as_str(),
            ];
            let run = ctx
                .run_with_heartbeat(
                    std::time::Duration::from_secs(5),
                    ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &args, &staging, 64 * 1024),
                )
                .await;
            let slow_err = match run {
                Ok(Ok(_)) => None,
                Ok(Err(e)) => Some(e.to_string()),
                Err(e) => Some(e.to_string()),
            };
            if let Some(msg) = slow_err {
                let _ = fs::remove_file(&slowed);
                return Err(WorkerExecError::Permanent {
                    code: "download_speed_failed",
                    msg,
                });
            }
            let slowed_len = fs::metadata(&slowed).map(|m| m.len()).unwrap_or(0);
            if slowed_len == 0 {
                let _ = fs::remove_file(&slowed);
                return Err(WorkerExecError::Permanent {
                    code: "download_speed_failed",
                    msg: "ffmpeg produced empty slowed output".into(),
                });
            }
            if pending.exists() {
                fs::remove_file(&pending).map_err(|e| WorkerExecError::Permanent {
                    code: "download_speed_failed",
                    msg: format!("replace pending output: {e}"),
                })?;
            }
            fs::rename(&slowed, &pending).map_err(|e| WorkerExecError::Permanent {
                code: "download_speed_failed",
                msg: format!("install slowed output: {e}"),
            })?;
        }
        let size = fs::metadata(&pending)
            .map_err(|e| WorkerExecError::Permanent {
                code: "missing_output",
                msg: e.to_string(),
            })?
            .len();
        if size == 0 {
            return Err(WorkerExecError::Permanent {
                code: "empty_download",
                msg: "downloader produced empty file".into(),
            });
        }
        let ffprobe = self.cfg.ffprobe_bin.clone();
        let pending_c = pending.clone();
        let join = ctx
            .run_with_heartbeat(
                std::time::Duration::from_secs(5),
                tokio::task::spawn_blocking(move || probe_media_sync(&ffprobe, &pending_c)),
            )
            .await?;
        let probe = join
            .map_err(|e| WorkerExecError::Transient {
                code: "download_probe_join",
                msg: e.to_string(),
            })?
            .map_err(|e| WorkerExecError::Permanent {
                code: "invalid_downloaded_media",
                msg: e.to_string(),
            })?;
        if probe.video.is_none() {
            return Err(WorkerExecError::Permanent {
                code: "download_no_video",
                msg: "downloaded file has no video stream".into(),
            });
        }
        let size_bytes = Self::finalize_file(ctx, &pending, &final_path, &staging)?;
        Ok(json!({
            "kind": "downloaded",
            "path": rel,
            "size_bytes": size_bytes,
            "duration_ms": probe.duration_ms,
            "engine": format!("{engine:?}").to_ascii_lowercase(),
            "download_speed": download_speed,
        }))
    }
}

async fn spawn_tool(
    ctx: &TaskContext,
    bin: &str,
    args: &[&str],
    staging: &Path,
) -> Result<(), WorkerExecError> {
    match ctx
        .run_with_heartbeat(
            std::time::Duration::from_secs(5),
            ctx.run_command_guarded(bin, args, staging, 64 * 1024),
        )
        .await?
    {
        Ok(_) => Ok(()),
        Err(e) => Err(WorkerExecError::from(e)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn download_speed_parses_and_defaults_to_legacy_baseline() {
        assert!((parse_download_speed(None) - 0.85).abs() < 1e-9);
        assert!((parse_download_speed(Some("0.9")) - 0.9).abs() < 1e-9);
        assert!((parse_download_speed(Some("0.1")) - 0.5).abs() < 1e-9);
        assert!((parse_download_speed(Some("1.5")) - 1.0).abs() < 1e-9);
        assert!((parse_download_speed(Some("bad")) - 0.85).abs() < 1e-9);
    }

    #[test]
    fn payload_intro_trim_seconds_parses_supported_values() {
        assert_eq!(payload_intro_trim_seconds(&json!({})), 0.0);
        assert_eq!(
            payload_intro_trim_seconds(&json!({ "intro_trim_seconds": 0 })),
            0.0
        );
        assert_eq!(
            payload_intro_trim_seconds(&json!({ "intro_trim_seconds": 12.5 })),
            12.5
        );
        assert_eq!(
            payload_intro_trim_seconds(&json!({ "intro_trim_seconds": " 7.25 " })),
            7.25
        );
        for bad in [json!(-1), json!("NaN"), json!("inf"), json!("abc"), json!(null)] {
            assert_eq!(
                payload_intro_trim_seconds(&json!({ "intro_trim_seconds": bad })),
                0.0
            );
        }
    }
}
