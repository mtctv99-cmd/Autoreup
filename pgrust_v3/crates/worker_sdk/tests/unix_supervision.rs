#![cfg(target_os = "linux")]
use std::{fs, time::Duration};
use tokio::time::{sleep, timeout};
use uuid::Uuid;
use worker_sdk::{ClaimedTask, ControlPlaneClient, SdkError, TaskContext, WorkerConfig};

fn context() -> TaskContext {
    let cfg = WorkerConfig::new("test", &[]);
    let task = ClaimedTask {
        task_id: 1,
        job_id: String::new(),
        stage: String::new(),
        language: String::new(),
        chunk_index: None,
        segment_index: None,
        item_key: String::new(),
        task_revision: 1,
        lease_id: Uuid::nil(),
        fencing_token: 1,
        lease_ttl_secs: 60,
        lease_expires_at_ms: i64::MAX,
        priority_score: 0.0,
        payload: serde_json::Value::Null,
    };
    TaskContext::new(
        ControlPlaneClient::new("http://127.0.0.1:1", None).unwrap(),
        task,
        &cfg,
    )
}

fn exited(pid: u32) -> bool {
    match fs::read_to_string(format!("/proc/{pid}/stat")) {
        Ok(stat) => {
            let fields = stat
                .rsplit_once(") ")
                .unwrap()
                .1
                .split_whitespace()
                .collect::<Vec<_>>();
            // Linux closes files before publishing zombie state. PF_EXITING
            // means the task already entered do_exit and cannot run user code.
            matches!(fields[0], "Z" | "X") || fields[6].parse::<u64>().unwrap() & 4 != 0
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => true,
        Err(e) => panic!("proc status: {e}"),
    }
}

async fn inherited_stdout(deadline: bool) {
    let dir = std::env::temp_dir().join(Uuid::new_v4().to_string());
    fs::create_dir(&dir).unwrap();
    let mut ctx = context();
    if deadline {
        ctx.safety_margin_ms = 58_500;
    }
    let args = [
        "-c",
        "/bin/sleep 15 2>/dev/null & echo $$ $! > pids; exit 0",
    ];
    let permit = tokio::sync::Semaphore::new(1);
    let held = permit.acquire().await.unwrap();
    let mut command = Box::pin(ctx.run_command_guarded("/bin/sh", &args, &dir, 1024));
    let descendant = timeout(Duration::from_secs(4), async {
        loop {
            tokio::select! {
                _ = &mut command => panic!("returned while stdout inherited"),
                _ = sleep(Duration::from_millis(10)) => {}
            }
            if let Ok(ids) = fs::read_to_string(dir.join("pids")) {
                let ids = ids
                    .split_whitespace()
                    .map(|n| n.parse::<u32>().unwrap())
                    .collect::<Vec<_>>();
                if ids.len() == 2 && exited(ids[0]) && !exited(ids[1]) {
                    break ids[1];
                }
            }
        }
    })
    .await
    .unwrap();
    if deadline {
        assert!(matches!(
            timeout(Duration::from_secs(4), &mut command).await.unwrap(),
            Err(SdkError::DeadlineExceeded)
        ));
    }
    drop(command);
    drop(held);
    let _next = permit.try_acquire().unwrap();
    assert!(
        exited(descendant),
        "grandchild still running at permit reuse"
    );
    fs::remove_file(dir.join("pids")).unwrap();
    fs::remove_dir(dir).unwrap();
}

#[tokio::test]
async fn cancel_after_leader_exit() {
    inherited_stdout(false).await;
}
#[tokio::test]
async fn deadline_after_leader_exit() {
    inherited_stdout(true).await;
}

async fn assert_stopped(pid: u32) {
    timeout(Duration::from_secs(3), async {
        while !exited(pid) {
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("supervised process survived");
}

#[tokio::test]
async fn success_cleans_up_silent_descendant() {
    let dir = std::env::temp_dir().join(Uuid::new_v4().to_string());
    fs::create_dir(&dir).unwrap();
    let args = ["-c", "/bin/sleep 15 >/dev/null 2>&1 & echo $!; exit 0"];
    let (out, _) = timeout(
        Duration::from_secs(4),
        context().run_command_guarded("/bin/sh", &args, &dir, 1024),
    )
    .await
    .unwrap()
    .unwrap();
    fs::remove_dir(dir).unwrap();
    assert_stopped(std::str::from_utf8(&out).unwrap().trim().parse().unwrap()).await;
}

#[tokio::test]
async fn worker_sigkill_stops_direct_child() {
    const MARKER: &str = "WORKER_SDK_TEST_PARENT_DEATH_DIR";
    if let Some(dir) = std::env::var_os(MARKER) {
        let args = ["-c", "echo $$ > pid; exec /bin/sleep 15"];
        context()
            .run_command_guarded("/bin/sh", &args, std::path::Path::new(&dir), 1024)
            .await
            .unwrap();
        panic!("expected test worker to be killed");
    }

    let dir = std::env::temp_dir().join(Uuid::new_v4().to_string());
    fs::create_dir(&dir).unwrap();
    let mut worker = tokio::process::Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "worker_sigkill_stops_direct_child"])
        .env(MARKER, &dir)
        .kill_on_drop(true)
        .spawn()
        .unwrap();
    let pid = timeout(Duration::from_secs(5), async {
        loop {
            if let Ok(s) = fs::read_to_string(dir.join("pid")) {
                if let Ok(pid) = s.trim().parse::<u32>() {
                    if fs::read_to_string(format!("/proc/{pid}/comm"))
                        .as_deref()
                        .ok()
                        == Some("sleep\n")
                    {
                        break pid;
                    }
                }
            }
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    worker.kill().await.unwrap();
    fs::remove_file(dir.join("pid")).unwrap();
    fs::remove_dir(dir).unwrap();
    assert_stopped(pid).await;
}
