use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

use providers::{
    compute_tts_fit, synthesize_batch_cached_with_ffmpeg, translate_batch_with_repair,
    validate_translated_segment, OpenAiTranslateClient, RemoteTtsClient, RoleTier, TierConfig,
    TierRouter, TranslateBatchRequest, TranslateSegmentInput, TtsBatchItem,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use worker_sdk::TaskContext;

use super::{
    extract_pcm16_data, is_pcm16_wav_silent, write_pcm16_wav, MediaWorkerExecutor, Segment,
    WorkerExecError,
};
use crate::{build_audio_chunk_args, probe_media_sync, AudioSegmentSpec};

fn string_list(value: Option<&Value>) -> Vec<String> {
    value
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default()
}

fn translate_cache_path(root: &Path, job_id: &str, chunk: i32, lang: &str) -> PathBuf {
    let mut hasher = Sha256::new();
    hasher.update(job_id.as_bytes());
    let digest = hex::encode(hasher.finalize());
    let safe_lang: String = lang
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '-' || c == '_' {
                c
            } else {
                '_'
            }
        })
        .collect();
    root.join("cache").join("translate").join(format!(
        "{}_{}_{}.json",
        &digest[..16],
        chunk,
        safe_lang
    ))
}

fn load_translate_cache(
    path: &Path,
    inputs: &[TranslateSegmentInput],
    req: &TranslateBatchRequest,
    model: &str,
) -> HashMap<usize, (String, String)> {
    let mut out = HashMap::new();
    let Ok(raw) = fs::read_to_string(path) else {
        return out;
    };
    let Ok(value) = serde_json::from_str::<Value>(&raw) else {
        return out;
    };
    if value["version"].as_u64() != Some(2) || value["model"].as_str() != Some(model) {
        return out;
    }
    let by_index: HashMap<usize, &TranslateSegmentInput> =
        inputs.iter().map(|s| (s.index, s)).collect();
    if let Some(entries) = value["entries"].as_array() {
        for entry in entries {
            let Some(index) = entry["index"].as_u64().map(|v| v as usize) else {
                continue;
            };
            let Some(src) = by_index.get(&index) else {
                continue;
            };
            if entry["start_ms"].as_u64() != Some(src.start_ms)
                || entry["end_ms"].as_u64() != Some(src.end_ms)
                || entry["source"].as_str() != Some(src.text.as_str())
            {
                continue;
            }
            let Some(raw_text) = entry["translated"].as_str() else {
                continue;
            };
            let Ok(clean) = validate_translated_segment(
                src,
                raw_text,
                &req.target_language,
                req.tts_normalize,
                req.check_negation,
                &req.glossary,
            ) else {
                continue;
            };
            let tier = entry["tier"].as_str().unwrap_or("cache").to_string();
            out.insert(index, (clean, tier));
        }
    }
    out
}

fn save_translate_cache(
    path: &Path,
    model: &str,
    inputs: &[TranslateSegmentInput],
    resolved: &HashMap<usize, (String, String)>,
) {
    let entries: Vec<Value> = inputs
        .iter()
        .filter_map(|src| {
            resolved.get(&src.index).map(|(translated, tier)| {
                json!({
                    "index": src.index,
                    "start_ms": src.start_ms,
                    "end_ms": src.end_ms,
                    "source": src.text,
                    "translated": translated,
                    "tier": tier,
                })
            })
        })
        .collect();
    let value = json!({ "version": 2, "model": model, "entries": entries });
    if let Some(parent) = path.parent() {
        if fs::create_dir_all(parent).is_err() {
            return;
        }
    }
    let tmp = path.with_extension("json.tmp");
    if let Ok(bytes) = serde_json::to_vec(&value) {
        if fs::write(&tmp, bytes).is_ok() {
            let _ = fs::rename(&tmp, path);
        }
    }
}

impl MediaWorkerExecutor {
    pub(super) async fn run_audio_chunk(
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
        let start_ms = ctx.task.payload["start_ms"].as_u64().unwrap_or(0);
        let end_ms = ctx.task.payload["end_ms"].as_u64().unwrap_or(0);
        if end_ms <= start_ms {
            return Err(WorkerExecError::Permanent {
                code: "bad_interval",
                msg: "end_ms must exceed start_ms".into(),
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

        let (rel, final_path, staging) = self.prepare_attempt_output(out_rel)?;
        let pending = staging.join("output.wav");
        let spec = AudioSegmentSpec {
            chunk_index: ctx.task.chunk_index.unwrap_or(0) as u32,
            nominal_start_ms: start_ms,
            nominal_end_ms: end_ms,
            extract_start_ms: start_ms,
            extract_end_ms: end_ms,
            overlap_left_ms: 0,
            overlap_right_ms: 0,
        };
        let args = build_audio_chunk_args(
            &src_path.to_string_lossy(),
            &pending.to_string_lossy(),
            &spec,
            probe.audio.is_some(),
        );
        let arg_refs: Vec<&str> = args.iter().map(String::as_str).collect();
        ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &arg_refs, &staging, 16 * 1024)
            .await?;
        let raw_wav = fs::read(&pending).map_err(|e| WorkerExecError::Permanent {
            code: "wav_read_failed",
            msg: e.to_string(),
        })?;
        let pcm = extract_pcm16_data(&raw_wav)?;
        let exact_bytes = ((end_ms - start_ms) as usize) * 32;
        let mut norm_pcm = Vec::with_capacity(exact_bytes);
        if pcm.len() >= exact_bytes {
            norm_pcm.extend_from_slice(&pcm[..exact_bytes]);
        } else {
            norm_pcm.extend_from_slice(pcm);
            norm_pcm.resize(exact_bytes, 0);
        }
        write_pcm16_wav(&pending, 16_000, 1, &norm_pcm)?;
        let size_bytes = Self::finalize_file(ctx, &pending, &final_path, &staging)?;
        let sep_meta = if ctx.task.payload["separate_vocals"].as_bool() == Some(true)
            && self.cfg.sep_bin.is_some()
        {
            let sep_dir = final_path
                .parent()
                .unwrap_or(&self.cfg.workspace_root)
                .join(format!("sep_{}", ctx.task.task_id));
            Some(self.run_vocal_sep_local(ctx, &final_path, &sep_dir).await?)
        } else {
            None
        };
        let mut out = json!({
            "kind": "audio_chunk",
            "path": rel,
            "size_bytes": size_bytes,
        });
        if let Some(m) = sep_meta {
            out["separation"] = m;
        }
        Ok(out)
    }

    pub(super) async fn run_stt(&self, ctx: &TaskContext) -> Result<Value, WorkerExecError> {
        let wav_key = ctx.task.payload["audio"]["path"].as_str().ok_or_else(|| {
            WorkerExecError::Permanent {
                code: "missing_audio",
                msg: "missing audio.path".into(),
            }
        })?;
        let wav_path = self.verify_artifact(wav_key, ctx.task.payload.get("input_artifacts"))?;
        let start_ms = ctx.task.payload["start_ms"].as_u64().unwrap_or(0);
        let end_ms = ctx.task.payload["end_ms"].as_u64().unwrap_or(0);
        if end_ms <= start_ms {
            return Err(WorkerExecError::Permanent {
                code: "bad_interval",
                msg: "invalid stt interval".into(),
            });
        }
        let bytes = fs::read(&wav_path).map_err(|e| WorkerExecError::Permanent {
            code: "wav_read_failed",
            msg: e.to_string(),
        })?;
        if is_pcm16_wav_silent(&bytes)? {
            return Ok(json!({ "kind": "no_speech" }));
        }
        let raw_segs: Vec<Segment> = if let Some(ref stt_bin) = self.cfg.stt_bin {
            self.run_stt_local_bin(ctx, stt_bin, &wav_path, start_ms)
                .await?
        } else {
            let Some(ref stt_url) = self.cfg.stt_url else {
                return Err(WorkerExecError::Permanent {
                    code: "stt_unconfigured",
                    msg: "non-silent WAV requires --stt-bin or --stt-url".into(),
                });
            };
            domain::security::validate_outbound_url(stt_url, self.cfg.allow_loopback_providers)
                .map_err(|e| WorkerExecError::Permanent {
                    code: "stt_url_invalid",
                    msg: e.to_string(),
                })?;
            let resp = ctx
                .run_with_heartbeat(
                    Duration::from_secs(5),
                    self.http
                        .post(stt_url)
                        .json(&json!({
                            "wav_path": wav_path,
                            "start_ms": start_ms,
                            "end_ms": end_ms,
                        }))
                        .send(),
                )
                .await?
                .map_err(|e| WorkerExecError::Transient {
                    code: "stt_http_error",
                    msg: e.to_string(),
                })?;
            if resp.status().as_u16() == 429 {
                let text = resp.text().await.unwrap_or_default();
                return Err(WorkerExecError::RateLimit {
                    code: "stt_rate_limited",
                    msg: format!("STT HTTP 429: {text}"),
                });
            }
            if !resp.status().is_success() {
                let status = resp.status().as_u16();
                let text = resp.text().await.unwrap_or_default();
                return Err(WorkerExecError::Transient {
                    code: "stt_http_status",
                    msg: format!("STT HTTP {status}: {text}"),
                });
            }
            let body: Value = resp.json().await.map_err(|e| WorkerExecError::Transient {
                code: "stt_invalid_json",
                msg: e.to_string(),
            })?;
            if body.get("segments").is_some() {
                serde_json::from_value(body["segments"].clone()).map_err(|e| {
                    WorkerExecError::Permanent {
                        code: "stt_bad_segments",
                        msg: e.to_string(),
                    }
                })?
            } else if let (Some(toks_v), Some(ts_v)) = (body.get("tokens"), body.get("timestamps"))
            {
                let tokens: Vec<String> = serde_json::from_value(toks_v.clone()).map_err(|e| {
                    WorkerExecError::Permanent {
                        code: "stt_bad_tokens",
                        msg: e.to_string(),
                    }
                })?;
                let timestamps: Vec<f32> = serde_json::from_value(ts_v.clone()).map_err(|e| {
                    WorkerExecError::Permanent {
                        code: "stt_bad_timestamps",
                        msg: e.to_string(),
                    }
                })?;
                let punct = body["punct_text"].as_str();
                ai_engines::stt::align_paraformer_tokens(
                    &tokens,
                    &timestamps,
                    start_ms,
                    end_ms,
                    punct,
                    ai_engines::stt::SentenceSplitConfig::default(),
                )
                .map_err(|e| WorkerExecError::Permanent {
                    code: "stt_align_failed",
                    msg: e.to_string(),
                })?
                .into_iter()
                .map(|s| Segment {
                    start_ms: s.start_ms,
                    end_ms: s.end_ms,
                    text: s.text,
                })
                .collect()
            } else {
                return Err(WorkerExecError::Permanent {
                    code: "stt_bad_segments",
                    msg: "STT response missing both segments and tokens/timestamps".into(),
                });
            }
        };
        if raw_segs.is_empty() {
            return Ok(json!({ "kind": "no_speech" }));
        }
        let duration = end_ms - start_ms;
        let mut prev_end = start_ms;
        let mut norm = Vec::with_capacity(raw_segs.len());
        for s in raw_segs {
            // Normalize either chunk-relative [0..duration] or already absolute [start_ms..end_ms] offsets.
            let (s_lo, s_hi) = if s.end_ms <= duration && start_ms > 0 {
                (start_ms + s.start_ms, start_ms + s.end_ms)
            } else {
                (s.start_ms, s.end_ms)
            };
            let t = s.text.trim();
            if t.is_empty() || s_lo < prev_end || s_hi <= s_lo || s_hi > end_ms {
                return Err(WorkerExecError::Permanent {
                    code: "stt_bad_timeline",
                    msg: format!("STT segment ({s_lo}..{s_hi}) outside [{prev_end}..{end_ms}]"),
                });
            }
            prev_end = s_hi;
            norm.push(Segment {
                start_ms: s_lo,
                end_ms: s_hi,
                text: t.to_string(),
            });
        }
        Ok(json!({ "kind": "transcribed", "segments": norm }))
    }

    pub(super) async fn run_translate(&self, ctx: &TaskContext) -> Result<Value, WorkerExecError> {
        let tr = &ctx.task.payload["transcript"];
        if tr["kind"].as_str() == Some("no_speech") {
            return Ok(json!({ "kind": "no_speech" }));
        }
        let segs: Vec<Segment> = serde_json::from_value(tr["segments"].clone()).map_err(|e| {
            WorkerExecError::Permanent {
                code: "missing_transcript",
                msg: e.to_string(),
            }
        })?;
        let mut tier_cfgs: Vec<TierConfig> = Vec::new();
        for (idx, spec) in self.cfg.translate_tiers.iter().enumerate() {
            if !spec.enabled || spec.base_url.trim().is_empty() || spec.model_id.trim().is_empty() {
                continue;
            }
            tier_cfgs.push(TierConfig {
                tier_id: format!("tier{}:{}", idx + 1, spec.model_id.trim()),
                role_tier: RoleTier::Balanced,
                base_url: spec.base_url.trim_end_matches('/').to_string(),
                model_id: spec.model_id.trim().to_string(),
                secret_env: if spec.secret_env.trim().is_empty() {
                    self.cfg.translate_secret_env.clone()
                } else {
                    spec.secret_env.clone()
                },
                inline_secret: None,
                timeout_ms: spec.timeout_ms.max(1000),
                priority: spec.priority,
                enabled: true,
                allow_loopback: self.cfg.allow_loopback_providers,
            });
        }
        if tier_cfgs.is_empty() {
            let url = self
                .cfg
                .translate_url
                .clone()
                .ok_or_else(|| WorkerExecError::Permanent {
                    code: "translate_unconfigured",
                    msg: "missing --translate-url or --translate-tiers".into(),
                })?;
            tier_cfgs.push(TierConfig {
                tier_id: "default".into(),
                role_tier: RoleTier::Balanced,
                base_url: url.trim_end_matches('/').to_string(),
                model_id: self.cfg.translate_model.clone(),
                secret_env: self.cfg.translate_secret_env.clone(),
                inline_secret: None,
                timeout_ms: 90_000,
                priority: 1,
                enabled: true,
                allow_loopback: self.cfg.allow_loopback_providers,
            });
        }
        TierRouter::new(tier_cfgs.clone()).map_err(|e| WorkerExecError::Permanent {
            code: "translate_tier_invalid",
            msg: e.to_string(),
        })?;
        let inputs: Vec<TranslateSegmentInput> = segs
            .iter()
            .enumerate()
            .map(|(i, s)| TranslateSegmentInput {
                index: i,
                start_ms: s.start_ms,
                end_ms: s.end_ms,
                text: s.text.clone(),
            })
            .collect();
        let source_language = ctx.task.payload["source_language"]
            .as_str()
            .unwrap_or("zh")
            .to_string();
        let context_title = ctx.task.payload["context_title"]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .map(str::to_string);
        let context_before = string_list(ctx.task.payload.get("context_before"));
        let context_after = string_list(ctx.task.payload.get("context_after"));
        let glossary: BTreeMap<String, String> = ctx
            .task
            .payload
            .get("glossary")
            .and_then(|v| serde_json::from_value(v.clone()).ok())
            .unwrap_or_default();
        let base_req = TranslateBatchRequest {
            source_language,
            target_language: ctx.task.language.clone(),
            requested_tier: RoleTier::Balanced,
            allow_failover: true,
            tts_normalize: ctx.task.payload["workflow_mode"].as_str() == Some("tts_dubbed"),
            check_negation: true,
            context_title,
            glossary,
            context_before,
            context_after,
            segments: inputs.clone(),
        };
        let client = OpenAiTranslateClient::new();
        let classify = |msg: String| {
            let low = msg.to_ascii_lowercase();
            if low.contains("429") || low.contains("rate limit") || low.contains("quota") {
                WorkerExecError::RateLimit {
                    code: "translate_rate_limited",
                    msg,
                }
            } else {
                WorkerExecError::Transient {
                    code: "translate_failed",
                    msg,
                }
            }
        };
        // Long chunks (e.g. 5-minute / 80+ segments) exceed a single provider call's
        // latency budget; translate in bounded batches and merge by original index.
        // Accepted batches are cached per job/chunk/language so retries only redo missing IDs.
        const TRANSLATE_BATCH_SEGMENTS: usize = 12;
        const TRANSLATE_BATCH_ATTEMPTS: usize = 3;
        let chunk_index = ctx.task.chunk_index.unwrap_or(0);
        let cache_path = translate_cache_path(
            &self.cfg.workspace_root,
            &ctx.task.job_id,
            chunk_index,
            &ctx.task.language,
        );
        let mut resolved: HashMap<usize, (String, String)> =
            load_translate_cache(&cache_path, &inputs, &base_req, &self.cfg.translate_model);
        let mut task_router =
            TierRouter::new(tier_cfgs.clone()).map_err(|e| WorkerExecError::Permanent {
                code: "translate_tier_invalid",
                msg: e.to_string(),
            })?;
        for batch in inputs.chunks(TRANSLATE_BATCH_SEGMENTS) {
            let missing: Vec<TranslateSegmentInput> = batch
                .iter()
                .filter(|s| !resolved.contains_key(&s.index))
                .cloned()
                .collect();
            if missing.is_empty() {
                continue;
            }
            let mut batch_res = None;
            let mut last_err = String::new();
            for attempt in 0..TRANSLATE_BATCH_ATTEMPTS {
                if attempt > 0 {
                    tokio::time::sleep(Duration::from_secs(2)).await;
                    task_router = TierRouter::new(tier_cfgs.clone()).map_err(|e| {
                        WorkerExecError::Permanent {
                            code: "translate_tier_invalid",
                            msg: e.to_string(),
                        }
                    })?;
                }
                let mut req = base_req.clone();
                req.segments = missing.clone();
                match ctx
                    .run_with_heartbeat(
                        Duration::from_secs(5),
                        translate_batch_with_repair(&client, &mut task_router, &req, 2),
                    )
                    .await?
                {
                    Ok(res) => {
                        batch_res = Some(res);
                        break;
                    }
                    Err(e) => last_err = e.to_string(),
                }
            }
            let res = batch_res.ok_or_else(|| classify(last_err))?;
            for seg in res.segments {
                resolved.insert(seg.index, (seg.translated_text, seg.tier_id));
            }
            save_translate_cache(&cache_path, &self.cfg.translate_model, &inputs, &resolved);
        }
        let mut out_segs: Vec<Segment> = Vec::with_capacity(inputs.len());
        for input in &inputs {
            let (text, _tier) =
                resolved
                    .get(&input.index)
                    .ok_or_else(|| WorkerExecError::Transient {
                        code: "translate_incomplete",
                        msg: format!("missing translation for segment {}", input.index),
                    })?;
            out_segs.push(Segment {
                start_ms: input.start_ms,
                end_ms: input.end_ms,
                text: text.clone(),
            });
        }
        Ok(json!({ "kind": "translated", "segments": out_segs }))
    }

    pub(super) async fn run_tts(
        &self,
        ctx: &TaskContext,
        out_rel: Option<&str>,
    ) -> Result<Value, WorkerExecError> {
        let tr = &ctx.task.payload["transcript"];
        if tr["kind"].as_str() == Some("no_speech") {
            return Ok(json!({ "kind": "no_speech" }));
        }
        let segs: Vec<Segment> = serde_json::from_value(tr["segments"].clone()).map_err(|e| {
            WorkerExecError::Permanent {
                code: "missing_translated",
                msg: e.to_string(),
            }
        })?;
        let lo = ctx.task.payload["start_ms"].as_u64().unwrap_or(0);
        let hi = ctx.task.payload["end_ms"].as_u64().unwrap_or(0);
        if hi <= lo {
            return Err(WorkerExecError::Permanent {
                code: "bad_interval",
                msg: "invalid tts interval".into(),
            });
        }
        let tts_url = self
            .cfg
            .tts_url
            .clone()
            .ok_or_else(|| WorkerExecError::Permanent {
                code: "tts_unconfigured",
                msg: "missing --tts-url".into(),
            })?;
        let voice = ctx.task.payload["voice_id"]
            .as_str()
            .map(str::trim)
            .filter(|v| !v.is_empty() && *v != "auto")
            .map(str::to_string)
            .or_else(|| self.cfg.tts_voice_map.get(&ctx.task.language).cloned())
            .unwrap_or_else(|| self.cfg.tts_voice.clone());
        let tier = TierConfig {
            tier_id: "tts-primary".into(),
            role_tier: RoleTier::Speech,
            base_url: tts_url,
            model_id: voice.clone(),
            secret_env: self.cfg.tts_secret_env.clone(),
            inline_secret: None,
            timeout_ms: 45_000,
            priority: 1,
            enabled: true,
            allow_loopback: self.cfg.allow_loopback_providers,
        };
        tier.validate().map_err(|e| WorkerExecError::Permanent {
            code: "tts_tier_invalid",
            msg: e.to_string(),
        })?;
        let items: Vec<TtsBatchItem> = segs
            .iter()
            .enumerate()
            .map(|(i, s)| TtsBatchItem {
                id: i.to_string(),
                voice_id: voice.clone(),
                language: ctx.task.language.clone(),
                text: s.text.clone(),
            })
            .collect();
        let client = RemoteTtsClient::new();
        let mut cache_guard = self.tts_cache.lock().await;
        let synths = ctx
            .run_with_heartbeat(
                Duration::from_secs(5),
                synthesize_batch_cached_with_ffmpeg(
                    &client,
                    &tier,
                    &items,
                    cache_guard.map_mut(),
                    &self.cfg.ffmpeg_bin,
                ),
            )
            .await?
            .map_err(|msg| {
                let low = msg.to_ascii_lowercase();
                if low.contains("429") || low.contains("rate limit") {
                    WorkerExecError::RateLimit {
                        code: "tts_rate_limited",
                        msg,
                    }
                } else {
                    WorkerExecError::Transient {
                        code: "tts_failed",
                        msg,
                    }
                }
            })?;
        let batch_keys: Vec<String> = synths
            .iter()
            .filter(|s| !s.wav_bytes.is_empty())
            .map(|s| s.cache_key.clone())
            .collect();
        cache_guard.sync_after_batch(&batch_keys);
        drop(cache_guard);

        let (rel, final_path, staging) = self.prepare_attempt_output(out_rel)?;
        let mut assembled_pcm: Vec<u8> = Vec::new();
        let mut pos_ms = lo;

        for (idx, (seg, syn)) in segs.iter().zip(synths.iter()).enumerate() {
            if seg.start_ms < pos_ms || seg.end_ms > hi || seg.end_ms <= seg.start_ms {
                return Err(WorkerExecError::Permanent {
                    code: "bad_tts_timeline",
                    msg: format!("cue {idx} timeline invalid"),
                });
            }
            let gap_ms = seg.start_ms - pos_ms;
            assembled_pcm.resize(assembled_pcm.len() + (gap_ms as usize) * 32, 0);

            let window_ms = seg.end_ms - seg.start_ms;
            if syn.wav_bytes.is_empty() {
                assembled_pcm.resize(assembled_pcm.len() + (window_ms as usize) * 32, 0);
                pos_ms = seg.end_ms;
                continue;
            }

            let raw_wav = staging.join(format!("raw_{idx}.wav"));
            let fit_wav = staging.join(format!("fit_{idx}.wav"));
            fs::write(&raw_wav, &syn.wav_bytes).map_err(|e| WorkerExecError::Permanent {
                code: "io_error",
                msg: e.to_string(),
            })?;

            let next_start = segs.get(idx + 1).map(|n| n.start_ms).unwrap_or(hi);
            let available_ms = next_start.saturating_sub(seg.start_ms).max(window_ms);
            let fit = compute_tts_fit(syn.duration_ms, available_ms, self.cfg.tts_fit_policy);
            let atempo = if fit.fits {
                fit.atempo
            } else if self.cfg.tts_fit_policy == providers::TtsFitPolicy::Lenient {
                // ponytail: cap extreme short-cue overflow at 2.2x within free gap; upgrade path is translation condensation retry.
                (syn.duration_ms as f64 / available_ms.max(1) as f64).clamp(1.0, 2.2)
            } else {
                return Err(WorkerExecError::Permanent {
                    code: "tts_overflow",
                    msg: fit.reason.unwrap_or_else(|| "tts exceeds slot".into()),
                });
            };
            let atempo_chain = format_atempo_chain(atempo);
            let raw_s = raw_wav.to_string_lossy().into_owned();
            let fit_s = fit_wav.to_string_lossy().into_owned();
            let args = vec![
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-f",
                "wav",
                "-i",
                &raw_s,
                "-af",
                &atempo_chain,
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                "-y",
                &fit_s,
            ];
            ctx.run_command_guarded(&self.cfg.ffmpeg_bin, &args, &staging, 8 * 1024)
                .await?;
            let fitted_bytes = fs::read(&fit_wav).map_err(|e| WorkerExecError::Permanent {
                code: "io_error",
                msg: e.to_string(),
            })?;
            let pcm = extract_pcm16_data(&fitted_bytes)?;
            let max_bytes = (available_ms as usize) * 32;
            let take = pcm.len().min(max_bytes);
            assembled_pcm.extend_from_slice(&pcm[..take]);
            let remainder_to_ms = (32 - (take % 32)) % 32;
            assembled_pcm.resize(assembled_pcm.len() + remainder_to_ms, 0);
            pos_ms = seg.start_ms + ((take + remainder_to_ms) as u64 / 32);
        }
        assembled_pcm.resize(((hi - lo) as usize) * 32, 0);
        let pending = staging.join("output.wav");
        write_pcm16_wav(&pending, 16_000, 1, &assembled_pcm)?;
        let size_bytes = Self::finalize_file(ctx, &pending, &final_path, &staging)?;
        Ok(json!({
            "kind": "dubbed_audio",
            "path": rel,
            "size_bytes": size_bytes,
        }))
    }
}

fn format_atempo_chain(ratio: f64) -> String {
    let mut r = ratio.max(0.5);
    let mut filters = Vec::new();
    while r > 2.0 {
        filters.push("atempo=2.0".to_string());
        r /= 2.0;
    }
    filters.push(format!("atempo={r:.6}"));
    filters.join(",")
}

#[cfg(test)]
mod translate_cache_tests {
    use super::*;

    #[test]
    fn partial_translate_cache_roundtrip_and_staleness() {
        let root = std::env::temp_dir().join(format!(
            "pgrust_translate_cache_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let path = translate_cache_path(&root, "job_1", 0, "vi");
        let inputs = vec![TranslateSegmentInput {
            index: 0,
            start_ms: 0,
            end_ms: 1500,
            text: "你好".into(),
        }];
        let req = TranslateBatchRequest {
            source_language: "zh".into(),
            target_language: "vi".into(),
            requested_tier: RoleTier::Balanced,
            allow_failover: true,
            tts_normalize: true,
            check_negation: true,
            context_title: None,
            glossary: BTreeMap::new(),
            context_before: vec![],
            context_after: vec![],
            segments: inputs.clone(),
        };
        let mut resolved = HashMap::new();
        resolved.insert(0, ("Xin chào".to_string(), "tier1".to_string()));
        save_translate_cache(&path, "model-a", &inputs, &resolved);

        let loaded = load_translate_cache(&path, &inputs, &req, "model-a");
        assert_eq!(loaded.get(&0).map(|v| v.0.as_str()), Some("Xin chào"));
        assert!(load_translate_cache(&path, &inputs, &req, "model-b").is_empty());

        let changed = vec![TranslateSegmentInput {
            text: "再见".into(),
            ..inputs[0].clone()
        }];
        assert!(load_translate_cache(&path, &changed, &req, "model-a").is_empty());
        let _ = fs::remove_dir_all(&root);
    }
}
