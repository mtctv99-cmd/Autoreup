//! Only for a trusted installation. Provision an absolute local directory private
//! to the worker account (on Windows the child inherits its ACL). Use distinct
//! roots for separate tenants. Never point this at a shared/network filesystem.
use super::{verify_wav_bytes, Digest, Sha256, MAX_WAV};
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    path::{Path, PathBuf},
};

// Sixteen independent locks bound total payload + digest bytes to 1 GiB.
// Bound file count too, so tiny clips cannot make eviction arbitrarily costly.
const SHARD_BYTES: u64 = 64 * 1024 * 1024;
const SHARD_FILES: usize = 512;

use super::{transient, TtsError};
use std::time::Duration;
type Shard = (File, PathBuf, PathBuf);
const LOCK_WAIT: Duration = Duration::from_secs(5);
#[derive(Clone)]
pub(super) struct Disk(PathBuf);
impl Disk {
    pub(super) fn configured() -> Option<Self> {
        let root = PathBuf::from(std::env::var_os("PGRUST_TTS_CACHE_DIR")?);
        Some(Self(root.join("tts-v1")))
    }

    fn locked(&self, key: &str) -> io::Result<Shard> {
        if !self.0.is_absolute() {
            return Err(io::ErrorKind::InvalidInput.into());
        }
        let name = hex::encode(Sha256::digest(key.as_bytes()));
        let dir = self.0.join(&name[..1]);
        for path in [&self.0, &dir] {
            let mut builder = fs::DirBuilder::new();
            #[cfg(unix)]
            {
                use std::os::unix::fs::DirBuilderExt;
                builder.mode(0o700);
            }
            builder.recursive(true).create(path)?;
            let meta = fs::symlink_metadata(path)?;
            if !meta.is_dir() || meta.is_symlink() {
                return Err(io::ErrorKind::PermissionDenied.into());
            }
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                if meta.permissions().mode() & 0o077 != 0 {
                    return Err(io::ErrorKind::PermissionDenied.into());
                }
            }
            #[cfg(windows)]
            {
                use std::os::windows::fs::MetadataExt;
                if meta.file_attributes() & 0x400 != 0 {
                    return Err(io::ErrorKind::PermissionDenied.into());
                }
            }
        }
        let lock = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(dir.join("lock"))?;
        lock.try_lock().map_err(io::Error::from)?;
        let path = dir.join(name);
        Ok((lock, dir, path))
    }

    // Bound lock files to 4096 stripes. Never wait under a shard lock or
    // occupy a blocking thread while waiting for another producer.
    fn try_claim(&self, key: &str) -> io::Result<File> {
        drop(self.locked(key)?);
        let hash = hex::encode(Sha256::digest(key.as_bytes()));
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(self.0.join(format!("flight-{}", &hash[..3])))?;
        file.try_lock().map_err(io::Error::from)?;
        Ok(file)
    }
    async fn acquire<T: Send + 'static>(
        &self,
        key: &str,
        wait: Duration,
        attempt: fn(&Self, &str) -> io::Result<T>,
    ) -> Result<T, TtsError> {
        use io::ErrorKind;
        tokio::time::timeout(wait, async {
            loop {
                let disk = self.clone();
                let key = key.to_owned();
                match tokio::task::spawn_blocking(move || attempt(&disk, &key)).await {
                    Ok(Ok(lock)) => return Ok(lock),
                    Ok(Err(e)) if e.kind() == ErrorKind::WouldBlock => {
                        tokio::time::sleep(Duration::from_millis(50)).await
                    }
                    Ok(Err(e)) if matches!(e.kind(),
                        ErrorKind::InvalidInput | ErrorKind::InvalidFilename
                        | ErrorKind::AlreadyExists | ErrorKind::NotADirectory
                        | ErrorKind::IsADirectory | ErrorKind::PermissionDenied
                        | ErrorKind::ReadOnlyFilesystem
                    ) => {
                        return Err((
                            super::ProviderErrorClass::Configuration,
                            "Check TTS cache directory and permissions".into(),
                        ));
                    }
                    _ => return Err(transient("TTS cache lock unavailable".into())),
                }
            }
        })
        .await
        .map_err(|_| transient("TTS cache lock timed out".into()))?
    }
    pub(super) async fn claim(&self, key: &str, timeout_ms: u64) -> Result<File, TtsError> {
        // A duplicate can wait behind the producer's slot queue, HTTP, decode and cache I/O.
        let wait = if std::env::var_os(super::gate::MAX_ENV).is_some() {
            super::gate::WAIT + Duration::from_millis(timeout_ms.max(1000)) + Duration::from_secs(75)
        } else {
            LOCK_WAIT
        };
        self.acquire(key, wait, Self::try_claim).await
    }
    #[cfg(test)]
    fn read(&self, key: &str) -> Option<(Vec<u8>, u64)> {
        Self::read_locked(key, self.locked(key).ok()?)
    }
    fn read_locked(key: &str, (_lock, _, path): Shard) -> Option<(Vec<u8>, u64)> {
        let meta = fs::symlink_metadata(&path).ok()?;
        if !meta.is_file() || !(76..=SHARD_BYTES).contains(&meta.len()) {
            return None;
        }
        let mut f = File::open(path).ok()?;
        let mut digest = [0; 32];
        f.read_exact(&mut digest).ok()?;
        let mut wav = vec![0; meta.len() as usize - 32];
        f.read_exact(&mut wav).ok()?;
        if checksum(key, &wav) != digest {
            return None;
        }
        let duration = verify_wav_bytes(&wav).ok()?;
        Some((wav, duration))
    }

    #[cfg(test)]
    fn write(&self, key: &str, wav: &[u8], limit: u64) -> io::Result<()> {
        let end = std::time::Instant::now() + LOCK_WAIT;
        loop {
            match self.locked(key) {
                Err(e)
                    if e.kind() == io::ErrorKind::WouldBlock && std::time::Instant::now() < end =>
                {
                    std::thread::sleep(Duration::from_millis(5))
                }
                result => return Self::write_locked(key, wav, limit, result?),
            }
        }
    }
    fn write_locked(
        key: &str,
        wav: &[u8],
        limit: u64,
        (_lock, dir, path): Shard,
    ) -> io::Result<()> {
        if wav.len() > MAX_WAV || wav.len() as u64 + 32 > limit || verify_wav_bytes(wav).is_err() {
            return Err(io::ErrorKind::InvalidInput.into());
        }

        let tmp = dir.join("pending");
        remove_if_present(&tmp)?; // interrupted writer
        let mut total = wav.len() as u64 + 32;
        let mut entries = Vec::new();
        for file in fs::read_dir(&dir)? {
            let file = file?;
            if file.file_name() == "lock" {
                continue;
            }
            let name = file.file_name();
            let name = name.to_string_lossy();
            let meta = file.metadata()?;
            if name.len() != 64 || !name.bytes().all(|b| b.is_ascii_hexdigit()) || !meta.is_file() {
                return Err(io::ErrorKind::InvalidData.into());
            }
            if file.path() == path {
                continue;
            }
            total = total
                .checked_add(meta.len())
                .ok_or(io::ErrorKind::InvalidData)?;
            entries.push((meta.modified()?, file.path(), meta.len()));
        }
        entries.sort_unstable();
        let mut count = entries.len();
        for (_, old, size) in entries {
            if total <= limit && count < SHARD_FILES {
                break;
            }
            fs::remove_file(old)?;
            total -= size;
            count -= 1;
        }
        let result = (|| {
            let mut opts = OpenOptions::new();
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                opts.mode(0o600);
            }
            let mut file = opts.create_new(true).write(true).open(&tmp)?;
            file.write_all(&checksum(key, wav))?;
            file.write_all(wav)?;
            file.sync_all()?;
            drop(file);
            fs::rename(&tmp, path)
        })();
        if result.is_err() {
            let _ = remove_if_present(&tmp);
        }
        result
    }

    pub(super) async fn lookup(&self, key: String) -> Result<Option<(Vec<u8>, u64)>, TtsError> {
        let shard = self.acquire(&key, LOCK_WAIT, Self::locked).await?;
        tokio::task::spawn_blocking(move || Self::read_locked(&key, shard))
            .await
            .map_err(|_| transient("TTS cache read task stopped".into()))
    }
    pub(super) async fn save(
        &self,
        key: String,
        wav: Vec<u8>,
        guard: Option<File>,
    ) -> Result<Vec<u8>, String> {
        let shard = self.acquire(&key, LOCK_WAIT, Self::locked).await.ok();
        tokio::task::spawn_blocking(move || {
            let _guard = guard; // retain ownership through rename even on cancellation
            if shard
                .and_then(|lock| Self::write_locked(&key, &wav, SHARD_BYTES, lock).ok())
                .is_none()
            {
                static WARNING: std::sync::Once = std::sync::Once::new();
                WARNING.call_once(|| {
                    let _ = writeln!(
                        io::stderr(),
                        "TTS cache write failed, using validated audio in memory"
                    );
                });
            }
            wav
        })
        .await
        .map_err(|_| "TTS cache task stopped".to_owned())
    }
}
fn checksum(key: &str, wav: &[u8]) -> [u8; 32] {
    Sha256::new()
        .chain_update(key)
        .chain_update(wav)
        .finalize()
        .into()
}
fn remove_if_present(path: &Path) -> io::Result<()> {
    match fs::remove_file(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        other => other,
    }
}

#[cfg(test)]
mod tests {
    use super::super::*;
    use super::*;
    use std::sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    };
    const WAV:&[u8]=b"RIFF\x26\0\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0\x80>\0\0\0}\0\0\x02\0\x10\0data\x02\0\0\0\x01\0";
    fn temp(label: &str) -> Disk {
        Disk(std::env::temp_dir().join(format!(
                "tts-{label}-{}-{}",
                std::process::id(),
                std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap()
                    .as_nanos()
            )))
    }
    #[test]
    fn concurrent_eviction_and_integrity() {
        let disk = temp("cap");
        let keys: Vec<_> = (0..)
            .map(|n| n.to_string())
            .filter(|s| Sha256::digest(s.as_bytes())[0] < 16)
            .take(8)
            .collect();
        std::thread::scope(|scope| {
            for key in &keys {
                let d = &disk;
                scope.spawn(move || d.write(key, WAV, 156).unwrap());
            }
        });
        let hits: Vec<_> = keys.iter().filter(|k| disk.read(k).is_some()).collect();
        assert_eq!(hits.len(), 2);
        for key in &hits {
            disk.write(key, WAV, 156).unwrap();
        }
        assert!(hits.iter().all(|key| disk.read(key).is_some()));
        let path = disk.locked(hits[0]).unwrap().2;
        let mut data = fs::read(&path).unwrap();
        data[76] ^= 1;
        fs::write(path, data).unwrap();
        assert!(disk.read(hits[0]).is_none());
        disk.write(hits[0], WAV, 156).unwrap();
        assert!(disk.read(hits[0]).is_some());
        fs::remove_dir_all(disk.0).unwrap();
    }
    #[tokio::test]
    async fn lock_contention_and_unavailable_fail_closed() {
        let disk = temp("claim");
        let owner = disk.claim("same", 5000).await.unwrap();
        let err = disk
            .acquire("same", Duration::from_millis(120), Disk::try_claim)
            .await
            .unwrap_err();
        assert!(matches!(err.0, ProviderErrorClass::Transient));
        assert!(err.1.contains("timed out"));
        drop(owner);
        drop(disk.claim("same", 5000).await.unwrap());
        let shard = disk.locked("same").unwrap();
        assert!(disk
            .acquire("same", Duration::from_millis(120), Disk::locked)
            .await
            .unwrap_err()
            .1
            .contains("timed out"));
        drop(shard);
        fs::remove_dir_all(&disk.0).unwrap();
        fs::write(&disk.0, []).unwrap();
        assert!(matches!(
            disk.claim("same", 5000).await,
            Err((ProviderErrorClass::Configuration, _))
        ));
        assert!(matches!(
            disk.lookup("same".into()).await,
            Err((ProviderErrorClass::Configuration, _))
        ));
        assert_eq!(
            disk.save("same".into(), WAV.to_vec(), None).await.unwrap(),
            WAV
        );
        fs::remove_file(disk.0).unwrap();
    }
    #[tokio::test]
    async fn relative_cache_path_is_configuration_without_path_disclosure() {
        let disk = Disk(PathBuf::from("private-relative-dir"));
        let (class, msg) = disk.claim("same", 5000).await.unwrap_err();
        assert_eq!(class, ProviderErrorClass::Configuration);
        assert!(!msg.contains("private-relative-dir"));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn unsafe_cache_permissions_are_configuration() {
        use std::os::unix::fs::PermissionsExt;
        let disk = temp("unsafe");
        fs::create_dir(&disk.0).unwrap();
        fs::set_permissions(&disk.0, fs::Permissions::from_mode(0o755)).unwrap();
        let (class, msg) = disk.lookup("same".into()).await.unwrap_err();
        fs::remove_dir(&disk.0).unwrap();
        assert_eq!(class, ProviderErrorClass::Configuration);
        assert!(!msg.contains("tts-unsafe"));
    }
    #[tokio::test]
    async fn failure_first_salvages_ready_without_waiting() {
        let disk = temp("ready");
        let mut set = tokio::task::JoinSet::<SpeechTask>::new();
        let done = set.spawn(async { Ok(("ok".into(), WAV.to_vec(), 1, false, None)) });
        set.spawn(std::future::pending());
        while !done.is_finished() {
            tokio::task::yield_now().await;
        }
        let mut budget = MAX_WAV;
        let error = tokio::time::timeout(
            Duration::from_secs(3),
            drain_ready(
                Ok(Err(transient("first".into()))),
                &mut set,
                Some(&disk),
                &mut budget,
                &HashMap::from([("ok".into(), 1)]),
                &mut HashMap::new(),
            ),
        )
        .await
        .unwrap()
        .unwrap_err();
        assert!(error.contains("first"));
        assert_eq!(disk.read("ok").unwrap().0, WAV);
        fs::remove_dir_all(disk.0).unwrap();
    }
    #[test]
    fn speech_identity_partitions_credentials_and_separators() {
        let mut tier = mock_tier(1);
        tier.inline_secret = Some("first".into());
        let a = cache_namespace(&tier, "").unwrap();
        tier.inline_secret = Some("second".into());
        let b = cache_namespace(&tier, "").unwrap();
        let key = speech_key(a.clone(), "a|b", "c", "hello");
        assert_ne!(key, speech_key(b, "a|b", "c", "hello"));
        assert_ne!(key, speech_key(a, "a", "b|c", "hello"));
    }
    fn mock_tier(port: u16) -> TierConfig {
        TierConfig {
            tier_id: "mock".into(),
            role_tier: crate::RoleTier::Speech,
            base_url: format!("http://127.0.0.1:{port}"),
            model_id: "mock".into(),
            secret_env: String::new(),
            inline_secret: None,
            timeout_ms: 5000,
            priority: 1,
            enabled: true,
            allow_loopback: true,
        }
    }
    #[tokio::test]
    #[ignore = "spawned by retry_with_fresh_memory"]
    async fn fresh_worker() {
        let port = std::env::var("TEST_TTS_MOCK_PORT")
            .unwrap()
            .parse()
            .unwrap();
        let client = RemoteTtsClient {
            http: reqwest::Client::builder().no_proxy().build().unwrap(),
        };
        let item = TtsBatchItem {
            id: "new".into(),
            voice_id: "a".into(),
            language: "en".into(),
            text: "hello".into(),
        };
        let out = synthesize_batch_cached(&client, &mock_tier(port), &[item], &mut HashMap::new())
            .await
            .unwrap();
        if std::env::var_os("TEST_TTS_RACE").is_some() {
            assert_eq!(out[0].wav_bytes, WAV);
            return;
        }
        assert_eq!(
            out[0].from_cache,
            std::env::var_os("TEST_EXPECT_HIT").is_some()
        );
    }
    #[tokio::test]
    async fn retry_with_fresh_memory() {
        use axum::{http::StatusCode, routing::post, Router};
        let calls = Arc::new(AtomicUsize::new(0));
        let counter = calls.clone();
        let app = Router::new().route(
            "/v1/audio/speech",
            post(move || {
                let n = counter.fetch_add(1, Ordering::SeqCst);
                async move {
                    tokio::time::sleep(Duration::from_millis(60)).await;
                    if n == 1 {
                        (StatusCode::TOO_MANY_REQUESTS, vec![])
                    } else {
                        (StatusCode::OK, WAV.to_vec())
                    }
                }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let tier = mock_tier(port);
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let client = RemoteTtsClient {
            http: reqwest::Client::builder().no_proxy().build().unwrap(),
        };

        let root = temp("retry").0;
        let disk = Disk(root.join("tts-v1"));
        let mut memory = HashMap::new();
        let mut items = ["hello", "again"].map(|text| TtsBatchItem {
            id: text.into(),
            voice_id: "a".into(),
            language: "en".into(),
            text: text.into(),
        });
        assert!(run_batch(
            &client,
            &tier,
            &items,
            &mut memory,
            "unused",
            (1, true),
            Some(disk.clone())
        )
        .await
        .unwrap_err()
        .contains("429"));
        assert!(memory.is_empty());
        let out = run_batch(
            &client,
            &tier,
            &items,
            &mut HashMap::new(),
            "unused",
            (1, true),
            Some(disk.clone()),
        )
        .await
        .unwrap();
        assert!(out[0].from_cache && !out[1].from_cache);
        assert_eq!(calls.load(Ordering::SeqCst), 3);
        items[0].voice_id = "b".into();
        let out = run_batch(
            &client,
            &tier,
            &items,
            &mut memory,
            "unused",
            (1, true),
            Some(disk.clone()),
        )
        .await
        .unwrap();
        assert!(!out[0].from_cache && out[1].from_cache);
        let before = calls.load(Ordering::SeqCst);
        for changed in [false, true] {
            let mut cmd = tokio::process::Command::new(std::env::current_exe().unwrap());
            cmd.args(["--ignored", "--exact", "tts::disk::tests::fresh_worker"])
                .env("TEST_TTS_MOCK_PORT", port.to_string())
                .env("PGRUST_TTS_CACHE_DIR", &root);
            if changed {
                let revision = std::env::var("PGRUST_TTS_MODEL_REVISION").unwrap_or_default();
                cmd.env_remove("TEST_EXPECT_HIT")
                    .env("PGRUST_TTS_MODEL_REVISION", format!("{revision}-changed"));
            } else {
                cmd.env("TEST_EXPECT_HIT", "1");
            }
            assert!(cmd.output().await.unwrap().status.success());
            assert_eq!(calls.load(Ordering::SeqCst), before + usize::from(changed));
        }
        let child = || {
            let mut cmd = tokio::process::Command::new(std::env::current_exe().unwrap());
            cmd.args(["--ignored", "--exact", "tts::disk::tests::fresh_worker"])
                .env("TEST_TTS_MOCK_PORT", port.to_string())
                .env("PGRUST_TTS_CACHE_DIR", &root)
                .env("TEST_TTS_RACE", "1")
                .env(
                    "PGRUST_TTS_MODEL_REVISION",
                    format!("race-{port}-{}", std::process::id()),
                );
            cmd
        };
        let before = calls.load(Ordering::SeqCst);
        let (mut first, mut second) = (child(), child());
        let (a, b) = tokio::join!(first.output(), second.output());
        assert!(a.unwrap().status.success() && b.unwrap().status.success());
        assert_eq!(calls.load(Ordering::SeqCst), before + 1);
        items[0].voice_id = "cold".into();
        let mut a = HashMap::new();
        let mut b = HashMap::new();
        let before = calls.load(Ordering::SeqCst);
        let (one, two) = tokio::join!(
            run_batch(
                &client,
                &tier,
                &items[..1],
                &mut a,
                "unused",
                (1, true),
                Some(disk.clone())
            ),
            run_batch(
                &client,
                &tier,
                &items[..1],
                &mut b,
                "unused",
                (1, true),
                Some(disk.clone())
            )
        );
        assert_ne!(one.unwrap()[0].from_cache, two.unwrap()[0].from_cache);
        assert_eq!(calls.load(Ordering::SeqCst), before + 1);
        server.abort();
        fs::remove_dir_all(root).unwrap();
    }
}
