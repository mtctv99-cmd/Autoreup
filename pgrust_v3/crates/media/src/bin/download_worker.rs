//! Dedicated Download Worker binary.
//! Claims only the `download` stage and routes source URLs to the appropriate
//! tool machine: `aria2c` (direct HTTP files), `bbdown` (Bilibili), `yt-dlp` (generic),
//! with `ffmpeg`/`ffprobe` used by the media worker for validation/mux.

use std::path::PathBuf;
mod runtime;

use media::{MediaWorkerConfig, MediaWorkerExecutor, WorkerExecError};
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
        .unwrap_or_else(|| format!("download-worker-{}", std::process::id()));
    let workspace = PathBuf::from(
        arg_or_env(&args, "--workspace", "PGRUST_ARTIFACT_ROOT")
            .expect("--workspace or PGRUST_ARTIFACT_ROOT required"),
    );
    let source_root = PathBuf::from(
        arg_or_env(&args, "--source-root", "PGRUST_SOURCE_ROOT")
            .unwrap_or_else(|| workspace.to_string_lossy().into_owned()),
    );
    let once = has_flag(&args, "--once");
    let idle_exit_secs = arg_or_env(&args, "--idle-exit-secs", "PGRUST_IDLE_EXIT_SECS")
        .and_then(|v| v.parse::<u64>().ok());

    let mut worker_cfg = WorkerConfig::new(&worker_id, &["download"]);
    worker_cfg.node_id =
        arg_or_env(&args, "--node-id", "PGRUST_NODE_ID").unwrap_or_else(|| "local-node".into());
    if let Some(profile) = arg_or_env(&args, "--stt-profile", "PGRUST_STT_PROFILE") {
        worker_cfg.stt_profile = profile;
    }
    worker_cfg.lease_ttl_secs = arg_or_env(&args, "--lease-ttl", "PGRUST_LEASE_TTL_SECS")
        .and_then(|v| v.parse().ok())
        .unwrap_or(120);

    let mut media_cfg = MediaWorkerConfig::new(workspace.clone(), source_root);
    media_cfg.ffmpeg_bin =
        arg_or_env(&args, "--ffmpeg", "FFMPEG_BIN").unwrap_or_else(|| "ffmpeg".into());
    media_cfg.ffprobe_bin =
        arg_or_env(&args, "--ffprobe", "FFPROBE_BIN").unwrap_or_else(|| "ffprobe".into());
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

    let client = ControlPlaneClient::new(control_plane, token).expect("control plane client");
    runtime::run(
        args,
        workspace,
        worker_cfg,
        media_cfg,
        client,
        once,
        idle_exit_secs,
    )
    .await;
}
