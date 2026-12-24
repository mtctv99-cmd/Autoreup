use std::collections::HashMap;
use std::process::Stdio;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use tokio::io::AsyncWriteExt;
use tokio::process::Command;

use crate::router::{ProviderErrorClass, TierConfig};

/// Converts legacy remote voice ids (`remote:<provider>:<voice>`) to the gateway's raw voice id.
pub fn normalize_tts_voice_id(voice: &str) -> String {
    let trimmed = voice.trim();
    if let Some(rest) = trimmed.strip_prefix("remote:") {
        if let Some((_, voice)) = rest.split_once(':') {
            let v = voice.trim();
            if !v.is_empty() {
                return v.to_string();
            }
        }
    }
    trimmed.to_string()
}

/// ffmpeg writes placeholder sizes when producing WAV on a non-seekable pipe; patch them from the
/// actual byte lengths before validating or caching the result.
fn patch_streamed_wav_sizes(mut bytes: Vec<u8>) -> Result<Vec<u8>, String> {
    if bytes.len() < 12 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"WAVE" {
        return Err("invalid WAV header from ffmpeg".into());
    }
    let riff_size = u32::try_from(bytes.len() - 8).map_err(|_| "WAV too large".to_string())?;
    bytes[4..8].copy_from_slice(&riff_size.to_le_bytes());
    let mut pos = 12usize;
    while pos + 8 <= bytes.len() {
        let id = [
            bytes[pos],
            bytes[pos + 1],
            bytes[pos + 2],
            bytes[pos + 3],
        ];
        let size = u32::from_le_bytes([
            bytes[pos + 4],
            bytes[pos + 5],
            bytes[pos + 6],
            bytes[pos + 7],
        ]);
        let body_start = pos + 8;
        if &id == b"data" {
            let data_len = u32::try_from(bytes.len() - body_start)
                .map_err(|_| "WAV data too large".to_string())?;
            bytes[pos + 4..pos + 8].copy_from_slice(&data_len.to_le_bytes());
            return Ok(bytes);
        }
        let advance = if size == u32::MAX {
            bytes.len().saturating_sub(body_start)
        } else {
            (size as usize).saturating_add((size as usize) % 2)
        };
        let next = body_start
            .checked_add(advance)
            .ok_or_else(|| "WAV chunk overflow".to_string())?;
        if next > bytes.len() {
            return Err("truncated WAV chunk".into());
        }
        pos = next;
    }
    Err("missing data chunk".into())
}

/// Converts non-WAV TTS payloads (e.g. MP3 from remote providers) into PCM16 WAV and validates them.
pub async fn normalize_tts_audio(
    bytes: Vec<u8>,
    ffmpeg_bin: &str,
) -> Result<(Vec<u8>, u64), String> {
    if bytes.starts_with(b"RIFF") {
        let duration_ms = verify_wav_bytes(&bytes)?;
        return Ok((bytes, duration_ms));
    }
    let mut child = Command::new(ffmpeg_bin)
        .args([
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-i",
            "pipe:0",
            "-vn",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            "-f",
            "wav",
            "pipe:1",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("spawn {ffmpeg_bin} for TTS decode: {e}"))?;
    let stdin = child
        .stdin
        .take()
        .ok_or_else(|| "ffmpeg TTS decode stdin unavailable".to_string())?;
    let writer = tokio::spawn(async move {
        let mut stdin = stdin;
        let res = tokio::time::timeout(Duration::from_secs(20), async {
            stdin.write_all(&bytes).await?;
            stdin.shutdown().await
        })
        .await;
        match res {
            Ok(inner) => inner.map_err(|e| format!("write TTS audio to ffmpeg: {e}")),
            Err(_) => Err("timeout feeding TTS audio to ffmpeg".to_string()),
        }
    });
    let output = tokio::time::timeout(Duration::from_secs(60), child.wait_with_output())
        .await
        .map_err(|_| "timeout decoding TTS audio with ffmpeg".to_string())?
        .map_err(|e| format!("wait ffmpeg TTS decode: {e}"))?;
    let write_res = writer
        .await
        .map_err(|e| format!("join ffmpeg TTS writer: {e}"))?;
    if !output.status.success() {
        return Err(format!(
            "ffmpeg TTS decode failed: {}",
            String::from_utf8_lossy(&output.stderr).trim()
        ));
    }
    write_res?;
    let wav = patch_streamed_wav_sizes(output.stdout)?;
    let duration_ms = verify_wav_bytes(&wav)?;
    Ok((wav, duration_ms))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TtsFitPolicy {
    Strict,  // max atempo 1.4x; reject overflow
    Stretch, // max atempo 1.4x, allow trailing slack expansion up to 1.5x window
    Lenient, // allow atempo up to 1.6x + window stretch up to 1.5x
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TtsFitDecision {
    pub fits: bool,
    pub atempo: f64,
    pub padded_window_ms: u64,
    pub reason: Option<String>,
}

/// Computes `atempo` & window padding matching `overlay-fit-and-lane-repair` policy.
pub fn compute_tts_fit(speech_ms: u64, window_ms: u64, policy: TtsFitPolicy) -> TtsFitDecision {
    if speech_ms == 0 || window_ms == 0 {
        return TtsFitDecision {
            fits: false,
            atempo: 1.0,
            padded_window_ms: window_ms,
            reason: Some("zero speech or window duration".into()),
        };
    }
    if speech_ms <= window_ms {
        return TtsFitDecision {
            fits: true,
            atempo: 1.0,
            padded_window_ms: window_ms,
            reason: None,
        };
    }
    let ratio = speech_ms as f64 / window_ms as f64;
    match policy {
        TtsFitPolicy::Strict => {
            if ratio <= 1.4 {
                TtsFitDecision {
                    fits: true,
                    atempo: ratio,
                    padded_window_ms: window_ms,
                    reason: None,
                }
            } else {
                TtsFitDecision {
                    fits: false,
                    atempo: ratio,
                    padded_window_ms: window_ms,
                    reason: Some(format!("speech ratio {ratio:.2} exceeds strict 1.40x")),
                }
            }
        }
        TtsFitPolicy::Stretch => {
            let max_window = ((window_ms as f64) * 1.5).round() as u64;
            let needed = (speech_ms as f64 / 1.4).ceil() as u64;
            if needed <= max_window {
                TtsFitDecision {
                    fits: true,
                    atempo: (speech_ms as f64 / needed.max(window_ms) as f64).clamp(1.0, 1.4),
                    padded_window_ms: needed.max(window_ms),
                    reason: None,
                }
            } else {
                TtsFitDecision {
                    fits: false,
                    atempo: ratio,
                    padded_window_ms: max_window,
                    reason: Some("exceeds 1.4x atempo even with 1.5x stretch".into()),
                }
            }
        }
        TtsFitPolicy::Lenient => {
            let max_window = ((window_ms as f64) * 1.5).round() as u64;
            let needed = (speech_ms as f64 / 1.6).ceil() as u64;
            let target_win = needed.max(window_ms).min(max_window);
            let atempo = (speech_ms as f64 / target_win as f64).max(1.0);
            TtsFitDecision {
                fits: atempo <= 1.65,
                atempo,
                padded_window_ms: target_win,
                reason: if atempo <= 1.65 {
                    None
                } else {
                    Some("exceeds lenient 1.65x ceiling".into())
                },
            }
        }
    }
}

pub fn tts_cache_key(voice_id: &str, language: &str, text: &str, speed: &str) -> String {
    let mut h = Sha256::new();
    h.update(voice_id.as_bytes());
    h.update(b"|");
    h.update(language.as_bytes());
    h.update(b"|");
    h.update(speed.as_bytes());
    h.update(b"|");
    h.update(text.trim().as_bytes());
    format!("tts_v1:{}", hex::encode(h.finalize()))
}

/// Validates uncompressed PCM16 mono/stereo WAV bytes and returns duration in milliseconds (`T07`).
pub fn verify_wav_bytes(bytes: &[u8]) -> Result<u64, String> {
    if bytes.len() < 44 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"WAVE" {
        return Err("invalid RIFF/WAVE header".into());
    }
    let mut pos = 12usize;
    let mut sample_rate: u32 = 0;
    let mut channels: u16 = 0;
    let mut bits_per_sample: u16 = 0;
    let mut data_slice: Option<&[u8]> = None;

    while pos + 8 <= bytes.len() {
        let id = &bytes[pos..pos + 4];
        let size = u32::from_le_bytes([
            bytes[pos + 4],
            bytes[pos + 5],
            bytes[pos + 6],
            bytes[pos + 7],
        ]) as usize;
        pos += 8;
        if pos + size > bytes.len() {
            return Err("truncated WAV chunk".into());
        }
        let body = &bytes[pos..pos + size];
        if id == b"fmt " && size >= 16 {
            let fmt_tag = u16::from_le_bytes([body[0], body[1]]);
            if fmt_tag != 1 {
                return Err(format!("expected PCM16 WAV (fmt=1), got {fmt_tag}"));
            }
            channels = u16::from_le_bytes([body[2], body[3]]);
            sample_rate = u32::from_le_bytes([body[4], body[5], body[6], body[7]]);
            bits_per_sample = u16::from_le_bytes([body[14], body[15]]);
        } else if id == b"data" {
            data_slice = Some(body);
        }
        pos += size + (size % 2);
    }

    let data = data_slice.ok_or_else(|| "missing WAV data chunk".to_string())?;
    if !(1..=2).contains(&channels)
        || !(8000..=48000).contains(&sample_rate)
        || bits_per_sample != 16
    {
        return Err("unsupported WAV format parameters".into());
    }
    let bytes_per_sec = u64::from(sample_rate) * u64::from(channels) * 2;
    if data.is_empty() {
        return Err("empty WAV audio payload".into());
    }
    if !data.iter().any(|&b| b != 0) {
        return Err("silent WAV audio payload".into());
    }
    Ok(((data.len() as u64) * 1000 / bytes_per_sec).max(1))
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TtsBatchItem {
    pub id: String,
    pub voice_id: String,
    pub language: String,
    pub text: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TtsSynthResult {
    pub id: String,
    pub cache_key: String,
    pub from_cache: bool,
    pub duration_ms: u64,
    pub wav_bytes: Vec<u8>,
}

pub struct RemoteTtsClient {
    http: reqwest::Client,
}

impl Default for RemoteTtsClient {
    fn default() -> Self {
        Self::new()
    }
}

impl RemoteTtsClient {
    pub fn new() -> Self {
        Self {
            http: reqwest::Client::new(),
        }
    }

    pub async fn synthesize_one(
        &self,
        tier: &TierConfig,
        voice: &str,
        text: &str,
    ) -> Result<Vec<u8>, (ProviderErrorClass, String)> {
        let base = tier.base_url.trim_end_matches('/');
        let url = if base.ends_with("/v1") {
            format!("{base}/audio/speech")
        } else {
            format!("{base}/v1/audio/speech")
        };
        let voice = normalize_tts_voice_id(voice);
        let mut builder = self
            .http
            .post(&url)
            .timeout(Duration::from_millis(tier.timeout_ms.max(1000)))
            .json(&serde_json::json!({
                "model": voice,
                "voice": voice,
                "input": text,
                "response_format": "wav",
            }));
        if let Some(secret) = tier.resolve_secret() {
            builder = builder.bearer_auth(secret);
        }
        let resp = builder
            .send()
            .await
            .map_err(|e| (ProviderErrorClass::Transient, e.to_string()))?;
        let status = resp.status().as_u16();
        let bytes = resp
            .bytes()
            .await
            .map_err(|e| (ProviderErrorClass::Transient, e.to_string()))?;
        if status >= 400 {
            let class = match status {
                402 | 429 => ProviderErrorClass::Quota,
                401 | 403 => ProviderErrorClass::Authentication,
                400 | 404 => ProviderErrorClass::Configuration,
                _ => ProviderErrorClass::Transient,
            };
            return Err((class, format!("TTS HTTP {status}")));
        }
        Ok(bytes.to_vec())
    }
}

/// Synthesizes items using content-addressed WAV cache (`T07`), avoiding duplicate TTS calls
/// for repeated lines, emitting silent markers for non-speech SFX cues, normalizing Vietnamese
/// numbers/symbols for speech, and dispatching unique uncached items concurrently (up to 6).
pub async fn synthesize_batch_cached(
    client: &RemoteTtsClient,
    tier: &TierConfig,
    items: &[TtsBatchItem],
    cache: &mut HashMap<String, Vec<u8>>,
) -> Result<Vec<TtsSynthResult>, String> {
    synthesize_batch_cached_with_ffmpeg(client, tier, items, cache, "ffmpeg").await
}

pub async fn synthesize_batch_cached_with_ffmpeg(
    client: &RemoteTtsClient,
    tier: &TierConfig,
    items: &[TtsBatchItem],
    cache: &mut HashMap<String, Vec<u8>>,
    ffmpeg_bin: &str,
) -> Result<Vec<TtsSynthResult>, String> {
    const MAX_CONCURRENCY: usize = 6;
    let mut prepared: Vec<(String, String, bool)> = Vec::with_capacity(items.len());
    let mut pending_unique: Vec<(String, String, String)> = Vec::new();
    let mut seen_pending = std::collections::HashSet::new();

    for item in items {
        if crate::tts_text::is_effect_text(&item.text) {
            let key = tts_cache_key(&item.voice_id, &item.language, "__silence__", "1.0");
            prepared.push((key, String::new(), true));
            continue;
        }
        let spoken = crate::tts_text::normalize_tts_text(&item.text, &item.language);
        let key = tts_cache_key(&item.voice_id, &item.language, &spoken, "1.0");
        if !cache.contains_key(&key) && seen_pending.insert(key.clone()) {
            pending_unique.push((key.clone(), item.voice_id.clone(), spoken.clone()));
        }
        prepared.push((key, spoken, false));
    }

    let mut fetched: HashMap<String, (Vec<u8>, u64)> = HashMap::new();
    for chunk in pending_unique.chunks(MAX_CONCURRENCY) {
        let mut set = tokio::task::JoinSet::new();
        for (key, voice, text) in chunk {
            let http = client.http.clone();
            let tier_c = tier.clone();
            let key_c = key.clone();
            let voice_c = voice.clone();
            let text_c = text.clone();
            let ffmpeg_c = ffmpeg_bin.to_string();
            set.spawn(async move {
                let c = RemoteTtsClient { http };
                let bytes = c
                    .synthesize_one(&tier_c, &voice_c, &text_c)
                    .await
                    .map_err(|(_, msg)| msg)?;
                let (wav, dur) = normalize_tts_audio(bytes, &ffmpeg_c).await?;
                Ok::<(String, Vec<u8>, u64), String>((key_c, wav, dur))
            });
        }
        while let Some(res) = set.join_next().await {
            let (key, wav, dur) = res.map_err(|e| format!("tts task join failed: {e}"))??;
            cache.insert(key.clone(), wav.clone());
            fetched.insert(key, (wav, dur));
        }
    }

    let mut out = Vec::with_capacity(items.len());
    let mut emitted = std::collections::HashSet::new();
    for (item, (key, _spoken, is_silent)) in items.iter().zip(prepared.into_iter()) {
        if is_silent {
            out.push(TtsSynthResult {
                id: item.id.clone(),
                cache_key: key,
                from_cache: true,
                duration_ms: 0,
                wav_bytes: Vec::new(),
            });
            continue;
        }
        let first_emit = emitted.insert(key.clone());
        if let Some((wav, dur)) = fetched.get(&key) {
            out.push(TtsSynthResult {
                id: item.id.clone(),
                cache_key: key,
                from_cache: !first_emit,
                duration_ms: *dur,
                wav_bytes: wav.clone(),
            });
        } else if let Some(cached) = cache.get(&key) {
            let duration_ms = verify_wav_bytes(cached)?;
            out.push(TtsSynthResult {
                id: item.id.clone(),
                cache_key: key,
                from_cache: true,
                duration_ms,
                wav_bytes: cached.clone(),
            });
        } else {
            return Err("internal TTS batch error: missing synthesized entry".into());
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn patches_ffmpeg_pipe_placeholder_wav_sizes() {
        let mut wav = Vec::new();
        wav.extend_from_slice(b"RIFF");
        wav.extend_from_slice(&u32::MAX.to_le_bytes());
        wav.extend_from_slice(b"WAVEfmt ");
        wav.extend_from_slice(&16u32.to_le_bytes());
        wav.extend_from_slice(&1u16.to_le_bytes());
        wav.extend_from_slice(&1u16.to_le_bytes());
        wav.extend_from_slice(&16000u32.to_le_bytes());
        wav.extend_from_slice(&32000u32.to_le_bytes());
        wav.extend_from_slice(&2u16.to_le_bytes());
        wav.extend_from_slice(&16u16.to_le_bytes());
        wav.extend_from_slice(b"data");
        wav.extend_from_slice(&u32::MAX.to_le_bytes());
        wav.extend_from_slice(&[0x11, 0x22, 0x33, 0x44, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]);
        let fixed = patch_streamed_wav_sizes(wav).unwrap();
        assert_eq!(u32::from_le_bytes(fixed[4..8].try_into().unwrap()) as usize, fixed.len() - 8);
        assert_eq!(u32::from_le_bytes(fixed[40..44].try_into().unwrap()), 16);
        assert!(verify_wav_bytes(&fixed).unwrap() > 0);
    }
}
