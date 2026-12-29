use std::fs::{self, File, Metadata};
use std::io::{self, Read};
use std::path::{Component, Path};
use std::time::{Duration, Instant, SystemTime};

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

/// Mark-and-sweep collector for attempts and repair staging.
/// Never removes any storage key present in `referenced_keys`, never follows symlinks,
/// and enforces `grace_period_secs` against file modification time.
pub(super) fn sweep_orphans(
    root: &Path,
    referenced_keys: &std::collections::HashSet<String>,
    active_tasks: &std::collections::HashSet<String>,
    cutoff: SystemTime,
    grace_period_secs: u64,
    dry_run: bool,
) -> Result<(usize, usize, usize, u64), StoreError> {
    let attempts_dir = root.join("attempts");
    if !fs::symlink_metadata(root).is_ok_and(|m| m.is_dir() && !link(&m)) {
        return Ok((0, 0, 0, 0));
    }
    let mut stack = Vec::new();
    match fs::symlink_metadata(&attempts_dir) {
        Ok(m) if m.is_dir() && !link(&m) => stack.push(attempts_dir),
        Err(e) if e.kind() == io::ErrorKind::NotFound => (),
        _ => return Err(StoreError::Unavailable("unsafe attempts directory".into())),
    }
    let grace = Duration::from_secs(grace_period_secs);
    let mut counts = (0, 0, 0, 0);
    if referenced_keys.contains(REPAIR_SNAPSHOT) && !grace.is_zero() {
        counts = sweep_repairs(root, referenced_keys, cutoff, grace, dry_run)?;
    }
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
            if !old_enough(&meta, cutoff, grace) {
                continue;
            }
            let size = meta.len();
            if dry_run || fs::remove_file(&path).is_ok() {
                deleted += 1;
                reclaimed_bytes += size;
            }
        }
    }
    Ok((
        scanned + counts.0,
        referenced + counts.1,
        deleted + counts.2,
        reclaimed_bytes + counts.3,
    ))
}

// Reserved non-storage key. Only emit in the same snapshot as all repair lease
// output keys, published paths and historical references. Older views lack these.
const REPAIR_SNAPSHOT: &str = "/gc/series-repairs/v1";

fn repair_filename(name: &str) -> bool {
    matches!(name, "full.mp4" | "list.txt")
        || name.strip_suffix(".mp4").is_some_and(|n| {
            n.parse::<usize>()
                .is_ok_and(|i| i < 4096 && i.to_string() == n)
        })
}

fn old_enough(meta: &Metadata, cutoff: SystemTime, grace: Duration) -> bool {
    meta.modified()
        .ok()
        .and_then(|mtime| cutoff.duration_since(mtime).ok())
        .is_some_and(|age| !age.is_zero() && age >= grace)
}

fn sweep_repairs(
    root: &Path,
    keys: &std::collections::HashSet<String>,
    cutoff: SystemTime,
    grace: Duration,
    dry_run: bool,
) -> Result<(usize, usize, usize, u64), StoreError> {
    let parent = root.join("series-repairs");
    let mut counts = (0usize, 0usize, 0usize, 0u64);
    if !fs::symlink_metadata(&parent).is_ok_and(|m| m.is_dir() && !link(&m)) {
        return Ok(counts);
    }
    let protected: std::collections::HashSet<_> = keys
        .iter()
        .filter_map(|key| {
            let path = Path::new(key);
            let rel = path
                .strip_prefix(root)
                .unwrap_or(path)
                .to_str()?
                .replace('\\', "/")
                .to_ascii_lowercase();
            Some(
                rel.strip_prefix("series-repairs/")?
                    .split('/')
                    .next()?
                    .to_owned(),
            )
        })
        .collect();
    let unavailable = |e| StoreError::Unavailable(format!("repair gc read: {e}"));
    'dirs: for entry in fs::read_dir(parent).map_err(unavailable)? {
        let entry = entry.map_err(unavailable)?;
        let Ok(id) = entry.file_name().into_string() else {
            continue;
        };
        if !uuid::Uuid::parse_str(&id)
            .is_ok_and(|u| u.get_version_num() == 4 && u.to_string() == id)
        {
            continue;
        }
        let dir = entry.path();
        let Ok(meta) = fs::symlink_metadata(&dir) else {
            continue;
        };
        if link(&meta) || !meta.is_dir() {
            continue;
        }
        let mut eligible = old_enough(&meta, cutoff, grace);
        let mut files = Vec::new();
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        for item in entries {
            let Ok(item) = item else { continue 'dirs };
            if !item.file_name().to_str().is_some_and(repair_filename) {
                continue 'dirs;
            }
            let Ok(m) = fs::symlink_metadata(item.path()) else {
                continue 'dirs;
            };
            if link(&m) || !m.is_file() {
                continue 'dirs;
            }
            eligible &= old_enough(&m, cutoff, grace);
            files.push((item.path(), m.len()));
        }
        counts.0 += files.len();
        if protected.contains(&id) {
            counts.1 += files.len();
            continue;
        }
        if !eligible {
            continue;
        }
        for (path, size) in files {
            if dry_run || fs::remove_file(path).is_ok() {
                counts.2 += 1;
                counts.3 += size;
            }
        }
        if !dry_run {
            let _ = fs::remove_dir(dir);
        }
    }
    Ok(counts)
}

#[cfg(test)]
mod repair_gc_tests {
    use super::*;

    #[test]
    fn only_generated_stage_names() {
        for name in ["0.mp4", "4095.mp4", "list.txt", "full.mp4"] {
            assert!(repair_filename(name));
        }
        for name in ["00.mp4", "4096.mp4", "+1.mp4", "other.mp4", "list.txt.bak"] {
            assert!(!repair_filename(name));
        }
    }

    #[test]
    fn delayed_marks_cannot_age_a_new_archive_into_the_sweep() {
        let root = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        let dir = root
            .join("series-repairs")
            .join(uuid::Uuid::new_v4().to_string());
        fs::create_dir_all(&dir).unwrap();
        let attempts = root.join("attempts");
        fs::create_dir(&attempts).unwrap();
        let attempt = attempts.join("output");
        fs::write(&attempt, b"test").unwrap();
        let cutoff = fs::metadata(&attempt).unwrap().modified().unwrap();
        let keys = std::collections::HashSet::from([REPAIR_SNAPSHOT.to_owned()]);
        let sweep = |time, grace| {
            sweep_orphans(&root, &keys, &Default::default(), time, grace, true).unwrap()
        };
        assert_eq!(sweep(cutoff, 0).2, 0);

        // Simulate publication after the snapshot and a delay longer than grace.
        let archive = dir.join("full.mp4");
        fs::write(&archive, b"data").unwrap();
        let published =
            fs::metadata(&dir).unwrap().modified().unwrap().max(cutoff) + Duration::from_secs(60);
        File::options()
            .write(true)
            .open(&archive)
            .unwrap()
            .set_modified(published)
            .unwrap();
        assert_eq!(sweep(cutoff, 300), (2, 0, 0, 0));
        assert_eq!(
            sweep(published + Duration::from_secs(600), 300),
            (2, 0, 2, 8)
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn repair_only_root_requires_complete_marks_and_honors_grace() {
        let root = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        let id = uuid::Uuid::new_v4();
        let dir = root.join("series-repairs").join(id.to_string());
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("0.mp4"), b"test").unwrap();
        let cutoff = fs::metadata(&dir).unwrap().modified().unwrap();
        let mut keys = std::collections::HashSet::new();
        assert_eq!(
            sweep_orphans(&root, &keys, &Default::default(), cutoff, 300, true)
                .unwrap()
                .0,
            0
        );
        keys.insert(REPAIR_SNAPSHOT.to_owned());
        assert_eq!(
            sweep_orphans(&root, &keys, &Default::default(), cutoff, 300, true).unwrap(),
            (1, 0, 0, 0)
        );
        let later = cutoff + Duration::from_secs(600);
        let check = |keys: &std::collections::HashSet<String>| {
            sweep_repairs(&root, keys, later, Duration::from_secs(300), true).unwrap()
        };
        assert_eq!(check(&keys), (1, 0, 1, 4));
        keys.insert(format!("series-repairs/{id}/full.mp4"));
        assert_eq!(check(&keys), (1, 1, 0, 0));
        keys.clear();
        fs::write(dir.join("foreign"), b"other").unwrap();
        assert_eq!(check(&keys).2, 0);
        assert!(dir.join("0.mp4").is_file());
        fs::remove_dir_all(root).unwrap();
    }
}
