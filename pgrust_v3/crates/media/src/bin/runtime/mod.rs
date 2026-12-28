use super::{
    arg_or_env, ControlPlaneClient, MediaWorkerConfig, MediaWorkerExecutor, SdkError, TaskContext,
    WorkerConfig, WorkerExecError,
};
use std::path::PathBuf;
use std::time::{Duration, Instant};
fn gpu_inventory() -> Vec<serde_json::Value> {
    // A masked CUDA ordinal need not be an nvidia-smi index. Refuse GPU work
    // on such a worker until a matching inventory can be established.
    if std::env::var_os("CUDA_VISIBLE_DEVICES").is_some() {
        return vec![];
    }
    let Ok(out) = std::process::Command::new("nvidia-smi")
        .args([
            "--query-gpu=index,uuid,name,memory.total",
            "--format=csv,noheader,nounits",
        ])
        .output()
    else {
        return vec![];
    };
    if !out.status.success() {
        return vec![];
    }
    String::from_utf8_lossy(&out.stdout).lines().filter_map(|line| {
        let mut parts=line.split(',').map(str::trim);
        let index=parts.next()?.parse::<u32>().ok()?;
        let device_id=parts.next()?;
        let name=parts.next()?;
        let vram_mb=parts.next()?.parse::<i32>().ok()?;
        Some(serde_json::json!({"index":index,"device_id":device_id,"name":name,"vram_mb":vram_mb}))
    }).collect()
}

fn free_mb(root: &std::path::Path) -> Option<i64> {
    if !cfg!(target_os = "linux") {
        return None;
    }
    let out = std::process::Command::new("df")
        .args(["-Pk", "--"])
        .arg(root)
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    Some(
        String::from_utf8_lossy(&out.stdout)
            .lines()
            .last()?
            .split_whitespace()
            .nth(3)?
            .parse::<i64>()
            .ok()?
            / 1024,
    )
}

pub(super) async fn run(
    args: Vec<String>,
    workspace: PathBuf,
    worker_cfg: WorkerConfig,
    media_cfg: MediaWorkerConfig,
    client: ControlPlaneClient,
    once: bool,
    idle_exit_secs: Option<u64>,
) {
    let worker_id = &worker_cfg.worker_id;
    let boot = arg_or_env(&args, "--node-boot-id", "PGRUST_NODE_BOOT_ID")
        .or_else(|| std::fs::read_to_string("/proc/sys/kernel/random/boot_id").ok());
    let mut identity = boot.map(|value| {
        let boot_id = uuid::Uuid::parse_str(value.trim()).expect("PGRUST_NODE_BOOT_ID must be the machine boot UUID");
        let total_cpu_millis = std::thread::available_parallelism().ok().map(|v|v.get()*1000);
        let total_ram_mb = std::fs::read_to_string("/proc/meminfo").ok().and_then(|s|s.lines().find(|l|l.starts_with("MemTotal:"))?.split_whitespace().nth(1)?.parse::<i64>().ok()).map(|kb|kb/1024);
        let min_disk_headroom_mb = std::env::var("PGRUST_MIN_DISK_FREE_MB").ok().and_then(|s|s.parse::<i64>().ok()).unwrap_or(2048);
        serde_json::json!({"boot_id":boot_id,"worker_boot_id":uuid::Uuid::new_v4(),"gpus":gpu_inventory(),"total_cpu_millis":total_cpu_millis,"total_ram_mb":total_ram_mb,"min_disk_headroom_mb":min_disk_headroom_mb})
    });
    if identity.is_none() {
        eprintln!("[{worker_id}] no machine boot ID, using legacy worker identity");
    }
    let mut last_report: Option<Instant> = None;

    let executor = MediaWorkerExecutor::new(media_cfg).expect("media worker executor");
    let mut last_work = Instant::now();
    let mut processed = 0usize;

    // Register once so termination while busy drains the lease before exit.
    let mut shutdown = tokio::spawn(async {
        #[cfg(unix)]
        {
            use tokio::signal::unix::{signal, SignalKind};
            let mut term = signal(SignalKind::terminate()).expect("SIGTERM");
            tokio::select! { _ = term.recv() => (), _ = tokio::signal::ctrl_c() => () }
        }
        #[cfg(not(unix))]
        let _ = tokio::signal::ctrl_c().await;
    });
    loop {
        if let Some(report) = identity.as_mut() {
            if last_report.is_none_or(|t| t.elapsed() >= Duration::from_secs(30)) {
                report["free_disk_mb"] = serde_json::json!(free_mb(&workspace));
                last_report = Some(Instant::now());
            }
        }
        tokio::select! {
            biased;
            _ = &mut shutdown => {
                eprintln!("[{worker_id}] shutdown signal received; processed={processed}");
                break;
            }
            claim = client.claim_with_identity(&worker_cfg,identity.as_ref()) => {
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
                            let result = ctx.run_with_heartbeat(Duration::from_secs(5), async {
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
                            }).await;
                            if let Err(err) = result {
                                eprintln!("[{worker_id}] stopped task={}: {err}", task.task_id);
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
