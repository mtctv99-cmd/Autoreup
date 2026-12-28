//! Stateless **Media / AI Worker** (`pgrust_worker`).
//!
//! Operates local tools/machines (`ffmpeg`/`ffprobe`, `crates/ai_engines_linux/*` binaries,
//! GPU/NVENC slots) and calls external AI services via `crates/providers`. Holds no durable
//! workflow state; control plane owns scheduling, leases, fencing, and Doctor/recovery.

mod ai_cli;
mod audio_ai;
mod chunking;
mod download;
mod separation;
mod video_render;

use std::collections::HashMap;
use std::fs;
use std::io::Read as _;
use std::path::{Component, Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use providers::TtsFitPolicy;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use tokio::sync::Mutex;
use worker_sdk::{SdkError, TaskContext};

use crate::{probe_media_sync, validate_full_decode_sync};

fn default_translate_secret_env() -> String {
    "OPENAI_API_KEY".into()
}

fn default_translate_timeout_ms() -> u64 {
    90_000
}

fn default_translate_priority() -> i32 {
    1
}

fn default_true() -> bool {
    true
}

/// One configured translation tier (mirrors legacy sever_v2 shared tier failover).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TranslateTierSpec {
    #[serde(alias = "url")]
    pub base_url: String,
    #[serde(alias = "model")]
    pub model_id: String,
    #[serde(default = "default_translate_secret_env")]
    pub secret_env: String,
    #[serde(default = "default_translate_timeout_ms")]
    pub timeout_ms: u64,
    #[serde(default = "default_translate_priority")]
    pub priority: i32,
    #[serde(default = "default_true")]
    pub enabled: bool,
}

#[derive(Debug, Clone)]
pub struct MediaWorkerConfig {
    pub workspace_root: PathBuf,
    pub source_root: PathBuf,
    pub ffmpeg_bin: String,
    pub ffprobe_bin: String,
    pub threads: u8,
    pub video_encoder: String, // "libx264" | "h264_nvenc"
    pub stt_url: Option<String>,
    pub translate_url: Option<String>,
    pub translate_model: String,
    pub translate_secret_env: String,
    pub translate_tiers: Vec<TranslateTierSpec>,
    pub tts_url: Option<String>,
    pub tts_voice: String,
    pub tts_voice_map: HashMap<String, String>,
    pub tts_secret_env: String,
    pub tts_fit_policy: TtsFitPolicy,
    pub allow_loopback_providers: bool,
    // Optional local Linux native AI stage binaries (`crates/ai_engines_linux/*`).
    pub stt_bin: Option<String>,
    pub paraformer_model: Option<PathBuf>,
    pub paraformer_tokens: Option<PathBuf>,
    pub punct_model: Option<PathBuf>,
    pub vad_model: Option<PathBuf>,
    pub stt_provider: String, // "cpu" | "cuda"
    pub ocr_bin: Option<String>,
    pub ocr_cache_dir: Option<PathBuf>,
    pub ocr_model_set: String,
    pub lama_bin: Option<String>,
    pub lama_model: Option<PathBuf>,
    pub lama_gpu_enabled: bool,
    pub sep_model: Option<String>,
    pub sep_bin: Option<String>,
    pub sep_preset: ai_engines::separation::SeparationPreset,
    pub allow_research_weights: bool,
    // Download tool machines (aria2 / bbdown / yt-dlp); ffmpeg is shared via `ffmpeg_bin`.
    pub aria2_bin: String,
    pub bbdown_bin: String,
    pub ytdlp_bin: String,
    pub download_engine: String, // "auto" | "aria2" | "bbdown" | "ytdlp"
    pub bilibili_cookie_file: Option<PathBuf>,
    pub thumbnail_ai_url: String,
    pub thumbnail_ai_model: String,
    pub thumbnail_ai_secret_env: String,
}

impl MediaWorkerConfig {
    pub fn new(workspace_root: PathBuf, source_root: PathBuf) -> Self {
        Self {
            workspace_root,
            source_root,
            ffmpeg_bin: "ffmpeg".into(),
            ffprobe_bin: "ffprobe".into(),
            threads: 2,
            video_encoder: "libx264".into(),
            stt_url: None,
            translate_url: None,
            translate_model: "gpt-4o-mini".into(),
            translate_secret_env: "OPENAI_API_KEY".into(),
            translate_tiers: vec![],
            tts_url: None,
            tts_voice: "vi_VN-ngoc_huyen-medium".into(),
            tts_voice_map: HashMap::new(),
            tts_secret_env: "OMNI_TTS_API_KEY".into(),
            tts_fit_policy: TtsFitPolicy::Stretch,
            allow_loopback_providers: true,
            stt_bin: None,
            paraformer_model: None,
            paraformer_tokens: None,
            punct_model: None,
            vad_model: None,
            stt_provider: "cpu".into(),
            ocr_bin: None,
            ocr_cache_dir: None,
            ocr_model_set: "ppocrv6-tiny".into(),
            lama_bin: None,
            lama_model: None,
            lama_gpu_enabled: false,
            sep_bin: None,
            sep_model: None,
            sep_preset: ai_engines::separation::SeparationPreset::CharonTigerDnr,
            allow_research_weights: false,
            aria2_bin: "aria2c".into(),
            bbdown_bin: "BBDown".into(),
            ytdlp_bin: "yt-dlp".into(),
            download_engine: "auto".into(),
            bilibili_cookie_file: None,
            thumbnail_ai_url: "http://127.0.0.1:18080/v1".into(),
            thumbnail_ai_model: "gemini-image".into(),
            thumbnail_ai_secret_env: "PGRUST_THUMBNAIL_AI_KEY".into(),
        }
    }
}

#[derive(Debug, Clone)]
pub enum WorkerExecError {
    Permanent { code: &'static str, msg: String },
    Transient { code: &'static str, msg: String },
    RateLimit { code: &'static str, msg: String },
    GpuOom { code: &'static str, msg: String },
    NvencCapacity { msg: String },
    LeaseLost(String),
}

impl WorkerExecError {
    pub fn kind_str(&self) -> &'static str {
        match self {
            Self::Permanent { .. } => "permanent",
            Self::Transient { .. } => "transient",
            Self::RateLimit { .. } => "rate_limit",
            Self::GpuOom { .. } => "gpu_oom",
            Self::NvencCapacity { .. } => "nvenc_capacity",
            Self::LeaseLost(_) => "transient",
        }
    }

    pub fn code_str(&self) -> &'static str {
        match self {
            Self::Permanent { code, .. }
            | Self::Transient { code, .. }
            | Self::RateLimit { code, .. }
            | Self::GpuOom { code, .. } => code,
            Self::NvencCapacity { .. } => "nvenc_busy",
            Self::LeaseLost(_) => "lease_lost",
        }
    }

    pub fn message(&self) -> &str {
        match self {
            Self::Permanent { msg, .. }
            | Self::Transient { msg, .. }
            | Self::RateLimit { msg, .. }
            | Self::GpuOom { msg, .. }
            | Self::NvencCapacity { msg }
            | Self::LeaseLost(msg) => msg,
        }
    }
}

impl From<SdkError> for WorkerExecError {
    fn from(err: SdkError) -> Self {
        match err {
            SdkError::LeaseConflict(m) => Self::LeaseLost(m),
            SdkError::DeadlineExceeded => Self::LeaseLost("local deadline exceeded".into()),
            SdkError::GpuBusy(m) => Self::NvencCapacity { msg: m },
            SdkError::SubprocessFailed { stderr, .. } => Self::Permanent {
                code: "ffmpeg_failed",
                msg: stderr,
            },
            other => Self::Transient {
                code: "sdk_error",
                msg: other.to_string(),
            },
        }
    }
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub(super) struct Segment {
    pub(super) start_ms: u64,
    pub(super) end_ms: u64,
    pub(super) text: String,
}

#[derive(Debug, Clone, Deserialize)]
struct ArtifactRef {
    path: String,
    size_bytes: u64,
    sha256: String,
}

pub(super) struct SttResidentChild {
    pub(super) child: tokio::process::Child,
    pub(super) stdin: tokio::process::ChildStdin,
    pub(super) stdout: tokio::io::BufReader<tokio::process::ChildStdout>,
    pub(super) key: String,
}

pub(super) struct BoundedTtsCache {
    map: HashMap<String, Vec<u8>>,
    order: std::collections::VecDeque<String>,
    total_bytes: usize,
    max_entries: usize,
    max_bytes: usize,
}

impl BoundedTtsCache {
    fn new(max_entries: usize, max_bytes: usize) -> Self {
        Self {
            map: HashMap::new(),
            order: std::collections::VecDeque::new(),
            total_bytes: 0,
            max_entries,
            max_bytes,
        }
    }

    pub(super) fn evict_if_needed(&mut self) {
        while self.map.len() > self.max_entries || self.total_bytes > self.max_bytes {
            let Some(oldest) = self.order.pop_front() else {
                break;
            };
            if let Some(removed) = self.map.remove(&oldest) {
                self.total_bytes = self.total_bytes.saturating_sub(removed.len());
            }
        }
    }

    pub(super) fn map_mut(&mut self) -> &mut HashMap<String, Vec<u8>> {
        &mut self.map
    }

    pub(super) fn sync_after_batch(&mut self, keys: &[String]) {
        for key in keys {
            if let Some(bytes) = self.map.get(key) {
                if !self.order.iter().any(|k| k == key) {
                    self.total_bytes += bytes.len();
                    self.order.push_back(key.clone());
                }
            }
        }
        self.evict_if_needed();
    }
}

#[derive(Clone)]
pub struct MediaWorkerExecutor {
    pub(super) cfg: MediaWorkerConfig,
    pub(super) http: reqwest::Client,
    pub(super) tts_cache: Arc<Mutex<BoundedTtsCache>>,
    pub(super) stt_resident: Arc<Mutex<Option<SttResidentChild>>>,
}

impl MediaWorkerExecutor {
    pub fn new(cfg: MediaWorkerConfig) -> Result<Self, String> {
        fs::create_dir_all(&cfg.workspace_root).map_err(|e| format!("create workspace: {e}"))?;
        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(120))
            .build()
            .map_err(|e| format!("http client: {e}"))?;
        Ok(Self {
            cfg,
            http,
            // Cap in-memory TTS WAV cache at 512 entries / 64 MiB for continuous 24/7 operation.
            tts_cache: Arc::new(Mutex::new(BoundedTtsCache::new(512, 64 * 1024 * 1024))),
            stt_resident: Arc::new(Mutex::new(None)),
        })
    }

    pub async fn execute(&self, ctx: &TaskContext) -> Result<Value, WorkerExecError> {
        let task = &ctx.task;
        let out_rel = task.payload["output_path"].as_str().map(str::to_string);
        match task.stage.as_str() {
            "download" => self.run_download(ctx, out_rel.as_deref()).await,
            "metadata" => self.run_metadata(ctx).await,
            "job_init" => self.run_job_init(ctx, out_rel.as_deref()).await,
            "watermark" => self.run_watermark(ctx, out_rel.as_deref()).await,
            "audio_chunk" => self.run_audio_chunk(ctx, out_rel.as_deref()).await,
            "stt" => self.run_stt(ctx).await,
            "translate" => self.run_translate(ctx).await,
            "tts" => self.run_tts(ctx, out_rel.as_deref()).await,
            "separate_audio" => self.run_separate_audio(ctx, out_rel.as_deref()).await,
            "clean_chunk" | "overlay_chunk" => self.run_overlay_chunk(ctx, out_rel.as_deref()).await,
            "final_concat" => self.run_final_concat(ctx, out_rel.as_deref()).await,
            "thumbnail" => self.run_thumbnail(ctx, out_rel.as_deref()).await,
            other => Err(WorkerExecError::Permanent {
                code: "unsupported_stage",
                msg: format!("unsupported stage: {other}"),
            }),
        }
    }

    pub(super) fn safe_rel(
        &self,
        root: &Path,
        rel: &str,
        create_parents: bool,
    ) -> Result<PathBuf, WorkerExecError> {
        let mut p = root.to_path_buf();
        let mut parts = Path::new(rel).components().peekable();
        if parts.peek().is_none() {
            return Err(WorkerExecError::Permanent {
                code: "bad_path",
                msg: "empty relative path".into(),
            });
        }
        while let Some(c) = parts.next() {
            let Component::Normal(seg) = c else {
                return Err(WorkerExecError::Permanent {
                    code: "bad_path",
                    msg: format!("invalid path component in {rel}"),
                });
            };
            p.push(seg);
            if parts.peek().is_some() && create_parents {
                fs::create_dir_all(&p).map_err(|e| WorkerExecError::Permanent {
                    code: "io_error",
                    msg: e.to_string(),
                })?;
            }
            if let Ok(meta) = fs::symlink_metadata(&p) {
                if meta.file_type().is_symlink() {
                    return Err(WorkerExecError::Permanent {
                        code: "symlink_denied",
                        msg: format!("symlink refused: {rel}"),
                    });
                }
            }
        }
        Ok(p)
    }

    // Large source and lossless chunks can take longer than a heartbeat to hash.
    pub(super) async fn verify_render_input(
        &self,
        path: &str,
        refs: Option<&Value>,
    ) -> Result<PathBuf, WorkerExecError> {
        let worker = self.clone();
        let path = path.to_owned();
        let refs = refs.cloned();
        tokio::task::spawn_blocking(move || worker.verify_artifact(&path, refs.as_ref()))
            .await
            .map_err(|e| WorkerExecError::Transient {
                code: "join_error",
                msg: e.to_string(),
            })?
    }

    pub(super) fn verify_artifact(
        &self,
        path_rel: &str,
        refs: Option<&Value>,
    ) -> Result<PathBuf, WorkerExecError> {
        let p = self.safe_rel(&self.cfg.workspace_root, path_rel, false)?;
        let meta = fs::metadata(&p).map_err(|e| WorkerExecError::Permanent {
            code: "missing_artifact",
            msg: format!("{path_rel}: {e}"),
        })?;
        if let Some(arr) = refs.and_then(Value::as_array) {
            let parsed: Vec<ArtifactRef> = arr
                .iter()
                .filter_map(|v| serde_json::from_value(v.clone()).ok())
                .collect();
            if let Some(expected) = parsed.into_iter().find(|r| r.path == path_rel) {
                if meta.len() != expected.size_bytes {
                    return Err(WorkerExecError::Permanent {
                        code: "artifact_size_mismatch",
                        msg: format!("size mismatch for {path_rel}"),
                    });
                }
                let mut f = fs::File::open(&p).map_err(|e| WorkerExecError::Permanent {
                    code: "io_error",
                    msg: e.to_string(),
                })?;
                let mut hasher = Sha256::new();
                let mut buf = [0u8; 64 * 1024];
                loop {
                    let n = f.read(&mut buf).map_err(|e| WorkerExecError::Permanent {
                        code: "io_error",
                        msg: e.to_string(),
                    })?;
                    if n == 0 {
                        break;
                    }
                    hasher.update(&buf[..n]);
                }
                let got = hex_encode(&hasher.finalize());
                if got != expected.sha256 {
                    return Err(WorkerExecError::Permanent {
                        code: "artifact_sha_mismatch",
                        msg: format!("checksum mismatch for {path_rel}"),
                    });
                }
            }
        }
        Ok(p)
    }

    pub(super) fn prepare_attempt_output(
        &self,
        rel: Option<&str>,
    ) -> Result<(String, PathBuf, PathBuf), WorkerExecError> {
        let rel = rel.ok_or_else(|| WorkerExecError::Permanent {
            code: "missing_output_path",
            msg: "claim payload missing output_path".into(),
        })?;
        let final_path = self.safe_rel(&self.cfg.workspace_root, rel, true)?;
        if final_path.exists() {
            return Err(WorkerExecError::Permanent {
                code: "output_exists",
                msg: format!("attempt output already exists: {rel}"),
            });
        }
        let parent = final_path.parent().unwrap_or(&self.cfg.workspace_root);
        let staging = parent.join(format!(
            ".tmp_{}_{}",
            std::process::id(),
            uuid::Uuid::new_v4().simple()
        ));
        fs::create_dir_all(&staging).map_err(|e| WorkerExecError::Permanent {
            code: "io_error",
            msg: e.to_string(),
        })?;
        Ok((rel.to_string(), final_path, staging))
    }

    pub(super) fn finalize_file(
        ctx: &TaskContext,
        tmp_file: &Path,
        final_path: &Path,
        staging: &Path,
    ) -> Result<u64, WorkerExecError> {
        if ctx.is_aborted() {
            let _ = fs::remove_dir_all(staging);
            return Err(WorkerExecError::LeaseLost(
                "lease aborted before commit".into(),
            ));
        }
        let size = fs::metadata(tmp_file)
            .map_err(|e| WorkerExecError::Permanent {
                code: "missing_output",
                msg: e.to_string(),
            })?
            .len();
        let sync_failure = |e: std::io::Error| WorkerExecError::Transient {
            code: "artifact_sync_failed",
            msg: e.to_string(),
        };
        fs::OpenOptions::new()
            .write(true)
            .open(tmp_file)
            .and_then(|file| file.sync_all())
            .map_err(sync_failure)?;
        if ctx.is_aborted() {
            return Err(WorkerExecError::LeaseLost("lease expired during sync".into()));
        }
        fs::rename(tmp_file, final_path).map_err(|e| WorkerExecError::Permanent {
            code: "rename_failed",
            msg: e.to_string(),
        })?;
        let _ = fs::remove_dir_all(staging);
        // Persist the attempt, revision, task and attempts entries up to the root.
        #[cfg(unix)]
        for dir in final_path.ancestors().skip(1).take(5) {
            fs::File::open(dir)
                .and_then(|dir| dir.sync_all())
                .map_err(sync_failure)?;
        }
        Ok(size)
    }

    async fn run_job_init(
        &self,
        ctx: &TaskContext,
        out_rel: Option<&str>,
    ) -> Result<Value, WorkerExecError> {
        if ctx.task.payload.get("workflow_mode").is_none() {
            return Ok(json!({ "kind": "initialized" }));
        }
        let source_artifact_path = ctx.task.payload["source_artifact_path"].as_str();
        let source_rel = ctx.task.payload["source_path"].as_str();
        let src = if let Some(rel_path) = source_artifact_path {
            self.verify_artifact(rel_path, ctx.task.payload.get("source_artifacts"))?
        } else {
            let source_rel = source_rel.ok_or_else(|| WorkerExecError::Permanent {
                code: "missing_source_path",
                msg: "missing source_path or source_artifact_path".into(),
            })?;
            self.safe_rel(&self.cfg.source_root, source_rel, false)?
        };
        let (rel, final_path, staging) = self.prepare_attempt_output(out_rel)?;
        let pending = staging.join("output.mp4");
        fs::copy(&src, &pending).map_err(|e| WorkerExecError::Permanent {
            code: "source_copy_failed",
            msg: format!("source: {e}"),
        })?;
        let ffprobe = self.cfg.ffprobe_bin.clone();
        let ffmpeg = self.cfg.ffmpeg_bin.clone();
        let pending_c = pending.clone();
        let automatic = ctx.task.payload["auto_chunks"] == true;
        let (probe, detect) = ctx
            .run_with_heartbeat(Duration::from_secs(5), async move {
                tokio::task::spawn_blocking(move || -> Result<_, String> {
                    let probe =
                        probe_media_sync(&ffprobe, &pending_c).map_err(|e| e.to_string())?;
                    let detect = automatic && probe.audio.is_some() && probe.duration_ms >= 330_000;
                    if !detect {
                        validate_full_decode_sync(&ffmpeg, &pending_c).map_err(|e| e.to_string())?;
                    }
                    Ok((probe, detect))
                })
                .await
                .map_err(|e| e.to_string())?
            })
            .await?
            .map_err(|msg| WorkerExecError::Permanent {
                code: "invalid_source_media",
                msg,
            })?;
        let silence = if detect {
            let args = [
                "-v", "error", "-nostdin", "-xerror", "-i", "output.mp4", "-map", "0:v:0",
                "-map", "0:a:0", "-af", chunking::DETECT, "-f", "null", "-",
            ];
            let (metadata, _) = ctx
                .run_with_heartbeat(
                    Duration::from_secs(5),
                    ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &args, &staging, 8192),
                )
                .await??;
            chunking::intervals(&metadata, probe.duration_ms)
        } else {
            Vec::new()
        };
        let size_bytes = Self::finalize_file(ctx, &pending, &final_path, &staging)?;
        let mut result = json!({
            "kind": "source_probed",
            "duration_ms": probe.duration_ms,
            "path": rel,
            "size_bytes": size_bytes,
        });
        if automatic {
            result["boundaries_ms"] = json!(domain::chunking::automatic_boundaries(
                probe.duration_ms,
                &silence
            ));
        }
        Ok(result)
    }
}

fn hex_encode(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

pub(super) fn extract_pcm16_data(bytes: &[u8]) -> Result<&[u8], WorkerExecError> {
    if bytes.len() < 44 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"WAVE" {
        return Err(WorkerExecError::Permanent {
            code: "invalid_wav",
            msg: "expected RIFF/WAVE header".into(),
        });
    }
    let mut pos = 12usize;
    while pos + 8 <= bytes.len() {
        let id = &bytes[pos..pos + 4];
        let size = u32::from_le_bytes([
            bytes[pos + 4],
            bytes[pos + 5],
            bytes[pos + 6],
            bytes[pos + 7],
        ]) as usize;
        pos += 8;
        if pos + size > bytes.len() {
            return Err(WorkerExecError::Permanent {
                code: "invalid_wav",
                msg: "truncated WAV chunk".into(),
            });
        }
        if id == b"data" {
            return Ok(&bytes[pos..pos + size]);
        }
        pos += size + (size % 2);
    }
    Err(WorkerExecError::Permanent {
        code: "invalid_wav",
        msg: "missing data chunk".into(),
    })
}

pub(super) fn is_pcm16_wav_silent(bytes: &[u8]) -> Result<bool, WorkerExecError> {
    let data = extract_pcm16_data(bytes)?;
    Ok(!data.iter().any(|&b| b != 0))
}

pub(super) fn write_pcm16_wav(
    path: &Path,
    sample_rate: u32,
    channels: u16,
    pcm: &[u8],
) -> Result<(), WorkerExecError> {
    let data_len = pcm.len() as u32;
    let byte_rate = sample_rate * u32::from(channels) * 2;
    let block_align = channels * 2;
    let mut out = Vec::with_capacity(44 + pcm.len());
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&(36 + data_len).to_le_bytes());
    out.extend_from_slice(b"WAVE");
    out.extend_from_slice(b"fmt ");
    out.extend_from_slice(&16u32.to_le_bytes());
    out.extend_from_slice(&1u16.to_le_bytes());
    out.extend_from_slice(&channels.to_le_bytes());
    out.extend_from_slice(&sample_rate.to_le_bytes());
    out.extend_from_slice(&byte_rate.to_le_bytes());
    out.extend_from_slice(&block_align.to_le_bytes());
    out.extend_from_slice(&16u16.to_le_bytes());
    out.extend_from_slice(b"data");
    out.extend_from_slice(&data_len.to_le_bytes());
    out.extend_from_slice(pcm);
    fs::write(path, out).map_err(|e| WorkerExecError::Permanent {
        code: "wav_write_failed",
        msg: e.to_string(),
    })
}
