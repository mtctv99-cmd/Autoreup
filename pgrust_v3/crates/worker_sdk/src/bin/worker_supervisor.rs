use serde_json::Value;
use std::{
    collections::BTreeMap,
    path::{Path, PathBuf},
    process::Command,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};
use worker_sdk::{
    native_policy::{self, Env},
    pool_planner::{Bounds, Observation, Planner},
    preflight,
    supervisor::Fleet,
};
fn get<'a>(e: &'a Env, k: &str, d: &'a str) -> &'a str {
    e.get(k).map(String::as_str).unwrap_or(d)
}
fn special(e: &Env) -> bool {
    !get(e, "PGRUST_POOL_PROFILE", "").is_empty()
}
fn id(e: &Env, r: &str, s: usize) -> String {
    format!("{}-{r}-{s}", e["PGRUST_NODE_ID"])
}
fn observation(e: &Env, p: &Planner, v: &Value) -> Result<Option<Observation>, String> {
    preflight::validate_status(e, v)?;
    if v["draining"] == true {
        return Ok(None);
    }
    let mut o = Observation {
        low_disk: v["low_disk"] == true,
        ..Default::default()
    };
    let mut q = BTreeMap::new();
    for row in v["queues"].as_array().unwrap() {
        q.insert(
            row["stage"].as_str().ok_or("queue stage")?,
            row["runnable"].as_u64().ok_or("queue count")? as usize,
        );
    }
    let mut overrides = BTreeMap::new();
    for row in v["scale"].as_array().unwrap() {
        let n = row["node_id"].as_str().ok_or("override node")?;
        let r = row["stage"].as_str().ok_or("override role")?;
        let d = row["desired"].as_i64().ok_or("desired count")?;
        if !special(e) || d >= 0 {
            overrides.insert((n, r), d);
        }
    }
    for (r, c) in &p.targets {
        o.runnable.insert(
            r.clone(),
            native_policy::stages(r, special(e))
                .ok_or("role")?
                .iter()
                .map(|s| q.get(s).copied().unwrap_or(0))
                .try_fold(0usize, |total, n| total.checked_add(n))
                .ok_or("queue count overflow")?,
        );
        o.idle_online.insert(
            r.clone(),
            (0..*c).all(|s| {
                v["workers"].as_array().unwrap().iter().any(|w| {
                    w["node_id"].as_str() == Some(&e["PGRUST_NODE_ID"])
                        && w["worker_id"].as_str() == Some(id(e, r, s).as_str())
                        && w["online"] == true
                        && w["leased"].as_u64() == Some(0)
                })
            }),
        );
        if let Some(d) = overrides
            .get(&(e["PGRUST_NODE_ID"].as_str(), r.as_str()))
            .or_else(|| overrides.get(&("*", r.as_str())))
        {
            if *d >= 0 {
                o.overrides.insert(r.clone(), *d as usize);
            }
        }
    }
    Ok(Some(o))
}
fn command(e: &Env, dir: &Path, r: &str, s: usize) -> Result<Command, String> {
    let mut c = Command::new(dir.join(if r == "download" {
        "download_worker"
    } else {
        "pgrust_worker"
    }));
    c.env_clear().envs(e).args([
        "--worker-id",
        &id(e, r, s),
        "--node-id",
        &e["PGRUST_NODE_ID"],
    ]);
    if r != "download" {
        c.args([
            "--stages",
            &native_policy::stages(r, special(e))
                .ok_or("role")?
                .join(","),
        ]);
    }
    if r == "clean_chunk" {
        let devices = native_policy::devices(e)?;
        let d = devices.get(s).ok_or("device")?;
        c.env("PGRUST_LAMA_DEVICE", d);
        if !special(e)
            && get(e, "PGRUST_SEP_PRESET", "") == "tiger-onnx"
            && get(e, "PGRUST_SEP_DEVICE", "") != "cpu"
        {
            c.env("PGRUST_SEP_DEVICE", d);
        }
    }
    Ok(c)
}
async fn status(client: &reqwest::Client, e: &Env) -> Result<Value, ()> {
    let mut response = client
        .get(format!(
            "{}/api/v2/worker-pool/status",
            e["PGRUST_CONTROL_PLANE_URL"].trim_end_matches('/')
        ))
        .query(&[
            ("node_id", e["PGRUST_NODE_ID"].as_str()),
            ("stt_profile", get(e, "PGRUST_STT_PROFILE", "funasr_local")),
        ])
        .bearer_auth(&e["PGRUST_WORKER_TOKEN"])
        .send()
        .await
        .map_err(|_| ())?
        .error_for_status()
        .map_err(|_| ())?;
    if !response.status().is_success() {
        return Err(());
    }
    let mut bytes = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(|_| ())? {
        if bytes.len() + chunk.len() > 4 * 1024 * 1024 {
            return Err(());
        }
        bytes.extend_from_slice(&chunk);
    }
    serde_json::from_slice(&bytes).map_err(|_| ())
}
async fn signal() {
    #[cfg(unix)]
    {
        let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
            .expect("signal registration");
        tokio::select! {_=tokio::signal::ctrl_c()=>{},_=term.recv()=>{}}
    }
    #[cfg(not(unix))]
    {
        let _ = tokio::signal::ctrl_c().await;
    }
}
#[tokio::main]
async fn main() {
    if run().await.is_err() {
        eprintln!("worker supervisor failed: configuration or local runtime fault");
        std::process::exit(1);
    }
}
async fn run() -> Result<(), String> {
    let mut check = false;
    let mut dir = None;
    let mut args = std::env::args().skip(1);
    while let Some(a) = args.next() {
        match a.as_str() {
            "--check" => check = true,
            "--bin-dir" => dir = Some(PathBuf::from(args.next().ok_or("bin directory")?)),
            "--help" | "-h" => {
                println!("worker_supervisor [--check] [--bin-dir PATH]");
                return Ok(());
            }
            _ => return Err("unknown option".into()),
        }
    }
    let mut e: Env = std::env::vars().collect();
    let pools = preflight::validate(&mut e, true)?;
    let mut p = Planner::new(
        pools
            .iter()
            .map(|(r, b)| {
                (
                    r.clone(),
                    Bounds {
                        minimum: b[0],
                        initial: b[1],
                        maximum: b[2],
                    },
                )
            })
            .collect(),
    )
    .map_err(str::to_owned)?;
    if check {
        let stages: BTreeMap<_, _> = pools
            .keys()
            .map(|r| (r, native_policy::stages(r, special(&e)).unwrap()))
            .collect();
        println!(
            "{}",
            serde_json::json!({"node_id":e["PGRUST_NODE_ID"],"pools":pools,"pool_profile":e.get("PGRUST_POOL_PROFILE"),"stages":stages,"initial_workers":p.targets.values().sum::<usize>(),"autoscale":get(&e,"PGRUST_AUTOSCALE","0")=="1"})
        );
        return Ok(());
    }
    native_policy::boot_id(&mut e)?;
    let dir = dir
        .or_else(|| e.get("PGRUST_BIN_DIR").map(PathBuf::from))
        .unwrap_or(
            std::env::current_exe()
                .map_err(|_| "exe")?
                .parent()
                .ok_or("exe directory")?
                .into(),
        );
    let client = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(7))
        .build()
        .map_err(|_| "client")?;
    let grace = Duration::from_secs(
        get(&e, "PGRUST_SUPERVISOR_SHUTDOWN_SECONDS", "30")
            .parse::<u64>()
            .map_err(|_| "grace")?
            .min(3600),
    );
    let mut fleet = Fleet::with_drain_grace(grace);
    let start = Instant::now();
    let stop = signal();
    tokio::pin!(stop);
    let mut reaper = tokio::time::interval(Duration::from_millis(100));
    let result = 'running: loop {
        let poll_started = Instant::now();
        if let Err(err) = preflight::validate(&mut e, false) {
            break Err(err);
        }
        let request = status(&client, &e);
        tokio::pin!(request);
        let response = loop {
            tokio::select! {
                biased;
                _=&mut stop=>break 'running Ok(()),
                v=&mut request=>break v,
                _=reaper.tick()=>fleet.reap(),
            }
        };
        fleet.reap();
        match response
            .ok()
            .and_then(|v| observation(&e, &p, &v).ok().map(|o| (v, o)))
        {
            Some((v, Some(o))) => {
                // Resource probes can take three seconds each. Keep lifecycle deadlines
                // and signal handling active while policy waits for nvidia-smi.
                let cancelled = Arc::new(AtomicBool::new(false));
                let probe_cancelled = cancelled.clone();
                let probe_env = e.clone();
                let now = start.elapsed().as_secs();
                let mut planning = tokio::task::spawn_blocking(move || {
                    let targets = p.plan(
                        &o,
                        now,
                        get(&probe_env, "PGRUST_AUTOSCALE", "0") == "1",
                        |r, s| admit(&probe_env, &v, r, s, &probe_cancelled),
                    );
                    (p, targets)
                });
                let (next_planner, targets) = loop {
                    tokio::select! {
                        biased;
                        _=&mut stop=>{
                            cancelled.store(true, Ordering::Relaxed);
                            // The probe kills and reaps its subprocess when cancelled.
                            let _ = planning.await;
                            break 'running Ok(());
                        },
                        result=&mut planning=>match result {
                            Ok(result)=>break result,
                            Err(_)=>break 'running Err("resource probe failed".into()),
                        },
                        _=reaper.tick()=>fleet.reap(),
                    }
                };
                p = next_planner;
                let desired = targets
                    .iter()
                    .flat_map(|(r, c)| (0..*c).map(|s| id(&e, r, s)))
                    .collect();
                fleet.retain(&desired);
                for (r, c) in targets {
                    for s in 0..c {
                        let mut cmd = command(&e, &dir, &r, s)?;
                        if fleet.spawn(&id(&e, &r, s), &mut cmd).is_err() {
                            eprintln!("worker spawn failed; backoff active");
                        }
                    }
                }
            }
            _ => {
                p.suspend();
                eprintln!("pool unavailable or maintenance; scaling suspended");
            }
        }
        let sleep =
            tokio::time::sleep(Duration::from_secs(15).saturating_sub(poll_started.elapsed()));
        tokio::pin!(sleep);
        loop {
            tokio::select! {
                biased;
                _=&mut stop=>break 'running Ok(()),
                _=&mut sleep=>break,
                _=reaper.tick()=>fleet.reap(),
            }
        }
    };
    fleet.shutdown(grace).map_err(|error| error.to_string())?;
    result
}
fn admit(e: &Env, v: &Value, r: &str, s: usize, cancelled: &AtomicBool) -> bool {
    if cancelled.load(Ordering::Relaxed) {
        return false;
    }
    #[cfg(target_os = "linux")]
    {
        linux_admit(e, v, r, s, cancelled).unwrap_or(false)
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = (e, v, r, s);
        false
    }
}
#[cfg(target_os = "linux")]
fn linux_admit(e: &Env, v: &Value, r: &str, s: usize, cancelled: &AtomicBool) -> Option<bool> {
    let host = v["nodes"]
        .as_array()?
        .iter()
        .find(|h| h["node_id"].as_str() == Some(&e["PGRUST_NODE_ID"]))?;
    let root = std::ffi::CString::new(e.get("PGRUST_ARTIFACT_ROOT")?.as_bytes()).ok()?;
    let mut fs = std::mem::MaybeUninit::<libc::statvfs>::uninit();
    let mut affinity = std::mem::MaybeUninit::<libc::cpu_set_t>::zeroed();
    let mut load = 0.0;
    unsafe {
        if libc::statvfs(root.as_ptr(), fs.as_mut_ptr()) != 0
            || libc::sched_getaffinity(
                0,
                std::mem::size_of::<libc::cpu_set_t>(),
                affinity.as_mut_ptr(),
            ) != 0
            || libc::getloadavg(&mut load, 1) != 1
        {
            return None;
        }
    }
    let fs = unsafe { fs.assume_init() };
    let cores = unsafe { libc::CPU_COUNT(&affinity.assume_init()) } as usize;
    let mem = std::fs::read_to_string("/proc/meminfo").ok()?;
    let available = mem
        .lines()
        .find(|l| l.starts_with("MemAvailable:"))?
        .split_whitespace()
        .nth(1)?
        .parse()
        .ok()?;
    let stages = native_policy::stages(r, special(e))?;
    if stages.contains(&"separate_audio") && preflight::separator(e).is_err() {
        return None;
    }
    let gpu = requires_gpu(r, &stages, e);
    let mut rows = Vec::new();
    if gpu {
        let mut c = Command::new("nvidia-smi");
        c.args([
            "--query-gpu=memory.free,utilization.gpu",
            "--format=csv,noheader,nounits",
        ]);
        if r == "clean_chunk" {
            c.args(["-i", native_policy::devices(e).ok()?.get(s)?]);
        }
        c.stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::null());
        let mut child = c.spawn().ok()?;
        let deadline = Instant::now() + Duration::from_secs(3);
        loop {
            if cancelled.load(Ordering::Relaxed) || Instant::now() >= deadline {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
            match child.try_wait() {
                Ok(Some(_)) => break,
                Ok(None) => {}
                Err(_) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        let out = child.wait_with_output().ok()?;
        if !out.status.success() {
            return None;
        }
        for line in std::str::from_utf8(&out.stdout).ok()?.lines() {
            let (a, b) = line.split_once(',')?;
            rows.push((a.trim().parse().ok()?, b.trim().parse().ok()?));
        }
    }
    Some(native_policy::admits(
        &native_policy::Resources {
            online: host["online"].as_bool()?,
            free_disk_mb: host["free_disk_mb"].as_u64()?,
            min_disk_mb: host["min_disk_headroom_mb"].as_u64()?,
            local_free_bytes: fs.f_bavail.saturating_mul(fs.f_frsize),
            affinity_cores: cores,
            cpu_millis: host["total_cpu_millis"].as_u64()?,
            load,
            available_kib: available,
            gpu: rows,
        },
        get(e, "PGRUST_SCALE_FREE_MB", "2048").parse().ok()?,
        if gpu {
            Some(get(e, "PGRUST_SCALE_VRAM_MB", "2048").parse().ok()?)
        } else {
            None
        },
    ))
}

fn requires_gpu(r: &str, stages: &[&str], e: &Env) -> bool {
    r == "gpu"
        || (stages.contains(&"stt") && get(e, "PGRUST_STT_PROVIDER", "") == "cuda")
        || (stages.contains(&"overlay_chunk")
            && get(e, "PGRUST_VIDEO_ENCODER", "").contains("nvenc"))
        || (r == "clean_chunk"
            && (get(e, "PGRUST_LAMA_GPU", "") == "1"
                || (get(e, "PGRUST_SEP_PRESET", "") == "tiger-onnx"
                    && get(e, "PGRUST_SEP_DEVICE", "") != "cpu")))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn grouped_render_resource_classification() {
        let render = vec!["watermark", "overlay_chunk", "final_concat"];
        let mut e = Env::new();
        e.insert("PGRUST_VIDEO_ENCODER".into(), "libx264".into());
        assert!(!requires_gpu("render_group", &render, &e));
        e.insert("PGRUST_VIDEO_ENCODER".into(), "h264_nvenc".into());
        assert!(requires_gpu("render_group", &render, &e));
        assert!(!requires_gpu("stt", &["stt"], &e));
        e.insert("PGRUST_STT_PROVIDER".into(), "cuda".into());
        assert!(requires_gpu("stt", &["stt"], &e));
        assert!(!requires_gpu("cpu", &["tts", "translate"], &e));
    }
    fn env() -> Env {
        Env::from([("PGRUST_NODE_ID".into(), "node-tts".into())])
    }
    fn planner() -> Planner {
        Planner::new(BTreeMap::from([(
            "tts".into(),
            Bounds {
                minimum: 0,
                initial: 1,
                maximum: 3,
            },
        )]))
        .unwrap()
    }
    fn fixture() -> Value {
        serde_json::json!({"draining":false,"low_disk":false,"queues":[{"stage":"tts","runnable":2}],"workers":[{"node_id":"node-tts","worker_id":"node-tts-tts-0","online":true,"leased":0}],"nodes":[],"scale":[{"node_id":"*","stage":"tts","desired":3},{"node_id":"node-tts","stage":"tts","desired":2}]})
    }
    #[test]
    fn status_mapping() {
        let e = env();
        let p = planner();
        let o = observation(&e, &p, &fixture()).unwrap().unwrap();
        assert_eq!(o.runnable["tts"], 2);
        assert!(o.idle_online["tts"]);
        assert_eq!(o.overrides["tts"], 2);
    }
    #[test]
    fn freeze_and_malformed() {
        let mut v = fixture();
        v["draining"] = true.into();
        assert!(observation(&env(), &planner(), &v).unwrap().is_none());
        v["queues"] = 0.into();
        assert!(observation(&env(), &planner(), &v).is_err());
    }
    #[test]
    fn exact_identity_and_negative_override() {
        let mut v = fixture();
        v["workers"][0]["worker_id"] = "node-tts-0".into();
        v["scale"][1]["desired"] = (-1).into();
        let o = observation(&env(), &planner(), &v).unwrap().unwrap();
        assert!(!o.idle_online["tts"]);
        assert!(o.overrides.is_empty());
    }
    #[test]
    fn arguments_devices() {
        let mut e = env();
        e.insert("PGRUST_LAMA_DEVICES".into(), "2,3".into());
        e.insert("PGRUST_SEP_PRESET".into(), "tiger-onnx".into());
        let c = command(&e, Path::new("bin"), "clean_chunk", 1).unwrap();
        let a: Vec<_> = c.get_args().map(|a| a.to_str().unwrap()).collect();
        assert_eq!(
            a,
            vec![
                "--worker-id",
                "node-tts-clean_chunk-1",
                "--node-id",
                "node-tts",
                "--stages",
                "clean_chunk,separate_audio"
            ]
        );
        assert!(c
            .get_envs()
            .any(|(k, v)| k == "PGRUST_SEP_DEVICE" && v == Some(std::ffi::OsStr::new("3"))));
        assert_eq!(
            command(&e, Path::new("bin"), "download", 0)
                .unwrap()
                .get_args()
                .count(),
            4
        );
    }
    #[test]
    fn fake_child() {
        if std::env::var_os("SUPERVISOR_TEST_CHILD_103").is_some() {
            std::thread::sleep(Duration::from_secs(30));
        }
    }
    #[test]
    fn bounded_child_shutdown() {
        let mut c = Command::new(std::env::current_exe().unwrap());
        c.args(["--exact", "tests::fake_child"])
            .env("SUPERVISOR_TEST_CHILD_103", "1")
            .stdout(std::process::Stdio::null());
        let mut f = Fleet::default();
        assert!(f.spawn("fake", &mut c).unwrap());
        assert!(!f.spawn("fake", &mut c).unwrap());
        let now = Instant::now();
        f.shutdown(Duration::from_millis(40)).unwrap();
        assert!(now.elapsed() < Duration::from_secs(3));
    }
    #[tokio::test]
    async fn mock_status_http() {
        use axum::{
            extract::{Query, State},
            http::{HeaderMap, StatusCode},
            routing::get,
            Json, Router,
        };
        async fn handler(
            State(v): State<Value>,
            Query(q): Query<BTreeMap<String, String>>,
            h: HeaderMap,
        ) -> Result<Json<Value>, StatusCode> {
            if q.get("node_id").map(String::as_str) != Some("node-tts")
                || q.get("stt_profile").map(String::as_str) != Some("funasr_local")
                || h.get("authorization").and_then(|h| h.to_str().ok())
                    != Some("Bearer test-fixture")
            {
                return Err(StatusCode::UNAUTHORIZED);
            }
            Ok(Json(v))
        }
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let app = Router::new()
            .route("/api/v2/worker-pool/status", get(handler))
            .with_state(fixture());
        let task = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let mut e = env();
        e.insert("PGRUST_CONTROL_PLANE_URL".into(), format!("http://{addr}"));
        e.insert("PGRUST_WORKER_TOKEN".into(), "test-fixture".into());
        let v = status(&reqwest::Client::builder().no_proxy().build().unwrap(), &e)
            .await
            .unwrap();
        assert_eq!(
            observation(&e, &planner(), &v).unwrap().unwrap().overrides["tts"],
            2
        );
        task.abort();
    }
    #[test]
    fn autoscale_windows() {
        let mut p = planner();
        let mut o = Observation::default();
        o.runnable.insert("tts".into(), 1);
        assert_eq!(p.plan(&o, 0, true, |_, _| true)["tts"], 1);
        assert_eq!(p.plan(&o, 60, true, |_, _| true)["tts"], 2);
        p.suspend();
        assert_eq!(p.plan(&o, 120, true, |_, _| false)["tts"], 2);
    }
}

#[cfg(test)]
mod restart_tests {
    use super::*;
    #[test]
    fn cancelled_admission_never_launches_a_probe() {
        assert!(!admit(
            &Env::new(),
            &Value::Null,
            "tts",
            0,
            &AtomicBool::new(true)
        ));
    }
    #[test]
    fn exited_child_restarts_after_backoff() {
        let child = || {
            let mut c = Command::new(std::env::current_exe().unwrap());
            c.args(["--exact", "tests::fake_child"])
                .stdout(std::process::Stdio::null());
            c
        };
        let mut f = Fleet::default();
        assert!(f.spawn("restart", &mut child()).unwrap());
        std::thread::sleep(Duration::from_millis(250));
        f.reap();
        assert!(!f.spawn("restart", &mut child()).unwrap());
        std::thread::sleep(Duration::from_millis(1100));
        assert!(f.spawn("restart", &mut child()).unwrap());
        f.shutdown(Duration::from_millis(50)).unwrap();
    }
    #[tokio::test]
    async fn http_failure_freezes() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let task =
            tokio::spawn(async move { axum::serve(listener, axum::Router::new()).await.unwrap() });
        let e = Env::from([
            ("PGRUST_CONTROL_PLANE_URL".into(), format!("http://{addr}")),
            ("PGRUST_WORKER_TOKEN".into(), "fixture".into()),
            ("PGRUST_NODE_ID".into(), "fixture".into()),
        ]);
        assert!(
            status(&reqwest::Client::builder().no_proxy().build().unwrap(), &e)
                .await
                .is_err()
        );
        task.abort();
    }
    #[tokio::test]
    async fn rejected_http_responses_freeze_even_with_json() {
        use axum::{http::StatusCode, routing::get, Router};
        for (code, body) in [
            (StatusCode::FOUND, "{}".to_owned()),
            (StatusCode::UNAUTHORIZED, "{}".to_owned()),
            (StatusCode::SERVICE_UNAVAILABLE, "{}".to_owned()),
            (StatusCode::OK, "not-json".to_owned()),
            (StatusCode::OK, " ".repeat(4 * 1024 * 1024 + 1)),
        ] {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let addr = listener.local_addr().unwrap();
            let app = Router::new().route(
                "/api/v2/worker-pool/status",
                get(move || {
                    let body = body.clone();
                    async move { (code, body) }
                }),
            );
            let task = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
            let e = Env::from([
                ("PGRUST_CONTROL_PLANE_URL".into(), format!("http://{addr}")),
                ("PGRUST_WORKER_TOKEN".into(), "fixture".into()),
                ("PGRUST_NODE_ID".into(), "fixture".into()),
            ]);
            let client = reqwest::Client::builder()
                .no_proxy()
                .redirect(reqwest::redirect::Policy::none())
                .build()
                .unwrap();
            assert!(status(&client, &e).await.is_err(), "{code}");
            task.abort();
        }
    }
}
