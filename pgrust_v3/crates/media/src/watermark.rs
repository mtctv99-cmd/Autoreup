use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WatermarkEngine {
    Boxblur,
    Telea,
    Skip,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WatermarkRegion {
    pub x: u32,
    pub y: u32,
    pub width: u32,
    pub height: u32,
    pub start_ms: Option<u64>,
    pub end_ms: Option<u64>,
    pub kind: String, // "subtitle" | "logo" | "watermark"
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WatermarkPlan {
    pub engine: WatermarkEngine,
    pub regions: Vec<WatermarkRegion>,
    pub video_width: u32,
    pub video_height: u32,
}

/// Coalesces adjacent/overlapping blur regions (mirroring `OverlayRenderService._coalesce_boxblur_regions`)
/// so FFmpeg filtergraph stays small and avoids 1200s filter explosion (`0.1.26` fix).
pub fn coalesce_blur_regions(
    regions: &[WatermarkRegion],
    video_width: u32,
    video_height: u32,
    max_regions: usize,
) -> Vec<WatermarkRegion> {
    if regions.is_empty() {
        return Vec::new();
    }
    let mut clamped: Vec<WatermarkRegion> = regions
        .iter()
        .filter_map(|r| {
            if r.width == 0 || r.height == 0 || video_width == 0 || video_height == 0 {
                return None;
            }
            let x = r.x.min(video_width.saturating_sub(2));
            let y = r.y.min(video_height.saturating_sub(2));
            let w = r.width.min(video_width - x).max(2);
            let h = r.height.min(video_height - y).max(2);
            Some(WatermarkRegion {
                x,
                y,
                width: w,
                height: h,
                start_ms: r.start_ms,
                end_ms: r.end_ms,
                kind: r.kind.clone(),
            })
        })
        .collect();

    if clamped.len() <= 1 {
        return clamped;
    }

    // Merge overlapping/close boxes with same time window.
    let mut merged: Vec<WatermarkRegion> = Vec::new();
    for item in clamped.drain(..) {
        if let Some(existing) = merged.iter_mut().find(|m| {
            m.kind == item.kind
                && m.start_ms == item.start_ms
                && m.end_ms == item.end_ms
                && boxes_overlap_or_near(m, &item, 16)
        }) {
            let x1 = existing.x.min(item.x);
            let y1 = existing.y.min(item.y);
            let x2 = (existing.x + existing.width).max(item.x + item.width);
            let y2 = (existing.y + existing.height).max(item.y + item.height);
            existing.x = x1;
            existing.y = y1;
            existing.width = x2 - x1;
            existing.height = y2 - y1;
        } else {
            merged.push(item);
        }
    }

    if max_regions > 0 && merged.len() > max_regions {
        // Collapse into bounding boxes per kind to prevent filter timeouts.
        let mut by_kind: Vec<WatermarkRegion> = Vec::new();
        for item in merged {
            if let Some(acc) = by_kind.iter_mut().find(|m| m.kind == item.kind) {
                let x1 = acc.x.min(item.x);
                let y1 = acc.y.min(item.y);
                let x2 = (acc.x + acc.width).max(item.x + item.width);
                let y2 = (acc.y + acc.height).max(item.y + item.height);
                acc.x = x1;
                acc.y = y1;
                acc.width = x2 - x1;
                acc.height = y2 - y1;
                acc.start_ms = None;
                acc.end_ms = None;
            } else {
                by_kind.push(item);
            }
        }
        return by_kind;
    }

    merged
}

fn boxes_overlap_or_near(a: &WatermarkRegion, b: &WatermarkRegion, pad: u32) -> bool {
    let ax1 = a.x.saturating_sub(pad);
    let ay1 = a.y.saturating_sub(pad);
    let ax2 = a.x + a.width + pad;
    let ay2 = a.y + a.height + pad;
    let bx1 = b.x;
    let by1 = b.y;
    let bx2 = b.x + b.width;
    let by2 = b.y + b.height;
    ax1 < bx2 && ax2 > bx1 && ay1 < by2 && ay2 > by1
}
