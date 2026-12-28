use serde::{Deserialize, Serialize};

use crate::state_machine::PipelineStage;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct BackpressureConfig {
    /// High watermark on pending TTS work before throttling upstream producers.
    pub max_pending_tts_segments: usize,
    /// Low watermark to resume translation once throttled.
    pub tts_resume_watermark: usize,
    /// Cap on pending `overlay_chunk` tasks before throttling upstream `tts`.
    pub max_pending_overlay_chunks: usize,
    /// Cap on concurrent active jobs entering `job_init`/`download`.
    pub max_active_jobs: usize,
}

impl Default for BackpressureConfig {
    fn default() -> Self {
        Self {
            max_pending_tts_segments: 500,
            tts_resume_watermark: 350,
            max_pending_overlay_chunks: 200,
            max_active_jobs: 16,
        }
    }
}

impl BackpressureConfig {
    pub fn from_env() -> Result<Self, String> {
        Self::from_settings(|name| std::env::var(name).ok())
    }

    fn from_settings(get: impl Fn(&str) -> Option<String>) -> Result<Self, String> {
        let positive = |name: &str, fallback: usize| match get(name) {
            None => Ok(fallback),
            Some(value) => value
                .trim()
                .parse::<usize>()
                .ok()
                .filter(|n| *n > 0)
                .ok_or_else(|| format!("{name} must be a positive integer")),
        };
        let cfg = Self::default();
        let cfg = Self {
            max_pending_tts_segments: positive(
                "PGRUST_MAX_PENDING_TTS_TASKS",
                cfg.max_pending_tts_segments,
            )?,
            tts_resume_watermark: positive(
                "PGRUST_TTS_RESUME_WATERMARK",
                cfg.tts_resume_watermark,
            )?,
            max_pending_overlay_chunks: positive(
                "PGRUST_MAX_PENDING_OVERLAY_CHUNKS",
                cfg.max_pending_overlay_chunks,
            )?,
            max_active_jobs: positive("PGRUST_MAX_ACTIVE_JOBS", cfg.max_active_jobs)?,
        };
        if cfg.tts_resume_watermark >= cfg.max_pending_tts_segments {
            return Err(
                "PGRUST_TTS_RESUME_WATERMARK must be below PGRUST_MAX_PENDING_TTS_TASKS".into(),
            );
        }
        Ok(cfg)
    }

    pub fn tts_throttled(self, snapshot: BackpressureSnapshot, was: bool) -> bool {
        snapshot.pending_tts_segments
            >= if was {
                self.tts_resume_watermark
            } else {
                self.max_pending_tts_segments
            }
    }

    /// Only throttle the producer directly feeding a saturated stage and new inputs.
    pub fn allows_workflow(
        self,
        stage: PipelineStage,
        mode: Option<&str>,
        snapshot: BackpressureSnapshot,
        tts_throttled: bool,
    ) -> bool {
        let overlay_full = snapshot.pending_overlay_chunks >= self.max_pending_overlay_chunks;
        match stage {
            PipelineStage::JobInit | PipelineStage::Download => !overlay_full && !tts_throttled,
            PipelineStage::Translate
                if matches!(mode, Some("subtitle_translated" | "original_vocals")) =>
            {
                !overlay_full
            }
            PipelineStage::Translate => !tts_throttled,
            PipelineStage::Stt if mode == Some("subtitle_only") => !overlay_full,
            PipelineStage::Tts => !overlay_full,
            _ => true,
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct BackpressureSnapshot {
    pub pending_tts_segments: usize,
    pub pending_overlay_chunks: usize,
    pub active_jobs: usize,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "decision", rename_all = "snake_case")]
pub enum BackpressureDecision {
    Admit,
    Throttle { reason: String },
}

impl BackpressureDecision {
    pub fn is_admitted(&self) -> bool {
        matches!(self, Self::Admit)
    }
}

/// Evaluates tiered backpressure without blocking near-complete downstream work.
/// `overlay_chunk`, `final_concat`, and `publish` are NEVER throttled (no HoL blocking).
pub fn evaluate_backpressure(
    stage: PipelineStage,
    cfg: BackpressureConfig,
    snap: BackpressureSnapshot,
    was_tts_throttled: bool,
) -> BackpressureDecision {
    match stage {
        PipelineStage::CleanChunk
        | PipelineStage::OverlayChunk
        | PipelineStage::FinalConcat
        | PipelineStage::Publish => BackpressureDecision::Admit,
        PipelineStage::JobInit | PipelineStage::Download => {
            if snap.active_jobs >= cfg.max_active_jobs {
                return BackpressureDecision::Throttle {
                    reason: format!(
                        "active_jobs={} >= max_active_jobs={}",
                        snap.active_jobs, cfg.max_active_jobs
                    ),
                };
            }
            if snap.pending_tts_segments >= cfg.max_pending_tts_segments {
                return BackpressureDecision::Throttle {
                    reason: format!(
                        "pending_tts_segments={} >= max_pending_tts_segments={}",
                        snap.pending_tts_segments, cfg.max_pending_tts_segments
                    ),
                };
            }
            BackpressureDecision::Admit
        }
        PipelineStage::Translate => {
            let threshold = if was_tts_throttled {
                cfg.tts_resume_watermark
            } else {
                cfg.max_pending_tts_segments
            };
            if snap.pending_tts_segments >= threshold {
                return BackpressureDecision::Throttle {
                    reason: format!(
                        "pending_tts_segments={} >= threshold={}",
                        snap.pending_tts_segments, threshold
                    ),
                };
            }
            BackpressureDecision::Admit
        }
        PipelineStage::Tts => {
            if snap.pending_overlay_chunks >= cfg.max_pending_overlay_chunks {
                return BackpressureDecision::Throttle {
                    reason: format!(
                        "pending_overlay_chunks={} >= max_pending_overlay_chunks={}",
                        snap.pending_overlay_chunks, cfg.max_pending_overlay_chunks
                    ),
                };
            }
            BackpressureDecision::Admit
        }
        PipelineStage::Metadata
        | PipelineStage::Watermark
        | PipelineStage::SeparateAudio
        | PipelineStage::AudioChunk
        | PipelineStage::Thumbnail
        | PipelineStage::Stt => BackpressureDecision::Admit,
    }
}

/// Evaluates disk headroom before standard queue backpressure.
/// Denies new intake/download admission when `free_disk_bytes < min_disk_free_bytes`.
pub fn evaluate_backpressure_with_disk(
    stage: PipelineStage,
    cfg: BackpressureConfig,
    snap: BackpressureSnapshot,
    was_tts_throttled: bool,
    free_disk_bytes: u64,
    min_disk_free_bytes: u64,
) -> BackpressureDecision {
    if free_disk_bytes < min_disk_free_bytes
        && matches!(stage, PipelineStage::JobInit | PipelineStage::Download)
    {
        return BackpressureDecision::Throttle {
            reason: format!(
                "disk headroom low: free={free_disk_bytes}B < min={min_disk_free_bytes}B"
            ),
        };
    }
    evaluate_backpressure(stage, cfg, snap, was_tts_throttled)
}

#[cfg(test)]
mod settings_tests {
    use super::*;
    #[test]
    fn rejects_invalid_admission_limits() {
        for (name, value) in [
            ("PGRUST_MAX_ACTIVE_JOBS", "0"),
            ("PGRUST_MAX_PENDING_TTS_TASKS", "350"),
            ("PGRUST_TTS_RESUME_WATERMARK", "501"),
            ("PGRUST_MAX_PENDING_OVERLAY_CHUNKS", "oops"),
        ] {
            assert!(
                BackpressureConfig::from_settings(|key| (key == name).then(|| value.into()))
                    .is_err()
            );
        }
    }
}
