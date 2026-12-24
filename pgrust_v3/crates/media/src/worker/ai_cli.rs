use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

use ai_engines::inpaint::{choose_inpaint_backend, InpaintBackend};
use ai_engines::separation::SeparationPreset;
use ai_engines::vision::{vote_persistent_regions, Bbox, OcrDetection};
use serde_json::{json, Value};
use worker_sdk::TaskContext;

use super::{MediaWorkerExecutor, Segment, WorkerExecError};
use crate::probe_media_sync;

#[derive(Default)]
struct CleanupDir(Option<PathBuf>);

impl Drop for CleanupDir {
    fn drop(&mut self) {
        if let Some(dir) = self.0.take() {
            let _ = fs::remove_dir_all(dir);
        }
    }
}

impl MediaWorkerExecutor {
    /// Run local `stt_sherpa_bin` and return aligned `Segment` list.
    pub(super) async fn run_stt_local_bin(
        &self,
        ctx: &TaskContext,
        bin: &str,
        wav_path: &Path,
        start_ms: u64,
    ) -> Result<Vec<Segment>, WorkerExecError> {
        let model =
            self.cfg
                .paraformer_model
                .as_ref()
                .ok_or_else(|| WorkerExecError::Permanent {
                    code: "stt_model_missing",
                    msg: "stt_bin requires paraformer_model".into(),
                })?;
        let tokens =
            self.cfg
                .paraformer_tokens
                .as_ref()
                .ok_or_else(|| WorkerExecError::Permanent {
                    code: "stt_tokens_missing",
                    msg: "stt_bin requires paraformer_tokens".into(),
                })?;
        let punct = self
            .cfg
            .punct_model
            .as_ref()
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_else(|| "-".into());
        let vad = self
            .cfg
            .vad_model
            .as_ref()
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_else(|| "-".into());
        let model_s = model.to_string_lossy().into_owned();
        let tokens_s = tokens.to_string_lossy().into_owned();
        let wav_s = wav_path.to_string_lossy().into_owned();
        let key = format!("{bin}|{model_s}|{tokens_s}|{punct}|{vad}|{}", self.cfg.stt_provider);

        let body: Value = {
            use std::process::Stdio;
            use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};

            let mut guard = self.stt_resident.lock().await;
            let needs_spawn = match guard.as_mut() {
                Some(proc) => proc.key != key || proc.child.try_wait().ok().flatten().is_some(),
                None => true,
            };
            if needs_spawn {
                *guard = None;
                let mut child = tokio::process::Command::new(bin)
                    .args([
                        model_s.as_str(),
                        tokens_s.as_str(),
                        punct.as_str(),
                        vad.as_str(),
                        "-",
                        self.cfg.stt_provider.as_str(),
                        "--resident",
                    ])
                    .stdin(Stdio::piped())
                    .stdout(Stdio::piped())
                    .stderr(Stdio::null())
                    .kill_on_drop(true)
                    .spawn()
                    .map_err(|e| WorkerExecError::Transient {
                        code: "stt_spawn_failed",
                        msg: e.to_string(),
                    })?;
                let stdin = child.stdin.take().ok_or_else(|| WorkerExecError::Transient {
                    code: "stt_stdin_missing",
                    msg: "resident stt stdin unavailable".into(),
                })?;
                let stdout = child.stdout.take().ok_or_else(|| WorkerExecError::Transient {
                    code: "stt_stdout_missing",
                    msg: "resident stt stdout unavailable".into(),
                })?;
                *guard = Some(super::SttResidentChild {
                    child,
                    stdin,
                    stdout: BufReader::new(stdout),
                    key,
                });
            }

            let req_line = format!("{}\n", json!({ "wav": wav_s }));
            let proc = guard.as_mut().expect("resident stt initialized");
            let mut resp_line = String::new();
            let io_res = ctx
                .run_with_heartbeat(Duration::from_secs(5), async {
                    proc.stdin.write_all(req_line.as_bytes()).await?;
                    proc.stdin.flush().await?;
                    let n = proc.stdout.read_line(&mut resp_line).await?;
                    if n == 0 {
                        return Err(std::io::Error::new(
                            std::io::ErrorKind::UnexpectedEof,
                            "resident stt exited",
                        ));
                    }
                    Ok(())
                })
                .await;
            match io_res {
                Ok(Ok(())) => {}
                Ok(Err(e)) => {
                    *guard = None;
                    return Err(WorkerExecError::Transient {
                        code: "stt_resident_io",
                        msg: e.to_string(),
                    });
                }
                Err(e) => {
                    *guard = None;
                    return Err(e.into());
                }
            }
            let parsed: Value =
                serde_json::from_str(resp_line.trim()).map_err(|e| {
                    *guard = None;
                    WorkerExecError::Transient {
                        code: "stt_bin_bad_json",
                        msg: e.to_string(),
                    }
                })?;
            if let Some(err) = parsed.get("error").and_then(Value::as_str) {
                return Err(WorkerExecError::Transient {
                    code: "stt_resident_error",
                    msg: err.to_string(),
                });
            }
            parsed
        };
        let raw_segs: Vec<Segment> =
            serde_json::from_value(body["segments"].clone()).map_err(|e| {
                WorkerExecError::Permanent {
                    code: "stt_bad_segments",
                    msg: e.to_string(),
                }
            })?;
        let split_cfg = ai_engines::stt::SentenceSplitConfig::default();
        let mut segs = Vec::with_capacity(raw_segs.len());
        for s in raw_segs {
            for piece in
                ai_engines::stt::split_oversized_segment(s.start_ms, s.end_ms, &s.text, split_cfg)
            {
                segs.push(Segment {
                    start_ms: piece.start_ms.saturating_add(start_ms),
                    end_ms: piece.end_ms.saturating_add(start_ms),
                    text: piece.text,
                });
            }
        }
        Ok(segs)
    }

    /// Run `sep_charon_bin` or `sep_stem_bin` to separate vocals & accompaniment.
    pub(super) async fn run_vocal_sep_local(
        &self,
        ctx: &TaskContext,
        wav_path: &Path,
        out_dir: &Path,
    ) -> Result<Value, WorkerExecError> {
        let bin = self
            .cfg
            .sep_bin
            .as_deref()
            .ok_or_else(|| WorkerExecError::Permanent {
                code: "sep_unconfigured",
                msg: "vocal separation requested without --sep-bin".into(),
            })?;
        let preset = self.cfg.sep_preset;
        preset
            .validate_commercial_policy(self.cfg.allow_research_weights)
            .map_err(|e| WorkerExecError::Permanent {
                code: "sep_license_blocked",
                msg: e.to_string(),
            })?;
        std::fs::create_dir_all(out_dir).map_err(|e| WorkerExecError::Permanent {
            code: "io_error",
            msg: e.to_string(),
        })?;
        let wav_s = wav_path.to_string_lossy().into_owned();
        let out_s = out_dir.to_string_lossy().into_owned();
        let mut args = vec![wav_s.as_str(), out_s.as_str()];
        if matches!(preset, SeparationPreset::CharonTigerDnr) {
            args.push("--tiger-dnr");
        }
        let (stdout, _) = ctx
            .run_with_heartbeat(
                Duration::from_secs(5),
                ctx.run_command_guarded(bin, &args, out_dir, 32 * 1024),
            )
            .await??;
        let meta: Value =
            serde_json::from_slice(&stdout).map_err(|e| WorkerExecError::Transient {
                code: "sep_bad_json",
                msg: e.to_string(),
            })?;
        if meta["ok"].as_bool() != Some(true) {
            return Err(WorkerExecError::Transient {
                code: "sep_failed",
                msg: meta.to_string(),
            });
        }
        Ok(meta)
    }

    /// Handles `watermark` stage:
    /// - mode `"ocr"` (default): runs `ocr_rapid_bin ocr` + `vote_persistent_bands`.
    /// - mode `"inpaint"`: picks LaMa vs Telea via `choose_inpaint_backend`.
    pub(super) async fn run_watermark(
        &self,
        ctx: &TaskContext,
        out_rel: Option<&str>,
    ) -> Result<Value, WorkerExecError> {
        let mode = ctx.task.payload["mode"].as_str().unwrap_or("ocr");
        if mode == "inpaint" {
            let frame_key = ctx.task.payload["frame_path"].as_str().ok_or_else(|| {
                WorkerExecError::Permanent {
                    code: "missing_frame",
                    msg: "inpaint requires frame_path".into(),
                }
            })?;
            let mask_key = ctx.task.payload["mask_path"].as_str().ok_or_else(|| {
                WorkerExecError::Permanent {
                    code: "missing_mask",
                    msg: "inpaint requires mask_path".into(),
                }
            })?;
            let frame_path =
                self.verify_artifact(frame_key, ctx.task.payload.get("input_artifacts"))?;
            let mask_path =
                self.verify_artifact(mask_key, ctx.task.payload.get("input_artifacts"))?;
            let mask_pixels = ctx.task.payload["mask_pixels"].as_u64().unwrap_or(0) as usize;
            let box_area = ctx.task.payload["box_area"].as_u64().unwrap_or(0) as u32;
            let gpu_ok = self.cfg.lama_gpu_enabled
                && self.cfg.lama_bin.is_some()
                && self.cfg.lama_model.is_some();
            let backend = choose_inpaint_backend(mask_pixels, box_area, gpu_ok);
            let (rel, final_path, staging) = self.prepare_attempt_output(out_rel)?;
            let pending = staging.join("output.png");
            let frame_s = frame_path.to_string_lossy().into_owned();
            let mask_s = mask_path.to_string_lossy().into_owned();
            let pending_s = pending.to_string_lossy().into_owned();
            match backend {
                InpaintBackend::LamaOnnxCuda => {
                    let bin = self.cfg.lama_bin.as_deref().unwrap();
                    let model_s = self
                        .cfg
                        .lama_model
                        .as_ref()
                        .unwrap()
                        .to_string_lossy()
                        .into_owned();
                    let args = [
                        model_s.as_str(),
                        frame_s.as_str(),
                        mask_s.as_str(),
                        pending_s.as_str(),
                    ];
                    ctx.run_with_heartbeat(
                        Duration::from_secs(5),
                        ctx.run_command_guarded(bin, &args, &staging, 16 * 1024),
                    )
                    .await??;
                }
                InpaintBackend::TeleaRustCpu => {
                    let bin =
                        self.cfg
                            .ocr_bin
                            .as_deref()
                            .ok_or_else(|| WorkerExecError::Permanent {
                                code: "ocr_bin_unconfigured",
                                msg: "telea inpaint requires --ocr-bin".into(),
                            })?;
                    let args = [
                        "telea",
                        frame_s.as_str(),
                        mask_s.as_str(),
                        pending_s.as_str(),
                    ];
                    ctx.run_with_heartbeat(
                        Duration::from_secs(5),
                        ctx.run_command_guarded(bin, &args, &staging, 16 * 1024),
                    )
                    .await??;
                }
            }
            let size_bytes = Self::finalize_file(ctx, &pending, &final_path, &staging)?;
            return Ok(json!({
                "kind": "inpainted_frame",
                "backend": format!("{backend:?}"),
                "path": rel,
                "size_bytes": size_bytes,
            }));
        }

        let explicit_frames: Option<Vec<String>> =
            if let Some(arr) = ctx.task.payload["frame_paths"].as_array() {
                Some(
                    arr.iter()
                        .filter_map(Value::as_str)
                        .map(str::to_string)
                        .collect(),
                )
            } else {
                ctx.task.payload["frame_path"]
                    .as_str()
                    .map(|one| vec![one.to_string()])
            };
        let payload_width = ctx.task.payload["video_width"]
            .as_u64()
            .map(|v| v as u32)
            .unwrap_or(1280);
        let (frames, video_width, video_height, _cleanup) = if let Some(frame_refs) = explicit_frames {
            if frame_refs.is_empty() {
                // No sampled frames configured: skip watermark detection (empty plan).
                return Ok(json!({ "kind": "watermark_plan", "regions": [] }));
            }
            let mut frames = Vec::with_capacity(frame_refs.len());
            for rel_frame in frame_refs {
                frames.push(
                    self.verify_artifact(&rel_frame, ctx.task.payload.get("input_artifacts"))?,
                );
            }
            let payload_height = ctx.task.payload["video_height"]
                .as_u64()
                .map(|v| v as u32)
                .unwrap_or(720);
            (frames, payload_width, payload_height, CleanupDir::default())
        } else {
            let source_key = ctx.task.payload["source_artifact_path"]
                .as_str()
                .ok_or_else(|| WorkerExecError::Permanent {
                    code: "missing_source_artifact",
                    msg: "watermark requires frame_paths or source_artifact_path".into(),
                })?;
            let source_path =
                self.verify_artifact(source_key, ctx.task.payload.get("source_artifacts"))?;
            let ffprobe = self.cfg.ffprobe_bin.clone();
            let source_c = source_path.clone();
            let probe = ctx
                .run_with_heartbeat(
                    Duration::from_secs(5),
                    tokio::task::spawn_blocking(move || probe_media_sync(&ffprobe, &source_c)),
                )
                .await?
                .map_err(|e| WorkerExecError::Transient {
                    code: "watermark_probe_join",
                    msg: e.to_string(),
                })?
                .map_err(|e| WorkerExecError::Permanent {
                    code: "watermark_probe_failed",
                    msg: e.to_string(),
                })?;
            let video_width = probe
                .video
                .as_ref()
                .and_then(|v| v.width)
                .unwrap_or(payload_width);
            let video_height = probe
                .video
                .as_ref()
                .and_then(|v| v.height)
                .unwrap_or(720);
            let sample_dir = self.cfg.workspace_root.join(format!(
                ".tmp_watermark_{}_{}",
                std::process::id(),
                uuid::Uuid::new_v4().simple()
            ));
            fs::create_dir_all(&sample_dir).map_err(|e| WorkerExecError::Permanent {
                code: "io_error",
                msg: e.to_string(),
            })?;
            let cleanup = CleanupDir(Some(sample_dir.clone()));
            let samples = 16u64;
            let mut frames = Vec::with_capacity(samples as usize);
            for i in 1..=samples {
                let ts_ms = probe.duration_ms.saturating_mul(i) / (samples + 1);
                let ts = format!("{:.3}", ts_ms as f64 / 1000.0);
                let out_path = sample_dir.join(format!("frame_{i}.png"));
                let out_s = out_path.to_string_lossy().into_owned();
                let source_s = source_path.to_string_lossy().into_owned();
                let args = [
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-nostdin",
                    "-y",
                    "-ss",
                    ts.as_str(),
                    "-i",
                    source_s.as_str(),
                    "-frames:v",
                    "1",
                    out_s.as_str(),
                ];
                ctx.run_with_heartbeat(
                    Duration::from_secs(5),
                    ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &args, &sample_dir, 16 * 1024),
                )
                .await?
                .map_err(|e| WorkerExecError::Transient {
                    code: "watermark_sample_failed",
                    msg: e.to_string(),
                })?;
                frames.push(out_path);
            }
            (frames, video_width, video_height, cleanup)
        };
        let ocr_bin = self
            .cfg
            .ocr_bin
            .as_deref()
            .ok_or_else(|| WorkerExecError::Permanent {
                code: "ocr_bin_unconfigured",
                msg: "ocr detection requires --ocr-bin".into(),
            })?;
        let cache_dir =
            self.cfg
                .ocr_cache_dir
                .as_ref()
                .ok_or_else(|| WorkerExecError::Permanent {
                    code: "ocr_cache_missing",
                    msg: "ocr detection requires --ocr-cache-dir".into(),
                })?;
        let cache_s = cache_dir.to_string_lossy().into_owned();
        let staging = self.cfg.workspace_root.join(".tmp_ocr");
        let _ = fs::create_dir_all(&staging);
        let mut all_detections: Vec<OcrDetection> = Vec::new();
        for (idx, frame_path) in frames.iter().enumerate() {
            let fp_s = frame_path.to_string_lossy().into_owned();
            let args = [
                "ocr",
                cache_s.as_str(),
                self.cfg.ocr_model_set.as_str(),
                fp_s.as_str(),
            ];
            let (stdout, _) = ctx
                .run_with_heartbeat(
                    Duration::from_secs(5),
                    ctx.run_command_guarded(ocr_bin, &args, &staging, 64 * 1024),
                )
                .await??;
            let body: Value =
                serde_json::from_slice(&stdout).map_err(|e| WorkerExecError::Transient {
                    code: "ocr_bad_json",
                    msg: e.to_string(),
                })?;
            if let Some(lines) = body["lines"].as_array() {
                for l in lines {
                    if let (Some(score), Some(b)) = (l["score"].as_f64(), l.get("bbox")) {
                        if let Ok(bbox) = serde_json::from_value::<Bbox>(b.clone()) {
                            all_detections.push(OcrDetection {
                                frame_idx: idx,
                                bbox,
                                score: score as f32,
                            });
                        }
                    }
                }
            }
        }
        let min_ratio = ctx.task.payload["min_vote_ratio"].as_f64().unwrap_or(0.3) as f32;
        let min_score = ctx.task.payload["min_score"].as_f64().unwrap_or(0.6) as f32;
        let max_regions = ctx.task.payload["max_regions"].as_u64().unwrap_or(6) as usize;
        let bands = vote_persistent_regions(
            &all_detections,
            frames.len(),
            video_width,
            video_height,
            min_ratio,
            min_score,
            max_regions,
        );
        let rc = ctx.task.payload.get("render_config");
        let remove_sub = rc
            .and_then(|v| v.get("remove_sub"))
            .and_then(Value::as_bool)
            .unwrap_or(true);
        let remove_watermark = rc
            .and_then(|v| v.get("remove_watermark"))
            .and_then(Value::as_bool)
            .unwrap_or(true);
        let regions: Vec<Value> = bands
            .into_iter()
            .filter(|b| {
                if b.label == "subtitle" {
                    remove_sub
                } else {
                    remove_watermark
                }
            })
            .map(|b| {
                json!({
                    "x": b.bbox.x0,
                    "y": b.bbox.y0,
                    "width": b.bbox.x1.saturating_sub(b.bbox.x0),
                    "height": b.bbox.y1.saturating_sub(b.bbox.y0),
                    "kind": b.label,
                })
            })
            .collect();
        Ok(json!({
            "kind": "watermark_plan",
            "regions": regions,
        }))
    }

    pub(super) async fn run_metadata(&self, ctx: &TaskContext) -> Result<Value, WorkerExecError> {
        let source_artifact = ctx.task.payload["source_artifact_path"].as_str();
        let source_rel = ctx.task.payload["source_path"].as_str();
        let src = if let Some(rel) = source_artifact {
            self.verify_artifact(rel, ctx.task.payload.get("source_artifacts"))?
        } else {
            let rel = source_rel.ok_or_else(|| WorkerExecError::Permanent {
                code: "missing_source_path",
                msg: "metadata requires source_artifact_path or source_path".into(),
            })?;
            self.safe_rel(&self.cfg.source_root, rel, false)?
        };
        let ffprobe = self.cfg.ffprobe_bin.clone();
        let probe = ctx
            .run_with_heartbeat(
                Duration::from_secs(5),
                tokio::task::spawn_blocking(move || probe_media_sync(&ffprobe, &src)),
            )
            .await?
            .map_err(|e| WorkerExecError::Transient {
                code: "metadata_probe_join",
                msg: e.to_string(),
            })?
            .map_err(|e| WorkerExecError::Permanent {
                code: "metadata_probe_failed",
                msg: e.to_string(),
            })?;
        Ok(json!({
            "kind": "metadata",
            "duration_ms": probe.duration_ms,
        }))
    }
}
