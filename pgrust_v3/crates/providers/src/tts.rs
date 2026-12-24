use std::collections::HashMap;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::router::{ProviderErrorClass, TierConfig};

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
            set.spawn(async move {
                let c = RemoteTtsClient { http };
                let wav = c
                    .synthesize_one(&tier_c, &voice_c, &text_c)
                    .await
                    .map_err(|(_, msg)| msg)?;
                let dur = verify_wav_bytes(&wav)?;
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
