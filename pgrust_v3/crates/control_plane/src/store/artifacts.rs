use std::fs::{self, File, Metadata};
use std::io::{self, Read};
use std::path::{Component, Path};
use std::time::{Duration, Instant};

use sha2::{Digest, Sha256};

use super::StoreError;

const MAX_BYTES: u64 = 8 * 1024 * 1024 * 1024;

fn link(meta: &Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        meta.file_attributes() & 0x400 != 0
    }
    #[cfg(not(windows))]
    {
        meta.is_symlink()
    }
}

pub(super) fn inspect(root: &Path, key: &str) -> Result<(i64, Vec<u8>), StoreError> {
    read_artifact(root, key)
        .map_err(|err| StoreError::InvalidInput(format!("unreadable artifact ({})", err.kind())))
}

pub(super) fn read_artifact(root: &Path, key: &str) -> io::Result<(i64, Vec<u8>)> {
    // ponytail: private shared workspace and immutable attempt files. Use a
    // separate writer identity and descriptor-relative opens before multi-tenant use.
    let mut path = root.to_path_buf();
    let mut components = Path::new(key).components().peekable();
    while let Some(Component::Normal(part)) = components.next() {
        path.push(part);
        let meta = fs::symlink_metadata(&path)?;
        if link(&meta) || (components.peek().is_some() && !meta.is_dir()) {
            return Err(io::ErrorKind::InvalidData.into());
        }
        if components.peek().is_none() && meta.is_file() {
            #[cfg(unix)]
            {
                use std::os::unix::fs::MetadataExt;
                if meta.nlink() != 1 {
                    return Err(io::ErrorKind::InvalidData.into());
                }
            }
            let size = meta.len();
            if !(1..=MAX_BYTES).contains(&size) {
                return Err(io::ErrorKind::InvalidData.into());
            }
            let deadline = Instant::now() + Duration::from_secs(20);
            let mut input = File::open(path)?.take(size + 1);
            let mut hash = Sha256::new();
            let mut bytes = 0;
            let mut buf = [0u8; 64 * 1024];
            loop {
                let n = input.read(&mut buf)?;
                if n == 0 {
                    break;
                }
                if Instant::now() >= deadline {
                    return Err(io::ErrorKind::TimedOut.into());
                }
                hash.update(&buf[..n]);
                bytes += n as u64;
            }
            let after = input.get_ref().metadata()?;
            if bytes != size || after.modified()? != meta.modified()? {
                return Err(io::ErrorKind::InvalidData.into());
            }
            return Ok((size as i64, hash.finalize().to_vec()));
        }
    }
    Err(io::ErrorKind::InvalidData.into())
}

/// Mark-and-sweep orphan artifact collector under `root/attempts`.
/// Never removes any storage key present in `referenced_keys`, never follows symlinks,
/// and enforces `grace_period_secs` against file modification time.
pub(super) fn sweep_orphans(
    root: &Path,
    referenced_keys: &std::collections::HashSet<String>,
    active_tasks: &std::collections::HashSet<String>,
    grace_period_secs: u64,
    dry_run: bool,
) -> Result<(usize, usize, usize, u64), StoreError> {
    use std::time::SystemTime;

    let attempts_dir = root.join("attempts");
    if !attempts_dir.exists() {
        return Ok((0, 0, 0, 0));
    }
    if !fs::symlink_metadata(&attempts_dir).is_ok_and(|m| !link(&m) && m.is_dir()) {
        return Err(StoreError::Unavailable("unsafe attempts directory".into()));
    }
    let now = SystemTime::now();
    let grace = Duration::from_secs(grace_period_secs);
    let mut stack = vec![attempts_dir];
    let mut scanned = 0usize;
    let mut referenced = 0usize;
    let mut deleted = 0usize;
    let mut reclaimed_bytes = 0u64;

    while let Some(dir) = stack.pop() {
        let entries = fs::read_dir(&dir)
            .map_err(|e| StoreError::Unavailable(format!("artifact gc read_dir: {e}")))?;
        for entry in entries {
            let entry =
                entry.map_err(|e| StoreError::Unavailable(format!("artifact gc entry: {e}")))?;
            let path = entry.path();
            let meta = fs::symlink_metadata(&path)
                .map_err(|e| StoreError::Unavailable(format!("artifact gc metadata: {e}")))?;
            if link(&meta) {
                continue;
            }
            if meta.is_dir() {
                stack.push(path);
                continue;
            }
            if !meta.is_file() {
                continue;
            }
            scanned += 1;
            let rel = path
                .strip_prefix(root)
                .map_err(|_| StoreError::Unavailable("gc path outside root".into()))?
                .to_string_lossy()
                .replace('\\', "/");
            if referenced_keys.contains(&rel)
                || rel
                    .split('/')
                    .nth(1)
                    .is_some_and(|id| active_tasks.contains(id))
            {
                referenced += 1;
                continue;
            }
            let age_ok = meta
                .modified()
                .ok()
                .and_then(|m| now.duration_since(m).ok())
                .is_some_and(|age| age >= grace);
            if !age_ok {
                continue;
            }
            let size = meta.len();
            if dry_run || fs::remove_file(&path).is_ok() {
                deleted += 1;
                reclaimed_bytes += size;
            }
        }
    }
    Ok((scanned, referenced, deleted, reclaimed_bytes))
}
