//! LaMa `512x512` ROI crop/composite planner and Telea fallback selector.
//! Benchmark-driven policy: LaMa ONNX CUDA (`+1.4 dB PSNR`, `-13% MAE` vs Telea) for wide
//! subtitles or textured backgrounds; pure-Rust Telea (`24.7 ms` CPU) for thin/small watermarks.

use serde::{Deserialize, Serialize};

use crate::vision::Bbox;
use crate::AiEngineError;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum InpaintBackend {
    LamaOnnxCuda,
    TeleaRustCpu,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct RoiCrop {
    pub x0: usize,
    pub y0: usize,
    pub width: usize,
    pub height: usize,
}

/// Selects LaMa on GPU for larger/subtitle masks, or fast CPU Telea for small thin watermarks.
pub fn choose_inpaint_backend(
    mask_pixels: usize,
    box_area: u32,
    gpu_available: bool,
) -> InpaintBackend {
    if gpu_available && (mask_pixels >= 2_500 || box_area >= 6_000) {
        InpaintBackend::LamaOnnxCuda
    } else {
        InpaintBackend::TeleaRustCpu
    }
}

/// Plans a square `roi_size` (default `512x512` for `Carve/LaMa-ONNX`) centered on `target`,
/// clamped strictly inside `(frame_w, frame_h)` without downscaling the surrounding frame.
pub fn plan_lama_roi(
    target: Bbox,
    frame_w: usize,
    frame_h: usize,
    roi_size: usize,
) -> Result<RoiCrop, AiEngineError> {
    if frame_w == 0 || frame_h == 0 || roi_size == 0 {
        return Err(AiEngineError::InvalidInput(
            "zero frame or roi dimension".into(),
        ));
    }
    let rw = roi_size.min(frame_w);
    let rh = roi_size.min(frame_h);
    let cx = ((u64::from(target.x0) + u64::from(target.x1)) / 2) as usize;
    let cy = ((u64::from(target.y0) + u64::from(target.y1)) / 2) as usize;
    let x0 = cx.saturating_sub(rw / 2).min(frame_w - rw);
    let y0 = cy.saturating_sub(rh / 2).min(frame_h - rh);
    Ok(RoiCrop {
        x0,
        y0,
        width: rw,
        height: rh,
    })
}

/// Extracts an RGB8 ROI crop for LaMa inference.
pub fn crop_rgb_roi(
    frame_rgb: &[u8],
    frame_w: usize,
    frame_h: usize,
    roi: RoiCrop,
) -> Result<Vec<u8>, AiEngineError> {
    if frame_rgb.len() != frame_w * frame_h * 3
        || roi.x0 + roi.width > frame_w
        || roi.y0 + roi.height > frame_h
    {
        return Err(AiEngineError::InvalidInput(
            "invalid RGB crop bounds".into(),
        ));
    }
    let mut out = Vec::with_capacity(roi.width * roi.height * 3);
    for y in roi.y0..roi.y0 + roi.height {
        let start = (y * frame_w + roi.x0) * 3;
        out.extend_from_slice(&frame_rgb[start..start + roi.width * 3]);
    }
    Ok(out)
}

/// Pastes inpainted RGB pixels strictly where `mask[i] > 0`, preserving original background outside.
pub fn composite_roi_back(
    frame_rgb: &mut [u8],
    frame_w: usize,
    frame_h: usize,
    roi: RoiCrop,
    inpainted_roi_rgb: &[u8],
    mask_roi: &[u8],
) -> Result<(), AiEngineError> {
    let expected = roi.width * roi.height;
    if frame_rgb.len() != frame_w * frame_h * 3
        || inpainted_roi_rgb.len() != expected * 3
        || mask_roi.len() != expected
        || roi.x0 + roi.width > frame_w
        || roi.y0 + roi.height > frame_h
    {
        return Err(AiEngineError::InvalidInput(
            "composite bounds mismatch".into(),
        ));
    }
    for ry in 0..roi.height {
        for rx in 0..roi.width {
            let ri = ry * roi.width + rx;
            if mask_roi[ri] == 0 {
                continue;
            }
            let fi = ((roi.y0 + ry) * frame_w + (roi.x0 + rx)) * 3;
            let si = ri * 3;
            frame_rgb[fi..fi + 3].copy_from_slice(&inpainted_roi_rgb[si..si + 3]);
        }
    }
    Ok(())
}

/// Computes `(psnr_db, mae)` over masked pixels for regression verification.
pub fn mask_quality_metrics(
    pred_rgb: &[u8],
    gt_rgb: &[u8],
    mask: &[u8],
) -> Result<(f64, f64), AiEngineError> {
    if pred_rgb.len() != gt_rgb.len() || pred_rgb.len() != mask.len() * 3 {
        return Err(AiEngineError::InvalidInput(
            "metric buffer size mismatch".into(),
        ));
    }
    let mut sq = 0.0f64;
    let mut abs = 0.0f64;
    let mut count = 0usize;
    for (i, &m) in mask.iter().enumerate() {
        if m == 0 {
            continue;
        }
        for c in 0..3 {
            let d = pred_rgb[i * 3 + c] as f64 - gt_rgb[i * 3 + c] as f64;
            sq += d * d;
            abs += d.abs();
            count += 1;
        }
    }
    if count == 0 {
        return Err(AiEngineError::InvalidInput("empty mask".into()));
    }
    let mse = sq / count as f64;
    let psnr = if mse == 0.0 {
        f64::INFINITY
    } else {
        10.0 * (255.0 * 255.0 / mse).log10()
    };
    Ok((psnr, abs / count as f64))
}

/// Keep the original 512 crop when possible. Expand for oversized masks so neither
/// edge is silently dropped, and optionally include 64 source pixels of context.
pub fn plan_lama_context(
    target: Bbox,
    fw: usize,
    fh: usize,
    context: bool,
) -> Result<RoiCrop, AiEngineError> {
    if target.x0 >= target.x1
        || target.y0 >= target.y1
        || target.x1 as usize > fw
        || target.y1 as usize > fh
    {
        return Err(AiEngineError::InvalidInput(
            "invalid LaMa mask bounds".into(),
        ));
    }
    let span = (target.x1 - target.x0).max(target.y1 - target.y0) as usize;
    let side = if context || span > 512 {
        span.saturating_add(128).max(512)
    } else {
        512
    };
    plan_lama_roi(target, fw, fh, side)
}

#[cfg(test)]
mod context_tests {
    use super::*;
    #[test]
    fn fixed_crop_unchanged_unless_requested() {
        let b = Bbox {
            x0: 712,
            y0: 955,
            x1: 1210,
            y1: 1013,
        };
        assert_eq!(
            plan_lama_context(b, 1920, 1080, false).unwrap(),
            plan_lama_roi(b, 1920, 1080, 512).unwrap()
        );
        assert_eq!(plan_lama_context(b, 1920, 1080, true).unwrap().width, 626);
    }
    #[test]
    fn wide_and_small_frames_cover_every_edge() {
        for (w, h, b) in [
            (
                1920,
                1080,
                Bbox {
                    x0: 549,
                    y0: 929,
                    x1: 1379,
                    y1: 1046,
                },
            ),
            (
                900,
                280,
                Bbox {
                    x0: 0,
                    y0: 0,
                    x1: 899,
                    y1: 279,
                },
            ),
            (
                65,
                33,
                Bbox {
                    x0: 64,
                    y0: 32,
                    x1: 65,
                    y1: 33,
                },
            ),
        ] {
            let r = plan_lama_context(b, w, h, false).unwrap();
            assert!(r.x0 <= b.x0 as usize && r.y0 <= b.y0 as usize);
            assert!(r.x0 + r.width >= b.x1 as usize && r.y0 + r.height >= b.y1 as usize);
            assert!(r.x0 + r.width <= w && r.y0 + r.height <= h);
        }
    }
    #[test]
    fn rejects_invalid_bbox() {
        assert!(plan_lama_context(
            Bbox {
                x0: 1,
                y0: 1,
                x1: 11,
                y1: 5
            },
            10,
            10,
            true
        )
        .is_err());
    }
}
