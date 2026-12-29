use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

use ai_engines::separation::SeparationPreset;
use serde_json::Value;
use sha2::{Digest, Sha256};
use worker_sdk::TaskContext;

use super::{MediaWorkerExecutor, WorkerExecError};
use crate::ffprobe::{probe_header, MediaProbe};

fn cache_error(e: std::io::Error) -> WorkerExecError {
    WorkerExecError::Transient {
        code: "stem_cache_io",
        msg: e.to_string(),
    }
}

pub(super) fn wants_background(payload: &Value) -> bool {
    payload["separate_vocals"]
        .as_bool()
        .or_else(|| payload["render_config"]["separate_vocals"].as_bool())
        .unwrap_or_else(|| payload["accompaniment_artifact_path"].is_string())
}

fn cache_namespace(preset: SeparationPreset) -> &'static str {
    // A v1 Tiger ONNX entry may contain only music.wav, even at the right duration.
    match preset {
        SeparationPreset::TigerOnnx => "stereo-44100-v2",
        _ => "stereo-44100-v1",
    }
}

fn stem_dir(staging: &Path, preset: SeparationPreset) -> Result<PathBuf, WorkerExecError> {
    if preset != SeparationPreset::TigerOnnx {
        return Ok(staging.join("stems"));
    }
    // A successful adapter report must never pick up a previous invocation's bed.
    let dir = staging.join(format!("stems-{}", uuid::Uuid::new_v4()));
    fs::create_dir(&dir).map_err(cache_error)?;
    Ok(dir)
}

fn background_file(dir: &Path, preset: SeparationPreset) -> Result<PathBuf, WorkerExecError> {
    let names: &[&str] = if preset == SeparationPreset::TigerOnnx {
        &["no_vocals.wav"]
    } else {
        &[
            "no_vocals.wav",
            "accompaniment.wav",
            "instrumental.wav",
            "music.wav",
        ]
    };
    names
        .iter()
        .map(|name| dir.join(name))
        .find(|path| path.symlink_metadata().is_ok_and(|m| m.is_file()))
        .ok_or_else(|| WorkerExecError::Permanent {
            code: "missing_background_stem",
            msg: format!("{preset:?} returned no background stem, expected {names:?}"),
        })
}

impl MediaWorkerExecutor {
    pub(super) async fn media_header(&self, path: &Path) -> Result<MediaProbe, WorkerExecError> {
        let ffprobe = self.cfg.ffprobe_bin.clone();
        let path = path.to_owned();
        tokio::task::spawn_blocking(move || probe_header(&ffprobe, &path))
            .await
            .map_err(|e| WorkerExecError::Transient {
                code: "join_error",
                msg: e.to_string(),
            })?
            .map_err(|e| WorkerExecError::Permanent {
                code: "ffprobe_failed",
                msg: e.to_string(),
            })
    }

    async fn validate_background(&self, path: &Path, duration: u64) -> Result<(), WorkerExecError> {
        let header = self.media_header(path).await?;
        if header.audio.is_none() || header.duration_ms.abs_diff(duration) > 150 {
            return Err(WorkerExecError::Permanent {
                code: "bad_background_stem",
                msg: format!(
                    "expected {duration} ms background, got {} ms",
                    header.duration_ms
                ),
            });
        }
        Ok(())
    }

    pub(super) async fn run_separate_audio(
        &self,
        ctx: &TaskContext,
        out_rel: Option<&str>,
    ) -> Result<Value, WorkerExecError> {
        let payload = &ctx.task.payload;
        let key =
            payload["source_artifact_path"]
                .as_str()
                .ok_or_else(|| WorkerExecError::Permanent {
                    code: "missing_source_artifact",
                    msg: "missing source_artifact_path".into(),
                })?;
        let source = self
            .verify_render_input(key, payload.get("source_artifacts"))
            .await?;
        let duration = self.media_header(&source).await?.duration_ms;
        let (rel, target, staging) = self.prepare_attempt_output(out_rel)?;
        // The graph owns fan-out for new jobs. Publish one immutable artifact
        // directly so a rollback never picks up an obsolete local cached stem.
        let (stem, report) = self
            .make_background(ctx, &staging, &source, duration)
            .await?;
        let size = Self::finalize_file(ctx, &stem, &target, &staging)?;
        Ok(serde_json::json!({"kind":"separated_audio", "path":rel,
            "duration_ms":duration, "size_bytes":size, "separation":report}))
    }

    async fn make_background(
        &self,
        ctx: &TaskContext,
        staging: &Path,
        source: &Path,
        duration: u64,
    ) -> Result<(PathBuf, Value), WorkerExecError> {
        let wav = staging.join("mix.wav");
        let seconds = format!("{}.{:03}", duration / 1000, duration % 1000);
        ctx.run_command_guarded(
            &self.cfg.ffmpeg_bin,
            &[
                "-v",
                "error",
                "-nostdin",
                "-xerror",
                "-i",
                &source.to_string_lossy(),
                "-map",
                "0:a:0",
                "-vn",
                "-af",
                "aresample=44100:async=1:first_pts=0,apad",
                "-t",
                &seconds,
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                &wav.to_string_lossy(),
            ],
            staging,
            16384,
        )
        .await?;
        let dir = stem_dir(staging, self.cfg.sep_preset)?;
        let report = self.run_vocal_sep_local(ctx, &wav, &dir).await?;
        let stem = background_file(&dir, self.cfg.sep_preset)?;
        self.validate_background(&stem, duration).await?;
        if ctx.is_aborted() {
            return Err(WorkerExecError::LeaseLost(
                "lease lost separating audio".into(),
            ));
        }
        Ok((stem, report))
    }

    pub(super) async fn background_stem(
        &self,
        ctx: &TaskContext,
        staging: &Path,
        source: &Path,
        duration: u64,
    ) -> Result<PathBuf, WorkerExecError> {
        let payload = &ctx.task.payload;
        if let Some(rel) = payload["accompaniment_artifact_path"].as_str() {
            let path = self
                .verify_render_input(rel, payload.get("accompaniment_artifacts"))
                .await?;
            self.validate_background(&path, duration).await?;
            return Ok(path);
        }
        let bin = self
            .cfg
            .sep_bin
            .as_deref()
            .ok_or_else(|| WorkerExecError::Permanent {
                code: "sep_unconfigured",
                msg: "vocal separation requires --sep-bin or PGRUST_SEP_BIN".into(),
            })?;
        self.cfg
            .sep_preset
            .validate_commercial_policy(self.cfg.allow_research_weights)
            .map_err(|e| WorkerExecError::Permanent {
                code: "sep_license_blocked",
                msg: e.to_string(),
            })?;
        // Scope the cache to the immutable source attempt. All channel workers
        // share the same filesystem and must use the same separator/model revision.
        let mut digest = Sha256::new();
        digest.update(format!(
            "{}:{:?}:{}:{}",
            cache_namespace(self.cfg.sep_preset),
            self.cfg.sep_preset,
            ctx.task.job_id,
            payload["source_artifacts"]
        ));
        for file in [
            Some(source),
            Some(Path::new(bin)),
            self.cfg.sep_model.as_deref().map(Path::new),
        ]
        .into_iter()
        .flatten()
        {
            let stat = file.metadata().ok().map(|m| (m.len(), m.modified().ok()));
            digest.update(format!("{file:?}{stat:?}"));
        }
        let key = hex::encode(digest.finalize());
        let root = source.parent().unwrap_or(&self.cfg.workspace_root);
        let cache = self.safe_rel(root, &format!(".stems/{key}.wav"), true)?;
        let lock_path = self.safe_rel(root, &format!(".stems/{key}.lock"), true)?;
        let lock = fs::OpenOptions::new()
            .create(true)
            .truncate(false)
            .write(true)
            .open(lock_path)
            .map_err(cache_error)?;
        loop {
            if ctx.is_aborted() {
                return Err(WorkerExecError::LeaseLost(
                    "lease lost waiting for stem".into(),
                ));
            }
            match lock.try_lock() {
                Ok(()) => break,
                Err(fs::TryLockError::WouldBlock) => {
                    tokio::time::sleep(Duration::from_millis(500)).await
                }
                Err(fs::TryLockError::Error(e)) => return Err(cache_error(e)),
            }
        }
        if cache.is_file() && self.validate_background(&cache, duration).await.is_ok() {
            return Ok(cache);
        }
        let (stem, _) = self.make_background(ctx, staging, source, duration).await?;
        fs::OpenOptions::new()
            .write(true)
            .open(&stem)
            .and_then(|f| f.sync_all())
            .map_err(cache_error)?;
        fs::rename(stem, &cache).map_err(cache_error)?;
        #[cfg(unix)]
        fs::File::open(cache.parent().unwrap())
            .and_then(|dir| dir.sync_all())
            .map_err(cache_error)?;
        Ok(cache)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn channel_switch_and_legacy_stems() {
        assert!(!wants_background(&json!({})));
        assert!(wants_background(&json!({"separate_vocals":true})));
        assert!(wants_background(
            &json!({"accompaniment_artifact_path":"old.wav"})
        ));
        assert!(!wants_background(
            &json!({"separate_vocals":false,"accompaniment_artifact_path":"old.wav"})
        ));
    }

    #[test]
    fn only_tiger_onnx_changes_cache_namespace() {
        use SeparationPreset::*;
        assert_eq!(cache_namespace(TigerOnnx), "stereo-44100-v2");
        for preset in [
            CharonTigerDnr,
            CharonHtDemucs,
            DemucsHtDemucs,
            StemSplitterHtDemucs,
            MelBandRoFormerOnnx,
            ScNetOnnx,
        ] {
            assert_eq!(cache_namespace(preset), "stereo-44100-v1");
        }
    }

    #[tokio::test]
    async fn tiger_onnx_skips_v1_cache_and_rejects_successful_music_only_adapter() {
        use crate::MediaWorkerConfig;
        use std::process::Command;
        use uuid::Uuid;
        use worker_sdk::{ClaimedTask, ControlPlaneClient, WorkerConfig};

        // Only the child may change device selection. The fake interpreter is
        // deliberately outside the bundled CPU adapter allowlist.
        const CHILD: &str = "PGRUST_TEST_MUSIC_ONLY_CHILD";
        if std::env::var_os(CHILD).is_none() {
            let module = module_path!().split_once("::").unwrap().1;
            let name = format!(
                "{module}::tiger_onnx_skips_v1_cache_and_rejects_successful_music_only_adapter"
            );
            let output = Command::new(std::env::current_exe().unwrap())
                .args(["--exact", &name, "--nocapture"])
                .env(CHILD, "1")
                .env_remove("PGRUST_SEP_DEVICE")
                .env("CUDA_VISIBLE_DEVICES", "")
                .output()
                .unwrap();
            assert!(
                output.status.success()
                    && String::from_utf8_lossy(&output.stdout).contains("1 passed"),
                "{output:?}"
            );
            return;
        }
        #[cfg(not(unix))]
        if Command::new("python")
            .arg("--version")
            .output()
            .map_or(true, |out| !out.status.success())
        {
            eprintln!("skipping music-only adapter test because Python is unavailable");
            return;
        }
        if ["ffmpeg", "ffprobe"].iter().any(|bin| {
            Command::new(bin)
                .arg("-version")
                .output()
                .map_or(true, |out| !out.status.success())
        }) {
            return;
        }
        let root = std::env::temp_dir().join(Uuid::new_v4().to_string());
        fs::create_dir(&root).unwrap();
        let staging = root.join("attempt");
        fs::create_dir(&staging).unwrap();
        let source = root.join("source.wav");
        assert!(Command::new("ffmpeg")
            .args(["-v", "error", "-nostdin", "-f", "lavfi", "-i", "sine=d=1", "-ac", "2"])
            .arg(&source)
            .status()
            .unwrap()
            .success());
        #[cfg(unix)]
        let (interpreter, script) = ("/bin/sh", root.join("separator.sh"));
        #[cfg(unix)]
        fs::write(
            &script,
            r#"set -eu
[ "$3" = '--tiger-onnx' ]
cp "$1" "$2/music.wav"
printf '%s
' '{"ok":true}'
"#,
        )
        .unwrap();
        #[cfg(not(unix))]
        let (interpreter, script) = ("python", root.join("separator.py"));
        #[cfg(not(unix))]
        fs::write(
            &script,
            r#"import pathlib, shutil, sys
assert sys.argv[3] == '--tiger-onnx'
shutil.copyfile(sys.argv[1], pathlib.Path(sys.argv[2]) / 'music.wav')
print('{"ok":true}')"#,
        )
        .unwrap();
        let mut cfg = MediaWorkerConfig::new(root.clone(), root.clone());
        cfg.sep_bin = Some(interpreter.into());
        cfg.sep_model = Some(script.display().to_string());
        cfg.sep_preset = SeparationPreset::TigerOnnx;
        let worker = MediaWorkerExecutor::new(cfg).unwrap();
        let ctx = TaskContext::new(
            ControlPlaneClient::new("http://127.0.0.1:1", None).unwrap(),
            ClaimedTask {
                task_id: 1,
                job_id: "stem-test".into(),
                stage: "final_concat".into(),
                language: "vi".into(),
                chunk_index: None,
                segment_index: None,
                item_key: "test".into(),
                task_revision: 1,
                lease_id: Uuid::new_v4(),
                fencing_token: 1,
                lease_ttl_secs: 240,
                lease_expires_at_ms: i64::MAX,
                priority_score: 1.0,
                payload: json!({}),
            },
            &WorkerConfig::new("local", &["final_concat"]),
        );
        // Reproduce the old key independently of the current namespace.
        let mut digest = Sha256::new();
        digest.update(b"stereo-44100-v1:TigerOnnx:stem-test:null");
        for file in [source.as_path(), Path::new(interpreter), script.as_path()] {
            let stat = file.metadata().ok().map(|m| (m.len(), m.modified().ok()));
            digest.update(format!("{file:?}{stat:?}"));
        }
        let cache = root.join(".stems");
        fs::create_dir(&cache).unwrap();
        let old = cache.join(format!("{}.wav", hex::encode(digest.finalize())));
        fs::copy(&source, &old).unwrap();
        worker.validate_background(&old, 1000).await.unwrap();
        let err = worker
            .background_stem(&ctx, &staging, &source, 1000)
            .await
            .unwrap_err();
        assert_eq!(err.code_str(), "missing_background_stem");
        assert_eq!(fs::read(old).unwrap(), fs::read(source).unwrap());
        assert_eq!(
            fs::read_dir(cache)
                .unwrap()
                .filter_map(Result::ok)
                .filter(|e| e.path().extension().is_some_and(|ext| ext == "wav"))
                .count(),
            1
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn tiger_onnx_requires_a_fresh_combined_bed() {
        let preset = SeparationPreset::TigerOnnx;
        let staging = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        fs::create_dir_all(staging.join("stems")).unwrap();
        fs::write(staging.join("stems/no_vocals.wav"), []).unwrap();
        let first = stem_dir(&staging, preset).unwrap();
        assert!(background_file(&first, preset).is_err());
        for name in ["music.wav", "accompaniment.wav", "instrumental.wav"] {
            fs::write(first.join(name), []).unwrap();
            assert!(background_file(&first, preset).is_err());
        }
        let bed = first.join("no_vocals.wav");
        fs::write(&bed, []).unwrap();
        assert_eq!(background_file(&first, preset).unwrap(), bed);
        let retry = stem_dir(&staging, preset).unwrap();
        assert!(background_file(&retry, preset).is_err());
        assert!(bed.is_file());
        fs::remove_dir_all(staging).unwrap();
    }

    #[test]
    fn legacy_presets_keep_background_priority_and_ignore_vocals() {
        use SeparationPreset::*;
        let dir = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        fs::create_dir(&dir).unwrap();
        fs::write(dir.join("vocals.wav"), []).unwrap();
        let presets = [
            CharonTigerDnr,
            CharonHtDemucs,
            DemucsHtDemucs,
            StemSplitterHtDemucs,
            MelBandRoFormerOnnx,
            ScNetOnnx,
        ];
        for preset in presets {
            assert!(background_file(&dir, preset).is_err());
        }
        for name in [
            "music.wav",
            "instrumental.wav",
            "accompaniment.wav",
            "no_vocals.wav",
        ] {
            fs::write(dir.join(name), []).unwrap();
            for preset in presets {
                assert_eq!(background_file(&dir, preset).unwrap(), dir.join(name));
            }
        }
        fs::remove_dir_all(dir).unwrap();
    }
}
