//! Bounded child lifecycle primitives for the worker supervisor.
use std::{
    collections::BTreeMap,
    process::{Child, Command},
    time::{Duration, Instant},
};

pub fn restart_delay(failures: u32) -> Duration {
    Duration::from_secs(1u64 << failures.saturating_sub(1).min(6))
}

#[derive(Default)]
pub struct Fleet {
    children: BTreeMap<String, Child>,
    retry: BTreeMap<String, (u32, Instant)>,
    stopping: BTreeMap<String, Instant>,
    started: BTreeMap<String, Instant>,
    drain_grace: Option<Duration>,
}
impl Fleet {
    pub fn with_drain_grace(grace: Duration) -> Self {
        let mut fleet = Self::default();
        fleet.drain_grace = Some(grace);
        fleet
    }
    pub fn reap(&mut self) {
        let now = Instant::now();
        for (id, since) in &self.started {
            if now.duration_since(*since) >= Duration::from_secs(300) {
                self.retry.remove(id);
            }
        }
        for (id, deadline) in &self.stopping {
            if now >= *deadline {
                if let Some(child) = self.children.get_mut(id) {
                    let _ = child.kill();
                }
            }
        }
        let exited: Vec<_> = self
            .children
            .iter_mut()
            .filter_map(|(id, child)| child.try_wait().ok().flatten().map(|_| id.clone()))
            .collect();
        for id in exited {
            self.children.remove(&id);
            self.started.remove(&id);
            if self.stopping.remove(&id).is_some() {
                self.retry.remove(&id);
                continue;
            }
            let retry = self.retry.entry(id).or_insert((0, Instant::now()));
            retry.0 = retry.0.saturating_add(1);
            retry.1 = Instant::now() + restart_delay(retry.0);
        }
    }
    /// SIGTERM asks the worker runtime to stop claiming and finish its task.
    pub fn retain(&mut self, desired: &std::collections::BTreeSet<String>) {
        for (id, child) in &mut self.children {
            if !desired.contains(id) && !self.stopping.contains_key(id) {
                self.stopping.insert(
                    id.clone(),
                    Instant::now() + self.drain_grace.unwrap_or(Duration::from_secs(30)),
                );
                #[cfg(unix)]
                unsafe {
                    libc::kill(child.id() as i32, libc::SIGTERM);
                }
                #[cfg(not(unix))]
                let _ = child.kill();
            }
        }
        self.retry.retain(|id, _| desired.contains(id));
    }
    /// Inherit the caller's environment and output streams. Never log arguments.
    pub fn spawn(&mut self, id: &str, command: &mut Command) -> std::io::Result<bool> {
        self.reap();
        if !self.stopping.is_empty()
            || self.children.contains_key(id)
            || self.retry.get(id).is_some_and(|r| r.1 > Instant::now())
        {
            return Ok(false);
        }
        match command.spawn() {
            Ok(child) => {
                self.started.insert(id.into(), Instant::now());
                self.children.insert(id.into(), child);
                Ok(true)
            }
            Err(error) => {
                let retry = self.retry.entry(id.into()).or_insert((0, Instant::now()));
                retry.0 = retry.0.saturating_add(1);
                retry.1 = Instant::now() + restart_delay(retry.0);
                Err(error)
            }
        }
    }
    pub fn shutdown(&mut self, grace: Duration) {
        for child in self.children.values_mut() {
            #[cfg(unix)]
            unsafe {
                libc::kill(child.id() as i32, libc::SIGTERM);
            }
            #[cfg(not(unix))]
            let _ = child.kill();
        }
        let deadline = Instant::now() + grace;
        while !self.children.is_empty() && Instant::now() < deadline {
            self.reap();
            std::thread::sleep(Duration::from_millis(20));
        }
        for child in self.children.values_mut() {
            let _ = child.kill();
            let _ = child.wait();
        }
        self.children.clear();
        self.started.clear();
        self.stopping.clear();
        self.retry.clear();
    }
}
impl Drop for Fleet {
    fn drop(&mut self) {
        self.shutdown(Duration::ZERO);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn stable_child_clears_failure_history() {
        let mut fleet = Fleet::default();
        fleet.spawn("test", &mut child(true)).unwrap();
        fleet.retry.insert("test".into(), (6, Instant::now()));
        fleet
            .started
            .insert("test".into(), Instant::now() - Duration::from_secs(301));
        fleet.reap();
        assert!(!fleet.retry.contains_key("test"));
    }
    #[test]
    fn drain_blocks_new_slots_and_expires() {
        let mut fleet = Fleet::with_drain_grace(Duration::from_millis(40));
        let ready = std::env::temp_dir().join(format!("supervisor-ready-{}", uuid::Uuid::new_v4()));
        let mut command = child(true);
        command.env("PGRUST_SUPERVISOR_TEST_READY", &ready);
        fleet.spawn("test", &mut command).unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        while !ready.exists() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(
            ready.exists(),
            "child must install its SIGTERM handler first"
        );
        std::fs::remove_file(ready).unwrap();
        fleet.retain(&Default::default());
        assert!(!fleet.spawn("replacement", &mut child(true)).unwrap());
        let deadline = Instant::now() + Duration::from_secs(3);
        while !fleet.children.is_empty() && Instant::now() < deadline {
            fleet.reap();
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(fleet.children.is_empty());
        assert!(fleet.spawn("test", &mut child(true)).unwrap());
    }
    #[test]
    fn retry_is_bounded() {
        assert_eq!(restart_delay(1), Duration::from_secs(1));
        assert_eq!(restart_delay(u32::MAX), Duration::from_secs(64));
    }
    #[test]
    fn empty_shutdown_completes() {
        Fleet::default().shutdown(Duration::ZERO);
    }
    #[test]
    fn fake_child() {
        if std::env::var_os("PGRUST_SUPERVISOR_TEST_SLEEP").is_some() {
            #[cfg(unix)]
            unsafe {
                libc::signal(libc::SIGTERM, libc::SIG_IGN);
            }
            if let Some(ready) = std::env::var_os("PGRUST_SUPERVISOR_TEST_READY") {
                std::fs::write(ready, b"ready").unwrap();
            }
            std::thread::sleep(Duration::from_secs(30));
        }
    }
    fn child(sleep: bool) -> Command {
        let mut command = Command::new(std::env::current_exe().unwrap());
        command.args(["--exact", "supervisor::tests::fake_child"]);
        if sleep {
            command.env("PGRUST_SUPERVISOR_TEST_SLEEP", "1");
        }
        command
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null());
        command
    }
    #[test]
    fn exited_child_is_reaped_and_restart_is_delayed() {
        let mut fleet = Fleet::default();
        assert!(fleet.spawn("test", &mut child(false)).unwrap());
        let deadline = Instant::now() + Duration::from_secs(5);
        while !fleet.children.is_empty() && Instant::now() < deadline {
            fleet.reap();
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(fleet.children.is_empty());
        assert!(!fleet.spawn("test", &mut child(false)).unwrap());
        fleet.retry.get_mut("test").unwrap().1 = Instant::now();
        assert!(fleet.spawn("test", &mut child(false)).unwrap());
    }
    #[test]
    fn shutdown_kills_and_reaps_child_with_deadline() {
        let mut fleet = Fleet::default();
        assert!(fleet.spawn("test", &mut child(true)).unwrap());
        let start = Instant::now();
        fleet.shutdown(Duration::from_millis(50));
        assert!(fleet.children.is_empty());
        assert!(start.elapsed() < Duration::from_secs(3));
    }
}
