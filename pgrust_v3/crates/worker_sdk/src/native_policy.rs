use serde_json::Value;
use std::collections::BTreeMap;
pub type Env = BTreeMap<String, String>;
pub type Pools = BTreeMap<String, [usize; 3]>;
pub(crate) fn get<'a>(e: &'a Env, k: &str, d: &'a str) -> &'a str {
    e.get(k).map(String::as_str).unwrap_or(d)
}
pub(crate) fn ordinal(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 3
        && s.bytes().all(|b| b.is_ascii_digit())
        && (s == "0" || !s.starts_with('0'))
}
pub fn devices(e: &Env) -> Result<Vec<String>, String> {
    let s = e
        .get("PGRUST_LAMA_DEVICES")
        .filter(|s| !s.is_empty())
        .or_else(|| e.get("PGRUST_LAMA_DEVICE").filter(|s| !s.is_empty()))
        .map(String::as_str)
        .unwrap_or("0");
    let d: Vec<String> = s.split(',').map(|s| s.trim().into()).collect();
    if d.iter().any(|s| !ordinal(s))
        || d.iter().collect::<std::collections::BTreeSet<_>>().len() != d.len()
    {
        return Err("invalid or duplicate LaMa device".into());
    }
    Ok(d)
}
pub fn stages(role: &str, special: bool) -> Option<Vec<&'static str>> {
    let media = vec![
        "job_init",
        "metadata",
        "watermark",
        "audio_chunk",
        "stt",
        "translate",
        "tts",
        "overlay_chunk",
        "final_concat",
        "thumbnail",
    ];
    if special {
        return match role {
            "job_init" => Some(vec!["job_init", "metadata"]),
            "separate_audio" => Some(vec!["separate_audio"]),
            r => media
                .iter()
                .copied()
                .find(|x| *x == r)
                .map(|x| vec![x])
                .or_else(|| (r == "download").then(|| vec!["download"]))
                .or_else(|| (r == "clean_chunk").then(|| vec!["clean_chunk"])),
        };
    }
    match role {
        "mixed" => Some(media),
        "render" => Some(vec!["overlay_chunk", "final_concat"]),
        "render_group" => Some(vec!["watermark", "overlay_chunk", "final_concat"]),
        "cpu" => Some(vec![
            "job_init",
            "metadata",
            "audio_chunk",
            "translate",
            "tts",
            "thumbnail",
        ]),
        "gpu" => Some(vec!["watermark", "stt", "overlay_chunk", "final_concat"]),
        "clean_chunk" => Some(vec!["clean_chunk", "separate_audio"]),
        "download" => Some(vec!["download"]),
        r => media.into_iter().find(|x| *x == r).map(|x| vec![x]),
    }
}
pub fn pools(raw: Option<&str>, slots: usize) -> Result<Pools, String> {
    let v: Value = serde_json::from_str(
        raw.filter(|s| !s.is_empty())
            .unwrap_or(r#"{"mixed":[1,2,4],"download":[1,1,2]}"#),
    )
    .map_err(|_| "invalid pool JSON")?;
    let obj = v
        .as_object()
        .filter(|o| !o.is_empty())
        .ok_or("empty pool object")?;
    let mut p = Pools::new();
    for (r, v) in obj {
        let a = v
            .as_array()
            .filter(|a| a.len() == 3)
            .ok_or("invalid bounds")?;
        let mut b = [0; 3];
        for i in 0..3 {
            b[i] = a[i].as_u64().filter(|x| *x <= 64).ok_or("invalid count")? as usize;
        }
        if stages(r, false).is_none() || b[0] > b[1] || b[1] > b[2] {
            return Err("invalid role or bounds".into());
        }
        p.insert(r.clone(), b);
    }
    let legacy: Vec<_> = ["mixed", "gpu"]
        .iter()
        .filter_map(|r| p.get(*r))
        .filter(|b| b[2] > 0)
        .copied()
        .collect();
    if !legacy.is_empty() {
        p.entry("clean_chunk".into()).or_insert([
            usize::from(legacy.iter().any(|b| b[0] > 0)),
            if legacy.iter().any(|b| b[1] > 0) {
                slots
            } else {
                0
            },
            slots,
        ]);
    }
    if p.get("clean_chunk").is_some_and(|b| b[2] > slots)
        || p.values().map(|b| b[2]).sum::<usize>() > 64
    {
        return Err("pool capacity exceeded".into());
    }
    Ok(p)
}
/// Pure checks; filesystem probes must follow before spawn and each poll. Never log Env.
pub fn credentials_origin(e: &Env) -> Result<(), String> {
    for k in [
        "PGRUST_DATABASE_URL",
        "DATABASE_URL",
        "PGPASSWORD",
        "PGPASSFILE",
        "PGRUST_OPERATOR_TOKEN",
    ] {
        if e.get(k).is_some_and(|v| !v.is_empty()) {
            return Err("controller credentials forbidden".into());
        }
    }
    let n = get(e, "PGRUST_NODE_ID", "");
    if n.is_empty()
        || n.len() > 60
        || !n
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
    {
        return Err("invalid node ID".into());
    }
    let t = get(e, "PGRUST_WORKER_TOKEN", "");
    if t.len() != 64 || !t.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("invalid worker token".into());
    }
    let u = reqwest::Url::parse(get(e, "PGRUST_CONTROL_PLANE_URL", ""))
        .map_err(|_| "invalid origin")?;
    if !["http", "https"].contains(&u.scheme())
        || u.host_str().is_none()
        || !u.username().is_empty()
        || u.password().is_some()
        || u.query().is_some()
        || u.fragment().is_some()
        || !u.path().trim_matches('/').is_empty()
    {
        return Err("invalid origin".into());
    }
    if !["localhost", "127.0.0.1", "[::1]"].contains(&u.host_str().unwrap())
        && (u.scheme() != "https" || get(e, "PGRUST_ARTIFACT_VOLUME_ID", "").is_empty())
    {
        return Err("remote requires TLS and volume identity".into());
    }
    Ok(())
}
#[derive(Default)]
pub struct Resources {
    pub online: bool,
    pub free_disk_mb: u64,
    pub min_disk_mb: u64,
    pub local_free_bytes: u64,
    pub affinity_cores: usize,
    pub cpu_millis: u64,
    pub load: f64,
    pub available_kib: u64,
    pub gpu: Vec<(u64, u64)>,
}
pub fn admits(r: &Resources, free_mb: u64, vram_mb: Option<u64>) -> bool {
    r.online
        && r.free_disk_mb > r.min_disk_mb
        && r.local_free_bytes >= r.min_disk_mb.max(1024).saturating_mul(1048576)
        && r.load.is_finite()
        && r.load >= 0.0
        && r.load < (r.affinity_cores as f64).min(r.cpu_millis as f64 / 1000.0) * 0.85
        && r.available_kib >= free_mb.saturating_mul(1024)
        && vram_mb.is_none_or(|m| r.gpu.iter().any(|(free, load)| *free >= m && *load < 85))
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn strict_devices() {
        for s in ["0,0", "01", "-1", "1000", ""] {
            let e = Env::from([("PGRUST_LAMA_DEVICES".into(), s.into())]);
            if !s.is_empty() {
                assert!(devices(&e).is_err());
            }
        }
        assert_eq!(devices(&Env::new()).unwrap(), vec!["0"]);
    }
    #[test]
    fn bounds() {
        assert!(pools(Some(r#"{"tts":[true,1,2]}"#), 1).is_err());
        assert!(pools(Some(r#"{"tts":[2,1,3]}"#), 1).is_err());
        assert_eq!(pools(None, 1).unwrap()["clean_chunk"], [1, 1, 1]);
        assert!(pools(Some(r#"{"clean_chunk":[0,1,2]}"#), 1).is_err());
    }
    #[test]
    fn fail_closed() {
        assert!(!admits(&Resources::default(), 2048, None));
        let r = Resources {
            online: true,
            free_disk_mb: 2049,
            min_disk_mb: 1024,
            local_free_bytes: 2 * 1073741824,
            affinity_cores: 4,
            cpu_millis: 4000,
            load: 0.1,
            available_kib: 4194304,
            gpu: vec![(2048, 84)],
        };
        assert!(admits(&r, 2048, Some(2048)));
        assert!(!admits(&r, 2048, Some(2049)));
    }
    #[test]
    fn roles() {
        assert!(stages("separate_audio", false).is_none());
        assert_eq!(stages("clean_chunk", false).unwrap().len(), 2);
        assert_eq!(stages("clean_chunk", true).unwrap().len(), 1);
    }
    #[test]
    fn render_group_excludes_stt_and_preserves_existing_roles() {
        assert_eq!(
            stages("render_group", false).unwrap(),
            vec!["watermark", "overlay_chunk", "final_concat"]
        );
        assert!(stages("render_group", true).is_none());
        assert_eq!(
            stages("render", false).unwrap(),
            vec!["overlay_chunk", "final_concat"]
        );
        assert!(stages("gpu", false).unwrap().contains(&"stt"));
    }
    #[test]
    fn fixed_stt_examples_cover_pipeline_without_overlapping_roles() {
        for (example, count, clean) in [
            (
                include_str!("../../../deploy/worker-pools-fixed5-stt.env.example"),
                5,
                1,
            ),
            (
                include_str!("../../../deploy/worker-pools-fixed6-stt.env.example"),
                6,
                2,
            ),
        ] {
            let env: Env = example
                .lines()
                .filter(|s| !s.is_empty() && !s.starts_with('#'))
                .map(|s| {
                    let (k, v) = s.split_once('=').unwrap();
                    (k.into(), v.into())
                })
                .collect();
            assert_eq!(env["PGRUST_POOL_PROFILE"], "");
            assert_eq!(env["PGRUST_AUTOSCALE"], "0");
            assert!(!env.contains_key("PGRUST_LAMA_DEVICES"));
            let fixture = Env::from([(
                "PGRUST_LAMA_DEVICES".into(),
                if clean == 1 { "0" } else { "0,1" }.into(),
            )]);
            let p = pools(Some(&env["PGRUST_POOLS"]), devices(&fixture).unwrap().len()).unwrap();
            assert_eq!(p.len(), 5);
            assert_eq!(p["clean_chunk"], [clean; 3]);
            for role in ["cpu", "stt", "render_group", "download"] {
                assert_eq!(p[role], [1; 3]);
            }
            assert_eq!(p.values().map(|b| b[1]).sum::<usize>(), count);
            let assigned: Vec<_> = p.keys().flat_map(|r| stages(r, false).unwrap()).collect();
            let unique: std::collections::BTreeSet<_> = assigned.iter().copied().collect();
            assert_eq!(assigned.len(), unique.len());
            let expected: std::collections::BTreeSet<_> = stages("mixed", false)
                .unwrap()
                .into_iter()
                .chain(["clean_chunk", "separate_audio", "download"])
                .collect();
            assert_eq!(unique, expected);
            if clean == 2 {
                assert!(pools(Some(&env["PGRUST_POOLS"]), 1).is_err());
            }
        }
    }
    #[test]
    fn resource_admission_boundaries() {
        let mut r = Resources {
            online: true,
            free_disk_mb: 2049,
            min_disk_mb: 1024,
            local_free_bytes: 1073741824,
            affinity_cores: 4,
            cpu_millis: 2000,
            load: 1.69,
            available_kib: 2048 * 1024,
            gpu: vec![(2048, 84)],
        };
        assert!(admits(&r, 2048, Some(2048)));
        r.load = 1.7;
        assert!(!admits(&r, 2048, Some(2048)));
        r.load = f64::NAN;
        assert!(!admits(&r, 2048, None));
        r.load = 0.0;
        r.available_kib -= 1;
        assert!(!admits(&r, 2048, None));
        r.available_kib += 1;
        r.gpu[0].1 = 85;
        assert!(!admits(&r, 2048, Some(2048)));
        assert!(admits(&r, 2048, None));
        r.local_free_bytes -= 1;
        assert!(!admits(&r, 2048, None));
        r.local_free_bytes += 1;
        r.free_disk_mb = r.min_disk_mb;
        assert!(!admits(&r, 2048, None));
    }
}

/// Resolve the boot UUID before spawning children. Errors never contain environment values.
pub fn boot_id(e: &mut Env) -> Result<uuid::Uuid, String> {
    let raw = match e.get("PGRUST_NODE_BOOT_ID").filter(|v| !v.is_empty()) {
        Some(v) => v.clone(),
        None => std::fs::read_to_string("/proc/sys/kernel/random/boot_id")
            .map_err(|_| "boot ID unavailable")?
            .trim()
            .to_owned(),
    };
    let id = uuid::Uuid::parse_str(&raw).map_err(|_| "invalid boot UUID")?;
    e.insert("PGRUST_NODE_BOOT_ID".into(), id.to_string());
    Ok(id)
}
/// Canonical worker identity; callers must also check the controller row node_id.
pub fn worker_slot(node: &str, role: &str, worker: &str) -> Option<usize> {
    let suffix = worker.strip_prefix(&format!("{node}-{role}-"))?;
    if suffix.is_empty()
        || !suffix.bytes().all(|b| b.is_ascii_digit())
        || (suffix.len() > 1 && suffix.starts_with('0'))
    {
        return None;
    }
    suffix.parse().ok()
}
#[cfg(test)]
mod identity_tests {
    use super::*;
    #[test]
    fn identity_and_boot() {
        assert_eq!(worker_slot("n", "tts", "n-tts-0"), Some(0));
        assert_eq!(worker_slot("n", "tts", "n-tts-01"), None);
        let mut e = Env::from([("PGRUST_NODE_BOOT_ID".into(), "bad".into())]);
        assert!(boot_id(&mut e).is_err());
    }
}
