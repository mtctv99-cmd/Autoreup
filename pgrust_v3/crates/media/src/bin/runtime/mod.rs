mod admission;
mod gpu_guard;
use super::{
    arg_or_env, ControlPlaneClient, MediaWorkerConfig, MediaWorkerExecutor, SdkError, TaskContext,
    WorkerConfig, WorkerExecError,
};
use std::path::PathBuf;
use std::time::{Duration, Instant};
async fn gpu_inventory() -> Vec<serde_json::Value> {
    // A masked CUDA ordinal need not be an nvidia-smi index. Refuse GPU work
    // on such a worker until a matching inventory can be established.
    if std::env::var_os("CUDA_VISIBLE_DEVICES").is_some() {
        return vec![];
    }
    let Ok(Ok(out)) = tokio::time::timeout(
        Duration::from_secs(2),
        tokio::process::Command::new("nvidia-smi")
            .kill_on_drop(true)
            .args([
                "--query-gpu=index,uuid,name,memory.total",
                "--format=csv,noheader,nounits",
            ])
            .output(),
    )
    .await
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
    let worker_cfg = admission::sequential(worker_cfg);
    let worker_id = &worker_cfg.worker_id;
    let boot = arg_or_env(&args, "--node-boot-id", "PGRUST_NODE_BOOT_ID")
        .or_else(|| std::fs::read_to_string("/proc/sys/kernel/random/boot_id").ok());
    let guarded = std::env::var_os("PGRUST_GPU_GUARD").is_some_and(|v| v != "0");
    let mut ordinals = std::collections::HashMap::new();
    let inventory = if !guarded && boot.is_some() {
        gpu_inventory().await
    } else {
        vec![]
    };
    let mut identity = boot.map(|value| {
        let boot_id = uuid::Uuid::parse_str(value.trim()).expect("PGRUST_NODE_BOOT_ID must be the machine boot UUID");
        let total_cpu_millis = std::thread::available_parallelism().ok().map(|v|v.get()*1000);
        let total_ram_mb = std::fs::read_to_string("/proc/meminfo").ok().and_then(|s|s.lines().find(|l|l.starts_with("MemTotal:"))?.split_whitespace().nth(1)?.parse::<i64>().ok()).map(|kb|kb/1024);
        let min_disk_headroom_mb = std::env::var("PGRUST_MIN_DISK_FREE_MB").ok().and_then(|s|s.parse::<i64>().ok()).unwrap_or(2048);
        serde_json::json!({"boot_id":boot_id,"worker_boot_id":uuid::Uuid::new_v4(),"gpus":inventory,"total_cpu_millis":total_cpu_millis,"total_ram_mb":total_ram_mb,"min_disk_headroom_mb":min_disk_headroom_mb})
    });
    if identity.is_none() {
        eprintln!("[{worker_id}] no machine boot ID, using legacy worker identity");
    }
    let mut last_report: Option<Instant> = None;

    let mut guard = gpu_guard::Guard::new(&media_cfg, &worker_cfg);
    let mut fallback_cfg = worker_cfg.clone();
    fallback_cfg.stages = vec!["separate_audio".into()];
    let mut fallback = gpu_guard::Guard::new(&media_cfg, &fallback_cfg);
    let media_nvenc = media_cfg.video_encoder == "h264_nvenc";
    let executor = MediaWorkerExecutor::new(media_cfg).expect("media worker executor");
    let mut last_work = Instant::now();
    let mut reporter = admission::Reporter::default();
    let mut processed = 0usize;

    // Register once so termination while busy drains the lease before exit.
    let shutdown = async {
        #[cfg(unix)]
        {
            use tokio::signal::unix::{signal, SignalKind};
            let mut term = signal(SignalKind::terminate()).expect("SIGTERM");
            tokio::select! { _ = term.recv() => (), _ = tokio::signal::ctrl_c() => () }
        }
        #[cfg(not(unix))]
        let _ = tokio::signal::ctrl_c().await;
    };
    tokio::pin!(shutdown);
    loop {
        let (cfg, mut permits) = tokio::select! {
            biased;
            _ = &mut shutdown => break,
            admitted = async {
                if let Some(report) = identity.as_mut() {
                    if last_report.is_none_or(|t| t.elapsed() >= Duration::from_secs(30)) {
                        if guarded {
                            let (rows, map) = guard.refresh().await;
                            if rows.is_empty() && media_nvenc {
                                eprintln!("[{worker_id}] NVENC unavailable, missing telemetry or ambiguous CUDA inventory");
                            }
                            report["gpus"] = serde_json::json!(rows);
                            ordinals = map;
                        }
                        report["free_disk_mb"] = serde_json::json!(free_mb(&workspace));
                        last_report = Some(Instant::now());
                    }
                }
                guard.admit(&worker_cfg).await
            } => admitted,
        };
        let blocked = cfg.stages.is_empty() && !worker_cfg.stages.is_empty();
        let report = admission::snapshot(&worker_cfg.stages, &cfg.stages, |stage| {
            guard.denial_reason(stage)
        });
        if !reporter
            .observe(&client, &worker_cfg, identity.as_ref(), report.clone())
            .await
        {
            eprintln!("[{worker_id}] registration fenced, stopping");
            break;
        }
        let Some(claim) = claim_until_stop(
            &mut shutdown,
            blocked,
            client.claim_with_identity(&cfg, identity.as_ref()),
        )
        .await
        else {
            eprintln!("[{worker_id}] shutdown signal received; processed={processed}");
            break;
        };
        match claim {
            Ok(tasks) if tasks.is_empty() => {
                if !permits.is_empty() {
                    guard.yield_unused();
                }
                drop(permits);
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
                let mut fenced = false;
                // Keep later tasks' locks, including repeated stages.
                let mut tasks = tasks.into_iter();
                while let Some(task) = tasks.next() {
                    let permit = take_permit(
                        &mut permits,
                        &task.stage,
                        tasks.as_slice().iter().map(|t| t.stage.as_str()),
                        || guard.yield_unused(),
                    );
                    last_work = Instant::now();
                    let ctx = TaskContext::new(client.clone(), task.clone(), &worker_cfg);
                    let work = ctx.run_with_heartbeat(Duration::from_secs(5), async {
                        let execution = async {
                            if !guarded { return executor.execute(&ctx).await; }
                            if guard.requires(&task.stage) && permit.is_none() {
                                return Err(WorkerExecError::Transient {code:"gpu_admission", msg:"missing GPU permit".into()});
                            }
                            // Older graphs may run separation inside final_concat.
                            let p = &ctx.task.payload;
                            let _fallback = if task.stage == "final_concat"
                                && !p["accompaniment_artifact_path"].is_string()
                                && p["separate_vocals"].as_bool().or_else(|| p["render_config"]["separate_vocals"].as_bool()) == Some(true)
                            {
                                let (allowed, held) = fallback.admit(&fallback_cfg).await;
                                if allowed.stages.is_empty() {
                                    return Err(fallback.late_refusal("separate_audio"));
                                }
                                Some(held)
                            } else { None };
                            let execution = executor.execute_with_ordinals(&ctx, ordinals.clone());
                            let launch = permit.as_ref().or_else(|| _fallback.as_ref()?.get("separate_audio"));
                            if let Some(held) = launch.cloned() {
                                media::worker::with_gpu_launch_check(move || held.clone().recheck(), execution).await
                            } else {
                                execution.await
                            }
                        };
                        let outcome = execution.await;
                        drop(permit);
                        match outcome {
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
                                let report = ctx
                                    .fail_with_retry_after(
                                        err.kind_str(),
                                        err.code_str(),
                                        err.message(),
                                        None,
                                        err.retry_after_ms(),
                                    )
                                    .await;
                                if matches!(err.kind_str(), "nvenc_capacity" | "gpu_oom") {
                                    let outcome = if report.is_ok() {
                                        "deferred"
                                    } else {
                                        "deferral unconfirmed"
                                    };
                                    eprintln!("[{worker_id}] task={} capacity wait ({}) {outcome}", task.task_id, err.code_str());
                                } else {
                                    eprintln!("[{worker_id}] task={} failed ({}): {}", task.task_id, err.code_str(), err.message());
                                }
                            }
                        }
                    });
                    let result = if fenced {
                        work.await
                    } else {
                        // Admission describes stage eligibility. The live lease count
                        // remains the occupancy signal, including during drain.
                        let refresh = async {
                            let mut ticks = tokio::time::interval(Duration::from_secs(1));
                            ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                            loop {
                                ticks.tick().await;
                                if !reporter
                                    .observe(&client, &worker_cfg, identity.as_ref(), report.clone())
                                    .await
                                {
                                    break;
                                }
                            }
                        };
                        admission::drain(work, refresh, &mut fenced).await
                    };
                    if let Err(err) = result {
                        eprintln!("[{worker_id}] stopped task={}: {err}", task.task_id);
                    }
                }
                if fenced {
                    eprintln!("[{worker_id}] registration fenced, stopping");
                    break;
                }
                if once {
                    break;
                }
            }
            Err(SdkError::LeaseConflict(_)) => {
                eprintln!("[{worker_id}] claim fenced, stopping");
                break;
            }
            Err(err) => {
                drop(permits);
                eprintln!("[{worker_id}] claim error: {err}");
                tokio::time::sleep(Duration::from_millis(500)).await;
            }
        }
    }
}

// Check again after admission. Once dispatched, await the entire response
// under the SDK's 15s HTTP timeout. Cancellation could hide a committed lease.
async fn claim_until_stop<T, E>(
    stop: impl std::future::Future<Output = ()>,
    blocked: bool,
    claim: impl std::future::Future<Output = Result<Vec<T>, E>>,
) -> Option<Result<Vec<T>, E>> {
    tokio::select! {
        biased;
        _ = stop => None,
        _ = std::future::ready(()) => Some(if blocked { Ok(vec![]) } else { claim.await }),
    }
}

#[cfg(test)]
mod shutdown_tests;

fn take_permit<'a, P: Clone>(
    permits: &mut std::collections::HashMap<String, P>,
    stage: &str,
    remaining: impl Iterator<Item = &'a str>,
    yield_unused: impl FnOnce(),
) -> Option<P> {
    let current = permits.get(stage).cloned();
    if current.is_none() && !permits.is_empty() {
        yield_unused();
    }
    let needed: std::collections::HashSet<_> = remaining.collect();
    permits.retain(|key, _| needed.contains(key.as_str()));
    current
}
