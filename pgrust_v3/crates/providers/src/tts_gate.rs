//! All participating workers must use the same stable, private local directory
//! and count. Provision trusted ancestors and private inherited ACLs on Windows.
//! Never clean up slot files while workers run: locks belong to open files.
use super::{transient, ProviderErrorClass, TtsError};
use std::{
    env,
    fs::{self, File, OpenOptions},
    io,
    path::{Path, PathBuf},
    sync::atomic::{AtomicUsize, Ordering},
    time::Duration,
};

pub(super) const MAX_ENV: &str = "PGRUST_TTS_SHARED_MAX_IN_FLIGHT";
const DIR_ENV: &str = "PGRUST_TTS_SHARED_LOCK_DIR";
pub(super) const WAIT: Duration = Duration::from_secs(120);
static NEXT: AtomicUsize = AtomicUsize::new(0);

fn config(message: String) -> TtsError {
    (ProviderErrorClass::Configuration, message)
}

fn settings(
    max: Option<std::ffi::OsString>,
    dir: Option<std::ffi::OsString>,
) -> Result<Option<(usize, PathBuf)>, TtsError> {
    let Some(raw) = max else { return Ok(None) };
    let count = raw
        .to_str()
        .and_then(|v| v.trim().parse::<usize>().ok())
        .filter(|n| (1..=6).contains(n))
        .ok_or_else(|| config(format!("Set {MAX_ENV} to 1..=6 or unset it")))?;
    let path = PathBuf::from(dir.unwrap_or_default());
    let mut valid = path.is_absolute()
        && path.file_name().is_some()
        && !path
            .components()
            .any(|c| c == std::path::Component::ParentDir);
    #[cfg(windows)]
    {
        valid &= matches!(path.components().next(), Some(std::path::Component::Prefix(p)) if matches!(p.kind(), std::path::Prefix::Disk(_)));
    }
    #[cfg(unix)]
    {
        valid &= !path.as_os_str().as_encoded_bytes().starts_with(b"//");
    }
    if !valid {
        return Err(config(format!(
            "Set {DIR_ENV} to an absolute private local directory"
        )));
    }
    Ok(Some((count, path)))
}

fn check(meta: &fs::Metadata, directory: bool) -> io::Result<()> {
    let mut safe = if directory {
        meta.is_dir()
    } else {
        meta.is_file()
    };
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        safe &= meta.mode() & 0o077 == 0 && (directory || meta.nlink() == 1);
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        safe &= meta.file_attributes() & 0x400 == 0;
    }
    if !safe {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    Ok(())
}

fn attempt(dir: &Path, count: usize, start: usize) -> io::Result<Option<File>> {
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.recursive(true).create(dir)?;
    check(&fs::symlink_metadata(dir)?, true)?;
    for i in 0..count {
        let path = dir.join(format!("tts-slot-{}.lock", (start + i) % count));
        match fs::symlink_metadata(&path) {
            Ok(meta) => check(&meta, false)?,
            Err(e) if e.kind() == io::ErrorKind::NotFound => (),
            Err(e) => return Err(e),
        }
        let mut options = OpenOptions::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let file = options
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(path)?;
        check(&file.metadata()?, false)?;
        match file.try_lock() {
            Ok(()) => return Ok(Some(file)),
            Err(fs::TryLockError::WouldBlock) => (),
            Err(fs::TryLockError::Error(e)) => return Err(e),
        }
    }
    Ok(None)
}

pub(super) async fn acquire() -> Result<Option<File>, TtsError> {
    let Some((count, dir)) = settings(env::var_os(MAX_ENV), env::var_os(DIR_ENV))? else {
        return Ok(None);
    };
    wait_for_slot(dir, count, WAIT).await
}

async fn wait_for_slot(
    dir: PathBuf,
    count: usize,
    wait: Duration,
) -> Result<Option<File>, TtsError> {
    use tokio::time::{sleep_until, timeout_at, Instant};
    let mut start = NEXT
        .fetch_add(1, Ordering::Relaxed)
        .wrapping_add(std::process::id() as usize)
        % count;
    let deadline = Instant::now() + wait;
    loop {
        let root = dir.clone();
        let probe = tokio::task::spawn_blocking(move || attempt(&root, count, start));
        let slot = timeout_at(deadline, probe)
            .await
            .map_err(|_| transient("Shared TTS lock check timed out".into()))?
            .map_err(|_| transient("Shared TTS lock task failed".into()))?
            .map_err(|e| {
                config(format!(
                    "Check {DIR_ENV} privacy, write access and local file locking ({})",
                    e.kind()
                ))
            })?;
        if slot.is_some() {
            return Ok(slot);
        }
        start = (start + 1) % count;
        // Only a completed scan with every slot locked confirms contention.
        sleep_until(deadline.min(Instant::now() + Duration::from_millis(50))).await;
        if Instant::now() >= deadline {
            return Err((
                ProviderErrorClass::TtsCapacityBusy,
                format!("Shared TTS slot timed out after {}s", wait.as_secs()),
            ));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{router::TierConfig, tts::RemoteTtsClient, RoleTier};
    use tokio::{
        io::{AsyncReadExt, AsyncWriteExt},
        net::{TcpListener, TcpStream},
        process::Command,
        time::timeout,
    };
    #[test]
    fn settings_fail_closed() {
        assert!(settings(None, None).unwrap().is_none());
        for v in ["", "0", "7", "oops"] {
            assert!(settings(Some(v.into()), Some(env::temp_dir().into())).is_err());
        }
        for d in [
            None,
            Some("relative".into()),
            Some("//host/share/path".into()),
        ] {
            assert!(settings(Some("1".into()), d).is_err());
        }
    }
    #[tokio::test]
    async fn sustained_contention_then_recovery() {
        let dir = env::temp_dir().join(format!(
            "tts-held-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let held = attempt(&dir, 1, 0).unwrap().unwrap();
        timeout(Duration::from_secs(5), async {
            for _ in 0..6 {
                let err = wait_for_slot(dir.clone(), 1, Duration::from_millis(150))
                    .await
                    .unwrap_err();
                assert_eq!(err.0, ProviderErrorClass::TtsCapacityBusy);
            }
            drop(held);
            assert!(wait_for_slot(dir.clone(), 1, Duration::from_secs(1))
                .await
                .unwrap()
                .is_some());
        })
        .await
        .unwrap();
        let file = dir.join("tts-slot-0.lock");
        let err = wait_for_slot(file.clone(), 1, Duration::from_secs(1))
            .await
            .unwrap_err();
        assert_eq!(err.0, ProviderErrorClass::Configuration);
        fs::remove_file(file).unwrap();
        fs::remove_dir(dir).unwrap();
    }

    async fn request(port: u16) {
        let tier = TierConfig {
            tier_id: "mock".into(),
            role_tier: RoleTier::Speech,
            base_url: format!("http://127.0.0.1:{port}"),
            model_id: "mock".into(),
            secret_env: String::new(),
            inline_secret: None,
            timeout_ms: 10000,
            priority: 1,
            enabled: true,
            allow_loopback: true,
        };
        let client = RemoteTtsClient {
            http: reqwest::Client::builder().no_proxy().build().unwrap(),
        };
        assert_eq!(
            client.synthesize_one(&tier, "voice", "text").await.unwrap(),
            b"ok"
        );
    }
    // Withhold the body to detect a permit dropped at headers.
    async fn headers(listener: &TcpListener) -> TcpStream {
        let (mut socket, _) = listener.accept().await.unwrap();
        let mut data = Vec::new();
        while !data.ends_with(b"\r\n\r\n") {
            data.push(socket.read_u8().await.unwrap());
        }
        let len: usize = String::from_utf8(data)
            .unwrap()
            .to_lowercase()
            .lines()
            .find_map(|s| s.strip_prefix("content-length: "))
            .unwrap()
            .parse()
            .unwrap();
        socket.read_exact(&mut vec![0; len]).await.unwrap();
        socket
            .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n")
            .await
            .unwrap();
        socket
    }
    #[tokio::test]
    #[ignore = "spawned by shared_http_peak_and_abort"]
    async fn shared_http_child() {
        let port = env::var("TEST_SHARED_TTS_PORT").unwrap().parse().unwrap();
        if port != 0 {
            return request(port).await;
        }
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let task = tokio::spawn(request(listener.local_addr().unwrap().port()));
        let _socket = headers(&listener).await;
        assert!(timeout(Duration::from_millis(150), acquire())
            .await
            .is_err());
        task.abort();
        assert!(task.await.unwrap_err().is_cancelled());
        assert!(timeout(Duration::from_secs(2), acquire())
            .await
            .unwrap()
            .unwrap()
            .is_some());

        let disk = crate::tts::disk::Disk::configured().unwrap();
        let owner = disk.claim("duplicate", 1000).await.unwrap();
        let release = async move {
            tokio::time::sleep(Duration::from_millis(5200)).await;
            drop(owner);
        };
        let (_, duplicate) = tokio::join!(release, disk.claim("duplicate", 1000));
        drop(duplicate.unwrap());
    }
    #[tokio::test]
    async fn shared_http_peak_and_abort() {
        let dir = env::temp_dir().join(format!(
            "tts-gate-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let child = |port: u16, max: &str| {
            Command::new(env::current_exe().unwrap())
                .args([
                    "--ignored",
                    "--exact",
                    "tts::gate::tests::shared_http_child",
                ])
                .env(MAX_ENV, max)
                .env(DIR_ENV, &dir)
                .env("PGRUST_TTS_CACHE_DIR", dir.join("cache"))
                .env("TEST_SHARED_TTS_PORT", port.to_string())
                .kill_on_drop(true)
                .spawn()
                .unwrap()
        };
        timeout(Duration::from_secs(20), async {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let children: Vec<_> = (0..4)
                .map(|_| child(listener.local_addr().unwrap().port(), "2"))
                .collect();
            for _ in 0..2 {
                let mut a = headers(&listener).await;
                let mut b = headers(&listener).await;
                assert!(timeout(Duration::from_millis(300), listener.accept())
                    .await
                    .is_err());
                a.write_all(b"ok").await.unwrap();
                b.write_all(b"ok").await.unwrap();
            }
            for mut c in children {
                assert!(c.wait().await.unwrap().success());
            }
            assert!(child(0, "1").wait().await.unwrap().success());
        })
        .await
        .unwrap();
        fs::remove_dir_all(dir).unwrap();
    }
}
