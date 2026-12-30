//! Bounded child lifecycle primitives for the worker supervisor.
use std::{
    collections::BTreeMap,
    process::{Child, Command},
    time::{Duration, Instant},
};

// Each Linux worker owns a session. SDK commands may create their own process
// groups, so a process-group signal alone cannot clean up the complete worker.
#[cfg(target_os = "linux")]
mod linux_session {
    use std::{
        io,
        os::fd::{AsRawFd, FromRawFd, OwnedFd},
        time::{Duration, Instant},
    };
    fn pidfd(pid: u32) -> io::Result<OwnedFd> {
        let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, pid, 0) };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(unsafe { OwnedFd::from_raw_fd(fd as i32) })
    }
    pub fn supported() -> io::Result<()> {
        let fd = pidfd(std::process::id())?;
        let rc = unsafe {
            libc::syscall(
                libc::SYS_pidfd_send_signal,
                fd.as_raw_fd(),
                0,
                std::ptr::null::<libc::siginfo_t>(),
                0,
            )
        };
        if rc < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }
    pub fn exited(pid: u32) -> io::Result<bool> {
        let mut info: libc::siginfo_t = unsafe { std::mem::zeroed() };
        let rc = unsafe {
            libc::waitid(
                libc::P_PID,
                pid,
                &mut info,
                libc::WEXITED | libc::WNOHANG | libc::WNOWAIT,
            )
        };
        if rc < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(unsafe { info.si_pid() } != 0)
    }
    fn member(pid: u32, session: u32) -> io::Result<bool> {
        let stat = match std::fs::read_to_string(format!("/proc/{pid}/stat")) {
            Ok(stat) => stat,
            Err(e) if [Some(libc::ENOENT), Some(libc::ESRCH)].contains(&e.raw_os_error()) => {
                return Ok(false)
            }
            Err(e) => return Err(e),
        };
        let fields: Vec<_> = stat
            .rsplit_once(')')
            .ok_or_else(|| io::Error::other("invalid process stat"))?
            .1
            .split_whitespace()
            .collect();
        Ok(
            fields.get(3).and_then(|v| v.parse::<u32>().ok()) == Some(session)
                && !matches!(fields.first(), Some(&"Z" | &"X")),
        )
    }
    pub fn kill(session: u32) -> io::Result<()> {
        let deadline = Instant::now() + Duration::from_secs(1);
        loop {
            let mut live = false;
            for entry in std::fs::read_dir("/proc")? {
                if Instant::now() >= deadline {
                    return Err(io::Error::other(
                        "worker session cleanup scan exceeded deadline",
                    ));
                }
                let entry = entry?;
                let Some(pid) = entry
                    .file_name()
                    .to_str()
                    .and_then(|s| s.parse::<u32>().ok())
                else {
                    continue;
                };
                // Open first and verify membership afterwards. The pidfd keeps
                // signaling tied to this process even if the PID is recycled.
                if !member(pid, session)? {
                    continue;
                }
                let fd = match pidfd(pid) {
                    Ok(fd) => fd,
                    Err(e) if e.raw_os_error() == Some(libc::ESRCH) => continue,
                    Err(e) => return Err(e),
                };
                if !member(pid, session)? {
                    continue;
                }
                live = true;
                let rc = unsafe {
                    libc::syscall(
                        libc::SYS_pidfd_send_signal,
                        fd.as_raw_fd(),
                        libc::SIGKILL,
                        std::ptr::null::<libc::siginfo_t>(),
                        0,
                    )
                };
                if rc < 0 {
                    let error = io::Error::last_os_error();
                    if error.raw_os_error() != Some(libc::ESRCH) {
                        return Err(error);
                    }
                }
            }
            if !live {
                return Ok(());
            }
            if Instant::now() >= deadline {
                return Err(io::Error::other(
                    "worker session still has live processes after SIGKILL",
                ));
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    }
}

fn force_stop(child: &mut Child) -> std::io::Result<()> {
    #[cfg(target_os = "linux")]
    {
        linux_session::kill(child.id())?;
    }
    #[cfg(not(target_os = "linux"))]
    child.kill()?;
    Ok(())
}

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
                    if let Err(error) = force_stop(child) {
                        eprintln!("worker session cleanup failed: {error}");
                    }
                }
            }
        }
        let exited: Vec<_> = self
            .children
            .iter_mut()
            .filter_map(|(id, child)| {
                #[cfg(target_os = "linux")]
                {
                    if !linux_session::exited(child.id()).ok()? {
                        return None;
                    }
                    if let Err(error) = force_stop(child) {
                        eprintln!("worker session cleanup failed: {error}");
                        return None;
                    }
                }
                child.try_wait().ok().flatten().map(|_| id.clone())
            })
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
        #[cfg(target_os = "linux")]
        {
            use std::os::unix::process::CommandExt;
            // Refuse unsupported kernels before starting any managed worker.
            linux_session::supported()?;
            unsafe {
                command.pre_exec(|| {
                    if libc::setsid() < 0 {
                        return Err(std::io::Error::last_os_error());
                    }
                    Ok(())
                });
            }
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
    pub fn shutdown(&mut self, grace: Duration) -> std::io::Result<()> {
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
        self.stop_sessions(force_stop)?;
        for child in self.children.values_mut() {
            child.wait()?;
        }
        self.children.clear();
        self.started.clear();
        self.stopping.clear();
        self.retry.clear();
        Ok(())
    }
    fn stop_sessions(
        &mut self,
        mut stop: impl FnMut(&mut Child) -> std::io::Result<()>,
    ) -> std::io::Result<()> {
        // Keep every leader unreaped until all cleanups succeed, so retrying
        // after an error cannot use a recycled session ID.
        let mut errors = Vec::new();
        for (id, child) in &mut self.children {
            if let Err(error) = stop(child) {
                errors.push(format!("{id}: {error}"));
            }
        }
        if !errors.is_empty() {
            return Err(std::io::Error::other(errors.join("; ")));
        }
        Ok(())
    }
}
impl Drop for Fleet {
    fn drop(&mut self) {
        if let Err(error) = self.shutdown(Duration::ZERO) {
            eprintln!("worker session cleanup failed during drop: {error}");
        }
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
        Fleet::default().shutdown(Duration::ZERO).unwrap();
    }
    #[cfg(target_os = "linux")]
    #[test]
    fn cleanup_error_attempts_later_sessions_and_retains_leaders() {
        let mut fleet = Fleet::default();
        fleet.spawn("a", &mut child(true)).unwrap();
        fleet.spawn("b", &mut child(true)).unwrap();
        let first = fleet.children["a"].id();
        let second = fleet.children["b"].id();
        let mut attempts = 0;
        let result = fleet.stop_sessions(|child| {
            attempts += 1;
            if child.id() == first {
                Err(std::io::Error::other("injected cleanup failure"))
            } else {
                force_stop(child)
            }
        });
        assert!(result
            .unwrap_err()
            .to_string()
            .contains("injected cleanup failure"));
        assert_eq!(attempts, 2);
        assert_eq!(fleet.children.len(), 2);
        assert!(!linux_session::exited(first).unwrap());
        assert!(linux_session::exited(second).unwrap());
        fleet.shutdown(Duration::ZERO).unwrap();
        assert!(fleet.children.is_empty());
    }
    #[test]
    fn fake_child() {
        if std::env::var_os("PGRUST_SUPERVISOR_TEST_SLEEP").is_some() {
            #[cfg(unix)]
            unsafe {
                libc::signal(libc::SIGTERM, libc::SIG_IGN);
            }
            #[cfg(target_os = "linux")]
            if let Some(root) = std::env::var_os("PGRUST_SUPERVISOR_TEST_TREE") {
                use std::os::unix::process::CommandExt;
                let root = std::path::PathBuf::from(root);
                let depth: u8 = std::env::var("PGRUST_SUPERVISOR_TEST_DEPTH")
                    .unwrap_or_else(|_| "0".into())
                    .parse()
                    .unwrap();
                std::fs::write(root.join(depth.to_string()), std::process::id().to_string())
                    .unwrap();
                if depth < 2 {
                    let mut next = child(true);
                    next.env("PGRUST_SUPERVISOR_TEST_DEPTH", (depth + 1).to_string())
                        .process_group(0);
                    let _descendant = next.spawn().unwrap();
                }
                if depth == 0 && std::env::var_os("PGRUST_SUPERVISOR_TEST_EARLY_EXIT").is_some() {
                    while !root.join("2").exists() {
                        std::thread::sleep(Duration::from_millis(5));
                    }
                    return;
                }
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
        fleet.shutdown(Duration::from_millis(50)).unwrap();
        assert!(fleet.children.is_empty());
        assert!(start.elapsed() < Duration::from_secs(3));
    }
    #[cfg(target_os = "linux")]
    fn session_tree_case(mode: &str) {
        let root = std::env::temp_dir().join(format!("supervisor-tree-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir(&root).unwrap();
        let mut outside = Fleet::default();
        outside.spawn("external", &mut child(true)).unwrap();
        let external = outside.children["external"].id();
        let mut fleet = Fleet::with_drain_grace(Duration::from_millis(40));
        let mut command = child(true);
        command.env("PGRUST_SUPERVISOR_TEST_TREE", &root);
        if mode == "exit" {
            command.env("PGRUST_SUPERVISOR_TEST_EARLY_EXIT", "1");
        }
        fleet.spawn("tree", &mut command).unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        while !(0..3).all(|n| root.join(n.to_string()).exists()) && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        let pids: Vec<u32> = (0..3)
            .map(|n| {
                std::fs::read_to_string(root.join(n.to_string()))
                    .unwrap()
                    .parse()
                    .unwrap()
            })
            .collect();
        assert_ne!(unsafe { libc::getsid(pids[0] as i32) }, unsafe {
            libc::getsid(0)
        });
        assert_eq!(unsafe { libc::getsid(pids[2] as i32) }, pids[0] as i32);
        assert_eq!(unsafe { libc::getpgid(pids[2] as i32) }, pids[2] as i32);
        match mode {
            "drop" => drop(fleet),
            "shutdown" => fleet.shutdown(Duration::from_millis(40)).unwrap(),
            _ => {
                if mode == "drain" {
                    fleet.retain(&Default::default());
                }
                let deadline = Instant::now() + Duration::from_secs(3);
                while !fleet.children.is_empty() && Instant::now() < deadline {
                    fleet.reap();
                    std::thread::sleep(Duration::from_millis(10));
                }
                assert!(fleet.children.is_empty());
            }
        }
        for pid in pids {
            let live = std::fs::read_to_string(format!("/proc/{pid}/stat"))
                .ok()
                .is_some_and(|s| {
                    s.rsplit_once(')')
                        .unwrap()
                        .1
                        .split_whitespace()
                        .next()
                        .is_some_and(|state| !["Z", "X"].contains(&state))
                });
            assert!(
                !live,
                "worker descendant {pid} survived {mode}, stat {:?}",
                std::fs::read_to_string(format!("/proc/{pid}/stat"))
            );
        }
        assert_eq!(
            unsafe { libc::kill(external as i32, 0) },
            0,
            "external session must survive"
        );
        outside.shutdown(Duration::ZERO).unwrap();
        std::fs::remove_dir_all(root).unwrap();
    }
    #[test]
    #[cfg(target_os = "linux")]
    fn drain_kills_separate_group_descendants() {
        session_tree_case("drain");
    }
    #[test]
    #[cfg(target_os = "linux")]
    fn shutdown_kills_separate_group_descendants() {
        session_tree_case("shutdown");
    }
    #[test]
    #[cfg(target_os = "linux")]
    fn exited_leader_cleans_separate_group_descendants() {
        session_tree_case("exit");
    }
    #[test]
    #[cfg(target_os = "linux")]
    fn dropped_fleet_cleans_separate_group_descendants() {
        session_tree_case("drop");
    }
}
