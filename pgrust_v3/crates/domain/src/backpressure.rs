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
        PipelineStage::OverlayChunk | PipelineStage::FinalConcat | PipelineStage::Publish => {
            BackpressureDecision::Admit
        }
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
        | PipelineStage::AudioChunk
        | PipelineStage::Thumbnail
        | PipelineStage::Stt => BackpressureDecision::Admit,
    }
}

/// Evaluates disk headroom before standard queue backpressure.
/// Denies new intake/download/render admission when `free_disk_bytes < min_disk_free_bytes`.
pub fn evaluate_backpressure_with_disk(
    stage: PipelineStage,
    cfg: BackpressureConfig,
    snap: BackpressureSnapshot,
    was_tts_throttled: bool,
    free_disk_bytes: u64,
    min_disk_free_bytes: u64,
) -> BackpressureDecision {
    if free_disk_bytes < min_disk_free_bytes
        && matches!(
            stage,
            PipelineStage::JobInit
                | PipelineStage::Download
                | PipelineStage::AudioChunk
                | PipelineStage::OverlayChunk
        )
    {
        return BackpressureDecision::Throttle {
            reason: format!(
                "disk headroom low: free={free_disk_bytes}B < min={min_disk_free_bytes}B"
            ),
        };
    }
    evaluate_backpressure(stage, cfg, snap, was_tts_throttled)
}
