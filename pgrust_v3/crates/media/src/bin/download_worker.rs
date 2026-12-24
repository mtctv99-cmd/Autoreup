//! Dedicated Download Worker binary.
//! Claims only the `download` stage and routes source URLs to the appropriate
//! tool machine: `aria2c` (direct HTTP files), `bbdown` (Bilibili), `yt-dlp` (generic),
//! with `ffmpeg`/`ffprobe` used by the media worker for validation/mux.

use std::path::PathBuf;
use std::time::{Duration, Instant};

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
    worker_cfg.lease_ttl_secs = arg_or_env(&args, "--lease-ttl", "PGRUST_LEASE_TTL_SECS")
        .and_then(|v| v.parse().ok())
        .unwrap_or(120);

    let mut media_cfg = MediaWorkerConfig::new(workspace, source_root);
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
    let executor = MediaWorkerExecutor::new(media_cfg).expect("download worker executor");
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
                                            eprintln!("[{worker_id}] stale commit task={}: {msg}", task.task_id);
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
