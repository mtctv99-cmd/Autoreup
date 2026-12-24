use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AudioSegmentSpec {
    pub chunk_index: u32,
    pub nominal_start_ms: u64,
    pub nominal_end_ms: u64,
    pub extract_start_ms: u64,
    pub extract_end_ms: u64,
    pub overlap_left_ms: u64,
    pub overlap_right_ms: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AudioChunkPlan {
    pub total_duration_ms: u64,
    pub overlap_ms: u64,
    pub chunks: Vec<AudioSegmentSpec>,
}

impl AudioChunkPlan {
    /// Builds deterministic rational-ms chunk windows with explicit boundary overlap
    /// so STT never drops speech across chunk cuts.
    pub fn build(total_duration_ms: u64, num_chunks: u32, overlap_ms: u64) -> Self {
        let count = num_chunks.max(1);
        let mut chunks = Vec::with_capacity(count as usize);
        for i in 0..count {
            let nom_start =
                (u128::from(total_duration_ms) * u128::from(i) / u128::from(count)) as u64;
            let nom_end =
                (u128::from(total_duration_ms) * u128::from(i + 1) / u128::from(count)) as u64;
            let extract_start = if i == 0 {
                nom_start
            } else {
                nom_start.saturating_sub(overlap_ms)
            };
            let extract_end = if i + 1 == count {
                nom_end
            } else {
                (nom_end + overlap_ms).min(total_duration_ms)
            };
            chunks.push(AudioSegmentSpec {
                chunk_index: i,
                nominal_start_ms: nom_start,
                nominal_end_ms: nom_end,
                extract_start_ms: extract_start,
                extract_end_ms: extract_end,
                overlap_left_ms: nom_start.saturating_sub(extract_start),
                overlap_right_ms: extract_end.saturating_sub(nom_end),
            });
        }
        Self {
            total_duration_ms,
            overlap_ms,
            chunks,
        }
    }
}

fn fmt_ms_seconds(ms: u64) -> String {
    format!("{}.{:03}", ms / 1000, ms % 1000)
}

/// Builds argv for FFmpeg 16kHz mono PCM16 WAV extraction (zero shell interpolation).
pub fn build_audio_chunk_args(
    source_path: &str,
    out_wav_path: &str,
    spec: &AudioSegmentSpec,
    has_audio: bool,
) -> Vec<String> {
    let dur_ms = spec
        .extract_end_ms
        .saturating_sub(spec.extract_start_ms)
        .max(1);
    let dur = fmt_ms_seconds(dur_ms);
    if !has_audio {
        return vec![
            "-hide_banner".into(),
            "-loglevel".into(),
            "error".into(),
            "-nostdin".into(),
            "-f".into(),
            "lavfi".into(),
            "-i".into(),
            "anullsrc=r=16000:cl=mono".into(),
            "-t".into(),
            dur,
            "-c:a".into(),
            "pcm_s16le".into(),
            "-y".into(),
            out_wav_path.into(),
        ];
    }
    vec![
        "-hide_banner".into(),
        "-loglevel".into(),
        "error".into(),
        "-nostdin".into(),
        "-ss".into(),
        fmt_ms_seconds(spec.extract_start_ms),
        "-t".into(),
        dur,
        "-i".into(),
        source_path.into(),
        "-vn".into(),
        "-acodec".into(),
        "pcm_s16le".into(),
        "-ar".into(),
        "16000".into(),
        "-ac".into(),
        "1".into(),
        "-y".into(),
        out_wav_path.into(),
    ]
}
