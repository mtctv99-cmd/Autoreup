use std::process::{Command, ExitStatus, Stdio};
use std::thread;
use std::time::{Duration, Instant};

fn exits_with_config(bind: &str, mode: Option<&str>, dsn: Option<&str>) -> (ExitStatus, String) {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_control_plane"));
    cmd.env_remove("PGRUST_DATABASE_URL")
        .env_remove("PGRUST_STORE")
        .env("PGRUST_BIND", bind)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if let Some(mode) = mode {
        cmd.env("PGRUST_STORE", mode);
    }
    if let Some(dsn) = dsn {
        cmd.env("PGRUST_DATABASE_URL", dsn);
    }
    let mut child = cmd.spawn().unwrap();
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        if child.try_wait().unwrap().is_some() {
            let output = child.wait_with_output().unwrap();
            assert!(!String::from_utf8_lossy(&output.stdout).contains("listening on"));
            return (output.status, String::from_utf8(output.stderr).unwrap());
        }
        if Instant::now() >= deadline {
            child.kill().unwrap();
            child.wait().unwrap();
            panic!("control plane stayed up with an invalid startup configuration");
        }
        thread::sleep(Duration::from_millis(20));
    }
}

#[test]
fn durable_startup_refuses_missing_database() {
    let (status, error) = exits_with_config("127.0.0.1:0", None, None);
    assert!(
        !status.success() && error.contains("PGRUST_DATABASE_URL"),
        "{error}"
    );
}

#[test]
fn memory_requires_loopback_and_rejects_database_url() {
    for (bind, dsn, expected) in [
        ("0.0.0.0:0", None, "loopback"),
        (
            "127.0.0.1:0",
            Some("must-not-be-used"),
            "PGRUST_DATABASE_URL",
        ),
    ] {
        let (status, error) = exits_with_config(bind, Some("memory"), dsn);
        assert!(!status.success() && error.contains(expected), "{error}");
    }
}
