//! Optional local admission for CUDA inference. All workers sharing GPUs must
//! share the same lock directory (including across container mounts).
#[path = "../../gpu_device.rs"]
mod gpu_device;
use super::{MediaWorkerConfig, WorkerConfig};
use ai_engines::separation::SeparationPreset;
use gpu_device::*;
use std::{
    collections::HashMap,
    env,
    fs::File,
    path::{Path, PathBuf},
    time::Duration,
};

type Candidates = HashMap<String, Result<std::sync::Arc<File>, LockFailure>>;

#[derive(Clone)]
pub(super) struct Permit {
    _lock: std::sync::Arc<File>,
    inventory: std::sync::Arc<[Gpu]>,
    id: String,
    minimum: u64,
}

impl Permit {
    pub(super) async fn recheck(self) -> Result<(), super::WorkerExecError> {
        self.validate(&probe().await.unwrap_or_default())
    }

    fn validate(&self, current: &[Gpu]) -> Result<(), super::WorkerExecError> {
        let free = current
            .iter()
            .find(|g| g.id == self.id && self.minimum <= g.total as u64)
            .and_then(|g| g.free);
        let msg = if !same_inventory(&self.inventory, current) {
            "GPU inventory changed or unavailable before launch".into()
        } else if let Some(free) = free {
            if free >= self.minimum {
                return Ok(());
            }
            return Err(super::WorkerExecError::GpuBusy {
                msg: format!(
                    "low VRAM before launch free={free} MiB required={} MiB",
                    self.minimum
                ),
            });
        } else {
            "missing VRAM telemetry before launch".into()
        };
        Err(super::WorkerExecError::Transient {
            code: "gpu_admission",
            msg,
        })
    }
}

pub(super) struct Guard {
    denials: HashMap<String, &'static str>,
    retry: Option<std::time::Instant>,
    warning: Option<std::time::Instant>,
    devices: HashMap<String, Option<usize>>,
    threshold: Option<u64>,
    dir: PathBuf,
    mask: Option<String>,
    pci_order: bool,
}

impl Guard {
    pub(super) fn new(cfg: &MediaWorkerConfig, worker: &WorkerConfig) -> Self {
        Self::configured(cfg, worker, &setting("PGRUST_GPU_GUARD", "0"))
    }

    fn configured(cfg: &MediaWorkerConfig, worker: &WorkerConfig, enabled: &str) -> Self {
        let sep = setting(
            "PGRUST_SEP_DEVICE",
            if cfg.sep_preset == SeparationPreset::TigerOnnx
                || cfg.sep_bin.as_deref().and_then(|s| Path::new(s).file_stem())
                    .and_then(|s| s.to_str())
                    .is_some_and(|s| s.eq_ignore_ascii_case("sep_stem_bin"))
            {
                "0"
            } else {
                "cpu"
            },
        );
        Self::with_separator(cfg, worker, enabled, &sep)
    }
    fn with_separator(
        cfg: &MediaWorkerConfig,
        worker: &WorkerConfig,
        enabled: &str,
        sep: &str,
    ) -> Self {
        let mut devices = HashMap::new();
        if enabled != "0" {
            for stage in &worker.stages {
                let ordinal = match stage.as_str() {
                    "clean_chunk" | "overlay_chunk" | "watermark"
                        if cfg.lama_gpu_enabled
                            && cfg.lama_bin.is_some()
                            && cfg.lama_model.is_some() =>
                    {
                        setting("PGRUST_LAMA_DEVICE", "0").parse().ok()
                    }
                    "separate_audio" if cfg.sep_bin.is_some() => {
                        let stem = cfg
                            .sep_bin
                            .as_deref()
                            .and_then(|p| Path::new(p).file_stem())
                            .and_then(|v| v.to_str())
                            .unwrap_or_default()
                            .to_ascii_lowercase();
                        match cfg.sep_preset {
                            _ if sep == "cpu" && cfg.supports_cpu_separator() => continue,
                            _ if sep == "cpu" => None,
                            _ if stem == "sep_stem_bin" => Some(0),
                            _ if stem == "sep_tiger"
                                && cfg.sep_preset != SeparationPreset::TigerOnnx =>
                            {
                                None
                            }
                            _ if stem == "htdemucs"
                                && cfg.sep_preset != SeparationPreset::DemucsHtDemucs =>
                            {
                                None
                            }
                            SeparationPreset::TigerOnnx => sep.parse().ok(),
                            SeparationPreset::CharonTigerDnr | SeparationPreset::CharonHtDemucs => {
                                if cfg.supports_cpu_separator() {
                                    continue;
                                }
                                None
                            }
                            SeparationPreset::DemucsHtDemucs => {
                                if sep == "cuda" {
                                    Some(0)
                                } else {
                                    sep.strip_prefix("cuda:").and_then(|v| v.parse().ok())
                                }
                            }
                            _ => Some(0),
                        }
                    }
                    "stt"
                        if cfg.stt_bin.is_some()
                            && !cfg.stt_provider.eq_ignore_ascii_case("cpu") =>
                    {
                        cfg.stt_provider.eq_ignore_ascii_case("cuda").then_some(0)
                    }
                    _ => continue,
                };
                devices.insert(stage.clone(), ordinal);
            }
        }
        Self {
            denials: HashMap::new(),
            retry: None,
            warning: None,
            devices,
            threshold: if enabled == "1" {
                threshold(
                    &setting("PGRUST_GPU_MIN_FREE_MB", "2048"),
                    &setting("PGRUST_GPU_RESERVE_MB", "1024"),
                )
            } else {
                None
            },
            dir: env::var_os("PGRUST_GPU_LOCK_DIR")
                .map(PathBuf::from)
                .unwrap_or_else(env::temp_dir),
            mask: env::var_os("CUDA_VISIBLE_DEVICES").map(|v| v.to_string_lossy().into_owned()),
            pci_order: setting("CUDA_DEVICE_ORDER", "") == "PCI_BUS_ID",
        }
    }

    pub(super) fn denial_reason(&self, stage: &str) -> Option<&'static str> {
        self.denials.get(stage).copied()
    }
    pub(super) fn late_refusal(&self, stage: &str) -> super::WorkerExecError {
        let reason = self.denial_reason(stage).unwrap_or("missing GPU permit");
        let msg = format!("GPU admission failed for {stage} ({reason})");
        match reason {
            "gpu_busy" | "gpu_memory" => super::WorkerExecError::GpuBusy { msg },
            _ => super::WorkerExecError::Transient {
                code: "gpu_admission",
                msg,
            },
        }
    }
    fn mark_backoff(&mut self) {
        for stage in self.devices.keys() {
            self.denials.entry(stage.clone()).or_insert("retry_backoff");
        }
    }
    pub(super) fn yield_unused(&mut self) {
        if !self.devices.is_empty() && self.retry.is_none_or(|t| std::time::Instant::now() >= t) {
            self.denials.clear();
            self.mark_backoff();
            self.retry = Some(
                std::time::Instant::now()
                    + Duration::from_millis(120 + u64::from(uuid::Uuid::new_v4().as_bytes()[0])),
            );
        }
    }
    pub(super) fn requires(&self, stage: &str) -> bool {
        self.devices.contains_key(stage)
    }
    pub(super) async fn admit(
        &mut self,
        worker: &WorkerConfig,
    ) -> (WorkerConfig, HashMap<String, Permit>) {
        if self.devices.is_empty() {
            return (worker.clone(), HashMap::new());
        }
        if self.retry.is_some_and(|t| std::time::Instant::now() < t) {
            self.mark_backoff();
            return self.filter(worker, &HashMap::new(), &[]);
        }
        let first = probe().await.unwrap_or_default();
        let locks = self.lock_candidates(&first);
        // Read again under lock. A previous holder may have started or completed
        // work between initial device discovery and acquisition.
        let current = if !locks.values().any(Result::is_ok) {
            first.clone()
        } else {
            probe().await.unwrap_or_default()
        };
        self.finish_probe(worker, locks, &first, &current)
    }
    fn finish_probe(
        &mut self,
        worker: &WorkerConfig,
        mut locks: Candidates,
        first: &[Gpu],
        current: &[Gpu],
    ) -> (WorkerConfig, HashMap<String, Permit>) {
        let stable = same_inventory(first, current);
        if !stable {
            locks.clear();
        }
        let result = self.filter(worker, &locks, current);
        self.retry = None;
        self.denials.clear();
        // Keep CPU claims flowing without hammering telemetry or competing for busy locks.
        if result.1.len() != self.devices.len() {
            self.retry = Some(
                std::time::Instant::now()
                    + Duration::from_millis(500 + u64::from(uuid::Uuid::new_v4().as_bytes()[0])),
            );
        }
        let warn = self.retry.is_some()
            && self
                .warning
                .is_none_or(|t| t.elapsed() >= Duration::from_secs(30));
        if warn {
            self.warning = Some(std::time::Instant::now());
        }
        for (stage, n) in &self.devices {
            if result.1.contains_key(stage) {
                continue;
            }
            let (code, reason) = self
                .check(first, *n)
                .and_then(|_| self.check(current, *n))
                .map_or_else(
                    |error| error,
                    |gpu| match locks.get(&gpu.id) {
                        _ if !stable => ("gpu_inventory", "GPU inventory changed".into()),
                        Some(Err(LockFailure::Busy)) => ("gpu_busy", "GPU lock busy".into()),
                        _ => ("gpu_unavailable", "GPU lock unavailable".into()),
                    },
                );
            self.denials.insert(stage.clone(), code);
            if warn {
                eprintln!(
                    "[{}] GPU admission blocked stage={stage} ordinal={n:?} {reason}",
                    worker.worker_id
                );
            }
        }
        result
    }

    fn lock_candidates(&self, readings: &[Gpu]) -> Candidates {
        let mut locks = HashMap::new();
        for ordinal in self.devices.values().flatten() {
            if let Some(gpu) = self.eligible(readings, *ordinal) {
                locks.entry(gpu.id.clone()).or_insert_with(|| {
                    try_device_lock(&self.dir, &gpu.id).map(std::sync::Arc::new)
                });
            }
        }
        locks
    }

    fn eligible<'a>(&self, readings: &'a [Gpu], ordinal: usize) -> Option<&'a Gpu> {
        // Never assume CUDA's default FASTEST_FIRST order equals NVML order.
        self.check(readings, Some(ordinal)).ok()
    }
    fn check<'a>(
        &self,
        cards: &'a [Gpu],
        n: Option<usize>,
    ) -> Result<&'a Gpu, (&'static str, String)> {
        let (Some(n), Some(required)) = (n, self.threshold) else {
            return Err(("gpu_config", "invalid GPU settings".into()));
        };
        if cards.is_empty() {
            return Err(("gpu_probe", "missing NVIDIA telemetry".into()));
        }
        let g = visible(cards, self.mask.as_deref(), self.pci_order)
            .and_then(|v| v.get(n).copied())
            .ok_or_else(|| {
                (
                    "gpu_unavailable",
                    "ambiguous CUDA order, mask or missing device".to_string(),
                )
            })?;
        let free = g
            .free
            .ok_or_else(|| ("gpu_probe", "missing VRAM telemetry".to_string()))?;
        if required > g.total as u64 {
            return Err(("gpu_config", "required VRAM exceeds device capacity".into()));
        }
        if free < required {
            return Err((
                "gpu_memory",
                format!("low VRAM free={free} MiB required={required} MiB"),
            ));
        }
        Ok(g)
    }
    fn inventory(&self, cards: &[Gpu]) -> Option<(Vec<serde_json::Value>, Inventory)> {
        let mut rows = vec![];
        let map = mapping(cards, self.mask.as_deref(), self.pci_order)?;
        for g in visible(cards, self.mask.as_deref(), self.pci_order)? {
            rows.push(serde_json::json!({"index":g.index,"device_id":g.id,"name":g.name,"vram_mb":g.total}));
        }
        Some((rows, map))
    }
    pub(super) async fn refresh(&self) -> (Vec<serde_json::Value>, Inventory) {
        probe()
            .await
            .and_then(|cards| self.inventory(&cards))
            .unwrap_or_default()
    }

    fn filter(
        &self,
        worker: &WorkerConfig,
        locks: &Candidates,
        current: &[Gpu],
    ) -> (WorkerConfig, HashMap<String, Permit>) {
        let mut cfg = worker.clone();
        cfg.max_tasks = 1;
        let mut permits = HashMap::new();
        cfg.stages.retain(|stage| {
            let Some(ordinal) = self.devices.get(stage) else {
                return true;
            };
            let Some(gpu) = ordinal.and_then(|n| self.eligible(current, n)) else {
                return false;
            };
            let Some(Ok(file)) = locks.get(&gpu.id) else {
                return false;
            };
            permits.insert(
                stage.clone(),
                Permit {
                    _lock: file.clone(),
                    inventory: current.into(),
                    id: gpu.id.clone(),
                    minimum: self.threshold.expect("eligible GPU has a threshold"),
                },
            );
            true
        });
        (cfg, permits)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const A: &str = "GPU-11111111-1111-1111-1111-111111111111";
    const B: &str = "GPU-22222222-2222-2222-2222-222222222222";
    fn cards(free: &str) -> Vec<Gpu> {
        parse(&format!(
            "00000000:65:00.0, {B}, 8000,0,second,24576
00000000:01:00.0, {A}, {free},1,first,24576"
        ))
        .unwrap()
    }
    fn guard() -> Guard {
        Guard {
            denials: HashMap::new(),
            retry: None,
            warning: None,
            devices: HashMap::from([
                ("clean_chunk".into(), Some(0)),
                ("separate_audio".into(), Some(1)),
            ]),
            threshold: threshold("2048", "1024"),
            dir: env::temp_dir().join(uuid::Uuid::new_v4().to_string()),
            mask: None,
            pci_order: true,
        }
    }
    #[test]
    fn stage_selection() {
        let mut cfg = MediaWorkerConfig::new(PathBuf::new(), PathBuf::new());
        cfg.lama_gpu_enabled = true;
        cfg.lama_bin = Some("lama".into());
        cfg.lama_model = Some("model".into());
        cfg.sep_bin = Some("sep".into());
        cfg.sep_preset = SeparationPreset::TigerOnnx;
        cfg.stt_bin = Some("speech".into());
        cfg.stt_provider = "cuda".into();
        let w = WorkerConfig::new(
            "test",
            &[
                "clean_chunk",
                "overlay_chunk",
                "watermark",
                "separate_audio",
                "stt",
                "tts",
                "metadata",
            ],
        );
        let mut disabled = Guard::configured(&cfg, &w, "0");
        disabled.yield_unused();
        assert!(disabled.devices.is_empty());
        assert_eq!(disabled.denial_reason("stt"), None);
        let g = Guard::configured(&cfg, &w, "1");
        assert_eq!(
            g.filter(&w, &HashMap::new(), &[]).0.stages,
            ["tts", "metadata"]
        );
        cfg.lama_gpu_enabled = false;
        cfg.sep_bin = Some("sep_charon_bin".into());
        cfg.sep_preset = SeparationPreset::CharonTigerDnr;
        cfg.stt_provider = "cpu".into();
        assert!(Guard::configured(&cfg, &w, "1").devices.is_empty());
        cfg.sep_bin = Some("sep_stem_bin.exe".into());
        assert!(Guard::configured(&cfg, &w, "1").requires("separate_audio"));
        cfg.sep_bin = None;
        assert!(Guard::configured(&cfg, &w, "1").devices.is_empty());
    }
    #[test]
    fn separator_devices() {
        let mut cfg = MediaWorkerConfig::new(PathBuf::new(), PathBuf::new());
        let w = WorkerConfig::new("test", &["separate_audio"]);
        cfg.sep_bin = Some("htdemucs.py".into());
        cfg.sep_preset = SeparationPreset::DemucsHtDemucs;
        let device = |cfg: &MediaWorkerConfig, sep| {
            Guard::with_separator(cfg, &w, "1", sep)
                .devices
                .get("separate_audio")
                .copied()
        };
        assert_eq!(device(&cfg, "cpu"), None);
        assert_eq!(device(&cfg, "cuda:2"), Some(Some(2)));
        assert_eq!(device(&cfg, "0"), Some(None));
        cfg.sep_bin = Some("sep_tiger.py".into());
        assert_eq!(device(&cfg, "cpu"), Some(None));
        cfg.sep_preset = SeparationPreset::TigerOnnx;
        assert_eq!(device(&cfg, "cpu"), None);
        assert_eq!(device(&cfg, "0"), Some(Some(0)));
        assert_eq!(device(&cfg, "1"), Some(Some(1)));
        cfg.sep_bin = Some("wrapper".into());
        assert_eq!(device(&cfg, "cpu"), Some(None));
        assert_eq!(device(&cfg, "1"), Some(Some(1)));
        for preset in [SeparationPreset::CharonTigerDnr, SeparationPreset::CharonHtDemucs] {
            cfg.sep_preset = preset;
            cfg.sep_bin = Some("unknown".into());
            assert_eq!(device(&cfg, "cpu"), Some(None));
            assert_eq!(device(&cfg, "1"), Some(None));
            cfg.sep_bin = Some("sep_charon_bin.exe".into());
            assert_eq!(device(&cfg, "cpu"), None);
        }
    }
    #[tokio::test]
    async fn cpu_claims_during_backoff() {
        let mut g = guard();
        g.retry = Some(std::time::Instant::now() + Duration::from_secs(60));
        let w = WorkerConfig::new("test", &["separate_audio", "metadata"]);
        assert_eq!(g.admit(&w).await.0.stages, ["metadata"]);
    }
    #[test]
    fn per_device_and_order() {
        let mut g = guard();
        let c = cards("3071");
        assert_eq!(
            g.inventory(&c)
                .unwrap()
                .1
                .into_iter()
                .map(|(k, v)| (k, v.0))
                .collect::<HashMap<_, _>>(),
            HashMap::from([(1, 0), (0, 1)])
        );
        for mask in ["0", A] {
            g.mask = Some(mask.into());
            assert_eq!(
                g.inventory(&c)
                    .unwrap()
                    .1
                    .into_iter()
                    .map(|(k, v)| (k, v.0))
                    .collect::<HashMap<_, _>>(),
                HashMap::from([(1, 0)])
            );
        }
        for mask in ["0,0", "+0", "0,1,2", "", "GPU-111", &format!("{A},1")] {
            g.mask = Some(mask.into());
            assert!(g.inventory(&c).is_none());
        }
        g.mask = None;
        assert!(g.check(&c, Some(0)).err().unwrap().1.contains("low VRAM"));
        assert!(g.check(&[], Some(0)).err().unwrap().1.contains("telemetry"));
        assert!(g.eligible(&c, 0).is_none());
        assert_eq!(g.eligible(&c, 1).unwrap().id, B);
        assert!(g.eligible(&cards("N/A"), 0).is_none());
        assert!(g.eligible(&[], 0).is_none());
        g.pci_order = false;
        assert!(g.eligible(&c, 1).is_none());
        g.mask = Some(B.into());
        assert_eq!(g.eligible(&c, 0).unwrap().id, B);
        g.mask = Some("1".into());
        assert!(g.eligible(&c, 0).is_none());
        assert!(parse("bad").is_none());
        assert!(threshold("0", "1").is_none());
        assert!(threshold(&u64::MAX.to_string(), "1").is_none());
    }
    #[tokio::test]
    async fn denial_recovery_and_yield() {
        let mut g = guard();
        std::fs::create_dir(&g.dir).unwrap();
        let w = WorkerConfig::new("test", &["clean_chunk", "separate_audio", "download"]);
        let c = cards("4096");
        let held = lock(&g.dir, B).unwrap();
        g.finish_probe(&w, g.lock_candidates(&c), &c, &cards("100"));
        g.retry = Some(std::time::Instant::now() + Duration::from_secs(60));
        assert_eq!(g.admit(&w).await.0.stages, ["download"]);
        assert_eq!(g.denial_reason("clean_chunk"), Some("gpu_memory"));
        assert_eq!(g.denial_reason("separate_audio"), Some("gpu_busy"));
        for stage in ["clean_chunk", "separate_audio"] {
            let err = g.late_refusal(stage);
            assert_eq!(err.kind_str(), "nvenc_capacity");
            assert_eq!(err.code_str(), "gpu_busy");
        }
        let (cfg, _) = g.finish_probe(&w, g.lock_candidates(&c), &c, &c);
        assert_eq!(cfg.stages, ["clean_chunk", "download"]);
        assert_eq!(g.denial_reason("clean_chunk"), None);
        g.retry = Some(std::time::Instant::now() + Duration::from_secs(60));
        g.admit(&w).await;
        assert_eq!(g.denial_reason("clean_chunk"), Some("retry_backoff"));
        assert_eq!(g.denial_reason("separate_audio"), Some("gpu_busy"));
        drop(held);
        g.finish_probe(&w, g.lock_candidates(&c), &c, &c);
        assert!(g.denials.is_empty());
        g.yield_unused();
        assert_eq!(g.denial_reason("separate_audio"), Some("retry_backoff"));
        assert_eq!(g.denial_reason("download"), None);
        for id in [A, B] {
            std::fs::remove_file(g.dir.join(format!("pgrust-{id}.lock"))).unwrap();
        }
        std::fs::remove_dir(g.dir).unwrap();
    }

    #[test]
    fn inaccessible_directory_is_not_contention() {
        let mut g = guard();
        let w = WorkerConfig::new("test", &["clean_chunk", "separate_audio", "tts"]);
        let c = cards("4096");
        File::create_new(&g.dir).unwrap();
        let (cfg, permits) = g.finish_probe(&w, g.lock_candidates(&c), &c, &c);
        std::fs::remove_file(&g.dir).unwrap();
        assert_eq!(cfg.stages, ["tts"]);
        assert!(permits.is_empty());
        assert_eq!(g.denial_reason("clean_chunk"), Some("gpu_unavailable"));
        assert_eq!(g.denial_reason("separate_audio"), Some("gpu_unavailable"));
        assert_eq!(g.late_refusal("separate_audio").kind_str(), "transient");
        g.threshold = Some(24577);
        assert_eq!(g.check(&c, Some(0)).err().unwrap().0, "gpu_config");
        g.mask = Some("0,0".into());
        g.finish_probe(&w, g.lock_candidates(&c), &c, &c);
        assert_eq!(g.denial_reason("clean_chunk"), Some("gpu_unavailable"));
    }

    #[tokio::test]
    async fn launch_rechecks_after_claim_and_on_retry() {
        use super::super::WorkerExecError;
        use media::worker::{recheck_gpu_launch, with_gpu_launch_check};
        let mut g = guard();
        std::fs::create_dir(&g.dir).unwrap();
        for stage in [
            "stt",
            "watermark",
            "clean_chunk",
            "overlay_chunk",
            "separate_audio",
            "final_concat",
        ] {
            let key = if stage == "final_concat" {
                "separate_audio"
            } else {
                stage
            };
            g.devices = HashMap::from([(key.into(), Some(0))]);
            let w = WorkerConfig::new("test", &[key]);
            let good = cards("3072");
            let (_, mut held) = g.finish_probe(&w, g.lock_candidates(&good), &good, &good);
            let permit = held.remove(key).unwrap();
            let mut changed = good.clone();
            changed.swap(0, 1);
            let script =
                std::sync::Mutex::new([cards("3071"), vec![], changed, good.clone()].into_iter());
            with_gpu_launch_check(
                move || {
                    let reading = script.lock().unwrap().next().unwrap();
                    std::future::ready(permit.validate(&reading))
                },
                async {
                    let err = recheck_gpu_launch().await.unwrap_err();
                    assert_eq!(err.kind_str(), "nvenc_capacity");
                    assert_eq!(err.code_str(), "gpu_busy");
                    for _ in 0..2 {
                        assert!(
                            matches!(
                                recheck_gpu_launch().await,
                                Err(WorkerExecError::Transient {
                                    code: "gpu_admission",
                                    ..
                                })
                            ),
                            "{stage}"
                        );
                        assert!(matches!(
                            g.lock_candidates(&good)[A],
                            Err(LockFailure::Busy)
                        ));
                    }
                    assert!(recheck_gpu_launch().await.is_ok());
                },
            )
            .await;
            assert!(g.lock_candidates(&good)[A].is_ok());
            assert!(recheck_gpu_launch().await.is_ok());
        }
        std::fs::remove_file(g.dir.join(format!("pgrust-{A}.lock"))).unwrap();
        std::fs::remove_dir(g.dir).unwrap();
    }

    #[test]
    fn contention_and_recheck() {
        let g = guard();
        std::fs::create_dir(&g.dir).unwrap();
        let w = WorkerConfig::new(
            "test",
            &["clean_chunk", "separate_audio", "tts", "metadata"],
        );
        let c = cards("3072");
        let mut changed = cards("100");
        assert!(same_inventory(&c, &changed));
        changed.swap(0, 1);
        assert!(!same_inventory(&c, &changed));
        assert!(!same_inventory(&c, &[]));
        let locks = g.lock_candidates(&c);
        assert_eq!(locks.len(), 2);
        assert!(g
            .lock_candidates(&c)
            .values()
            .all(|v| matches!(v, Err(LockFailure::Busy))));
        let (cfg, held) = g.filter(&w, &locks, &cards("100"));
        assert_eq!(cfg.stages, ["separate_audio", "tts", "metadata"]);
        drop(locks);
        assert_eq!(held.len(), 1);
        assert!(g.lock_candidates(&c)[A].is_ok());
        let (cfg, _) = g.filter(&w, &g.lock_candidates(&c), &[]);
        assert_eq!(cfg.stages, ["tts", "metadata"]);
        drop(held);
        assert!(g.lock_candidates(&c).values().all(Result::is_ok));
        for id in [A, B] {
            std::fs::remove_file(g.dir.join(format!("pgrust-{id}.lock"))).unwrap();
        }
        std::fs::remove_dir(g.dir).unwrap();
    }
}
