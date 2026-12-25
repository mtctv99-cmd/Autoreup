use std::path::PathBuf;
use std::time::{Duration, Instant};

use media::{MediaWorkerConfig, MediaWorkerExecutor, WorkerExecError};
use providers::TtsFitPolicy;
use worker_sdk::{ControlPlaneClient, SdkError, TaskContext, WorkerConfig};

fn arg_or_env(args: &[String], flag: &str, env_name: &str) -> Option<String> {
    args.windows(2)
        .find(|w| w[0] == flag)
        .map(|w| w[1].clone())
        .or_else(|| std::env::var(env_name).ok().filter(|v| !v.is_empty()))
}

fn has_flag(args: &[String], flag: &str) -> bool {
    args.iter().any(|a| a == flag)
}

#[tokio::main]
async fn main() {
    let args: Vec<String> = std::env::args().collect();
    let control_plane = arg_or_env(&args, "--control-plane", "PGRUST_CONTROL_PLANE_URL")
        .unwrap_or_else(|| "http://127.0.0.1:8088".into());
    let token = arg_or_env(&args, "--token", "PGRUST_WORKER_TOKEN");
    let worker_id = arg_or_env(&args, "--worker-id", "PGRUST_WORKER_ID")
        .unwrap_or_else(|| format!("rust-worker-{}", std::process::id()));
    let workspace = PathBuf::from(
        arg_or_env(&args, "--workspace", "PGRUST_ARTIFACT_ROOT")
            .expect("--workspace or PGRUST_ARTIFACT_ROOT required"),
    );
    let source_root = PathBuf::from(
        arg_or_env(&args, "--source-root", "PGRUST_SOURCE_ROOT")
            .unwrap_or_else(|| workspace.to_string_lossy().into_owned()),
    );
    let stages_raw = arg_or_env(&args, "--stages", "PGRUST_WORKER_STAGES").unwrap_or_else(|| {
        "download,job_init,metadata,watermark,audio_chunk,stt,translate,tts,overlay_chunk,final_concat,thumbnail"
            .into()
    });
    let stages: Vec<&str> = stages_raw
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect();

    let mut worker_cfg = WorkerConfig::new(&worker_id, &stages);
    worker_cfg.node_id =
        arg_or_env(&args, "--node-id", "PGRUST_NODE_ID").unwrap_or_else(|| "local-node".into());
    worker_cfg.stt_profile = arg_or_env(&args, "--stt-profile", "PGRUST_STT_PROFILE")
        .unwrap_or_else(|| "funasr_local".into());
    worker_cfg.lease_ttl_secs = arg_or_env(&args, "--lease-ttl", "PGRUST_LEASE_TTL_SECS")
        .and_then(|v| v.parse().ok())
        .unwrap_or(120);

    let mut media_cfg = MediaWorkerConfig::new(workspace, source_root);
    media_cfg.ffmpeg_bin =
        arg_or_env(&args, "--ffmpeg", "FFMPEG_BIN").unwrap_or_else(|| "ffmpeg".into());
    media_cfg.ffprobe_bin =
        arg_or_env(&args, "--ffprobe", "FFPROBE_BIN").unwrap_or_else(|| "ffprobe".into());
    media_cfg.threads = arg_or_env(&args, "--threads", "PGRUST_RENDER_THREADS")
        .and_then(|v| v.parse().ok())
        .unwrap_or(2);
    media_cfg.video_encoder =
        arg_or_env(&args, "--encoder", "PGRUST_VIDEO_ENCODER").unwrap_or_else(|| "libx264".into());
    media_cfg.stt_url = arg_or_env(&args, "--stt-url", "PGRUST_STT_URL");
    media_cfg.translate_url = arg_or_env(&args, "--translate-url", "PGRUST_TRANSLATE_URL");
    media_cfg.translate_model = arg_or_env(&args, "--translate-model", "PGRUST_TRANSLATE_MODEL")
        .unwrap_or_else(|| "gpt-4o-mini".into());
    if let Some(env_name) = arg_or_env(
        &args,
        "--translate-secret-env",
        "PGRUST_TRANSLATE_SECRET_ENV",
    ) {
        media_cfg.translate_secret_env = env_name;
    }
    if let Some(raw) = arg_or_env(&args, "--translate-tiers", "PGRUST_TRANSLATE_TIERS") {
        match serde_json::from_str::<Vec<media::TranslateTierSpec>>(&raw) {
            Ok(tiers) => media_cfg.translate_tiers = tiers,
            Err(e) => eprintln!("[{worker_id}] invalid --translate-tiers JSON ignored: {e}"),
        }
    }
    media_cfg.tts_url = arg_or_env(&args, "--tts-url", "PGRUST_TTS_URL");
    media_cfg.tts_voice = arg_or_env(&args, "--tts-voice", "PGRUST_TTS_VOICE")
        .unwrap_or_else(|| "vi_VN-ngoc_huyen-medium".into());
    if let Some(map) = arg_or_env(&args, "--tts-voice-map", "PGRUST_TTS_VOICE_MAP") {
        for pair in map.split(',') {
            if let Some((lang, voice)) = pair.split_once('=') {
                let (lang, voice) = (lang.trim(), voice.trim());
                if !lang.is_empty() && !voice.is_empty() {
                    media_cfg
                        .tts_voice_map
                        .insert(lang.to_string(), voice.to_string());
                }
            }
        }
    }
    if let Some(env_name) = arg_or_env(&args, "--tts-secret-env", "PGRUST_TTS_SECRET_ENV") {
        media_cfg.tts_secret_env = env_name;
    }
    media_cfg.tts_fit_policy =
        match arg_or_env(&args, "--tts-fit", "PGRUST_TTS_FIT_POLICY").as_deref() {
            Some("strict") => TtsFitPolicy::Strict,
            Some("lenient") => TtsFitPolicy::Lenient,
            _ => TtsFitPolicy::Stretch,
        };
    media_cfg.stt_bin = arg_or_env(&args, "--stt-bin", "PGRUST_STT_BIN");
    media_cfg.paraformer_model =
        arg_or_env(&args, "--paraformer-model", "PGRUST_PARAFORMER_MODEL").map(PathBuf::from);
    media_cfg.paraformer_tokens =
        arg_or_env(&args, "--paraformer-tokens", "PGRUST_PARAFORMER_TOKENS").map(PathBuf::from);
    media_cfg.punct_model =
        arg_or_env(&args, "--punct-model", "PGRUST_PUNCT_MODEL").map(PathBuf::from);
    media_cfg.vad_model = arg_or_env(&args, "--vad-model", "PGRUST_VAD_MODEL").map(PathBuf::from);
    media_cfg.stt_provider =
        arg_or_env(&args, "--stt-provider", "PGRUST_STT_PROVIDER").unwrap_or_else(|| "cpu".into());
    media_cfg.ocr_bin = arg_or_env(&args, "--ocr-bin", "PGRUST_OCR_BIN");
    media_cfg.ocr_cache_dir =
        arg_or_env(&args, "--ocr-cache-dir", "PGRUST_OCR_CACHE_DIR").map(PathBuf::from);
    media_cfg.ocr_model_set = arg_or_env(&args, "--ocr-model-set", "PGRUST_OCR_MODEL_SET")
        .unwrap_or_else(|| "ppocrv6-tiny".into());
    media_cfg.lama_bin = arg_or_env(&args, "--lama-bin", "PGRUST_LAMA_BIN");
    media_cfg.lama_model =
        arg_or_env(&args, "--lama-model", "PGRUST_LAMA_MODEL").map(PathBuf::from);
    media_cfg.lama_gpu_enabled =
        has_flag(&args, "--lama-gpu") || std::env::var("PGRUST_LAMA_GPU").as_deref() == Ok("1");
    media_cfg.sep_bin = arg_or_env(&args, "--sep-bin", "PGRUST_SEP_BIN");
    media_cfg.aria2_bin =
        arg_or_env(&args, "--aria2-bin", "PGRUST_ARIA2_BIN").unwrap_or_else(|| "aria2c".into());
    media_cfg.bbdown_bin =
        arg_or_env(&args, "--bbdown-bin", "PGRUST_BBDOWN_BIN").unwrap_or_else(|| "BBDown".into());
    media_cfg.ytdlp_bin =
        arg_or_env(&args, "--ytdlp-bin", "PGRUST_YTDLP_BIN").unwrap_or_else(|| "yt-dlp".into());
    media_cfg.download_engine = arg_or_env(&args, "--download-engine", "PGRUST_DOWNLOAD_ENGINE")
        .unwrap_or_else(|| "auto".into());
    media_cfg.bilibili_cookie_file =
        arg_or_env(&args, "--bilibili-cookie", "PGRUST_BILIBILI_COOKIE").map(PathBuf::from);
    media_cfg.thumbnail_ai_url =
        arg_or_env(&args, "--thumbnail-ai-url", "PGRUST_THUMBNAIL_AI_URL")
            .unwrap_or_else(|| "http://127.0.0.1:18080/v1".into());
    media_cfg.thumbnail_ai_model =
        arg_or_env(&args, "--thumbnail-ai-model", "PGRUST_THUMBNAIL_AI_MODEL")
            .unwrap_or_else(|| "gemini-image".into());
    media_cfg.thumbnail_ai_secret_env =
        arg_or_env(&args, "--thumbnail-ai-secret-env", "PGRUST_THUMBNAIL_AI_SECRET_ENV")
            .unwrap_or_else(|| "PGRUST_THUMBNAIL_AI_KEY".into());
    media_cfg.allow_research_weights = has_flag(&args, "--allow-research-weights")
        || std::env::var("PGRUST_ALLOW_RESEARCH_WEIGHTS").as_deref() == Ok("1");

    let idle_exit_secs = arg_or_env(&args, "--idle-exit-secs", "PGRUST_IDLE_EXIT_SECS")
        .and_then(|v| v.parse::<u64>().ok());
    let once = has_flag(&args, "--once");

    let client = ControlPlaneClient::new(control_plane, token).expect("control plane client");
    let executor = MediaWorkerExecutor::new(media_cfg).expect("media worker executor");
    let mut last_work = Instant::now();
    let mut processed = 0usize;

    loop {
        tokio::select! {
            _ = tokio::signal::ctrl_c() => {
                eprintln!("[{worker_id}] shutdown signal received; processed={processed}");
                break;
            }
            claim = client.claim(&worker_cfg) => {
                match claim {
                    Ok(tasks) if tasks.is_empty() => {
                        if once && processed > 0 {
                            break;
                        }
                        if let Some(secs) = idle_exit_secs {
                            if last_work.elapsed() >= Duration::from_secs(secs) {
                                break;
                            }
                        }
                        tokio::time::sleep(Duration::from_millis(100)).await;
                    }
                    Ok(tasks) => {
                        for task in tasks {
                            last_work = Instant::now();
                            let ctx = TaskContext::new(client.clone(), task.clone(), &worker_cfg);
                            match executor.execute(&ctx).await {
                                Ok(artifacts) => {
                                    match ctx.commit(artifacts, vec![], None, None).await {
                                        Ok(_) => processed += 1,
                                        Err(SdkError::LeaseConflict(msg)) => {
                                            eprintln!("[{worker_id}] stale commit conflict task={}: {msg}", task.task_id);
                                        }
                                        Err(e) => {
                                            eprintln!("[{worker_id}] commit error task={}: {e}", task.task_id);
                                        }
                                    }
                                }
                                Err(WorkerExecError::LeaseLost(msg)) => {
                                    eprintln!("[{worker_id}] lease lost task={}: {msg}", task.task_id);
                                }
                                Err(err) => {
                                    let _ = ctx
                                        .fail(err.kind_str(), err.code_str(), err.message(), None)
                                        .await;
                                    eprintln!("[{worker_id}] task={} failed ({}): {}", task.task_id, err.code_str(), err.message());
                                }
                            }
                        }
                        if once {
                            break;
                        }
                    }
                    Err(err) => {
                        eprintln!("[{worker_id}] claim error: {err}");
                        tokio::time::sleep(Duration::from_millis(500)).await;
                    }
                }
            }
        }
    }
}
