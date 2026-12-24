use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SttSegment {
    pub start_ms: u64,
    pub end_ms: u64,
    pub text: String,
    pub chunk_index: u32,
}

/// Deduplicates and normalizes overlapping STT segments across adjacent chunks (`T05`).
/// Segments whose midpoint falls outside the chunk's `[nominal_start_ms, nominal_end_ms)`
/// (except the final chunk's inclusive right edge) are owned by the neighbor chunk,
/// preventing boundary duplication while preserving speech spanning the cut point.
pub fn merge_overlap_segments(
    chunk_windows: &[(u32, u64, u64)], // (chunk_index, nominal_start_ms, nominal_end_ms)
    raw_segments: &[SttSegment],
) -> Vec<SttSegment> {
    let last_chunk = chunk_windows.iter().map(|c| c.0).max().unwrap_or(0);
    let mut kept: Vec<SttSegment> = Vec::new();

    for seg in raw_segments {
        let trimmed = seg.text.trim();
        if trimmed.is_empty() || seg.end_ms <= seg.start_ms {
            continue;
        }
        let Some(&(_, nom_start, nom_end)) = chunk_windows
            .iter()
            .find(|(idx, _, _)| *idx == seg.chunk_index)
        else {
            continue;
        };
        let midpoint = seg.start_ms + (seg.end_ms - seg.start_ms) / 2;
        let in_owner_window = if seg.chunk_index == last_chunk {
            midpoint >= nom_start && midpoint <= nom_end
        } else {
            midpoint >= nom_start && midpoint < nom_end
        };
        if !in_owner_window {
            continue;
        }
        kept.push(SttSegment {
            start_ms: seg.start_ms,
            end_ms: seg.end_ms,
            text: trimmed.to_string(),
            chunk_index: seg.chunk_index,
        });
    }

    kept.sort_by_key(|s| (s.start_ms, s.end_ms, s.chunk_index));

    // Also clamp/dedup any residual timestamp overlap or near-identical text at boundary.
    let mut deduped: Vec<SttSegment> = Vec::with_capacity(kept.len());
    for mut seg in kept {
        if let Some(prev) = deduped.last_mut() {
            if seg.start_ms < prev.end_ms {
                let overlap = prev.end_ms - seg.start_ms;
                let norm_prev: String = prev.text.chars().filter(|c| !c.is_whitespace()).collect();
                let norm_curr: String = seg.text.chars().filter(|c| !c.is_whitespace()).collect();
                if norm_prev == norm_curr || (overlap * 2 >= (seg.end_ms - seg.start_ms)) {
                    continue;
                }
                seg.start_ms = prev.end_ms;
                if seg.end_ms <= seg.start_ms {
                    continue;
                }
            }
        }
        deduped.push(seg);
    }
    deduped
}
