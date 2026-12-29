use crate::native_policy::*;
use std::path::{Component, Path};
fn err<T>() -> Result<T, String> {
    Err("native preflight failed".into())
}
fn access(p: &Path, write: bool, execute: bool) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt;
        let Ok(c) = std::ffi::CString::new(p.as_os_str().as_bytes()) else {
            return false;
        };
        unsafe {
            unsafe extern "C" {
                fn access(p: *const std::ffi::c_char, m: i32) -> i32;
            }
            access(
                c.as_ptr(),
                (if write { 2 } else { 0 }) | (if execute { 1 } else { 0 }),
            ) == 0
        }
    }
    #[cfg(not(unix))]
    {
        let _ = execute;
        p.metadata()
            .is_ok_and(|m| !write || !m.permissions().readonly())
    }
}
pub fn separator(e: &Env) -> Result<(), String> {
    if get(e, "PGRUST_SEP_DEVICE", "") != "cpu" {
        return Ok(());
    }
    let preset = get(
        e,
        "PGRUST_SEP_PRESET",
        if get(e, "PGRUST_POOL_PROFILE", "").is_empty() {
            "tiger-dnr"
        } else {
            "tiger-onnx"
        },
    );
    let p = Path::new(get(e, "PGRUST_SEP_BIN", ""));
    let name = p.file_name().and_then(|x| x.to_str()).unwrap_or("");
    if !match preset {
        "tiger-onnx" => name == "sep_tiger.py",
        "htdemucs" => name == "htdemucs.py",
        "tiger-dnr" => ["sep_charon_bin", "sep_charon_bin.exe"].contains(&name),
        _ => false,
    } {
        return err();
    }
    if cfg!(target_os = "linux")
        && preset == "tiger-onnx"
        && !(p.is_absolute() && p.is_file() && access(p, false, true))
    {
        return err();
    }
    Ok(())
}
pub fn shared_tts(e: &Env, initialize: bool) -> Result<(), String> {
    let Some(limit) = e.get("PGRUST_TTS_SHARED_MAX_IN_FLIGHT") else {
        return Ok(());
    };
    if !["1", "2", "3", "4", "5", "6"].contains(&limit.as_str()) {
        return err();
    }
    let raw = get(e, "PGRUST_TTS_SHARED_LOCK_DIR", "");
    let p = Path::new(raw);
    if !p.is_absolute()
        || raw.trim() != raw
        || raw.starts_with("//")
        || raw.starts_with("\\")
        || p.components().any(|c| c == Component::ParentDir)
    {
        return err();
    }
    if initialize {
        #[allow(unused_mut)] // DirBuilderExt::mode requires mutability only on Unix.
        let mut b = std::fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            b.mode(0o700);
        }
        if let Err(x) = b.create(p) {
            if x.kind() != std::io::ErrorKind::AlreadyExists {
                return err();
            }
        }
    }
    let m = std::fs::symlink_metadata(p).map_err(|_| "TTS directory unavailable")?;
    if !m.is_dir() || !access(p, true, true) {
        return err();
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        unsafe extern "C" {
            fn geteuid() -> u32;
        }
        if m.uid() != unsafe { geteuid() } || m.mode() & 0o7777 != 0o700 {
            return err();
        }
    }
    Ok(())
}
pub fn mounts(e: &Env) -> Result<(), String> {
    let root = Path::new(get(e, "PGRUST_ARTIFACT_ROOT", ""));
    let source = Path::new(get(e, "PGRUST_SOURCE_ROOT", ""));
    if !(root.is_absolute()
        && root.is_dir()
        && access(root, true, false)
        && source.is_absolute()
        && source.is_dir())
    {
        return err();
    }
    if let Some(id) = e.get("PGRUST_ARTIFACT_VOLUME_ID").filter(|s| !s.is_empty()) {
        let expected = uuid::Uuid::parse_str(id).map_err(|_| "invalid volume UUID")?;
        let p = root.join(".pgrust-volume-id");
        use std::io::Read;
        let mut options = std::fs::OpenOptions::new();
        options.read(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
        }
        #[cfg(windows)]
        {
            use std::os::windows::fs::OpenOptionsExt;
            options.custom_flags(0x00200000); // FILE_FLAG_OPEN_REPARSE_POINT
        }
        let file = options.open(&p).map_err(|_| "missing volume marker")?;
        let m = file.metadata().map_err(|_| "unreadable volume marker")?;
        #[cfg(windows)]
        {
            use std::os::windows::fs::MetadataExt;
            if m.file_attributes() & 0x400 != 0 {
                return err();
            }
        }
        if expected.is_nil() || !m.is_file() || m.len() > 64 {
            return err();
        }
        let mut text = String::new();
        file.take(65)
            .read_to_string(&mut text)
            .map_err(|_| "unreadable volume marker")?;
        if text.len() > 64 {
            return err();
        }
        if uuid::Uuid::parse_str(text.trim()).ok() != Some(expected) {
            return err();
        }
    }
    Ok(())
}
pub fn specialized() -> Pools {
    [
        ("job_init", [0, 1, 2]),
        ("download", [0, 2, 4]),
        ("watermark", [0, 2, 4]),
        ("audio_chunk", [0, 2, 4]),
        ("stt", [0, 2, 4]),
        ("translate", [0, 6, 12]),
        ("tts", [0, 3, 6]),
        ("clean_chunk", [0, 1, 1]),
        ("separate_audio", [0, 1, 1]),
        ("overlay_chunk", [0, 2, 4]),
        ("final_concat", [0, 1, 2]),
        ("thumbnail", [0, 1, 2]),
    ]
    .into_iter()
    .map(|(r, b)| (r.into(), b))
    .collect()
}
pub fn validate(e: &mut Env, initialize: bool) -> Result<Pools, String> {
    credentials_origin(e)?;
    mounts(e)?;
    if !["0", "1"].contains(&get(e, "PGRUST_AUTOSCALE", "0")) {
        return err();
    }
    let d = devices(e)?;
    separator(e)?;
    let special = !get(e, "PGRUST_POOL_PROFILE", "").is_empty();
    let p = if special {
        if get(e, "PGRUST_POOL_PROFILE", "") != "specialized-24"
            || get(e, "PGRUST_AUTOSCALE", "0") == "1"
            || !get(e, "PGRUST_POOLS", "").is_empty()
        {
            return err();
        }
        for (k, v) in [
            ("PGRUST_AUTOSCALE", "0"),
            ("PGRUST_GPU_GUARD", "1"),
            ("PGRUST_TTS_MAX_IN_FLIGHT", "1"),
            ("CUDA_DEVICE_ORDER", "PCI_BUS_ID"),
        ] {
            if e.entry(k.into()).or_insert(v.into()) != v {
                return err();
            }
        }
        for (k, v) in [
            ("PGRUST_GPU_MIN_FREE_MB", "2048"),
            ("PGRUST_GPU_RESERVE_MB", "4096"),
        ] {
            let s = e.entry(k.into()).or_insert(v.into());
            if s.is_empty()
                || s.len() > 9
                || s.starts_with('0')
                || !s.bytes().all(|b| b.is_ascii_digit())
            {
                return err();
            }
        }
        let lock = e
            .entry("PGRUST_GPU_LOCK_DIR".into())
            .or_insert("/var/lib/autoreup-worker".into())
            .clone();
        let l = Path::new(&lock);
        if !l.is_absolute() || !l.is_dir() || !access(l, true, true) {
            return err();
        }
        e.entry("PGRUST_LAMA_DEVICE".into()).or_insert(d[0].clone());
        if e.entry("PGRUST_SEP_PRESET".into())
            .or_insert("tiger-onnx".into())
            == "tiger-onnx"
        {
            let s = e.entry("PGRUST_SEP_DEVICE".into()).or_insert("0".into());
            if s != "cpu" && !ordinal(s) {
                return err();
            }
        }
        e.entry("PGRUST_TTS_SHARED_MAX_IN_FLIGHT".into())
            .or_insert("1".into());
        e.entry("PGRUST_TTS_SHARED_LOCK_DIR".into())
            .or_insert(l.join("tts").to_string_lossy().into());
        specialized()
    } else {
        pools(e.get("PGRUST_POOLS").map(String::as_str), d.len())?
    };
    if !special && get(e, "PGRUST_AUTOSCALE", "0") == "1" && !p.values().any(|b| b[0] > 0) {
        return err();
    }
    separator(e)?;
    shared_tts(e, initialize)?;
    Ok(p)
}
pub fn validate_status(e: &Env, data: &Value) -> Result<(), String> {
    if !data.is_object()
        || !data["draining"].is_boolean()
        || !data["low_disk"].is_boolean()
        || ["queues", "workers", "nodes", "scale"]
            .iter()
            .any(|k| !data[k].is_array())
    {
        return err();
    }
    for row in data["queues"].as_array().unwrap() {
        if !row["stage"].is_string() || row["runnable"].as_u64().is_none() {
            return err();
        }
    }
    for row in data["workers"].as_array().unwrap() {
        if !row["node_id"].is_string()
            || !row["worker_id"].is_string()
            || !row["online"].is_boolean()
            || row["leased"].as_u64().is_none()
        {
            return err();
        }
    }
    for row in data["nodes"].as_array().unwrap() {
        if !row["node_id"].is_string()
            || !row["online"].is_boolean()
            || ["free_disk_mb", "min_disk_headroom_mb", "total_cpu_millis"]
                .iter()
                .any(|k| row[k].as_u64().is_none())
        {
            return err();
        }
    }
    for row in data["scale"].as_array().unwrap() {
        if !row["node_id"].is_string()
            || !row["stage"].is_string()
            || row["desired"].as_i64().is_none()
        {
            return err();
        }
    }
    let profile = get(e, "PGRUST_POOL_PROFILE", "");
    if !(data["pool_profile"].is_null() || data["pool_profile"].is_string())
        || data["pool_profile"].as_str().unwrap_or("") != profile
    {
        return err();
    }
    if !profile.is_empty() {
        let p = specialized();
        let roles: BTreeMap<_, _> = p
            .keys()
            .map(|r| (r.clone(), stages(r, true).unwrap()))
            .collect();
        if data["pool_node_id"].as_str() != e.get("PGRUST_NODE_ID").map(String::as_str)
            || data["pool_bounds"] != serde_json::to_value(p).unwrap()
            || data["pool_stages"] != serde_json::to_value(roles).unwrap()
            || data["autoscale"] != false
        {
            return err();
        }
    }
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn fixture_preflight() {
        let dir = std::env::temp_dir().join(format!("native-policy-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut e = Env::from([
            ("PGRUST_ARTIFACT_ROOT".into(), dir.to_string_lossy().into()),
            ("PGRUST_SOURCE_ROOT".into(), dir.to_string_lossy().into()),
        ]);
        assert!(mounts(&e).is_ok());
        e.insert(
            "PGRUST_ARTIFACT_VOLUME_ID".into(),
            "12345678-1234-1234-1234-123456789abc".into(),
        );
        assert!(mounts(&e).is_err());
        std::fs::write(
            dir.join(".pgrust-volume-id"),
            &e["PGRUST_ARTIFACT_VOLUME_ID"],
        )
        .unwrap();
        assert!(mounts(&e).is_ok());
        std::fs::write(dir.join(".pgrust-volume-id"), "wrong").unwrap();
        assert!(mounts(&e).is_err());
        std::fs::remove_dir_all(dir).unwrap();
    }
    #[test]
    fn status_fixture() {
        let e = Env::new();
        let mut v = serde_json::json!({"draining":false,"low_disk":false,"queues":[],"workers":[],"nodes":[],"scale":[]});
        assert!(validate_status(&e, &v).is_ok());
        v["draining"] = 0.into();
        assert!(validate_status(&e, &v).is_err());
    }
    #[test]
    fn malformed_records_freeze() {
        let base = serde_json::json!({"draining":false,"low_disk":false,"queues":[],"workers":[],"nodes":[],"scale":[]});
        for key in ["queues", "workers", "nodes", "scale"] {
            for bad in [
                Value::Null,
                serde_json::json!({}),
                serde_json::json!({"node_id":true}),
            ] {
                let mut v = base.clone();
                v[key] = serde_json::json!([bad]);
                assert!(validate_status(&Env::new(), &v).is_err(), "{key}");
            }
        }
    }
    #[test]
    fn numeric_and_boolean_types_are_strict() {
        let base = serde_json::json!({"draining":false,"low_disk":false,"queues":[{"stage":"tts","runnable":1}],"workers":[{"node_id":"n","worker_id":"n-tts-0","online":true,"leased":0}],"nodes":[{"node_id":"n","online":true,"free_disk_mb":2000,"min_disk_headroom_mb":1000,"total_cpu_millis":4000}],"scale":[]});
        assert!(validate_status(&Env::new(), &base).is_ok());
        for (array, field, bad) in [
            ("queues", "runnable", serde_json::json!(true)),
            ("workers", "online", serde_json::json!(1)),
            ("workers", "leased", serde_json::json!(-1)),
            ("nodes", "total_cpu_millis", Value::Null),
        ] {
            let mut v = base.clone();
            v[array][0][field] = bad;
            assert!(validate_status(&Env::new(), &v).is_err());
        }
    }
    #[test]
    fn native_profile_defaults_are_validated() {
        let dir = std::env::temp_dir().join(format!(
            "profile-{}-{}",
            std::process::id(),
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let mut e = Env::from([
            ("PGRUST_NODE_ID".into(), "fixture".into()),
            ("PGRUST_WORKER_TOKEN".into(), "a".repeat(64)),
            ("PGRUST_CONTROL_PLANE_URL".into(), "http://localhost".into()),
            ("PGRUST_ARTIFACT_ROOT".into(), dir.to_string_lossy().into()),
            ("PGRUST_SOURCE_ROOT".into(), dir.to_string_lossy().into()),
        ]);
        assert_eq!(validate(&mut e, false).unwrap()["mixed"], [1, 2, 4]);
        e.insert("PGRUST_POOL_PROFILE".into(), "specialized-24".into());
        e.insert("PGRUST_GPU_LOCK_DIR".into(), dir.to_string_lossy().into());
        assert_eq!(
            validate(&mut e, true)
                .unwrap()
                .values()
                .map(|b| b[1])
                .sum::<usize>(),
            24
        );
        assert_eq!(e["PGRUST_SEP_PRESET"], "tiger-onnx");
        e.insert("PGRUST_AUTOSCALE".into(), "1".into());
        assert!(validate(&mut e, false).is_err());
        std::fs::remove_dir_all(dir).unwrap();
    }
    #[cfg(unix)]
    #[test]
    fn marker_symlink_is_rejected() {
        let dir = std::env::temp_dir().join(format!("marker-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let id = uuid::Uuid::new_v4().to_string();
        let e = Env::from([
            ("PGRUST_ARTIFACT_ROOT".into(), dir.to_string_lossy().into()),
            ("PGRUST_SOURCE_ROOT".into(), dir.to_string_lossy().into()),
            ("PGRUST_ARTIFACT_VOLUME_ID".into(), id.clone()),
        ]);
        let marker = dir.join(".pgrust-volume-id");
        assert!(mounts(&e).is_err());
        assert!(!marker.exists());
        std::fs::write(dir.join("target"), &id).unwrap();
        std::os::unix::fs::symlink(dir.join("target"), &marker).unwrap();
        assert!(mounts(&e).is_err());
        std::fs::remove_file(&marker).unwrap();
        std::fs::write(&marker, "x".repeat(65)).unwrap();
        assert!(mounts(&e).is_err());
        std::fs::write(&marker, id).unwrap();
        assert!(mounts(&e).is_ok());
        std::fs::remove_dir_all(dir).unwrap();
    }
    #[test]
    fn separator_fixture() {
        let mut e = Env::from([
            ("PGRUST_SEP_DEVICE".into(), "cpu".into()),
            ("PGRUST_SEP_BIN".into(), "sep_charon_bin".into()),
        ]);
        assert!(separator(&e).is_ok());
        e.insert("PGRUST_SEP_PRESET".into(), "htdemucs".into());
        assert!(separator(&e).is_err());
    }
}

use serde_json::Value;
use std::collections::BTreeMap;
