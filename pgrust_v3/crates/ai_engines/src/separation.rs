//! Vocal separation presets, 4→2 stem folding (`original_vocals` + `no_vocals`),
//! NaN/Inf rejection, residual conservation gate, and license policy metadata.

use serde::{Deserialize, Serialize};

use crate::AiEngineError;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SeparationPreset {
    /// `stem-splitter-core 1.3.0` (ort CUDA auto, 10.4x CPU speedup, 13.17 dB SDR).
    StemSplitterHtDemucs,
    /// Local Demucs CLI adapter with explicit checkpoint.
    DemucsHtDemucs,
    /// `charon-audio 0.1.2` (ort CPU/CoreML, 13.8x CPU speedup, 13.48 dB SDR).
    CharonHtDemucs,
    /// `charon-audio 0.1.2` TIGER-DnR speech/SFX vs music branch.
    CharonTigerDnr,
    /// Apache 2.0 TIGER-DnR (audiojs export), music and effects.
    TigerOnnx,
    /// Mel-Band-RoFormer ONNX (`MSS_ONNX_TensorRT`, ~10.98 dB Multisong, MIT).
    MelBandRoFormerOnnx,
    /// SCNet ONNX (`MSS_ONNX_TensorRT`, ~10.69 dB vocals, MIT).
    ScNetOnnx,
}

impl SeparationPreset {
    pub fn is_research_only_weights(self) -> bool {
        matches!(self, Self::StemSplitterHtDemucs | Self::CharonHtDemucs | Self::DemucsHtDemucs)
    }

    pub fn supports_cuda_ep(self) -> bool {
        matches!(
            self,
            Self::TigerOnnx | Self::StemSplitterHtDemucs | Self::MelBandRoFormerOnnx | Self::ScNetOnnx
        )
    }

    pub fn validate_commercial_policy(
        self,
        allow_research_only: bool,
    ) -> Result<(), AiEngineError> {
        if self.is_research_only_weights() && !allow_research_only {
            return Err(AiEngineError::QualityGate(format!(
                "{self:?} uses Meta HTDemucs weights (research-only per demucs#327); select MelBandRoFormerOnnx/ScNetOnnx/CharonTigerDnr or set allow_research_only_weights=true"
            )));
        }
        Ok(())
    }
}

#[derive(Debug, Clone)]
pub struct TwoStemResult {
    pub vocals: Vec<f32>,
    pub no_vocals: Vec<f32>,
    pub residual_max: f32,
}

/// Folds 4-stem output (`drums`, `bass`, `other`, `vocals`) into `(vocals, no_vocals)`,
/// rejects NaN/Inf (catches `nikhilunni/demucs-rs`-style Metal/Burn failures), and checks
/// energy conservation `max |mix - (vocals + no_vocals)| <= max_residual`.
pub fn fold_and_verify_stems(
    mix: &[f32],
    drums: &[f32],
    bass: &[f32],
    other: &[f32],
    vocals: &[f32],
    max_residual: f32,
) -> Result<TwoStemResult, AiEngineError> {
    let n = mix.len();
    if n == 0 || drums.len() != n || bass.len() != n || other.len() != n || vocals.len() != n {
        return Err(AiEngineError::InvalidInput(
            "stem buffer lengths must match mix".into(),
        ));
    }
    let mut no_vocals = Vec::with_capacity(n);
    let mut residual_max = 0.0f32;
    for i in 0..n {
        let v = vocals[i];
        let bg = drums[i] + bass[i] + other[i];
        if !v.is_finite() || !bg.is_finite() || !mix[i].is_finite() {
            return Err(AiEngineError::QualityGate(format!(
                "non-finite sample detected at index {i}"
            )));
        }
        let err = (mix[i] - (v + bg)).abs();
        if err > residual_max {
            residual_max = err;
        }
        no_vocals.push(bg);
    }
    if residual_max > max_residual {
        return Err(AiEngineError::QualityGate(format!(
            "stem residual {residual_max:.5} exceeds limit {max_residual:.5}"
        )));
    }
    Ok(TwoStemResult {
        vocals: vocals.to_vec(),
        no_vocals,
        residual_max,
    })
}
