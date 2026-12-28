use serde::{Deserialize, Serialize};

use crate::state_machine::PipelineStage;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct PriorityInput {
    pub stage: PipelineStage,
    pub total_chunks: u32,
    pub remaining_chunks: u32,
    pub priority_boost: i32,
    pub active_tasks_for_job: u32,
}

pub fn stage_base_weight(stage: PipelineStage) -> f64 {
    match stage {
        PipelineStage::Publish => 1_100.0,
        PipelineStage::FinalConcat => 1_000.0,
        PipelineStage::CleanChunk | PipelineStage::OverlayChunk => 850.0,
        PipelineStage::Tts => 700.0,
        PipelineStage::Translate => 600.0,
        PipelineStage::Stt => 500.0,
        PipelineStage::SeparateAudio => 850.0,
        PipelineStage::AudioChunk => 400.0,
        PipelineStage::Watermark => 300.0,
        PipelineStage::Download => 200.0,
        PipelineStage::Metadata => 450.0,
        PipelineStage::JobInit => 100.0,
        PipelineStage::Thumbnail => 900.0,
    }
}

/// Computes dynamic scheduling priority.
/// Jobs with fewer remaining chunks (closer to 100% done) receive a steep
/// completion bonus so they finish quickly instead of stalling at 99%.
pub fn compute_priority_score(input: PriorityInput) -> f64 {
    let base = stage_base_weight(input.stage);

    let total = input.total_chunks.max(1);
    let remaining = input.remaining_chunks.min(total);
    let completed = total.saturating_sub(remaining);
    let completion_ratio = f64::from(completed) / f64::from(total);

    // Near-completion boost:
    // 1) Linear completion progress (0..300)
    // 2) Inverse-remaining bonus so 1 chunk left beats 50 chunks left even if total differs
    let progress_bonus = completion_ratio * 300.0;
    let tail_bonus = 250.0 / (1.0 + f64::from(remaining));

    let boost = f64::from(input.priority_boost) * 50.0;
    let fair_penalty = f64::from(input.active_tasks_for_job) * 5.0;

    base + progress_bonus + tail_bonus + boost - fair_penalty
}

/// Extends `compute_priority_score` with bounded aging (+1.0 per 10s queued, capped at +600)
/// to rank tasks within one job. Job order always uses enqueue sequence.
pub fn compute_priority_with_aging(input: PriorityInput, age_secs: u64) -> f64 {
    let aging_bonus = (age_secs as f64 / 10.0).min(600.0);
    compute_priority_score(input) + aging_bonus
}
