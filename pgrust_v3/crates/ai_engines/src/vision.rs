//! Pure-Rust video overlay & burned-in subtitle vision algorithms:
//! 1. `build_bright_glyph_mask`: exact port of OpenCV `_bright_glyph_mask`
//!    (gray > 195, 25x5 rect blackhat > 30, 5x5 ellipse dilations, core/stroke bitwise logic).
//! 2. `detect_static_overlays`: temporal pixel std + gradient edge energy across sampled frames
//!    inside top 22% / bottom 25% bands with connected-component bounding boxes.
//! 3. `vote_persistent_bands`: vertical-band temporal OCR voting replacing `WatermarkVisionService`.

use serde::{Deserialize, Serialize};

use crate::AiEngineError;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Bbox {
    pub x0: u32,
    pub y0: u32,
    pub x1: u32,
    pub y1: u32,
}

impl Bbox {
    pub fn width(self) -> u32 {
        self.x1.saturating_sub(self.x0)
    }

    pub fn height(self) -> u32 {
        self.y1.saturating_sub(self.y0)
    }

    pub fn area(self) -> u32 {
        self.width().saturating_mul(self.height())
    }
}

/// 5x5 ellipse structuring element offsets (exact parity with `cv2.getStructuringElement(MORPH_ELLIPSE, (5,5))` = 17 px).
const ELLIPSE_5X5: &[(isize, isize)] = &[
    (-2, 0),
    (-1, -1),
    (-1, 0),
    (-1, 1),
    (0, -2),
    (0, -1),
    (0, 0),
    (0, 1),
    (0, 2),
    (1, -1),
    (1, 0),
    (1, 1),
    (2, 0),
    (-1, -2),
    (-1, 2),
    (1, -2),
    (1, 2),
];

/// Computes grayscale bright-glyph + dark-stroke binary mask (`0` or `255`) from an RGB8 frame.
pub fn build_bright_glyph_mask(
    rgb: &[u8],
    width: usize,
    height: usize,
) -> Result<Vec<u8>, AiEngineError> {
    if width == 0 || height == 0 || rgb.len() != width * height * 3 {
        return Err(AiEngineError::InvalidInput(
            "rgb buffer size mismatch".into(),
        ));
    }
    let len = width * height;
    let mut gray = vec![0u8; len];
    let mut bright = vec![0u8; len];
    for i in 0..len {
        let r = rgb[i * 3] as u32;
        let g = rgb[i * 3 + 1] as u32;
        let b = rgb[i * 3 + 2] as u32;
        // BT.601 luma matching cv2.cvtColor(BGR2GRAY) integer weights.
        let y = ((r * 299 + g * 587 + b * 114 + 500) / 1000) as u8;
        gray[i] = y;
        if y > 195 {
            bright[i] = 255;
        }
    }

    // Separable 25x5 rectangular blackhat: closing(gray) - gray > 30.
    let closed = rect_erode(
        &rect_dilate(&gray, width, height, 12, 2),
        width,
        height,
        12,
        2,
    );
    let mut dark_bin = vec![0u8; len];
    for i in 0..len {
        if closed[i].saturating_sub(gray[i]) > 30 {
            dark_bin[i] = 255;
        }
    }

    let bright_near = dilate_ellipse(&bright, width, height, 2);
    let dark_dil3 = dilate_ellipse(&dark_bin, width, height, 3);
    let mut glyphs = vec![0u8; len];
    let mut glyph_count = 0usize;
    let mut bright_count = 0usize;
    for i in 0..len {
        let stroke = dark_bin[i] & bright_near[i];
        let core = bright[i] & dark_dil3[i];
        let g = core | stroke;
        glyphs[i] = g;
        if g != 0 {
            glyph_count += 1;
        }
        if bright[i] != 0 {
            bright_count += 1;
        }
    }
    if glyph_count == 0 && bright_count > 0 {
        let dark_dil2 = dilate_ellipse(&dark_bin, width, height, 2);
        for i in 0..len {
            glyphs[i] = bright[i] | dark_dil2[i];
        }
    }
    Ok(dilate_ellipse(&glyphs, width, height, 2))
}

fn rect_dilate(src: &[u8], w: usize, h: usize, rx: usize, ry: usize) -> Vec<u8> {
    let mut tmp = vec![0u8; w * h];
    for y in 0..h {
        let row = y * w;
        for x in 0..w {
            let x0 = x.saturating_sub(rx);
            let x1 = (x + rx).min(w - 1);
            let mut m = 0u8;
            for xx in x0..=x1 {
                m = m.max(src[row + xx]);
            }
            tmp[row + x] = m;
        }
    }
    let mut out = vec![0u8; w * h];
    for y in 0..h {
        let y0 = y.saturating_sub(ry);
        let y1 = (y + ry).min(h - 1);
        for x in 0..w {
            let mut m = 0u8;
            for yy in y0..=y1 {
                m = m.max(tmp[yy * w + x]);
            }
            out[y * w + x] = m;
        }
    }
    out
}

fn rect_erode(src: &[u8], w: usize, h: usize, rx: usize, ry: usize) -> Vec<u8> {
    let mut tmp = vec![0u8; w * h];
    for y in 0..h {
        let row = y * w;
        for x in 0..w {
            let x0 = x.saturating_sub(rx);
            let x1 = (x + rx).min(w - 1);
            let mut m = 255u8;
            for xx in x0..=x1 {
                m = m.min(src[row + xx]);
            }
            tmp[row + x] = m;
        }
    }
    let mut out = vec![0u8; w * h];
    for y in 0..h {
        let y0 = y.saturating_sub(ry);
        let y1 = (y + ry).min(h - 1);
        for x in 0..w {
            let mut m = 255u8;
            for yy in y0..=y1 {
                m = m.min(tmp[yy * w + x]);
            }
            out[y * w + x] = m;
        }
    }
    out
}

fn dilate_ellipse(src: &[u8], w: usize, h: usize, iters: usize) -> Vec<u8> {
    let mut cur = src.to_vec();
    let mut next = vec![0u8; w * h];
    for _ in 0..iters {
        next.fill(0);
        for y in 0..h {
            for x in 0..w {
                if cur[y * w + x] == 0 {
                    continue;
                }
                for &(dy, dx) in ELLIPSE_5X5 {
                    let ny = y as isize + dy;
                    let nx = x as isize + dx;
                    if ny >= 0 && nx >= 0 && (ny as usize) < h && (nx as usize) < w {
                        next[ny as usize * w + nx as usize] = 255;
                    }
                }
            }
        }
        std::mem::swap(&mut cur, &mut next);
    }
    cur
}

/// Detects persistent corner logos/watermarks across grayscale frames using temporal pixel
/// variance + Sobel gradient energy inside top 22% and bottom 25% frame bands.
pub fn detect_static_overlays(
    frames_gray: &[&[u8]],
    width: usize,
    height: usize,
    max_std: f32,
    min_grad: f32,
) -> Result<Vec<Bbox>, AiEngineError> {
    if frames_gray.len() < 2 || width < 3 || height < 3 {
        return Err(AiEngineError::InvalidInput(
            "need at least 2 frames >= 3x3".into(),
        ));
    }
    let len = width * height;
    if frames_gray.iter().any(|f| f.len() != len) {
        return Err(AiEngineError::InvalidInput(
            "frame dimension mismatch".into(),
        ));
    }
    let n = frames_gray.len() as f32;
    let top_cut = (height as f32 * 0.22) as usize;
    let bot_cut = (height as f32 * 0.75) as usize;

    let mut mask = vec![0u8; len];
    for y in 1..height - 1 {
        if y >= top_cut && y < bot_cut {
            continue;
        }
        for x in 1..width - 1 {
            let i = y * width + x;
            let mut sum = 0.0f32;
            let mut grad_sum = 0.0f32;
            for f in frames_gray {
                sum += f[i] as f32;
                let gx = (f[i + 1] as f32 - f[i - 1] as f32).abs();
                let gy = (f[i + width] as f32 - f[i - width] as f32).abs();
                grad_sum += gx + gy;
            }
            let mean = sum / n;
            let mut var = 0.0f32;
            for f in frames_gray {
                let d = f[i] as f32 - mean;
                var += d * d;
            }
            if (var / n).sqrt() < max_std && (grad_sum / n) > min_grad {
                mask[i] = 255;
            }
        }
    }

    let dil = rect_dilate(&mask, width, height, 5, 3);
    Ok(connected_components(&dil, width, height, 60, 12, 8))
}

fn connected_components(
    mask: &[u8],
    w: usize,
    h: usize,
    min_area: u32,
    min_w: u32,
    min_h: u32,
) -> Vec<Bbox> {
    let mut seen = vec![false; w * h];
    let mut stack = Vec::new();
    let mut boxes = Vec::new();
    for y in 0..h {
        for x in 0..w {
            let idx = y * w + x;
            if mask[idx] == 0 || seen[idx] {
                continue;
            }
            seen[idx] = true;
            stack.push((x, y));
            let (mut x0, mut y0, mut x1, mut y1) = (x, y, x, y);
            while let Some((cx, cy)) = stack.pop() {
                x0 = x0.min(cx);
                y0 = y0.min(cy);
                x1 = x1.max(cx);
                y1 = y1.max(cy);
                for (ny, nx) in [
                    (cy.wrapping_sub(1), cx),
                    (cy + 1, cx),
                    (cy, cx.wrapping_sub(1)),
                    (cy, cx + 1),
                ] {
                    if ny < h && nx < w {
                        let ni = ny * w + nx;
                        if mask[ni] != 0 && !seen[ni] {
                            seen[ni] = true;
                            stack.push((nx, ny));
                        }
                    }
                }
            }
            let b = Bbox {
                x0: x0 as u32,
                y0: y0 as u32,
                x1: (x1 + 1) as u32,
                y1: (y1 + 1) as u32,
            };
            if b.area() >= min_area && b.width() >= min_w && b.height() >= min_h {
                boxes.push(b);
            }
        }
    }
    boxes
}

#[derive(Debug, Clone, PartialEq)]
pub struct VotedRegion {
    pub bbox: Bbox,
    /// `"subtitle"` for bottom subtitle bands, `"logo"` for border watermarks/logos.
    pub label: String,
    pub votes: usize,
}

struct RegionCluster {
    bbox: Bbox,
    frames: std::collections::BTreeSet<usize>,
    boxes: Vec<Bbox>,
}

fn boxes_match_legacy(a: Bbox, b: Bbox, width: u32, height: u32) -> bool {
    let aw = a.width();
    let ah = a.height();
    let bw = b.width();
    let bh = b.height();
    let inter_x0 = a.x0.max(b.x0);
    let inter_y0 = a.y0.max(b.y0);
    let inter_x1 = a.x1.min(b.x1);
    let inter_y1 = a.y1.min(b.y1);
    let inter_w = inter_x1.saturating_sub(inter_x0);
    let inter_h = inter_y1.saturating_sub(inter_y0);
    let inter_area = inter_w as f64 * inter_h as f64;
    if inter_area > 0.0 {
        let union = aw as f64 * ah as f64 + bw as f64 * bh as f64 - inter_area;
        if inter_area / union.max(1.0) >= 0.25 {
            return true;
        }
    }
    let tol_y = ((height as f64 * 0.04).round() as i64).max(8) as f64;
    let tol_x = ((width as f64 * 0.05).round() as i64).max(10) as f64;
    let ay = (a.y0 as f64 + a.y1 as f64) / 2.0;
    let by = (b.y0 as f64 + b.y1 as f64) / 2.0;
    let ax = (a.x0 as f64 + a.x1 as f64) / 2.0;
    let bx = (b.x0 as f64 + b.x1 as f64) / 2.0;
    if (ay - by).abs() > tol_y || (ax - bx).abs() > tol_x {
        return false;
    }
    // Wide bottom subtitle lines legitimately vary in width across frames.
    if by >= height as f64 * 0.55 && bw as f64 >= width as f64 * 0.30 {
        return true;
    }
    // Do not chain unrelated scene text into a logo cluster just because their
    // centers are nearby; persistent logos keep a similar box size.
    let w_ratio = aw.max(bw) as f64 / aw.min(bw).max(1) as f64;
    let h_ratio = ah.max(bh) as f64 / ah.min(bh).max(1) as f64;
    w_ratio <= 2.0 && h_ratio <= 2.0
}

fn merge_overlapping_voted(regions: Vec<VotedRegion>) -> Vec<VotedRegion> {
    let mut merged: Vec<VotedRegion> = Vec::new();
    for region in regions {
        if let Some(existing) = merged.iter_mut().find(|m| {
            m.label == region.label
                && m.bbox.x0 < region.bbox.x1
                && m.bbox.x1 > region.bbox.x0
                && m.bbox.y0 < region.bbox.y1
                && m.bbox.y1 > region.bbox.y0
        }) {
            existing.bbox = Bbox {
                x0: existing.bbox.x0.min(region.bbox.x0),
                y0: existing.bbox.y0.min(region.bbox.y0),
                x1: existing.bbox.x1.max(region.bbox.x1),
                y1: existing.bbox.y1.max(region.bbox.y1),
            };
            existing.votes = existing.votes.max(region.votes);
        } else {
            merged.push(region);
        }
    }
    merged
}

/// Port of legacy `WatermarkVisionService._vote_regions` + `_filter_target_regions`:
/// clusters OCR boxes in 2D across frames, classifies bottom subtitle bands vs border
/// logos, drops scene text in the middle, caps subtitle/logo regions, and merges overlaps.
pub fn vote_persistent_regions(
    detections: &[OcrDetection],
    total_frames: usize,
    video_width: u32,
    video_height: u32,
    min_vote_ratio: f32,
    min_score: f32,
    max_regions: usize,
) -> Vec<VotedRegion> {
    if total_frames == 0 || video_width == 0 || video_height == 0 {
        return Vec::new();
    }
    let width = video_width as f64;
    let height = video_height as f64;
    let min_width = (width * 0.02).max(2.0);
    let mut clusters: Vec<RegionCluster> = Vec::new();
    for d in detections {
        if d.score < min_score || (d.bbox.width() as f64) < min_width {
            continue;
        }
        let y_center = (d.bbox.y0 as f64 + d.bbox.y1 as f64) / 2.0;
        if y_center > height * 0.25
            && y_center < height * 0.55
            && (d.bbox.width() as f64) < width * 0.70
        {
            continue;
        }
        if let Some(cluster) = clusters
            .iter_mut()
            .find(|c| {
                let anchor = c.boxes.first().copied().unwrap_or(c.bbox);
                boxes_match_legacy(anchor, d.bbox, video_width, video_height)
            })
        {
            cluster.frames.insert(d.frame_idx);
            cluster.boxes.push(d.bbox);
            cluster.bbox = Bbox {
                x0: cluster.bbox.x0.min(d.bbox.x0),
                y0: cluster.bbox.y0.min(d.bbox.y0),
                x1: cluster.bbox.x1.max(d.bbox.x1),
                y1: cluster.bbox.y1.max(d.bbox.y1),
            };
        } else {
            let mut frames = std::collections::BTreeSet::new();
            frames.insert(d.frame_idx);
            clusters.push(RegionCluster {
                bbox: d.bbox,
                frames,
                boxes: vec![d.bbox],
            });
        }
    }
    let min_votes = ((total_frames as f32 * min_vote_ratio).ceil() as usize).max(2);
    let mut regions: Vec<VotedRegion> = Vec::new();
    for cluster in clusters {
        let votes = cluster.frames.len();
        if votes < min_votes {
            continue;
        }
        let x0 = cluster.boxes.iter().map(|b| b.x0).min().unwrap_or(0);
        let x1 = cluster.boxes.iter().map(|b| b.x1).max().unwrap_or(0);
        let y0 = cluster.boxes.iter().map(|b| b.y0).min().unwrap_or(0);
        let y1 = cluster.boxes.iter().map(|b| b.y1).max().unwrap_or(0);
        let pad_x = (width * 0.01) as u32;
        let pad_y = (height * 0.01) as u32;
        let mut rx0 = x0.saturating_sub(pad_x).min(video_width.saturating_sub(2));
        let mut ry0 = y0.saturating_sub(pad_y).min(video_height.saturating_sub(2));
        let rx1 = x1.saturating_add(pad_x).min(video_width);
        let mut ry1 = y1.saturating_add(pad_y).min(video_height);
        let mut rw = rx1.saturating_sub(rx0);
        let mut rh = ry1.saturating_sub(ry0);
        if rw < 2 || rh < 2 {
            continue;
        }
        let y_center = ry0 as f64 + rh as f64 / 2.0;
        let is_subtitle = y_center >= height * 0.55
            && (rw as f64) >= width * 0.30
            && rw > rh;
        let max_allowed_h = ((height * if is_subtitle { 0.25 } else { 0.16 }).round() as u32).max(2);
        if rh > max_allowed_h {
            let y_mid = ry0 as f64 + rh as f64 / 2.0;
            rh = max_allowed_h;
            ry0 = ((y_mid - rh as f64 / 2.0).round() as i64).max(0) as u32;
            ry1 = ry0 + rh;
        }
        let label = if is_subtitle {
            let target_w = ((rw as f64).max(width * 0.70).min(width).round()) as u32;
            rx0 = (((width - target_w as f64) / 2.0).round() as i64).max(0) as u32;
            rx0 = rx0.min(video_width.saturating_sub(target_w));
            rw = target_w;
            "subtitle"
        } else {
            "logo"
        };
        regions.push(VotedRegion {
            bbox: Bbox {
                x0: rx0,
                y0: ry0,
                x1: (rx0 + rw).min(video_width),
                y1: ry1.min(video_height),
            },
            label: label.to_string(),
            votes,
        });
    }

    // Legacy `_filter_target_regions`: keep real bottom subtitle bands + border logos.
    let mut subtitles: Vec<VotedRegion> = Vec::new();
    let mut logos: Vec<VotedRegion> = Vec::new();
    for r in regions {
        let w = r.bbox.width() as f64;
        let h = r.bbox.height() as f64;
        let y_center = r.bbox.y0 as f64 + h / 2.0;
        if r.label == "subtitle" {
            if y_center >= height * 0.55 && w >= width * 0.30 {
                subtitles.push(r);
            }
            continue;
        }
        let border = y_center <= height * 0.25 || y_center >= height * 0.80;
        if !border {
            continue;
        }
        if w <= width * 0.75 && h <= height * 0.25 {
            logos.push(r);
        }
    }
    subtitles.sort_by(|a, b| {
        let ay = a.bbox.y0 as f64 + a.bbox.height() as f64 / 2.0;
        let by = b.bbox.y0 as f64 + b.bbox.height() as f64 / 2.0;
        by.partial_cmp(&ay)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| b.votes.cmp(&a.votes))
    });
    let mut selected: Vec<VotedRegion> = Vec::new();
    if let Some(first) = subtitles.first() {
        selected.push(first.clone());
        for candidate in subtitles.iter().skip(1) {
            if selected.len() >= 3 {
                break;
            }
            let last = selected.last().unwrap();
            let last_top = last.bbox.y0 as i64;
            let cand_bottom = candidate.bbox.y1 as i64;
            if (last_top - cand_bottom) as f64 <= height * 0.08 {
                selected.push(candidate.clone());
            } else {
                break;
            }
        }
    }
    logos.sort_by(|a, b| {
        b.votes.cmp(&a.votes).then_with(|| {
            (b.bbox.width() as u64 * b.bbox.height() as u64)
                .cmp(&(a.bbox.width() as u64 * a.bbox.height() as u64))
        })
    });
    let remaining = max_regions.saturating_sub(selected.len());
    selected.extend(logos.into_iter().take(remaining));
    selected.sort_by(|a, b| b.votes.cmp(&a.votes).then_with(|| b.bbox.width().cmp(&a.bbox.width())));
    merge_overlapping_voted(selected)
}

#[derive(Debug, Clone)]
pub struct OcrDetection {
    pub frame_idx: usize,
    pub bbox: Bbox,
    pub score: f32,
}

/// Clusters per-frame OCR boxes by vertical band and keeps only bands recurring across
/// at least `min_vote_ratio * total_frames` (burned-in subtitles & watermarks, dropping scene text).
pub fn vote_persistent_bands(
    detections: &[OcrDetection],
    total_frames: usize,
    video_width: u32,
    min_vote_ratio: f32,
    min_score: f32,
    max_regions: usize,
) -> Vec<Bbox> {
    if total_frames == 0 || video_width == 0 {
        return Vec::new();
    }
    let min_frames = ((total_frames as f32) * min_vote_ratio).ceil().max(1.0) as usize;
    let mut bands: Vec<(u32, u32, std::collections::BTreeSet<usize>, Bbox)> = Vec::new();

    for d in detections {
        if d.score < min_score || d.bbox.width() < (video_width / 50).max(2) {
            continue;
        }
        let cy = (d.bbox.y0 + d.bbox.y1) / 2;
        if let Some((_, _, frames, acc)) = bands
            .iter_mut()
            .find(|(y0, y1, _, _)| cy >= y0.saturating_sub(14) && cy <= y1.saturating_add(14))
        {
            frames.insert(d.frame_idx);
            acc.x0 = acc.x0.min(d.bbox.x0);
            acc.y0 = acc.y0.min(d.bbox.y0);
            acc.x1 = acc.x1.max(d.bbox.x1);
            acc.y1 = acc.y1.max(d.bbox.y1);
        } else {
            let mut frames = std::collections::BTreeSet::new();
            frames.insert(d.frame_idx);
            bands.push((d.bbox.y0, d.bbox.y1, frames, d.bbox));
        }
    }

    let mut kept: Vec<(usize, Bbox)> = bands
        .into_iter()
        .filter(|(_, _, f, _)| f.len() >= min_frames)
        .map(|(_, _, f, b)| (f.len(), b))
        .collect();
    kept.sort_by(|a, b| b.0.cmp(&a.0));
    kept.truncate(max_regions);
    kept.into_iter().map(|(_, b)| b).collect()
}
