use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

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

fn background_file(dir: &Path) -> Result<PathBuf, WorkerExecError> {
    [
        "no_vocals.wav",
        "accompaniment.wav",
        "instrumental.wav",
        "music.wav",
    ]
    .iter()
    .map(|name| dir.join(name))
    .find(|path| path.symlink_metadata().is_ok_and(|m| m.is_file()))
    .ok_or_else(|| WorkerExecError::Permanent {
        code: "missing_background_stem",
        msg: "separator returned no instrumental or music WAV".into(),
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
        let result = self.make_background(ctx, &staging, &source, duration).await;
        if result.is_err() {
            let _ = fs::remove_dir_all(&staging);
        }
        let (stem, report) = result?;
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
        let dir = staging.join("stems");
        let report = self.run_vocal_sep_local(ctx, &wav, &dir).await?;
        let stem = background_file(&dir)?;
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
            "stereo-44100-v1:{:?}:{}:{}",
            self.cfg.sep_preset, ctx.task.job_id, payload["source_artifacts"]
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
    fn never_select_the_vocal_track_as_background() {
        let dir = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        fs::create_dir(&dir).unwrap();
        fs::write(dir.join("vocals.wav"), []).unwrap();
        assert!(background_file(&dir).is_err());
        fs::write(dir.join("music.wav"), []).unwrap();
        assert_eq!(background_file(&dir).unwrap(), dir.join("music.wav"));
        fs::write(dir.join("no_vocals.wav"), []).unwrap();
        assert_eq!(background_file(&dir).unwrap(), dir.join("no_vocals.wav"));
        fs::remove_dir_all(dir).unwrap();
    }
}
