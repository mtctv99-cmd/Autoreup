//! Pure-Rust algorithms, contracts, and quality gates shared across Autoreup V2's AI stages:
//! - `stt`: Silero-VAD padding (`300ms`) + Paraformer `us_cif_peak` token/timestamp alignment
//!   (`@@` BPE merge, punctuation attachment, `6s / 42 char` sentence segmentation).
//! - `vision`: `_bright_glyph_mask` morphology, temporal static-overlay detector, and vertical-band voter.
//! - `inpaint`: LaMa `512x512` ROI crop/composite planner + Telea fallback selector.
//! - `separation`: HTDemucs/RoFormer/SCNet/TIGER-DnR presets, 4→2 stem folding, NaN & residual checks.
//!
//! Native Linux/GPU inference runtimes (`sherpa-onnx`, `rapidocr-core`, `inpaint`, `ort` LaMa,
//! `charon-audio`, `stem-splitter-core`) live in the sibling standalone crate `crates/ai_engines_linux`
//! so the core workspace remains offline-locked and cross-platform on Windows MSVC and Linux.

pub mod cleanup_qa;
pub mod dialogue;
pub mod inpaint;
pub mod separation;
pub mod stt;
pub mod vision;

use serde::{Deserialize, Serialize};
use thiserror::Error;

#[derive(Debug, Error)]
pub enum AiEngineError {
    #[error("invalid input: {0}")]
    InvalidInput(String),
    #[error("quality gate failed: {0}")]
    QualityGate(String),
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AiStackConfig {
    pub stt_backend: String,
    pub vad_pad_ms: u64,
    pub vad_threshold: f32,
    pub ocr_model_set: String,
    pub inpaint_backend: String,
    pub lama_roi_size: usize,
    pub separation_preset: separation::SeparationPreset,
    pub allow_research_only_weights: bool,
}

impl Default for AiStackConfig {
    fn default() -> Self {
        Self {
            stt_backend: "sherpa_paraformer_ts_2023".into(),
            vad_pad_ms: 300,
            vad_threshold: 0.35,
            ocr_model_set: "ppocrv6-tiny".into(),
            inpaint_backend: "lama_onnx_cuda".into(),
            lama_roi_size: 512,
            separation_preset: separation::SeparationPreset::StemSplitterHtDemucs,
            allow_research_only_weights: false,
        }
    }
}
