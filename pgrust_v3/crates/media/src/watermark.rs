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
    #[serde(alias = "w")]
    pub width: u32,
    #[serde(alias = "h")]
    pub height: u32,
    pub start_ms: Option<u64>,
    pub end_ms: Option<u64>,
    #[serde(alias = "label")]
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
/// Resolve cleanup before overlay. Explicit LaMa must never degrade to blur.
pub(crate) fn cleanup_plan(
    payload: &serde_json::Value,
    width: u32,
    height: u32,
    available: bool,
) -> Result<(WatermarkEngine, Vec<WatermarkRegion>, bool), String> {
    let rc = &payload["render_config"];
    let engine = rc["inpaint_engine"]
        .as_str()
        .or_else(|| payload["watermark_engine"].as_str())
        .unwrap_or("auto");
    let lama = match engine {
        "auto" => available,
        "lama" => true,
        "boxblur" | "skip" => false,
        _ => return Err(format!("unknown cleanup engine {engine}")),
    };
    let sub = rc["remove_sub"].as_bool().unwrap_or(true);
    let logo = rc["remove_watermark"].as_bool().unwrap_or(true);
    if engine == "skip" || (!sub && !logo) {
        return Ok((WatermarkEngine::Skip, vec![], false));
    }
    let explicit = !rc["inpaint_regions"].is_null();
    let raw = if explicit {
        &rc["inpaint_regions"]
    } else {
        &payload["blur_regions"]
    };
    let mut regions: Vec<WatermarkRegion> = if raw.is_null() {
        vec![]
    } else {
        serde_json::from_value(raw.clone()).map_err(|e| format!("invalid cleanup regions: {e}"))?
    };
    for r in &mut regions {
        r.kind.make_ascii_lowercase();
    }
    regions.retain(|r| if r.kind == "subtitle" { sub } else { logo });
    // OCR can lock onto lower captions instead of the actual dialogue row.
    // Only expand the stroke search for automatic LaMa masks, preserving timing.
    if lama && sub && !explicit {
        let top = height * 825 / 1080;
        let bottom = height * 1020 / 1080;
        let mut found = false;
        for r in regions.iter_mut().filter(|r| r.kind == "subtitle") {
            found = true;
            if r.y >= top && r.y <= height * 9 / 10 {
                let end = r.y.saturating_add(r.height).max(bottom).min(height);
                r.y = top;
                r.height = end - top;
            }
        }
        if !found {
            regions.push(WatermarkRegion {
                x: width / 8,
                y: top,
                width: width * 3 / 4,
                height: bottom - top,
                start_ms: None,
                end_ms: None,
                kind: "subtitle".into(),
            });
        }
    }
    let survey = lama
        && !explicit
        && payload["transcript"]["segments"]
            .as_array()
            .is_some_and(|s| !s.is_empty());
    if regions.is_empty() && !survey {
        return Ok((WatermarkEngine::Skip, regions, false));
    }
    let filter = match (lama, engine) {
        (true, _) => WatermarkEngine::Skip,
        _ => WatermarkEngine::Boxblur,
    };
    Ok((filter, regions, lama))
}

#[test]
fn lama_covers_stale_dialogue_band_and_respects_overrides() {
    use serde_json::json;
    let mut payload = json!({"watermark_engine":"auto", "blur_regions":[
        {"x":1490,"y":26,"w":410,"h":84,"label":"logo"},
        {"x":240,"y":922,"width":1440,"height":72,"kind":"subtitle"}]});
    let (filter, regions, lama) = cleanup_plan(&payload, 1920, 1080, true).unwrap();
    assert!(lama && filter == WatermarkEngine::Skip);
    assert_eq!(regions[0].y, 26);
    assert!(regions[1].y <= 852 && regions[1].y + regions[1].height >= 1005);
    let (filter, regions, lama) = cleanup_plan(&payload, 1920, 1080, false).unwrap();
    assert!(!lama && filter == WatermarkEngine::Boxblur);
    assert_eq!(regions[1].y, 922);
    payload["render_config"] = json!({"remove_sub":false});
    assert_eq!(cleanup_plan(&payload, 1920, 1080, true).unwrap().1.len(), 1);
    payload["render_config"] = json!({"inpaint_engine":"lama","remove_watermark":false,"inpaint_regions":payload["blur_regions"]});
    let (_, regions, lama) = cleanup_plan(&payload, 1920, 1080, false).unwrap();
    assert!(lama && regions.len() == 1 && regions[0].y == 922);
    let (_, regions, _) = cleanup_plan(&json!({}), 1280, 720, true).unwrap();
    assert_eq!((regions[0].y, regions[0].height), (550, 130));
}
