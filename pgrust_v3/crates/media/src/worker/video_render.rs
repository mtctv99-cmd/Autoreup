use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

use domain::AudioMode;
use serde_json::{json, Value};
use worker_sdk::{SdkError, TaskContext};

use super::{extract_pcm16_data, write_pcm16_wav, MediaWorkerExecutor, Segment, WorkerExecError};
use crate::{
    build_ass_subtitles, build_overlay_chunk_args, build_thumbnail_frame_args,
    concat_chunks_with_verified_fallback, probe_media_sync, validate_full_decode_sync,
    AssStyleConfig, OverlayChunkPlan, SubtitleCue, WatermarkEngine,
};

impl MediaWorkerExecutor {
    pub(super) async fn run_overlay_chunk(
        &self,
        ctx: &TaskContext,
        out_rel: Option<&str>,
    ) -> Result<Value, WorkerExecError> {
        let mode_str = ctx.task.payload["workflow_mode"].as_str();
        let (rel, final_path, staging) = self.prepare_attempt_output(out_rel)?;
        let pending = staging.join("output.mp4");

        if mode_str.is_none() {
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
            return Ok(json!({ "kind": "rendered_chunk", "path": rel }));
        }

        let src_key = ctx.task.payload["source_artifact_path"]
            .as_str()
            .ok_or_else(|| WorkerExecError::Permanent {
                code: "missing_source_artifact",
                msg: "missing source_artifact_path".into(),
            })?;
        let src_path = self.verify_artifact(src_key, ctx.task.payload.get("source_artifacts"))?;
        let start_ms = ctx.task.payload["start_ms"].as_u64().unwrap_or(0);
        let end_ms = ctx.task.payload["end_ms"].as_u64().unwrap_or(0);
        if end_ms <= start_ms {
            return Err(WorkerExecError::Permanent {
                code: "bad_interval",
                msg: "invalid render interval".into(),
            });
        }

        let ffprobe = self.cfg.ffprobe_bin.clone();
        let src_c = src_path.clone();
        let probe = tokio::task::spawn_blocking(move || probe_media_sync(&ffprobe, &src_c))
            .await
            .map_err(|e| WorkerExecError::Transient {
                code: "join_error",
                msg: e.to_string(),
            })?
            .map_err(|e| WorkerExecError::Permanent {
                code: "ffprobe_failed",
                msg: e.to_string(),
            })?;
        let video = probe.video.ok_or_else(|| WorkerExecError::Permanent {
            code: "missing_video_stream",
            msg: "source has no video stream".into(),
        })?;
        let width = video.width.unwrap_or(1280);
        let height = video.height.unwrap_or(720);

        let mut ass_path: Option<String> = None;
        let tr = &ctx.task.payload["transcript"];
        if tr["kind"].as_str() != Some("no_speech") {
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
                    let ass_text =
                        build_ass_subtitles(&cues, width, height, &AssStyleConfig::default());
                    fs::write(&ass_file, ass_text).map_err(|e| WorkerExecError::Permanent {
                        code: "io_error",
                        msg: e.to_string(),
                    })?;
                    ass_path = Some(ass_file.to_string_lossy().into_owned());
                }
            }
        }

        let mut acquired_gpu = false;
        let encoder = if self.cfg.video_encoder == "h264_nvenc" {
            match ctx
                .acquire_gpu("nvenc", None, Some(ctx.task.lease_ttl_secs))
                .await
            {
                Ok(_) => {
                    acquired_gpu = true;
                    "h264_nvenc".to_string()
                }
                Err(SdkError::GpuBusy(_)) => "libx264".to_string(),
                Err(e) => return Err(e.into()),
            }
        } else {
            "libx264".to_string()
        };

        let blur_regions: Vec<crate::WatermarkRegion> = ctx
            .task
            .payload
            .get("blur_regions")
            .and_then(|v| serde_json::from_value(v.clone()).ok())
            .unwrap_or_default();
        let watermark_engine: WatermarkEngine = ctx
            .task
            .payload
            .get("watermark_engine")
            .and_then(|v| serde_json::from_value(v.clone()).ok())
            .unwrap_or(if blur_regions.is_empty() {
                WatermarkEngine::Skip
            } else {
                WatermarkEngine::Boxblur
            });
        let plan = OverlayChunkPlan {
            source_video: src_path.to_string_lossy().into_owned(),
            output_path: pending.to_string_lossy().into_owned(),
            start_ms,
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
        };

        let args = build_overlay_chunk_args(&plan);
        let arg_refs: Vec<&str> = args.iter().map(String::as_str).collect();
        let render_res = ctx
            .run_with_heartbeat(
                Duration::from_secs(5),
                ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &arg_refs, &staging, 16 * 1024),
            )
            .await;

        let final_res: Result<(), WorkerExecError> = match render_res {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(_)) if plan.video_encoder == "h264_nvenc" => {
                let mut cpu_plan = plan;
                cpu_plan.video_encoder = "libx264".into();
                let cpu_args = build_overlay_chunk_args(&cpu_plan);
                let cpu_refs: Vec<&str> = cpu_args.iter().map(String::as_str).collect();
                ctx.run_with_heartbeat(
                    Duration::from_secs(5),
                    ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &cpu_refs, &staging, 16 * 1024),
                )
                .await?
                .map(|_| ())
                .map_err(WorkerExecError::from)
            }
            Ok(Err(SdkError::SubprocessFailed { ref stderr, .. }))
                if stderr.to_ascii_lowercase().contains("out of memory")
                    || stderr
                        .to_ascii_lowercase()
                        .contains("cuda_error_out_of_memory") =>
            {
                Err(WorkerExecError::GpuOom {
                    code: "gpu_oom",
                    msg: stderr.clone(),
                })
            }
            Ok(Err(e)) => Err(WorkerExecError::from(e)),
            Err(e) => Err(WorkerExecError::from(e)),
        };

        if acquired_gpu {
            let _ = ctx.release_gpu().await;
        }
        final_res?;
        Self::finalize_file(ctx, &pending, &final_path, &staging)?;
        Ok(json!({ "kind": "rendered_chunk", "path": rel }))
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
            chunk_paths.push(self.verify_artifact(rel, ctx.task.payload.get("input_artifacts"))?);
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
        let concat_target = if ctx.task.payload["workflow_mode"].as_str() == Some("tts_dubbed") {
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

        if ctx.task.payload["workflow_mode"].as_str() == Some("tts_dubbed") {
            self.mux_dubbed_audio(ctx, &staging, &concat_only, &pending)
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
        Self::finalize_file(ctx, &pending, &final_path, &staging)?;
        Ok(json!({ "kind": "finalized", "path": rel }))
    }

    async fn mux_dubbed_audio(
        &self,
        ctx: &TaskContext,
        staging: &Path,
        concat_only: &Path,
        pending: &Path,
    ) -> Result<(), WorkerExecError> {
        let src_key = ctx.task.payload["source_artifact_path"]
            .as_str()
            .ok_or_else(|| WorkerExecError::Permanent {
                code: "missing_source_artifact",
                msg: "missing source_artifact_path".into(),
            })?;
        let src_path = self.verify_artifact(src_key, ctx.task.payload.get("source_artifacts"))?;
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
        let ffprobe_bin = self.cfg.ffprobe_bin.clone();
        let src_c = src_path.clone();
        let probe = tokio::task::spawn_blocking(move || probe_media_sync(&ffprobe_bin, &src_c))
            .await
            .map_err(|e| WorkerExecError::Transient {
                code: "join_error",
                msg: e.to_string(),
            })?
            .map_err(|e| WorkerExecError::Permanent {
                code: "ffprobe_failed",
                msg: e.to_string(),
            })?;
        let duration_ms = probe.duration_ms;

        let mut full_pcm: Vec<u8> = Vec::new();
        for (idx, item) in dubbed_arr.iter().enumerate() {
            let lo = item["start_ms"]
                .as_u64()
                .unwrap_or_else(|| duration_ms * (idx as u64) / (dubbed_arr.len() as u64));
            let hi = item["end_ms"]
                .as_u64()
                .unwrap_or_else(|| duration_ms * (idx as u64 + 1) / (dubbed_arr.len() as u64));
            let chunk_bytes = (hi.saturating_sub(lo) as usize) * 32;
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
        let bg_path =
            if let Some(acc_rel) = ctx.task.payload["accompaniment_artifact_path"].as_str() {
                self.verify_artifact(acc_rel, ctx.task.payload.get("source_artifacts"))?
            } else {
                src_path.clone()
            };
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
        let filter_complex = if speech_intervals.is_empty() && probe.audio.is_some() {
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
        let src_path = self.verify_artifact(src_key, ctx.task.payload.get("source_artifacts"))?;
        let (rel, final_path, staging) = self.prepare_attempt_output(out_rel)?;
        let pending = staging.join("output.jpg");
        let args = build_thumbnail_frame_args(
            &src_path.to_string_lossy(),
            &pending.to_string_lossy(),
            500,
            self.cfg.threads,
        );
        let refs: Vec<&str> = args.iter().map(String::as_str).collect();
        ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &refs, &staging, 8 * 1024)
            .await?;
        Self::finalize_file(ctx, &pending, &final_path, &staging)?;
        Ok(json!({ "kind": "thumbnail", "path": rel }))
    }
}
