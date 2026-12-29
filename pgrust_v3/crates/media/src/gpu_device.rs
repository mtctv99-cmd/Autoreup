use std::{collections::HashMap, env, fs::File, path::Path, time::Duration};
pub(super) fn setting(key: &str, default: &str) -> String {
    match env::var(key) {
        Ok(s) => s,
        Err(env::VarError::NotPresent) => default.into(),
        Err(_) => String::new(),
    }
}

pub(super) fn threshold(minimum: &str, reserve: &str) -> Option<u64> {
    let min = minimum.parse::<u64>().ok()?;
    (min > 0).then_some(min)?.checked_add(reserve.parse().ok()?)
}

pub(super) fn lock(dir: &Path, id: &str) -> Option<File> {
    try_device_lock(dir, id).ok()
}

#[derive(Debug)]
pub(super) enum LockFailure {
    Busy,
    Unavailable,
}

pub(super) fn try_device_lock(dir: &Path, id: &str) -> Result<File, LockFailure> {
    let file = File::options()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(dir.join(format!("pgrust-{id}.lock")))
        .map_err(|_| LockFailure::Unavailable)?;
    file.try_lock().map_err(|err| match err {
        std::fs::TryLockError::WouldBlock => LockFailure::Busy,
        std::fs::TryLockError::Error(_) => LockFailure::Unavailable,
    })?;
    Ok(file)
}

#[derive(Clone)]
pub(super) struct Gpu {
    pub(super) index: u32,
    pub(super) name: String,
    pub(super) total: i32,
    pub(super) pci: String,
    pub(super) id: String,
    pub(super) free: Option<u64>,
}
pub(super) fn same_inventory(first: &[Gpu], current: &[Gpu]) -> bool {
    first.len() == current.len()
        && first
            .iter()
            .zip(current)
            .all(|(a, b)| a.id == b.id && a.index == b.index && a.pci == b.pci)
}
pub(super) fn parse(raw: &str) -> Option<Vec<Gpu>> {
    let mut cards = Vec::new();
    for line in raw.lines() {
        let fields = line.split(',').map(str::trim).collect::<Vec<_>>();
        let [pci, id, free, index, name, total] = fields.as_slice() else {
            return None;
        };
        let uuid = uuid::Uuid::parse_str(id.strip_prefix("GPU-")?).ok()?;
        let index = index.parse::<u32>().ok()?;
        let total = total.parse::<i32>().ok()?;
        if index >= 64 || total <= 0 || format!("GPU-{uuid}") != *id || name.len() > 128 {
            return None;
        }
        if pci.len() != 16
            || !pci.bytes().enumerate().all(|(i, b)| match i {
                8 | 11 => b == b':',
                14 => b == b'.',
                _ => b.is_ascii_hexdigit(),
            })
            || cards
                .iter()
                .any(|g: &Gpu| g.index == index || g.id == *id || g.pci.eq_ignore_ascii_case(pci))
        {
            return None;
        }
        cards.push(Gpu {
            index,
            name: name.to_string(),
            total,
            pci: pci.to_ascii_uppercase(),
            id: id.to_string(),
            free: free.parse().ok().filter(|n: &u64| *n <= total as u64),
        });
    }
    cards.sort_by(|a, b| a.pci.cmp(&b.pci));
    Some(cards)
}
pub(super) async fn probe() -> Option<Vec<Gpu>> {
    let mut cmd = tokio::process::Command::new("nvidia-smi");
    cmd.kill_on_drop(true).args([
        "--query-gpu=pci.bus_id,uuid,memory.free,index,name,memory.total",
        "--format=csv,noheader,nounits",
    ]);
    let out = tokio::time::timeout(Duration::from_secs(2), cmd.output())
        .await
        .ok()?
        .ok()?;
    if !out.status.success() {
        return None;
    }
    parse(std::str::from_utf8(&out.stdout).ok()?)
}

pub(super) fn visible<'a>(
    readings: &'a [Gpu],
    mask: Option<&str>,
    pci_order: bool,
) -> Option<Vec<&'a Gpu>> {
    match mask {
        Some(mask) => {
            let mut seen = std::collections::HashSet::new();
            let visible = mask
                .split(',')
                .map(|s| {
                    let g = if mask.starts_with("GPU-") {
                        readings.iter().find(|g| g.id == s)?
                    } else if pci_order || readings.len() == 1 {
                        let n = s.parse::<usize>().ok()?;
                        if n.to_string() != s {
                            return None;
                        }
                        readings.get(n)?
                    } else {
                        return None;
                    };
                    seen.insert(&g.id).then_some(g)
                })
                .collect::<Option<Vec<_>>>()?;
            Some(visible)
        }
        None if pci_order || readings.len() == 1 => Some(readings.iter().collect()),
        _ => return None,
    }
}

// Physical NVML index -> (CUDA ordinal, UUID, PCI bus address).
pub(super) type Inventory = HashMap<u32, (u32, String, String)>;
pub(super) fn mapping(cards: &[Gpu], mask: Option<&str>, pci_order: bool) -> Option<Inventory> {
    Some(
        visible(cards, mask, pci_order)?
            .into_iter()
            .enumerate()
            .map(|(n, g)| (g.index, (n as u32, g.id.clone(), g.pci.clone())))
            .collect(),
    )
}
