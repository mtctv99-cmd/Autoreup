//! Discovery / Watcher daemon worker.
//! Polls `discovery_cursors` due for a drip scan, invokes the configured scanner command,
//! records episodes idempotently, and creates jobs on the control plane.

use discovery::{run_daemon, DiscoveryWorkerConfig};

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
    let database_url = arg_or_env(&args, "--database-url", "PGRUST_DATABASE_URL")
        .expect("PGRUST_DATABASE_URL or --database-url required");
    let control_plane_url = arg_or_env(&args, "--control-plane", "PGRUST_CONTROL_PLANE_URL")
        .unwrap_or_else(|| "http://127.0.0.1:8088".into());
    let scanner_bin = arg_or_env(&args, "--scanner", "PGRUST_DISCOVERY_SCANNER")
        .expect("--scanner or PGRUST_DISCOVERY_SCANNER required");
    let target_languages = arg_or_env(&args, "--languages", "PGRUST_DISCOVERY_LANGS")
        .map(|raw| {
            raw.split(',')
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .collect::<Vec<_>>()
        })
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| vec!["vi".into()]);
    let cfg = DiscoveryWorkerConfig {
        database_url,
        control_plane_url,
        operator_token: arg_or_env(&args, "--operator-token", "PGRUST_OPERATOR_TOKEN"),
        scanner_bin,
        target_languages,
        default_workflow_mode: arg_or_env(
            &args,
            "--workflow-mode",
            "PGRUST_DISCOVERY_WORKFLOW_MODE",
        )
        .unwrap_or_else(|| "subtitle_only".into()),
        default_num_chunks: arg_or_env(&args, "--num-chunks", "PGRUST_DISCOVERY_NUM_CHUNKS")
            .and_then(|v| v.parse().ok())
            .unwrap_or(0),
        poll_ms: arg_or_env(&args, "--poll-ms", "PGRUST_DISCOVERY_POLL_MS")
            .and_then(|v| v.parse().ok())
            .unwrap_or(5_000),
        once: has_flag(&args, "--once"),
    };
    if let Err(err) = run_daemon(cfg).await {
        eprintln!("discovery_worker fatal: {err}");
        std::process::exit(1);
    }
}
