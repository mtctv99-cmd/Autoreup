use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

use domain::AudioMode;
use serde_json::{json, Value};
use worker_sdk::{SdkError, TaskContext};

use super::ai_cli::{check_thumbnail_quality, decode_base64, encode_base64};
use super::{extract_pcm16_data, write_pcm16_wav, MediaWorkerExecutor, Segment, WorkerExecError};
use crate::{
    build_ass_subtitles, build_final_overlays_args,
    build_thumbnail_frame_args, concat_chunks_with_verified_fallback, probe_media_sync,
    validate_full_decode_sync, AssStyleConfig, FinalOverlayPlan, OverlayChunkPlan, SubtitleCue,
};

fn png_dimensions(path: &Path) -> Option<(u32, u32)> {
    let bytes = fs::read(path).ok()?;
    if bytes.len() >= 24 && bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
        let w = u32::from_be_bytes(bytes[16..20].try_into().ok()?);
        let h = u32::from_be_bytes(bytes[20..24].try_into().ok()?);
        if w > 0 && h > 0 {
            return Some((w, h));
        }
    }
    None
}

fn is_image_bytes(bytes: &[u8]) -> bool {
    bytes.starts_with(&[0xff, 0xd8, 0xff])
        || bytes.starts_with(b"\x89PNG\r\n\x1a\n")
        || (bytes.len() >= 12 && &bytes[..4] == b"RIFF" && &bytes[8..12] == b"WEBP")
        || bytes.starts_with(b"GIF8")
}

fn detect_image_mime(bytes: &[u8]) -> &'static str {
    if bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
        "image/png"
    } else if bytes.len() >= 12 && &bytes[..4] == b"RIFF" && &bytes[8..12] == b"WEBP" {
        "image/webp"
    } else if bytes.starts_with(b"GIF8") {
        "image/gif"
    } else {
        "image/jpeg"
    }
}

fn decode_image_url(url: &str) -> Option<Vec<u8>> {
    if !url.starts_with("data:image/") {
        return None;
    }
    let idx = url.find("base64,")?;
    decode_base64(&url[idx + 7..])
}

fn extract_generated_image_ref(parsed: &Value) -> Option<(Option<Vec<u8>>, Option<String>)> {
    let message = parsed.pointer("/choices/0/message")?;
    if let Some(images) = message.get("images").and_then(Value::as_array) {
        for image in images {
            let url = image
                .pointer("/image_url/url")
                .or_else(|| image.pointer("/url"))
                .and_then(Value::as_str)
                .unwrap_or("");
            if let Some(bytes) = decode_image_url(url) {
                return Some((Some(bytes), None));
            }
            if url.starts_with("http://") || url.starts_with("https://") || url.starts_with('/') {
                return Some((None, Some(url.to_string())));
            }
        }
    }
    let content = message.get("content").and_then(Value::as_str).unwrap_or("");
    if let Some(idx) = content.find("data:image/") {
        let tail = &content[idx..];
        let end = tail.find(')').unwrap_or(tail.len());
        let url = tail[..end].trim().trim_matches('"');
        if let Some(bytes) = decode_image_url(url) {
            return Some((Some(bytes), None));
        }
    }
    if let Some(idx) = content.find("](/") {
        let tail = &content[idx + 2..];
        let end = tail.find(')').unwrap_or(tail.len());
        let url = tail[..end].trim();
        if url.starts_with('/') {
            return Some((None, Some(url.to_string())));
        }
    }
    None
}

#[derive(Debug, Clone)]
struct SeriesEpisodePlan {
    path: Option<String>,
    current: bool,
}

#[derive(Debug, Clone)]
struct SeriesConcatPlan {
    output_path: String,
    episodes: Vec<SeriesEpisodePlan>,
    series_artifacts: Value,
}

fn series_invalid(msg: impl Into<String>) -> WorkerExecError {
    WorkerExecError::Permanent {
        code: "series_concat_invalid",
        msg: msg.into(),
    }
}

fn parse_series_concat_plan(payload: &Value) -> Result<Option<SeriesConcatPlan>, WorkerExecError> {
    let Some(value) = payload.get("series_concat") else {
        return Ok(None);
    };
    if !value.is_object() {
        return Ok(None);
    }
    let output_path = value
        .get("output_path")
        .and_then(Value::as_str)
        .filter(|path| !path.is_empty())
        .ok_or_else(|| series_invalid("series_concat output_path is required"))?
        .to_owned();
    let raw_episodes = value
        .get("episodes")
        .and_then(Value::as_array)
        .ok_or_else(|| series_invalid("series_concat episodes is required"))?;
    if raw_episodes.is_empty() {
        return Err(series_invalid("series_concat episodes cannot be empty"));
    }
    let series_artifacts = value
        .get("series_artifacts")
        .cloned()
        .ok_or_else(|| series_invalid("series_concat series_artifacts is required"))?;
    if !series_artifacts.is_array() {
        return Err(series_invalid(
            "series_concat series_artifacts must be an array",
        ));
    }
    let mut episodes = Vec::with_capacity(raw_episodes.len());
    let mut current_count = 0usize;
    for raw in raw_episodes {
        let episode_obj = raw
            .as_object()
            .ok_or_else(|| series_invalid("series_concat episode must be an object"))?;
        let current = episode_obj
            .get("current")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let path = match episode_obj.get("path") {
            None | Some(Value::Null) => None,
            Some(Value::String(path)) if !path.is_empty() => Some(path.clone()),
            Some(Value::String(_)) if current => None,
            Some(Value::String(_)) => return Err(series_invalid("episode path cannot be empty")),
            Some(_) => return Err(series_invalid("episode path must be a string")),
        };
        if current {
            current_count += 1;
        } else if path.is_none() {
            return Err(series_invalid("non-current episode is missing path"));
        }
        episodes.push(SeriesEpisodePlan { path, current });
    }
    if current_count != 1 {
        return Err(series_invalid(
            "series_concat requires exactly one current episode",
        ));
    }
    Ok(Some(SeriesConcatPlan {
        output_path,
        episodes,
        series_artifacts,
    }))
}

fn clean_encode_args(mut args: Vec<String>, bt709_rgb: bool) -> Vec<String> {
    // The intermediate feeds all channel renders. Keep the YUV planes and audio
    // lossless, without holding an NVENC slot throughout the inference pass.
    for arg in &mut args {
        if arg == "aac" {
            *arg = "alac".into();
        } else if bt709_rgb && arg.contains("format=yuv420p") {
            *arg = arg.replace("format=yuv420p", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p");
        }
    }
    let mut options = vec!["-qp", "0", "-preset", "ultrafast"];
    if bt709_rgb {
        options.extend(["-colorspace", "bt709"]);
    }
    args.splice(args.len()-1..args.len()-1, options.into_iter().map(str::to_owned));
    args
}

fn duration_qa(video: Option<u64>, audio: Option<u64>) -> Value {
    let drift = video.zip(audio).map(|(v,a)| v.abs_diff(a));
    let status = match drift {
        Some(ms) if ms > 150 => "warning",
        Some(_) => "ok",
        None => "not_measured",
    };
    json!({"status":status,"video_ms":video,"audio_ms":audio,"drift_ms":drift,"threshold_ms":150})
}

impl MediaWorkerExecutor {
    async fn render_overlay_attempt(
        &self,
        ctx: &TaskContext,
        plan: &OverlayChunkPlan,
        staging: &Path,
        lama_fps: Option<&str>,
        bt709: bool,
        gpu: Option<u32>,
    ) -> Result<(Vec<u8>, String), SdkError> {
        let encode = |args| {
            if ctx.task.stage == "clean_chunk" {
                clean_encode_args(args, bt709 && lama_fps.is_some())
            } else {
                select_device(args, gpu)
            }
        };
        if let Some(fps) = lama_fps {
            let (Some(bin), Some(model)) = (&self.cfg.lama_bin, &self.cfg.lama_model) else {
                return Err(SdkError::InvalidResponse("LaMa binary and model are required".into()));
            };
            let payload = &ctx.task.payload;
            let rc = &payload["render_config"];
            let segments: Vec<_> = payload["transcript"]["segments"].as_array().into_iter().flatten()
                .map(|s| json!({"start_ms":s["start_ms"], "end_ms":s["end_ms"]}))
                .collect();
            let spec = json!({
                "segments": segments,
                "detect_sub": rc["remove_sub"].as_bool().unwrap_or(true),
                "detect_logo": rc["remove_watermark"].as_bool().unwrap_or(true),
                "explicit_regions": !rc["inpaint_regions"].is_null(),
                "width": plan.video_width, "height": plan.video_height,
                "source": plan.source_video, "start_ms": plan.start_ms,
                "duration_ms": plan.duration_ms, "fps": fps, "regions": plan.blur_regions,
                "ffmpeg": self.cfg.ffmpeg_bin, "gpu": self.cfg.lama_gpu_enabled,
                "encode_args": encode(crate::filter_graph::overlay_output_args(plan, "1:a:0?")),
            });
            fs::write(staging.join("lama.json"), spec.to_string())
                .map_err(|e| SdkError::Transport(e.to_string()))?;
            let model = model.to_string_lossy();
            return ctx.run_command_guarded(bin, &[&model, "--video", "lama.json"], staging, 16384).await;
        }
        let pre_cut = ctx.task.stage == "overlay_chunk" && ctx.task.payload["clean_artifact_path"].is_string();
        let args = encode(crate::filter_graph::overlay_input_args(plan, pre_cut));
        let refs: Vec<_> = args.iter().map(String::as_str).collect();
        ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &refs, staging, 16384).await
    }

    pub(super) async fn run_overlay_chunk(
        &self,
        ctx: &TaskContext,
        out_rel: Option<&str>,
    ) -> Result<Value, WorkerExecError> {
        let payload = &ctx.task.payload;
        let started = std::time::Instant::now();
        let clean = ctx.task.stage == "clean_chunk";
        let kind = if clean { "cleaned_chunk" } else { "rendered_chunk" };
        let reuse = !clean && !payload["clean_artifact_path"].is_null();
        let mode_str = payload["workflow_mode"].as_str();
        let (rel, final_path, staging) = self.prepare_attempt_output(out_rel)?;
        let pending = staging.join("output.mp4");

        if mode_str.is_none() && !reuse && payload["source_artifact_path"].is_null() {
            // Legacy/synthetic v1 mode without media source artifact.
            let args = vec![
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=320x180:r=24:d=1",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=mono",
                "-t",
                "1.0",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-y",
            ];
            let p_str = pending.to_string_lossy().into_owned();
            let mut full = args;
            full.push(&p_str);
            ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &full, &staging, 16 * 1024)
                .await?;
            Self::finalize_file(ctx, &pending, &final_path, &staging)?;
            return Ok(json!({ "kind": kind, "path": rel }));
        }

        let (key, refs) = if reuse {
            ("clean_artifact_path", "clean_artifacts")
        } else {
            ("source_artifact_path", "source_artifacts")
        };
        let src_key = payload[key]
            .as_str()
            .ok_or_else(|| WorkerExecError::Permanent {
                code: "missing_source_artifact",
                msg: "missing source_artifact_path".into(),
            })?;
        let src_path = self.verify_render_input(src_key, payload.get(refs)).await?;
        let start_ms = ctx.task.payload["start_ms"].as_u64().unwrap_or(0);
        let end_ms = ctx.task.payload["end_ms"].as_u64().unwrap_or(0);
        if end_ms <= start_ms {
            return Err(WorkerExecError::Permanent {
                code: "bad_interval",
                msg: "invalid render interval".into(),
            });
        }

        let probe = self.media_header(&src_path).await?;
        let video = probe.video.ok_or_else(|| WorkerExecError::Permanent {
            code: "missing_video_stream",
            msg: "source has no video stream".into(),
        })?;
        let width = video.width.unwrap_or(1280);
        let height = video.height.unwrap_or(720);

        let mut ass_path: Option<String> = None;
        let tr = &ctx.task.payload["transcript"];
        if !clean && tr["kind"].as_str() != Some("no_speech") {
            if let Ok(segs) = serde_json::from_value::<Vec<Segment>>(tr["segments"].clone()) {
                let cues: Vec<SubtitleCue> = segs
                    .into_iter()
                    .filter(|s| s.end_ms > start_ms && s.start_ms < end_ms)
                    .map(|s| SubtitleCue {
                        start_ms: s.start_ms.saturating_sub(start_ms),
                        end_ms: s.end_ms.min(end_ms).saturating_sub(start_ms),
                        text: s.text,
                    })
                    .collect();
                if !cues.is_empty() {
                    let ass_file = staging.join("subs.ass");
                    let mut style = AssStyleConfig::default();
                    let scale_v = height as f64 / 1080.0;
                    let rc = ctx.task.payload.get("render_config");
                    let sub = rc.and_then(|r| r.get("subtitle"));
                    let raw_font_size = sub
                        .and_then(|s| s.get("font_size"))
                        .and_then(Value::as_u64)
                        .unwrap_or(32);
                    style.font_size = (((raw_font_size as f64) * scale_v).round() as u32).max(16);
                    let plain = sub
                        .and_then(|s| s.get("plain"))
                        .and_then(Value::as_bool)
                        .unwrap_or(true);
                    if let Some(f) = sub.and_then(|s| s.get("font_family")).and_then(Value::as_str) {
                        if !f.trim().is_empty() {
                            style.font_family = f.trim().to_string();
                        }
                    }
                    if plain {
                        style.primary_color = "#FFFFFF".into();
                        style.outline_width = 0;
                        style.shadow = 0;
                    } else {
                        if let Some(c) = sub
                            .and_then(|s| s.get("primary_color").or_else(|| s.get("font_color")))
                            .and_then(Value::as_str)
                        {
                            if c.starts_with('#') && c.len() == 7 {
                                style.primary_color = c.to_string();
                            }
                        }
                        if let Some(c) = sub.and_then(|s| s.get("outline_color")).and_then(Value::as_str) {
                            if c.starts_with('#') && c.len() == 7 {
                                style.outline_color = c.to_string();
                            }
                        }
                        let raw_outline = sub
                            .and_then(|s| s.get("outline_width"))
                            .and_then(Value::as_f64)
                            .unwrap_or(2.0);
                        style.outline_width = if raw_outline > 2.0 {
                            ((raw_outline * scale_v).round() as u32).max(2)
                        } else {
                            ((style.font_size as f64 * 0.28).round() as u32).max(3)
                        };
                        style.shadow = 0;
                    }
                    let raw_margin_v = sub
                        .and_then(|s| s.get("margin_v"))
                        .and_then(Value::as_u64)
                        .unwrap_or(50);
                    let mut margin_v = (((raw_margin_v as f64) * scale_v).round() as u32).max(35);
                    if let Some(ai) = rc.and_then(|r| r.get("ai_badge")) {
                        if ai.get("enabled").and_then(Value::as_bool).unwrap_or(false) {
                            let bar_h = ai
                                .get("bar_height")
                                .and_then(Value::as_u64)
                                .unwrap_or(34);
                            let margin_y = ai
                                .get("margin_y")
                                .and_then(Value::as_u64)
                                .unwrap_or(18);
                            margin_v = margin_v.max((bar_h + margin_y + 10) as u32);
                        }
                    }
                    style.margin_v = margin_v;
                    if let Some(b) = sub.and_then(|s| s.get("bold")).and_then(Value::as_bool) {
                        style.bold = b;
                    }
                    let ass_text = build_ass_subtitles(&cues, width, height, &style);
                    fs::write(&ass_file, ass_text).map_err(|e| WorkerExecError::Permanent {
                        code: "io_error",
                        msg: e.to_string(),
                    })?;
                    ass_path = Some("subs.ass".into());
                }
            }
        }

        let (watermark_engine, blur_regions, lama) = if reuse {
            (crate::watermark::WatermarkEngine::Skip, Vec::new(), false)
        } else {
            crate::watermark::cleanup_plan(
                &ctx.task.payload,
                width,
                height,
                self.cfg.lama_bin.is_some() && self.cfg.lama_model.is_some(),
            ).map_err(|msg| WorkerExecError::Permanent { code: "invalid_cleanup", msg })?
        };
        let bt709 = video.color_space.as_deref() == Some("bt709");
        let lama_fps = lama.then(|| video.r_frame_rate.as_deref().unwrap_or(""));
        let cleanup_engine = if reuse { json!("reused") } else if lama { json!("lama") } else { json!(watermark_engine) };
        let mut acquired_gpu = None;
        let encoder = if !clean && self.cfg.video_encoder == "h264_nvenc" {
            match ctx
                .acquire_gpu("nvenc", None, Some(ctx.task.lease_ttl_secs))
                .await
            {
                Ok(slot) => {
                    acquired_gpu = Some(slot.gpu_index);
                    "h264_nvenc".to_string()
                }
                Err(SdkError::GpuBusy(_)) => "libx264".to_string(),
                Err(e) => return Err(e.into()),
            }
        } else {
            "libx264".to_string()
        };

        let rc = payload.get("render_config").filter(|_| !clean);
        let zoom = rc
            .and_then(|v| v.get("zoom"))
            .and_then(Value::as_f64)
            .filter(|z| z.is_finite())
            .map(|z| z.clamp(1.0, 3.0) as f32)
            .unwrap_or(1.0);
        let flip = rc
            .and_then(|v| v.get("flip"))
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let plan = OverlayChunkPlan {
            source_video: src_path.to_string_lossy().into_owned(),
            output_path: pending.to_string_lossy().into_owned(),
            start_ms: if reuse { 0 } else { start_ms },
            duration_ms: end_ms - start_ms,
            video_width: width,
            video_height: height,
            audio_mode: AudioMode::SubtitleOnly, // chunk renders video+burned subs; final_concat handles dubbed mux
            dubbed_wav: None,
            vocals_wav: None,
            ass_path,
            blur_regions,
            watermark_engine,
            video_encoder: encoder,
            threads: self.cfg.threads,
            duck_db: -20.0,
            speech_intervals_ms: vec![],
            zoom,
            flip,
        };

        let render_res = ctx
            .run_with_heartbeat(
                Duration::from_secs(5),
                self.render_overlay_attempt(ctx, &plan, &staging, lama_fps, bt709, acquired_gpu),
            )
            .await;

        let final_res: Result<Vec<u8>, WorkerExecError> = match render_res {
            Ok(Ok((stdout, _))) => Ok(stdout),
            Ok(Err(SdkError::SubprocessFailed { stderr, .. }))
                if nvenc_oom(acquired_gpu, &stderr) =>
            {
                // Keep the slot until fail_task records the cooldown and releases it atomically.
                return Err(WorkerExecError::GpuOom { code: "gpu_oom", msg: stderr });
            }
            Ok(Err(_)) if plan.video_encoder == "h264_nvenc" => {
                let mut cpu_plan = plan;
                cpu_plan.video_encoder = "libx264".into();
                ctx.run_with_heartbeat(
                    Duration::from_secs(5),
                    self.render_overlay_attempt(ctx, &cpu_plan, &staging, lama_fps, bt709, None),
                )
                .await
                .and_then(|result| result)
                .map(|(stdout, _)| stdout)
                .map_err(WorkerExecError::from)
            }
            Ok(Err(e)) => Err(WorkerExecError::from(e)),
            Err(e) => Err(WorkerExecError::from(e)),
        };

        if acquired_gpu.is_some() {
            let _ = ctx.release_gpu().await;
        }
        let stdout = final_res?;
        let mut cleanup = if lama {
            serde_json::from_slice::<Value>(&stdout).map_err(|e| WorkerExecError::Transient {
                code: "lama_report_invalid",
                msg: e.to_string(),
            })?
        } else {
            json!({"engine":cleanup_engine})
        };
        if clean {
            if !cleanup.is_object() {
                return Err(WorkerExecError::Transient {
                    code: "lama_report_invalid", msg: "expected JSON object".into(),
                });
            }
            cleanup["elapsed_ms"] = json!(started.elapsed().as_millis());
            if !cleanup["qa"].is_object() {
                cleanup["qa"] = json!({"status":"not_measured","samples":0});
            }
            let verified = self.media_header(&pending).await?;
            if verified.video.is_none() || verified.duration_ms.abs_diff(end_ms - start_ms) > 150 {
                return Err(WorkerExecError::Permanent {
                    code: "bad_clean_chunk",
                    msg: format!("expected {} ms video, got {} ms", end_ms-start_ms, verified.duration_ms),
                });
            }
        }
        let size = Self::finalize_file(ctx, &pending, &final_path, &staging)?;
        Ok(json!({ "kind": kind, "path": rel, "cleanup": cleanup, "duration_ms": end_ms-start_ms, "size_bytes": size }))
    }

    pub(super) async fn run_final_concat(
        &self,
        ctx: &TaskContext,
        out_rel: Option<&str>,
    ) -> Result<Value, WorkerExecError> {
        let inputs: Vec<String> = serde_json::from_value(ctx.task.payload["inputs"].clone())
            .map_err(|e| WorkerExecError::Permanent {
                code: "missing_inputs",
                msg: e.to_string(),
            })?;
        let unique: HashSet<&String> = inputs.iter().collect();
        if inputs.is_empty() || unique.len() != inputs.len() {
            return Err(WorkerExecError::Permanent {
                code: "invalid_inputs",
                msg: "final_concat inputs must be non-empty and unique".into(),
            });
        }
        let mut chunk_paths = Vec::with_capacity(inputs.len());
        for rel in &inputs {
            chunk_paths.push(self.verify_render_input(rel, ctx.task.payload.get("input_artifacts")).await?);
        }

        let (rel, final_path, staging) = self.prepare_attempt_output(out_rel)?;
        let concat_only = staging.join("concat.mp4");
        let manifest = self.cfg.workspace_root.join(format!(
            ".concat_{}_{}.ffconcat",
            ctx.task.task_id,
            uuid::Uuid::new_v4().simple()
        ));
        let pending = staging.join("output.mp4");

        let ffmpeg = self.cfg.ffmpeg_bin.clone();
        let ffprobe = self.cfg.ffprobe_bin.clone();
        let threads = self.cfg.threads;
        let dubbed = ctx.task.payload["workflow_mode"].as_str() == Some("tts_dubbed");
        let separate = super::separation::wants_background(&ctx.task.payload);
        let concat_target = if dubbed || separate {
            concat_only.clone()
        } else {
            pending.clone()
        };
        let chunk_clone = chunk_paths.clone();
        let manifest_c = manifest.clone();
        let target_c = concat_target.clone();
        let concat_res = ctx
            .run_with_heartbeat(Duration::from_secs(5), async move {
                tokio::task::spawn_blocking(move || {
                    let refs: Vec<&Path> = chunk_clone.iter().map(PathBuf::as_path).collect();
                    concat_chunks_with_verified_fallback(
                        &ffmpeg,
                        &ffprobe,
                        &refs,
                        &manifest_c,
                        &target_c,
                        threads,
                    )
                    .map_err(|e| e.to_string())
                })
                .await
                .map_err(|e| e.to_string())?
            })
            .await;
        let _ = fs::remove_file(&manifest);
        concat_res?.map_err(|msg| WorkerExecError::Permanent {
            code: "concat_failed",
            msg,
        })?;

        if dubbed || separate {
            self.mux_final_audio(ctx, &staging, &concat_only, &pending, dubbed, separate)
                .await?;
        }
        if let Some(rc) = ctx.task.payload.get("render_config") {
            self.apply_final_overlays(ctx, &staging, &pending, rc)
                .await?;
        }

        let ffmpeg = self.cfg.ffmpeg_bin.clone();
        let pending_c = pending.clone();
        tokio::task::spawn_blocking(move || validate_full_decode_sync(&ffmpeg, &pending_c))
            .await
            .map_err(|e| WorkerExecError::Transient {
                code: "join_error",
                msg: e.to_string(),
            })?
            .map_err(|e| WorkerExecError::Permanent {
                code: "final_decode_failed",
                msg: e.to_string(),
            })?;
        let qa = match self.media_header(&pending).await {
            Ok(info) => duration_qa(
                info.video.and_then(|v| v.duration_ms),
                info.audio.and_then(|a| a.duration_ms),
            ),
            Err(_) => duration_qa(None,None),
        };
        Self::finalize_file(ctx, &pending, &final_path, &staging)?;
        if let Some(plan) = parse_series_concat_plan(&ctx.task.payload)? {
            let full_series_path = self.run_series_concat(ctx, plan, &final_path).await?;
            return Ok(json!({
                "kind": "finalized",
                "path": rel,
                "full_series_path": full_series_path,
                "qa": qa,
            }));
        }
        Ok(json!({ "kind": "finalized", "path": rel, "qa": qa }))
    }

    async fn run_series_concat(
        &self,
        ctx: &TaskContext,
        plan: SeriesConcatPlan,
        final_path: &Path,
    ) -> Result<String, WorkerExecError> {
        let mut inputs = Vec::with_capacity(plan.episodes.len());
        for episode in &plan.episodes {
            if episode.current {
                inputs.push(final_path.to_path_buf());
            } else {
                let path = episode
                    .path
                    .as_deref()
                    .ok_or_else(|| series_invalid("segment episode path missing"))?;
                inputs.push(self.verify_artifact(path, Some(&plan.series_artifacts))?);
            }
        }
        if inputs.is_empty() {
            return Err(series_invalid("series_concat has no inputs"));
        }
        let target = self.safe_rel(&self.cfg.workspace_root, &plan.output_path, true)?;
        let filename = target
            .file_name()
            .and_then(|name| name.to_str())
            .ok_or_else(|| series_invalid("invalid series output filename"))?;
        let temp = target.with_file_name(format!(
            ".{filename}.{}.{}.tmp.mp4",
            std::process::id(),
            uuid::Uuid::new_v4().simple()
        ));
        let manifest = self.cfg.workspace_root.join(format!(
            ".concat_series_{}_{}.ffconcat",
            ctx.task.task_id,
            uuid::Uuid::new_v4().simple()
        ));

        let ffmpeg = self.cfg.ffmpeg_bin.clone();
        let ffprobe = self.cfg.ffprobe_bin.clone();
        let threads = self.cfg.threads;
        let temp_c = temp.clone();
        let manifest_c = manifest.clone();
        let concat_res = ctx
            .run_with_heartbeat(Duration::from_secs(5), async move {
                tokio::task::spawn_blocking(move || -> Result<(), String> {
                    if inputs.len() == 1 {
                        fs::copy(&inputs[0], &temp_c).map_err(|e| format!("copy episode: {e}"))?;
                        validate_full_decode_sync(&ffmpeg, &temp_c).map_err(|e| e.to_string())
                    } else {
                        let refs: Vec<&Path> = inputs.iter().map(PathBuf::as_path).collect();
                        concat_chunks_with_verified_fallback(
                            &ffmpeg,
                            &ffprobe,
                            &refs,
                            &manifest_c,
                            &temp_c,
                            threads,
                        )
                        .map(|_| ())
                        .map_err(|e| e.to_string())
                    }
                })
                .await
                .map_err(|e| format!("join error: {e}"))?
            })
            .await;
        let _ = fs::remove_file(&manifest);
        match concat_res {
            Ok(Ok(())) => {}
            Ok(Err(msg)) => {
                let _ = fs::remove_file(&temp);
                return Err(WorkerExecError::Transient {
                    code: "series_concat_failed",
                    msg,
                });
            }
            Err(err) => {
                let _ = fs::remove_file(&temp);
                return Err(err.into());
            }
        }
        let size = match fs::metadata(&temp) {
            Ok(meta) => meta.len(),
            Err(err) => {
                let _ = fs::remove_file(&temp);
                return Err(WorkerExecError::Transient {
                    code: "series_concat_failed",
                    msg: format!("series output missing: {err}"),
                });
            }
        };
        if size == 0 {
            let _ = fs::remove_file(&temp);
            return Err(WorkerExecError::Transient {
                code: "series_concat_failed",
                msg: "series concat produced an empty file".into(),
            });
        }
        let sync_failure = |err: std::io::Error| WorkerExecError::Transient {
            code: "series_sync_failed",
            msg: err.to_string(),
        };
        fs::OpenOptions::new().write(true).open(&temp)
            .and_then(|file| file.sync_all()).map_err(sync_failure)?;
        if ctx.is_aborted() {
            return Err(WorkerExecError::LeaseLost("lease expired during series sync".into()));
        }
        if let Err(err) = fs::rename(&temp, &target) {
            let _ = fs::remove_file(&temp);
            return Err(WorkerExecError::Transient {
                code: "series_concat_failed",
                msg: format!("rename series output: {err}"),
            });
        }
        #[cfg(unix)]
        if let Some(parent) = target.parent() {
            fs::File::open(parent).and_then(|dir| dir.sync_all()).map_err(sync_failure)?;
        }
        Ok(plan.output_path)
    }

    async fn mux_final_audio(
        &self,
        ctx: &TaskContext,
        staging: &Path,
        concat_only: &Path,
        pending: &Path,
        dubbed: bool,
        separate: bool,
    ) -> Result<(), WorkerExecError> {
        let src_key = ctx.task.payload["source_artifact_path"]
            .as_str()
            .ok_or_else(|| WorkerExecError::Permanent {
                code: "missing_source_artifact",
                msg: "missing source_artifact_path".into(),
            })?;
        let src_path = self.verify_render_input(src_key, ctx.task.payload.get("source_artifacts")).await?;
        let probe = self.media_header(&src_path).await?;
        let duration_ms = probe.duration_ms;
        let bg_path = if separate {
            self.background_stem(ctx, staging, &src_path, duration_ms).await?
        } else {
            src_path
        };
        if !dubbed {
            ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &[
                "-v", "error", "-nostdin", "-xerror", "-i", &concat_only.to_string_lossy(),
                "-i", &bg_path.to_string_lossy(), "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-movflags", "+faststart", &pending.to_string_lossy(),
            ], staging, 16384).await?;
            return Ok(());
        }
        let dubbed_arr = ctx.task.payload["dubbed_audio"].as_array().ok_or_else(|| {
            WorkerExecError::Permanent {
                code: "missing_dubbed_audio",
                msg: "missing dubbed_audio".into(),
            }
        })?;
        let transcripts = ctx.task.payload["transcripts"].as_array().ok_or_else(|| {
            WorkerExecError::Permanent {
                code: "missing_transcripts",
                msg: "missing transcripts".into(),
            }
        })?;
        let invalid_window = || WorkerExecError::Permanent {
            code: "bad_dubbed_item",
            msg: "dubbed chunk coverage differs from probe timeline".into(),
        };
        if dubbed_arr.is_empty() || transcripts.len() != dubbed_arr.len() {
            return Err(invalid_window());
        }
        let bounds = if let Some(plan) = ctx.task.payload.get("boundaries_ms") {
            let times: Vec<u64> =
                serde_json::from_value(plan.clone()).map_err(|_| invalid_window())?;
            if times.len() != dubbed_arr.len() + 1
                || !domain::chunking::valid_automatic_boundaries(duration_ms, &times)
            {
                return Err(invalid_window());
            }
            times
        } else {
            (0..=dubbed_arr.len())
                .map(|i| duration_ms * i as u64 / dubbed_arr.len() as u64)
                .collect()
        };
        let mut full_pcm: Vec<u8> = Vec::new();
        for (idx, item) in dubbed_arr.iter().enumerate() {
            let chunk_bytes = ((bounds[idx + 1] - bounds[idx]) as usize) * 32;
            if (item["kind"] == "no_speech") != (transcripts[idx]["kind"] == "no_speech") {
                return Err(invalid_window());
            }
            if item["kind"].as_str() == Some("no_speech") {
                full_pcm.resize(full_pcm.len() + chunk_bytes, 0);
            } else {
                let p_rel = item["path"]
                    .as_str()
                    .ok_or_else(|| WorkerExecError::Permanent {
                        code: "bad_dubbed_item",
                        msg: "missing dubbed chunk path".into(),
                    })?;
                let p = self.verify_artifact(p_rel, ctx.task.payload.get("dubbed_artifacts"))?;
                let wav_bytes = fs::read(&p).map_err(|e| WorkerExecError::Permanent {
                    code: "io_error",
                    msg: e.to_string(),
                })?;
                let pcm = extract_pcm16_data(&wav_bytes)?;
                if pcm.len() != chunk_bytes {
                    return Err(invalid_window());
                }
                full_pcm.extend_from_slice(pcm);
            }
        }
        let dubbed_wav = staging.join("dubbed_full.wav");
        write_pcm16_wav(&dubbed_wav, 16_000, 1, &full_pcm)?;

        let mut speech_intervals: Vec<(u64, u64)> = Vec::new();
        for tr in transcripts {
            if let Some(arr) = tr["segments"].as_array() {
                for s in arr {
                    if let (Some(a), Some(b)) = (s["start_ms"].as_u64(), s["end_ms"].as_u64()) {
                        speech_intervals.push((a, b));
                    }
                }
            }
        }
        let concat_s = concat_only.to_string_lossy().into_owned();
        let src_s = bg_path.to_string_lossy().into_owned();
        let dub_s = dubbed_wav.to_string_lossy().into_owned();
        let out_s = pending.to_string_lossy().into_owned();

        let mut args = vec![
            "-hide_banner".to_string(),
            "-loglevel".into(),
            "error".into(),
            "-nostdin".into(),
            "-xerror".into(),
            "-i".into(),
            concat_s,
        ];
        let filter_complex = if separate && !speech_intervals.is_empty() {
            args.extend(["-i".into(), src_s, "-i".into(), dub_s]);
            "[1:a:0]aresample=48000,volume=0.35[bg];[2:a:0]aresample=48000[fg];[fg][bg]amix=inputs=2:duration=first:normalize=0[aout]".to_owned()
        } else if speech_intervals.is_empty() && (separate || probe.audio.is_some()) {
            args.extend(["-i".into(), src_s]);
            "[1:a:0]aresample=48000[aout]".to_string()
        } else if probe.audio.is_some() && !speech_intervals.is_empty() {
            args.extend(["-i".into(), src_s, "-i".into(), dub_s]);
            let cond = speech_intervals
                .iter()
                .map(|(s, e)| {
                    format!(
                        "between(t,{}.{:03},{}.{:03})",
                        s / 1000,
                        s % 1000,
                        e / 1000,
                        e % 1000
                    )
                })
                .collect::<Vec<_>>()
                .join("+");
            "[1:a:0]volume='if(".to_owned()
                + &cond
                + ",0.0100,0.1000)':eval=frame[bg];[2:a:0]aresample=48000[fg];[bg][fg]amix=inputs=2:duration=first:normalize=0[aout]"
        } else {
            args.extend(["-i".into(), dub_s]);
            "[1:a:0]aresample=48000[aout]".to_string()
        };
        args.extend([
            "-filter_complex".into(),
            filter_complex,
            "-map".into(),
            "0:v:0".into(),
            "-map".into(),
            "[aout]".into(),
            "-dn".into(),
            "-map_metadata".into(),
            "-1".into(),
            "-map_chapters".into(),
            "-1".into(),
            "-c:v".into(),
            "copy".into(),
            "-c:a".into(),
            "aac".into(),
            "-ar".into(),
            "48000".into(),
            "-ac".into(),
            "2".into(),
            "-movflags".into(),
            "+faststart".into(),
            "-y".into(),
            out_s,
        ]);
        let refs: Vec<&str> = args.iter().map(String::as_str).collect();
        ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &refs, staging, 16 * 1024)
            .await?;
        Ok(())
    }

    fn resolve_asset_file(&self, rel: &str) -> Option<String> {
        let rel = rel.trim();
        if rel.is_empty() || rel.contains("..") {
            return None;
        }
        let deploy_root = self.cfg.workspace_root.parent().unwrap_or(&self.cfg.workspace_root);
        let p = deploy_root.join(rel);
        p.is_file().then(|| p.to_string_lossy().into_owned())
    }

    async fn apply_final_overlays(
        &self,
        ctx: &TaskContext,
        staging: &Path,
        pending: &Path,
        rc: &Value,
    ) -> Result<(), WorkerExecError> {
        let logo_cfg = rc.get("logo");
        let logo_path = if logo_cfg
            .and_then(|v| v.get("enabled"))
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            self.resolve_asset_file(
                logo_cfg
                    .and_then(|v| v.get("path"))
                    .and_then(Value::as_str)
                    .unwrap_or("data/assets/logo.png"),
            )
        } else {
            None
        };

        let sticker_cfg = rc.get("sticker");
        let sticker_enabled = sticker_cfg
            .and_then(|v| v.get("enabled"))
            .and_then(Value::as_bool)
            .unwrap_or(false)
            && sticker_cfg
                .and_then(|v| v.get("mode"))
                .and_then(Value::as_str)
                .unwrap_or("sprite_trucks")
                == "sprite_trucks";
        let truck_sprite_path = if sticker_enabled {
            self.resolve_asset_file(
                sticker_cfg
                    .and_then(|v| v.get("path"))
                    .and_then(Value::as_str)
                    .unwrap_or("data/assets/truck_sprite.png"),
            )
        } else {
            None
        };

        let ai_cfg = rc.get("ai_badge");
        let ai_badge_enabled = ai_cfg
            .and_then(|v| v.get("enabled"))
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let desired_final_speed = rc
            .get("final_speed")
            .and_then(Value::as_f64)
            .filter(|s| s.is_finite())
            .map(|s| s.clamp(0.5, 2.0))
            .unwrap_or(1.0);
        let download_baseline = ctx
            .task
            .payload
            .get("download_speed")
            .and_then(Value::as_f64)
            .filter(|s| s.is_finite() && *s > 0.0)
            .unwrap_or(1.0);
        let final_speed = (desired_final_speed / download_baseline).clamp(0.5, 2.0) as f32;
        let speed_changed = (final_speed - 1.0).abs() > 0.01;
        if logo_path.is_none() && truck_sprite_path.is_none() && !ai_badge_enabled && !speed_changed
        {
            return Ok(());
        }

        let ffprobe = self.cfg.ffprobe_bin.clone();
        let in_c = pending.to_path_buf();
        let probe = tokio::task::spawn_blocking(move || probe_media_sync(&ffprobe, &in_c))
            .await
            .map_err(|e| WorkerExecError::Transient {
                code: "join_error",
                msg: e.to_string(),
            })?
            .map_err(|e| WorkerExecError::Permanent {
                code: "ffprobe_failed",
                msg: e.to_string(),
            })?;
        let (width, height) = probe
            .video
            .map(|v| (v.width.unwrap_or(1280), v.height.unwrap_or(720)))
            .unwrap_or((1280, 720));
        let sub_font_size = rc
            .get("subtitle")
            .and_then(|s| s.get("font_size"))
            .and_then(Value::as_f64)
            .unwrap_or(32.0);
        let scaled_sticker_font = ((sub_font_size * height as f64 / 1080.0).round() as u32).max(16);
        let sprite_ratio = sticker_cfg
            .and_then(|v| v.get("sprite_height_font_ratio"))
            .and_then(Value::as_f64)
            .unwrap_or(1.88);
        let truck_height_px =
            ((scaled_sticker_font as f64 * sprite_ratio).round() as u32).max(18);
        let (sprite_w, sprite_h) = truck_sprite_path
            .as_deref()
            .and_then(|p| png_dimensions(Path::new(p)))
            .unwrap_or((144, 82));
        let truck_width_px = ((truck_height_px as f64 * sprite_w as f64 / sprite_h as f64).round()
            as u32)
            .max(2);
        let logo_size_px = logo_cfg
            .and_then(|v| v.get("size"))
            .and_then(Value::as_u64)
            .filter(|s| *s >= 2)
            .map(|s| s as u32)
            .unwrap_or_else(|| {
                ((width as f64 * 0.145).round() as u32).clamp(210, 300)
            });
        let font_file = [
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ]
        .into_iter()
        .find(|p| Path::new(p).is_file())
        .map(str::to_string);

        let mut acquired_gpu = None;
        let encoder = if self.cfg.video_encoder == "h264_nvenc" {
            match ctx
                .acquire_gpu("nvenc", None, Some(ctx.task.lease_ttl_secs))
                .await
            {
                Ok(slot) => {
                    acquired_gpu = Some(slot.gpu_index);
                    "h264_nvenc".to_string()
                }
                Err(SdkError::GpuBusy(_)) => "libx264".to_string(),
                Err(e) => return Err(e.into()),
            }
        } else {
            "libx264".to_string()
        };

        let out_tmp = staging.join("output_overlay.mp4");
        let plan = FinalOverlayPlan {
            input_video: pending.to_string_lossy().into_owned(),
            output_path: out_tmp.to_string_lossy().into_owned(),
            video_width: width,
            video_height: height,
            video_encoder: encoder,
            threads: self.cfg.threads,
            logo_path,
            logo_size_px,
            logo_opacity: logo_cfg
                .and_then(|v| v.get("opacity"))
                .and_then(Value::as_f64)
                .unwrap_or(0.85) as f32,
            logo_margin_h: logo_cfg
                .and_then(|v| v.get("margin_h"))
                .and_then(Value::as_u64)
                .unwrap_or(22) as u32,
            logo_margin_v: logo_cfg
                .and_then(|v| v.get("margin_v"))
                .and_then(Value::as_u64)
                .unwrap_or(20) as u32,
            truck_sprite_path,
            truck_count: sticker_cfg
                .and_then(|v| v.get("sprite_count").or_else(|| v.get("count")))
                .and_then(Value::as_u64)
                .unwrap_or(4) as u32,
            truck_spacing_secs: sticker_cfg
                .and_then(|v| {
                    v.get("sprite_spacing_seconds")
                        .or_else(|| v.get("spacing_seconds"))
                })
                .and_then(Value::as_f64)
                .unwrap_or(4.0) as f32,
            truck_travel_secs: sticker_cfg
                .and_then(|v| {
                    v.get("sprite_travel_seconds")
                        .or_else(|| v.get("travel_seconds"))
                })
                .and_then(Value::as_f64)
                .unwrap_or(6.0) as f32,
            truck_height_px,
            truck_width_px,
            ai_badge_enabled,
            ai_badge_text: ai_cfg
                .and_then(|v| v.get("text"))
                .and_then(Value::as_str)
                .unwrap_or("16+ | NÃƒÆ’Ã‚Â¡Ãƒâ€šÃ‚Â»ÃƒÂ¢Ã¢â‚¬Å¾Ã‚Â¢i dung ÃƒÆ’Ã¢â‚¬Å¾ÃƒÂ¢Ã¢â€šÂ¬Ã‹Å“ÃƒÆ’Ã¢â‚¬Â Ãƒâ€šÃ‚Â°ÃƒÆ’Ã‚Â¡Ãƒâ€šÃ‚Â»Ãƒâ€šÃ‚Â£c tÃƒÆ’Ã‚Â¡Ãƒâ€šÃ‚ÂºÃƒâ€šÃ‚Â¡o bÃƒÆ’Ã‚Â¡Ãƒâ€šÃ‚Â»Ãƒâ€¦Ã‚Â¸i AI")
                .to_string(),
            ai_badge_label: ai_cfg
                .and_then(|v| v.get("badge_text"))
                .and_then(Value::as_str)
                .unwrap_or("AI")
                .to_string(),
            ai_badge_color: ai_cfg
                .and_then(|v| v.get("badge_color"))
                .and_then(Value::as_str)
                .unwrap_or("#0066FF")
                .to_string(),
            ai_badge_bar_height: ai_cfg
                .and_then(|v| v.get("bar_height"))
                .and_then(Value::as_u64)
                .unwrap_or(34) as u32,
            ai_badge_margin_x: ai_cfg
                .and_then(|v| v.get("margin_x"))
                .and_then(Value::as_u64)
                .unwrap_or(18) as u32,
            ai_badge_margin_y: ai_cfg
                .and_then(|v| v.get("margin_y"))
                .and_then(Value::as_u64)
                .unwrap_or(18) as u32,
            font_file,
            final_speed,
        };
        let args = select_device(build_final_overlays_args(&plan), acquired_gpu);
        let refs: Vec<&str> = args.iter().map(String::as_str).collect();
        let res = ctx
            .run_with_heartbeat(
                Duration::from_secs(5),
                ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &refs, staging, 16 * 1024),
            )
            .await;
        let final_res: Result<(), WorkerExecError> = match res {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(SdkError::SubprocessFailed { stderr, .. }))
                if nvenc_oom(acquired_gpu, &stderr) =>
            {
                // Keep the slot until fail_task records the cooldown and releases it atomically.
                return Err(WorkerExecError::GpuOom { code: "gpu_oom", msg: stderr });
            }
            Ok(Err(_)) if plan.video_encoder == "h264_nvenc" => {
                let mut cpu = plan;
                cpu.video_encoder = "libx264".into();
                let cpu_args = build_final_overlays_args(&cpu);
                let cpu_refs: Vec<&str> = cpu_args.iter().map(String::as_str).collect();
                ctx.run_with_heartbeat(
                    Duration::from_secs(5),
                    ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &cpu_refs, staging, 16 * 1024),
                )
                .await?
                .map(|_| ())
                .map_err(WorkerExecError::from)
            }
            Ok(Err(e)) => Err(WorkerExecError::from(e)),
            Err(e) => Err(WorkerExecError::from(e)),
        };
        if acquired_gpu.is_some() {
            let _ = ctx.release_gpu().await;
        }
        final_res?;
        fs::rename(&out_tmp, pending).map_err(|e| WorkerExecError::Permanent {
            code: "io_error",
            msg: format!("replace final overlay output: {e}"),
        })?;
        Ok(())
    }

    pub(super) async fn run_thumbnail(
        &self,
        ctx: &TaskContext,
        out_rel: Option<&str>,
    ) -> Result<Value, WorkerExecError> {
        let src_key = ctx.task.payload["source_artifact_path"]
            .as_str()
            .ok_or_else(|| WorkerExecError::Permanent {
                code: "missing_source_artifact",
                msg: "missing source_artifact_path".into(),
            })?;
        let src_path = self.verify_render_input(src_key, ctx.task.payload.get("source_artifacts")).await?;
        let (rel, final_path, staging) = self.prepare_attempt_output(out_rel)?;
        let pending = staging.join("output.jpg");

        let metadata_thumb_url = ctx.task.payload["metadata_thumbnail_url"]
            .as_str()
            .map(str::trim)
            .filter(|u| u.starts_with("http://") || u.starts_with("https://"));
        let title = ctx.task.payload["metadata_title"]
            .as_str()
            .or_else(|| ctx.task.payload["title"].as_str())
            .unwrap_or("")
            .trim()
            .chars()
            .take(240)
            .collect::<String>();

        let frame_path = staging.join("frame.jpg");
        let mut base_bytes: Option<Vec<u8>> = None;
        let mut from_metadata_thumbnail = false;
        if let Some(url) = metadata_thumb_url {
            if let Some(bytes) = self.download_thumbnail_bytes(url).await {
                base_bytes = Some(bytes);
                from_metadata_thumbnail = true;
            }
        }
        let base_path = if let Some(bytes) = base_bytes.as_ref() {
            let p = staging.join("base.img");
            fs::write(&p, bytes).map_err(|e| WorkerExecError::Permanent {
                code: "io_error",
                msg: e.to_string(),
            })?;
            p
        } else {
            let args = build_thumbnail_frame_args(
                &src_path.to_string_lossy(),
                &frame_path.to_string_lossy(),
                500,
                self.cfg.threads,
            );
            let refs: Vec<&str> = args.iter().map(String::as_str).collect();
            ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &refs, &staging, 8 * 1024)
                .await?;
            let bytes = fs::read(&frame_path).map_err(|e| WorkerExecError::Permanent {
                code: "io_error",
                msg: e.to_string(),
            })?;
            base_bytes = Some(bytes);
            frame_path
        };

        let prompt = if from_metadata_thumbnail {
            format!(
                "Edit this video thumbnail for a Vietnamese YouTube channel. \
If the thumbnail contains Chinese text, translate ALL Chinese text into natural Vietnamese and redraw the translated text in the same position with matching style, size and colors; preserve the artwork, subject, layout and branding. \
If there is no Chinese text, add a short punchy Vietnamese title/hook of 4-8 words suited to this video; keep the design clean. \
Video title: {title}. Do not invent extra text. Output only the final edited 16:9 thumbnail image at 1280x720."
            )
        } else {
            format!(
                "Use this video frame as reference and create a polished high-CTR Vietnamese YouTube thumbnail in 16:9. \
Preserve the main subject and context, improve lighting/contrast/composition, and add a short punchy Vietnamese title/hook of 4-8 words suited to this video. Remove or translate any Chinese text; do not use Chinese characters. \
Video title: {title}. Do not invent extra text. Output only the final 16:9 thumbnail image at 1280x720."
            )
        };

        let ai_input_path = staging.join("ai_input.jpg");
        let ai_input = {
            let base_s = base_path.to_string_lossy().into_owned();
            let out_s = ai_input_path.to_string_lossy().into_owned();
            let scale_args = vec![
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-i",
                base_s.as_str(),
                "-frames:v",
                "1",
                "-vf",
                "scale=w='min(1024,iw)':h=-2:flags=lanczos",
                "-q:v",
                "4",
                out_s.as_str(),
            ];
            if ctx
                .run_command_guarded(&self.cfg.ffmpeg_bin, &scale_args, &staging, 8 * 1024)
                .await
                .is_ok()
            {
                fs::read(&ai_input_path).ok()
            } else {
                None
            }
        };
        let ai_payload = ai_input.as_deref().or(base_bytes.as_deref());
        let mut input_for_encode = base_path.clone();
        if let Some(base) = ai_payload {
            let check_backoffs = [2u64];
            let deadline = tokio::time::Instant::now() + Duration::from_secs(210);
            let mut prompt_try = prompt.clone();
            let mut chosen_ai: Option<PathBuf> = None;
            let mut last_ai: Option<PathBuf> = None;
            let mut quality_status = "fallback_base";
            for attempt in 0..=check_backoffs.len() {
                if tokio::time::Instant::now() >= deadline {
                    quality_status = if last_ai.is_some() {
                        "deadline_exceeded"
                    } else {
                        "fallback_base"
                    };
                    break;
                }
                let Some(ai_bytes) = self
                    .generate_thumbnail_with_ai(ctx, base, &prompt_try, deadline)
                    .await
                else {
                    if last_ai.is_none() {
                        quality_status = "ai_failed";
                    }
                    break;
                };
                let candidate = staging.join(format!("ai_thumb_{attempt}.img"));
                if fs::write(&candidate, &ai_bytes).is_err() {
                    break;
                }
                match check_thumbnail_quality(ctx, &self.cfg, &candidate, &title).await {
                    Some((true, _)) => {
                        chosen_ai = Some(candidate);
                        quality_status = "pass";
                        break;
                    }
                    Some((false, issues)) => {
                        eprintln!(
                            "[thumbnail] task={} attempt={} quality_fail: {}",
                            ctx.task.task_id, attempt, issues
                        );
                        last_ai = Some(candidate);
                        quality_status = "failed_max_retries";
                        let Some(delay) = check_backoffs.get(attempt) else {
                            break;
                        };
                        let remaining = deadline.saturating_duration_since(tokio::time::Instant::now());
                        if remaining <= Duration::from_secs(*delay + 5) {
                            quality_status = "deadline_exceeded";
                            break;
                        }
                        let note = if issues.is_empty() {
                            "fix Vietnamese spelling/diacritics and remove any remaining Chinese characters".to_string()
                        } else {
                            issues
                        };
                        prompt_try = format!(
                            "{prompt}

Previous image failed quality review: {note}. Regenerate the final thumbnail and fix every listed issue. Use natural, grammatically correct Vietnamese with exact diacritics; do not leave any Chinese characters."
                        );
                        tokio::time::sleep(Duration::from_secs(*delay)).await;
                    }
                    None => {
                        chosen_ai = Some(candidate);
                        quality_status = "check_skipped";
                        break;
                    }
                }
            }
            eprintln!(
                "[thumbnail] task={} final quality_status={quality_status}",
                ctx.task.task_id
            );
            if let Some(path) = chosen_ai.or(last_ai) {
                input_for_encode = path;
            }
        }

        let input_s = input_for_encode.to_string_lossy().into_owned();
        let pending_s = pending.to_string_lossy().into_owned();
        let convert_args = vec![
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-i",
            input_s.as_str(),
            "-frames:v",
            "1",
            "-vf",
            "scale=w=1280:h=720:force_original_aspect_ratio=decrease:flags=lanczos,pad=1280:720:(ow-iw)/2:(oh-ih)/2:color=black",
            "-c:v",
            "mjpeg",
            "-q:v",
            "3",
            pending_s.as_str(),
        ];
        ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &convert_args, &staging, 8 * 1024)
            .await?;
        Self::finalize_file(ctx, &pending, &final_path, &staging)?;
        Ok(json!({ "kind": "thumbnail", "path": rel }))
    }

    async fn download_thumbnail_bytes(&self, url: &str) -> Option<Vec<u8>> {
        let mut req = self
            .http
            .get(url)
            .header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
            .timeout(Duration::from_secs(20));
        if url.to_ascii_lowercase().contains("bilibili") || url.to_ascii_lowercase().contains("hdslb") {
            req = req.header("Referer", "https://www.bilibili.com/");
        }
        let resp = req.send().await.ok()?;
        if !resp.status().is_success() {
            return None;
        }
        let bytes = resp.bytes().await.ok()?;
        if bytes.len() < 64 || bytes.len() > 16 * 1024 * 1024 || !is_image_bytes(&bytes) {
            return None;
        }
        Some(bytes.to_vec())
    }

    async fn generate_thumbnail_with_ai(
        &self,
        ctx: &TaskContext,
        base: &[u8],
        prompt: &str,
        deadline: tokio::time::Instant,
    ) -> Option<Vec<u8>> {
        let base_url = self.cfg.thumbnail_ai_url.trim().trim_end_matches('/');
        if base_url.is_empty() {
            return None;
        }
        let endpoint = if base_url.ends_with("/chat/completions") {
            base_url.to_string()
        } else {
            format!("{base_url}/chat/completions")
        };
        let secret = std::env::var(&self.cfg.thumbnail_ai_secret_env).unwrap_or_default();
        let data_url = format!(
            "data:{};base64,{}",
            detect_image_mime(base),
            encode_base64(base)
        );
        let body = json!({
            "model": self.cfg.thumbnail_ai_model,
            "stream": false,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": data_url}}
                ]
            }]
        });
        let backoffs_secs = [1u64, 2, 4, 8, 16];
        for attempt in 0..=backoffs_secs.len() {
            let remaining = deadline.saturating_duration_since(tokio::time::Instant::now());
            if remaining.is_zero() {
                return None;
            }
            let req_timeout = remaining.min(Duration::from_secs(125));
            let request = {
                let client = self.http.clone();
                let endpoint = endpoint.clone();
                let body = body.clone();
                let secret = secret.clone();
                let base_url = base_url.to_string();
                async move {
                    let mut req = client
                        .post(&endpoint)
                        .timeout(req_timeout)
                        .json(&body);
                    if !secret.is_empty() {
                        req = req.bearer_auth(&secret);
                    }
                    let resp = req.send().await.ok()?;
                    if !resp.status().is_success() {
                        return None;
                    }
                    let parsed: Value = resp.json().await.ok()?;
                    let (data_bytes, image_url) = extract_generated_image_ref(&parsed)?;
                    if let Some(bytes) = data_bytes {
                        return is_image_bytes(&bytes).then_some(bytes);
                    }
                    let url = image_url?;
                    let full_url = if url.starts_with("http://") || url.starts_with("https://") {
                        url
                    } else if url.starts_with('/') {
                        let origin = base_url
                            .find("/v1")
                            .map(|idx| &base_url[..idx])
                            .unwrap_or(base_url.as_str());
                        format!("{origin}{url}")
                    } else {
                        return None;
                    };
                    let mut get = client.get(&full_url).timeout(Duration::from_secs(30));
                    if !secret.is_empty() {
                        get = get.bearer_auth(&secret);
                    }
                    let img_resp = get.send().await.ok()?;
                    if !img_resp.status().is_success() {
                        return None;
                    }
                    let bytes = img_resp.bytes().await.ok()?;
                    (bytes.len() <= 24 * 1024 * 1024 && is_image_bytes(&bytes))
                        .then(|| bytes.to_vec())
                }
            };
            if let Ok(Some(bytes)) = ctx.run_with_heartbeat(Duration::from_secs(5), request).await {
                return Some(bytes);
            }
            if let Some(delay) = backoffs_secs.get(attempt) {
                let remaining = deadline.saturating_duration_since(tokio::time::Instant::now());
                if remaining <= Duration::from_secs(*delay) {
                    return None;
                }
                tokio::time::sleep(Duration::from_secs(*delay)).await;
            }
        }
        None
    }

}

#[cfg(test)]
mod series_concat_tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn duration_warnings_require_measured_streams() {
        assert_eq!(duration_qa(None, Some(100))["status"], "not_measured");
        assert_eq!(duration_qa(Some(1000), Some(1150))["status"], "ok");
        assert_eq!(duration_qa(Some(1200), Some(1000))["status"], "warning");
    }

    #[test]
    fn parses_series_concat_plan_in_episode_order() {
        let plan = parse_series_concat_plan(&json!({
            "series_concat": {
                "output_path": "series/sf-abc/sf-abc_full_series.mp4",
                "episodes": [
                    {"episode_number": 1, "path": "attempts/1/0/opaque/output.mp4", "current": false},
                    {"episode_number": 2, "path": null, "current": true}
                ],
                "series_artifacts": [{
                    "path": "attempts/1/0/opaque/output.mp4",
                    "size_bytes": 12,
                    "sha256": "abc"
                }]
            }
        }))
        .unwrap()
        .unwrap();
        assert_eq!(
            plan.output_path,
            "series/sf-abc/sf-abc_full_series.mp4"
        );
        assert_eq!(plan.episodes.len(), 2);
        assert_eq!(
            plan.episodes[0].path.as_deref(),
            Some("attempts/1/0/opaque/output.mp4")
        );
        assert!(!plan.episodes[0].current);
        assert!(plan.episodes[1].current);
        assert_eq!(plan.series_artifacts.as_array().map(Vec::len), Some(1));
    }

    #[test]
    fn ignores_absent_or_non_object_series_concat() {
        assert!(parse_series_concat_plan(&json!({})).unwrap().is_none());
        assert!(parse_series_concat_plan(&json!({"series_concat": null}))
            .unwrap()
            .is_none());
    }

    #[test]
    fn rejects_malformed_series_concat() {
        let invalid = [
            json!({"series_concat": {"episodes": [], "series_artifacts": []}}),
            json!({"series_concat": {
                "output_path": "series/a/a.mp4",
                "episodes": [{"path": "ep.mp4", "current": false}],
                "series_artifacts": []
            }}),
            json!({"series_concat": {
                "output_path": "series/a/a.mp4",
                "episodes": [
                    {"path": "a.mp4", "current": true},
                    {"path": "b.mp4", "current": true}
                ],
                "series_artifacts": []
            }}),
            json!({"series_concat": {
                "output_path": "series/a/a.mp4",
                "episodes": [{"path": "a.mp4", "current": false}],
                "series_artifacts": "not-array"
            }}),
        ];
        for payload in invalid {
            let err = parse_series_concat_plan(&payload).unwrap_err();
            assert_eq!(err.code_str(), "series_concat_invalid");
        }
    }
}

fn nvenc_oom(gpu: Option<u32>, stderr: &str) -> bool {
    let msg = stderr.to_ascii_lowercase();
    gpu.is_some() && (msg.contains("out of memory") || msg.contains("cuda_error_out_of_memory"))
}

#[test]
fn nvenc_oom_is_device_scoped() {
    assert!(nvenc_oom(Some(3), "CUDA_ERROR_OUT_OF_MEMORY"));
    assert!(nvenc_oom(Some(0), "OpenEncodeSessionEx failed: out of memory"));
    assert!(!nvenc_oom(None, "out of memory"));
    assert!(!nvenc_oom(Some(0), "unknown encoder"));
}

// Both builders place the output filename last. -gpu is an encoder output option.
fn select_device(mut args: Vec<String>, gpu: Option<u32>) -> Vec<String> {
    if let Some(index) = gpu {
        let pos = args.len().saturating_sub(1);
        args.splice(pos..pos, ["-gpu".into(), index.to_string()]);
    }
    args
}

#[test]
fn encoder_device_precedes_output_only_for_gpu() {
    let args = vec!["-y".to_string(), "out.mp4".to_string()];
    assert_eq!(select_device(args.clone(), None), args);
    assert_eq!(select_device(args, Some(3)), ["-y", "-gpu", "3", "out.mp4"]);
}
