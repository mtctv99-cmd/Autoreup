//! Silero-VAD segment padding and Paraformer `us_cif_peak` token/timestamp alignment.
//! Matches production `adapters_stt.py` sentence limits (`6s / 42 chars`) while handling
//! `sherpa-onnx` Paraformer `2023-09-14` BPE `@@` tokens and punctuation strings.

use serde::{Deserialize, Serialize};

use crate::AiEngineError;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AlignedSegment {
    pub start_ms: u64,
    pub end_ms: u64,
    pub text: String,
}

#[derive(Debug, Clone, Copy)]
pub struct SentenceSplitConfig {
    pub max_duration_ms: u64,
    pub max_chars: usize,
    pub gap_split_ms: u64,
    pub tail_ms: u64,
}

impl Default for SentenceSplitConfig {
    fn default() -> Self {
        Self {
            max_duration_ms: 6_000,
            max_chars: 42,
            gap_split_ms: 650,
            tail_ms: 180,
        }
    }
}

/// Splits any speech span longer than `max_ms` at the lowest-RMS energy valley
/// inside `[lo + min_ms, lo + max_ms]` so Paraformer stays inside its short-utterance
/// sweet spot without slicing mid-syllable.
pub fn split_long_spans_on_energy(
    spans_ms: &[(u64, u64)],
    samples: &[f32],
    sample_rate: usize,
    min_ms: u64,
    max_ms: u64,
) -> Vec<(u64, u64)> {
    let sr = sample_rate.max(1);
    let win_samples = (sr / 10).max(1); // 100ms RMS window
    let step_samples = (sr / 20).max(1); // 50ms hop
    let mut out = Vec::with_capacity(spans_ms.len());
    for &(orig_lo, orig_hi) in spans_ms {
        let mut lo = orig_lo;
        while orig_hi.saturating_sub(lo) > max_ms {
            let search_lo = lo.saturating_add(min_ms).min(orig_hi);
            let search_hi = lo.saturating_add(max_ms).min(orig_hi);
            let s_lo = ((search_lo as usize) * sr / 1000).min(samples.len());
            let s_hi = ((search_hi as usize) * sr / 1000).min(samples.len());
            let mut best_ms = search_hi;
            let mut best_energy = f64::INFINITY;
            let mut pos = s_lo;
            while pos + win_samples <= s_hi {
                let energy: f64 = samples[pos..pos + win_samples]
                    .iter()
                    .map(|&x| f64::from(x) * f64::from(x))
                    .sum();
                if energy < best_energy {
                    best_energy = energy;
                    best_ms = ((pos + win_samples / 2) as u64 * 1000) / sr as u64;
                }
                pos += step_samples;
            }
            let cut = best_ms.max(lo + 1000).min(orig_hi);
            out.push((lo, cut));
            lo = cut;
        }
        if orig_hi > lo {
            out.push((lo, orig_hi));
        }
    }
    out
}

/// Pads Silero-VAD speech intervals by `pad_ms` (default 300ms to prevent clipping leading
/// syllables like `正` observed at 200ms), clamps to `[0, total_ms]`, and merges overlaps.
pub fn pad_vad_segments(
    segments_ms: &[(u64, u64)],
    total_ms: u64,
    pad_ms: u64,
    merge_gap_ms: u64,
) -> Vec<(u64, u64)> {
    let mut padded: Vec<(u64, u64)> = segments_ms
        .iter()
        .filter(|(a, b)| b > a && *a < total_ms)
        .map(|(a, b)| {
            (
                a.saturating_sub(pad_ms),
                b.saturating_add(pad_ms).min(total_ms),
            )
        })
        .collect();
    padded.sort_unstable();
    let mut merged: Vec<(u64, u64)> = Vec::with_capacity(padded.len());
    for (lo, hi) in padded {
        if let Some(prev) = merged.last_mut() {
            if lo <= prev.1.saturating_add(merge_gap_ms) {
                prev.1 = prev.1.max(hi);
                continue;
            }
        }
        merged.push((lo, hi));
    }
    merged
}

#[derive(Debug, Clone)]
struct WordPiece {
    start_ms: u64,
    end_ms: u64,
    text: String,
    is_latin: bool,
}

/// Merges Paraformer BPE subword pieces (`ye@@`, `ster@@`, `day` -> `yesterday`) and
/// groups tokens into monotonic `6s / 42 char` sentences using timestamps and gaps.
pub fn align_paraformer_tokens(
    tokens: &[String],
    timestamps_s: &[f32],
    offset_ms: u64,
    window_end_ms: u64,
    punct_text: Option<&str>,
    cfg: SentenceSplitConfig,
) -> Result<Vec<AlignedSegment>, AiEngineError> {
    if tokens.is_empty() {
        return Ok(Vec::new());
    }
    if tokens.len() != timestamps_s.len() {
        return Err(AiEngineError::InvalidInput(format!(
            "token/timestamp length mismatch: {} vs {}",
            tokens.len(),
            timestamps_s.len()
        )));
    }

    let mut pieces: Vec<WordPiece> = Vec::with_capacity(tokens.len());
    let mut buf = String::new();
    let mut buf_start: Option<u64> = None;
    let mut last_ts_ms = offset_ms;

    for (tok, &ts_s) in tokens.iter().zip(timestamps_s.iter()) {
        if !ts_s.is_finite() || ts_s < 0.0 {
            return Err(AiEngineError::InvalidInput(format!(
                "invalid timestamp {ts_s} for token {tok:?}"
            )));
        }
        let abs_ms = offset_ms
            .saturating_add((ts_s * 1000.0).round() as u64)
            .min(window_end_ms)
            .max(last_ts_ms);
        last_ts_ms = abs_ms;

        if let Some(stem) = tok.strip_suffix("@@") {
            if buf_start.is_none() {
                buf_start = Some(abs_ms);
            }
            buf.push_str(stem);
            continue;
        }

        let start = buf_start.take().unwrap_or(abs_ms);
        buf.push_str(tok);
        let text = std::mem::take(&mut buf);
        if text.trim().is_empty() {
            continue;
        }
        let is_latin = text.bytes().all(|b| b.is_ascii());
        pieces.push(WordPiece {
            start_ms: start,
            end_ms: abs_ms.saturating_add(cfg.tail_ms).min(window_end_ms),
            text,
            is_latin,
        });
    }

    if !buf.is_empty() {
        let start = buf_start.unwrap_or(last_ts_ms);
        pieces.push(WordPiece {
            start_ms: start,
            end_ms: last_ts_ms.saturating_add(cfg.tail_ms).min(window_end_ms),
            text: buf,
            is_latin: true,
        });
    }

    // Attach optional sentence-level punctuation characters back onto word boundaries.
    let punct_after = punct_text
        .map(|pt| map_punctuation_breaks(&pieces, pt))
        .unwrap_or_else(|| vec![None; pieces.len()]);

    let mut segments = Vec::new();
    let mut cur_text = String::new();
    let mut cur_start = 0u64;
    let mut cur_end = 0u64;
    let mut prev_latin = false;

    for (i, piece) in pieces.iter().enumerate() {
        let gap = if cur_text.is_empty() {
            0
        } else {
            piece.start_ms.saturating_sub(cur_end)
        };
        let char_count = cur_text.chars().count() + piece.text.chars().count();
        let dur = piece.end_ms.saturating_sub(cur_start);
        if !cur_text.is_empty()
            && (gap >= cfg.gap_split_ms || dur > cfg.max_duration_ms || char_count > cfg.max_chars)
        {
            segments.push(AlignedSegment {
                start_ms: cur_start,
                end_ms: cur_end.max(cur_start + 1).min(window_end_ms),
                text: cur_text.trim().to_string(),
            });
            cur_text.clear();
            prev_latin = false;
        }

        if cur_text.is_empty() {
            cur_start = piece.start_ms;
        } else if prev_latin || piece.is_latin {
            cur_text.push(' ');
        }
        cur_text.push_str(&piece.text);
        cur_end = piece.end_ms.max(cur_end);
        prev_latin = piece.is_latin;

        if let Some(p) = punct_after[i] {
            cur_text.push(p);
            if matches!(p, '。' | '！' | '？' | '.' | '!' | '?')
                || (p == '，' && cur_text.chars().count() >= 14)
            {
                segments.push(AlignedSegment {
                    start_ms: cur_start,
                    end_ms: cur_end.max(cur_start + 1).min(window_end_ms),
                    text: cur_text.trim().to_string(),
                });
                cur_text.clear();
                prev_latin = false;
            }
        }
    }

    if !cur_text.is_empty() {
        segments.push(AlignedSegment {
            start_ms: cur_start,
            end_ms: cur_end.max(cur_start + 1).min(window_end_ms),
            text: cur_text.trim().to_string(),
        });
    }

    // Clamp consecutive end_ms <= next start_ms so downstream timeline validators always pass.
    for i in 1..segments.len() {
        if segments[i].start_ms < segments[i - 1].end_ms {
            let boundary = segments[i].start_ms;
            if boundary > segments[i - 1].start_ms {
                segments[i - 1].end_ms = boundary;
            } else {
                segments[i].start_ms = segments[i - 1].end_ms;
            }
        }
    }
    segments.retain(|s| s.end_ms > s.start_ms && !s.text.is_empty());
    Ok(segments)
}

fn is_punct(c: char) -> bool {
    matches!(
        c,
        '，' | '。' | '？' | '！' | '、' | '；' | '：' | ',' | '.' | '?' | '!' | ';' | ':'
    )
}

/// Splits an oversized punctuated STT segment proportionally by character count.
///
/// ponytail: `speech_seaco_paraformer_large` int8 lacks `us_cif_peak` timestamps so
/// `stt_sherpa_bin` can emit one span per clip; swap to a timestamp-enabled Paraformer
/// ONNX and unmerge VAD splits in `stt_sherpa_bin` for frame-exact boundaries.
pub fn split_oversized_segment(
    start_ms: u64,
    end_ms: u64,
    text: &str,
    cfg: SentenceSplitConfig,
) -> Vec<AlignedSegment> {
    let trimmed = text.trim();
    let total_ms = end_ms.saturating_sub(start_ms);
    let total_chars = trimmed.chars().count();
    if trimmed.is_empty()
        || total_ms == 0
        || (total_ms <= cfg.max_duration_ms && total_chars <= cfg.max_chars)
    {
        return if trimmed.is_empty() || total_ms == 0 {
            Vec::new()
        } else {
            vec![AlignedSegment {
                start_ms,
                end_ms,
                text: trimmed.to_string(),
            }]
        };
    }

    let mut clauses = Vec::new();
    let mut cur = String::new();
    let mut cur_len = 0usize;
    for ch in trimmed.chars() {
        cur.push(ch);
        cur_len += 1;
        let strong = matches!(ch, '。' | '！' | '？' | '；' | '.' | '!' | '?' | ';');
        let comma = matches!(ch, '，' | ',' | '、');
        if strong || (comma && cur_len >= 12) || cur_len >= cfg.max_chars {
            let piece = cur.trim();
            if !piece.is_empty() {
                clauses.push(piece.to_string());
            }
            cur.clear();
            cur_len = 0;
        }
    }
    if !cur.trim().is_empty() {
        clauses.push(cur.trim().to_string());
    }

    let mut parts: Vec<String> = Vec::new();
    for clause in clauses {
        if let Some(prev) = parts.last_mut() {
            let prev_len = prev.chars().count();
            let ends_strong = prev
                .chars()
                .last()
                .is_some_and(|c| matches!(c, '。' | '！' | '？' | '.' | '!' | '?'));
            if prev_len + clause.chars().count() <= cfg.max_chars && (!ends_strong || prev_len < 12)
            {
                prev.push_str(&clause);
                continue;
            }
        }
        parts.push(clause);
    }

    if parts.len() <= 1 || (total_ms as usize) < parts.len() {
        return vec![AlignedSegment {
            start_ms,
            end_ms,
            text: trimmed.to_string(),
        }];
    }

    let weights: Vec<usize> = parts
        .iter()
        .map(|p| p.chars().filter(|c| !c.is_whitespace()).count().max(1))
        .collect();
    let weight_sum: usize = weights.iter().sum();
    let total = parts.len();
    let mut out = Vec::with_capacity(total);
    let mut cursor = start_ms;
    let mut acc = 0usize;
    for (idx, (part, weight)) in parts.into_iter().zip(weights).enumerate() {
        acc += weight;
        let remaining = total - idx - 1;
        let next_end = if idx + 1 == total {
            end_ms
        } else {
            let target = start_ms + (total_ms.saturating_mul(acc as u64)) / (weight_sum as u64);
            target
                .max(cursor + 1)
                .min(end_ms.saturating_sub(remaining as u64))
        };
        if next_end <= cursor {
            break;
        }
        out.push(AlignedSegment {
            start_ms: cursor,
            end_ms: next_end,
            text: part,
        });
        cursor = next_end;
    }
    out
}

fn map_punctuation_breaks(pieces: &[WordPiece], punct_text: &str) -> Vec<Option<char>> {
    let mut out = vec![None; pieces.len()];
    let mut iter = punct_text.chars().peekable();
    for (idx, piece) in pieces.iter().enumerate() {
        for expected in piece.text.chars() {
            if expected.is_whitespace() {
                continue;
            }
            while let Some(&c) = iter.peek() {
                if c.is_whitespace() {
                    iter.next();
                    continue;
                }
                if c.eq_ignore_ascii_case(&expected) {
                    iter.next();
                    break;
                }
                if is_punct(c) {
                    iter.next();
                } else {
                    break;
                }
            }
        }
        while let Some(&c) = iter.peek() {
            if c.is_whitespace() {
                iter.next();
                continue;
            }
            if is_punct(c) {
                out[idx] = Some(c);
                iter.next();
            } else {
                break;
            }
        }
    }
    out
}
