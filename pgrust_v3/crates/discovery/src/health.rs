use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    fs,
    io::{self, Read, Write},
    path::{Path, PathBuf},
    time::{SystemTime, UNIX_EPOCH},
};

pub(crate) const SCAN_SECONDS: u64 = 300;
fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}
fn path() -> Option<PathBuf> {
    // Only opt in under the two deployed systemd units' private StateDirectory.
    let dir = PathBuf::from(std::env::var_os("STATE_DIRECTORY")?);
    (cfg!(target_os = "linux") && dir == Path::new("/var/lib/autoreup-controller"))
        .then(|| dir.join("discovery-status.json"))
}

#[derive(Serialize, Deserialize)]
pub(crate) struct Heartbeat {
    pid: u32,
    started_at_ms: u64,
    identity: Option<(String, u64)>,
    poll_ms: u64,
    progress_at_ms: Option<u64>,
    last_cycle_at_ms: Option<u64>,
    last_success_at_ms: Option<u64>,
    last_cycle_ok: Option<bool>,
    scanned: Option<usize>,
    jobs_created: Option<usize>,
}
fn start_ticks(stat: &str) -> Option<u64> {
    let mut fields = stat.rsplit_once(')')?.1.split_whitespace();
    if matches!(fields.next()?, "Z" | "X") {
        return None;
    }
    fields.nth(18)?.parse().ok()
}
fn identity(pid: u32) -> io::Result<(String, u64)> {
    let boot = fs::read_to_string("/proc/sys/kernel/random/boot_id")?;
    let proc = PathBuf::from(format!("/proc/{pid}"));
    let exe = fs::read_link(proc.join("exe"))?;
    if !matches!(
        exe.file_name().and_then(|s| s.to_str()),
        Some("discovery_worker" | "discovery_worker (deleted)")
    ) {
        return Err(io::ErrorKind::NotFound.into());
    }
    let ticks =
        start_ticks(&fs::read_to_string(proc.join("stat"))?).ok_or(io::ErrorKind::InvalidData)?;
    Ok((boot.trim().to_owned(), ticks))
}
impl Heartbeat {
    pub(crate) fn new(poll_ms: u64) -> Self {
        let pid = std::process::id();
        Self {
            pid,
            started_at_ms: now(),
            identity: path().and_then(|_| identity(pid).ok()),
            poll_ms,
            progress_at_ms: None,
            last_cycle_at_ms: None,
            last_success_at_ms: None,
            last_cycle_ok: None,
            scanned: None,
            jobs_created: None,
        }
    }
    pub(crate) fn progress(&mut self) {
        self.progress_at_ms = Some(now());
        self.publish();
    }
    pub(crate) fn finish(&mut self, ok: bool, counts: Option<(usize, usize)>) {
        self.progress_at_ms = None;
        self.last_cycle_at_ms = Some(now());
        self.last_cycle_ok = Some(ok);
        if ok {
            self.last_success_at_ms = self.last_cycle_at_ms;
        }
        self.scanned = counts.map(|c| c.0);
        self.jobs_created = counts.map(|c| c.1);
    }
    pub(crate) fn publish(&self) {
        if let Some(file) = path() {
            if self.replace(&file).is_err() {
                eprintln!("[discovery] status write failed");
            }
        }
    }
    fn replace(&self, file: &Path) -> io::Result<()> {
        let temp = file.with_extension(format!("{}.{}.tmp", self.pid, self.started_at_ms));
        let mut options = fs::OpenOptions::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let mut out = options.create_new(true).write(true).open(&temp)?;
        let result = out.write_all(&serde_json::to_vec(self)?);
        drop(out);
        let result = result.and_then(|_| fs::rename(&temp, file));
        if result.is_err() {
            let _ = fs::remove_file(temp);
        }
        result
    }
}
fn load(file: &Path) -> Option<Heartbeat> {
    let meta = fs::symlink_metadata(file).ok()?;
    if !meta.is_file() || meta.len() > 4096 {
        return None;
    }
    let mut buf = Vec::new();
    fs::File::open(file)
        .ok()?
        .take(4097)
        .read_to_end(&mut buf)
        .ok()?;
    if buf.len() > 4096 {
        return None;
    }
    serde_json::from_slice(&buf).ok()
}
fn classify(
    h: Option<Heartbeat>,
    time: u64,
    live: impl FnOnce(u32) -> io::Result<(String, u64)>,
) -> Value {
    let unknown = json!({"status":"unknown","heartbeat_age_sec":null,"last_success_at_ms":null,"scanned":null,"jobs_created":null});
    let Some(h) = h else { return unknown };
    let cycle = h.last_cycle_at_ms.unwrap_or(h.started_at_ms);
    let stamp = h.progress_at_ms.unwrap_or(cycle);
    if h.pid == 0
        || h.started_at_ms == 0
        || cycle < h.started_at_ms
        || stamp < cycle
        || stamp > time
        || h.last_success_at_ms
            .is_some_and(|s| s < h.started_at_ms || s > cycle)
        || h.last_cycle_ok.is_some() != h.last_cycle_at_ms.is_some()
    {
        return unknown;
    }
    let age = time - stamp;
    let Some(expected) = h.identity else {
        return unknown;
    };
    let alive = match live(h.pid) {
        Ok(id) => id == expected,
        Err(e) if e.kind() == io::ErrorKind::NotFound => false,
        Err(_) => return unknown,
    };
    let limit = h.poll_ms.min(86_400_000) + 1000 * (SCAN_SECONDS + 30);
    let status = if !alive {
        "stopped"
    } else if age > limit {
        "stale"
    } else {
        match h.last_cycle_ok {
            None => "unknown",
            Some(true) => "fresh",
            Some(false) => "error",
        }
    };
    json!({"status":status,"heartbeat_age_sec":age/1000,"last_success_at_ms":h.last_success_at_ms,"scanned":h.scanned,"jobs_created":h.jobs_created})
}
/// Read only the allowlisted progress fields. Never expose process identifiers or scanner errors.
pub fn status() -> Value {
    classify(path().and_then(|p| load(&p)), now(), identity)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cycle_health() {
        let dir =
            std::env::temp_dir().join(format!("discovery-test-{}-{}", std::process::id(), now()));
        fs::create_dir(&dir).unwrap();
        let file = dir.join("status");
        let mut h = Heartbeat::new(5000);
        h.identity = Some(("boot".into(), 1));
        let read = |time, ticks| classify(load(&file), time, |_| Ok(("boot".into(), ticks)));
        assert_eq!(read(now(), 1)["status"], "unknown");
        h.replace(&file).unwrap();
        assert_eq!(read(now(), 1)["status"], "unknown");
        h.finish(true, Some((0, 0)));
        h.replace(&file).unwrap();
        let t = h.last_success_at_ms.unwrap();
        assert_eq!(read(t, 1)["status"], "fresh");
        assert_eq!(read(t, 1)["scanned"], 0);
        assert_eq!(read(t + 335001, 1)["status"], "stale");
        assert_eq!(read(t, 2)["status"], "stopped");
        assert_eq!(read(t - 1, 1)["status"], "unknown");
        h.finish(false, Some((4, 2)));
        h.replace(&file).unwrap();
        let v = read(now(), 1);
        assert_eq!(v["status"], "error");
        assert_eq!(v["last_success_at_ms"], t);
        assert_eq!(v["jobs_created"], 2);
        fs::write(&file, [32; 4097]).unwrap();
        assert!(load(&file).is_none());
        fs::remove_file(file).unwrap();
        fs::remove_dir(dir).unwrap();
    }
    #[test]
    fn sequential_scans_refresh_age_without_finishing_a_cycle() {
        let mut h = Heartbeat::new(5000);
        h.identity = Some(("boot".into(), 1));
        h.finish(true, Some((0, 0)));
        let success = h.last_success_at_ms.unwrap();
        for (ok, status) in [(true, "fresh"), (false, "error")] {
            if !ok {
                h.finish(false, Some((4, 2)));
            }
            let start = h.last_cycle_at_ms.unwrap();
            for i in 0..8 {
                let t = start + i * SCAN_SECONDS * 1000;
                h.progress_at_ms = Some(t);
                let read = |at| {
                    let snapshot =
                        serde_json::from_slice(&serde_json::to_vec(&h).unwrap()).unwrap();
                    classify(Some(snapshot), at, |_| Ok(("boot".into(), 1)))
                };
                let v = read(t + SCAN_SECONDS * 1000);
                assert_eq!(v["status"], status);
                assert_eq!(v["heartbeat_age_sec"], SCAN_SECONDS);
                assert_eq!(v["last_success_at_ms"], success);
                assert_eq!(v["jobs_created"], if ok { 0 } else { 2 });
                assert_eq!(read(t + 335001)["status"], "stale");
            }
        }
    }
    #[test]
    fn linux_stat() {
        assert_eq!(
            start_ticks("123 (test ) name) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 999 20"),
            Some(999)
        );
    }
}
