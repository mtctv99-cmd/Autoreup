use std::collections::HashMap;
use std::process::Stdio;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWriteExt};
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
    if bytes[4..8] == u32::MAX.to_le_bytes() {
        bytes[4..8].copy_from_slice(&riff_size.to_le_bytes());
    }
    let mut pos = 12usize;
    while pos + 8 <= bytes.len() {
        let id = [bytes[pos], bytes[pos + 1], bytes[pos + 2], bytes[pos + 3]];
        let size = u32::from_le_bytes([
            bytes[pos + 4],
            bytes[pos + 5],
            bytes[pos + 6],
            bytes[pos + 7],
        ]);
        let body_start = pos + 8;
        if &id == b"data" {
            if size != u32::MAX {
                return Ok(bytes);
            }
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
    decode_audio(bytes, ffmpeg_bin)
        .await
        .map_err(|(_, msg)| msg)
}
async fn bounded_output(reader: impl AsyncRead + Unpin, limit: usize) -> Result<Vec<u8>, TtsError> {
    let mut data = Vec::new();
    reader
        .take(limit as u64 + 1)
        .read_to_end(&mut data)
        .await
        .map_err(|e| transient(format!("read TTS decoder output: {e}")))?;
    if data.len() > limit {
        return Err(invalid("TTS decoder output exceeds size limit".into()));
    }
    Ok(data)
}
async fn decode_audio(bytes: Vec<u8>, ffmpeg_bin: &str) -> Result<(Vec<u8>, u64), TtsError> {
    if bytes.len() > MAX_RESPONSE {
        return Err(invalid("TTS input exceeds size limit".into()));
    }
    if bytes.starts_with(b"RIFF") {
        let duration_ms = verify_wav_bytes(&bytes).map_err(invalid)?;
        return Ok((bytes, duration_ms));
    }
    let mut cmd = Command::new(ffmpeg_bin);
    cmd.args([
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
    ]);
    let output = run_decoder(cmd, bytes, Duration::from_secs(60)).await?;
    let wav = patch_streamed_wav_sizes(output).map_err(invalid)?;
    let duration_ms = verify_wav_bytes(&wav).map_err(invalid)?;
    Ok((wav, duration_ms))
}
async fn run_decoder(
    mut cmd: Command,
    bytes: Vec<u8>,
    deadline: Duration,
) -> Result<Vec<u8>, TtsError> {
    let mut child = cmd
        .kill_on_drop(true)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| transient(format!("spawn TTS decoder: {e}")))?;
    let mut stdin = child.stdin.take().expect("piped stdin");
    let stdout = child.stdout.take().expect("piped stdout");
    // Cancellation drops both pipes and the kill-on-drop child together.
    let feed = async move {
        tokio::time::timeout(Duration::from_secs(20), async {
            stdin.write_all(&bytes).await?;
            stdin.shutdown().await
        })
        .await
        .map_err(|_| transient("timeout feeding TTS decoder".into()))?
        .map_err(|e| invalid(format!("TTS decoder rejected input: {e}")))
    };
    let wait = async {
        let status = child
            .wait()
            .await
            .map_err(|e| transient(format!("wait TTS decoder: {e}")))?;
        if !status.success() {
            return Err(invalid("ffmpeg TTS decode failed".into()));
        }
        Ok(())
    };
    let (_, output, _) = tokio::time::timeout(deadline, async {
        tokio::try_join!(feed, bounded_output(stdout, MAX_WAV), wait)
    })
    .await
    .map_err(|_| transient("timeout decoding TTS audio with ffmpeg".into()))??;
    Ok(output)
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

/// Validate the whole container, allowing silent PCM for media assembly.
/// Returns sample rate, channel count and complete PCM frames.
pub fn parse_pcm16_wav(bytes: &[u8]) -> Result<(u32, u16, &[u8]), String> {
    let (rate, channels, data) = parse_extracted_pcm16_wav(bytes)?;
    if data.is_empty() {
        return Err("empty or incomplete WAV audio frame".into());
    }
    Ok((rate, channels, data))
}

/// Raw FFmpeg extraction beyond the audio track can have a zero-length data chunk.
pub fn parse_extracted_pcm16_wav(bytes: &[u8]) -> Result<(u32, u16, &[u8]), String> {
    if bytes.len() < 44 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"WAVE" {
        return Err("invalid RIFF/WAVE header".into());
    }
    let riff = u32::from_le_bytes(bytes[4..8].try_into().unwrap());
    let actual = u32::try_from(bytes.len() - 8).map_err(|_| "WAV too large")?;
    if riff != u32::MAX && riff != actual {
        return Err("invalid RIFF length".into());
    }
    let mut pos = 12;
    let mut format = None;
    let mut payload = None;
    while pos < bytes.len() {
        let header = bytes[pos..].get(..8).ok_or("truncated WAV chunk header")?;
        pos += 8;
        let id = &header[..4];
        let size = u32::from_le_bytes(header[4..].try_into().unwrap());
        // FFmpeg pipe data runs to EOF. Finite sizes must always be honored.
        let len = if id == b"data" && size == u32::MAX {
            bytes.len() - pos
        } else {
            size as usize
        };
        let body = bytes[pos..].get(..len).ok_or("truncated WAV chunk")?;
        if id == b"fmt " {
            if format.is_some() || len < 16 {
                return Err("duplicate or short WAV fmt chunk".into());
            }
            let fmt_tag = u16::from_le_bytes([body[0], body[1]]);
            if fmt_tag != 1 {
                return Err(format!("expected PCM16 WAV (fmt=1), got {fmt_tag}"));
            }
            let channels = u16::from_le_bytes([body[2], body[3]]);
            let rate = u32::from_le_bytes(body[4..8].try_into().unwrap());
            let byte_rate = u32::from_le_bytes(body[8..12].try_into().unwrap());
            let align = u16::from_le_bytes([body[12], body[13]]);
            let bits = u16::from_le_bytes([body[14], body[15]]);
            if !(1..=2).contains(&channels)
                || !(8000..=48000).contains(&rate)
                || bits != 16
                || align != channels * 2
                || byte_rate != rate * u32::from(align)
            {
                return Err("unsupported WAV format parameters".into());
            }
            format = Some((rate, channels));
        } else if id == b"data" && payload.replace(body).is_some() {
            return Err("duplicate WAV data chunk".into());
        }
        pos += len;
        if len % 2 != 0 {
            if pos == bytes.len() {
                return Err("missing WAV chunk padding".into());
            }
            pos += 1;
        }
    }
    let (rate, channels) = format.ok_or("missing WAV fmt chunk")?;
    let data = payload.ok_or("missing WAV data chunk")?;
    if data.len() % (usize::from(channels) * 2) != 0 {
        return Err("empty or incomplete WAV audio frame".into());
    }
    Ok((rate, channels, data))
}

/// Validates uncompressed PCM16 mono/stereo WAV bytes and returns duration in milliseconds (`T07`).
pub fn verify_wav_bytes(bytes: &[u8]) -> Result<u64, String> {
    let (sample_rate, channels, data) = parse_pcm16_wav(bytes)?;
    let bytes_per_sec = u64::from(sample_rate) * u64::from(channels) * 2;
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
        self.synthesize_one_typed(tier, voice, text).await.map_err(|e| (e.class, e.message))
    }

    async fn synthesize_one_typed(
        &self,
        tier: &TierConfig,
        voice: &str,
        text: &str,
    ) -> Result<Vec<u8>, crate::ProviderFailure> {
        let url = speech_url(&tier.base_url)?;
        let voice = normalize_tts_voice_id(voice);
        let mut builder = self
            .http
            .post(url)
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
        let _permit = gate::acquire().await?;
        let mut resp = builder
            .send()
            .await
            .map_err(|e| transient(e.without_url().to_string()))?;
        check_tts_status(&resp)?;
        read_response(&mut resp, MAX_RESPONSE).await.map_err(Into::into)
    }
}

fn check_tts_status(resp: &reqwest::Response) -> Result<(), crate::ProviderFailure> {
    let status = resp.status().as_u16();
    if status < 400 {
        return Ok(());
    }
    if let Some(error) = crate::ProviderFailure::rate_limit(resp, "TTS ") {
        return Err(error);
    }
    let message = format!("TTS HTTP {status}");
    let class = match status {
        401 | 403 => ProviderErrorClass::Authentication,
        400 | 404 | 405 | 413 | 415 | 422 => ProviderErrorClass::Configuration,
        _ => ProviderErrorClass::Transient,
    };
    Err((class, message).into())
}

type TtsError = (ProviderErrorClass, String);
const MAX_RESPONSE: usize = 32 * 1024 * 1024;
const MAX_WAV: usize = 64 * 1024 * 1024;
fn invalid(message: String) -> TtsError {
    (ProviderErrorClass::InvalidResponse, message)
}
fn transient(message: String) -> TtsError {
    (ProviderErrorClass::Transient, message)
}
async fn read_response(resp: &mut reqwest::Response, limit: usize) -> Result<Vec<u8>, TtsError> {
    let oversized = || invalid("TTS response exceeds size limit".into());
    if resp.content_length().is_some_and(|n| n > limit as u64) {
        return Err(oversized());
    }
    let mut data = Vec::new();
    while let Some(chunk) = resp
        .chunk()
        .await
        .map_err(|e| transient(e.without_url().to_string()))?
    {
        if chunk.len() > limit - data.len() {
            return Err(oversized());
        }
        data.extend_from_slice(&chunk);
    }
    Ok(data)
}
fn speech_url(base: &str) -> Result<reqwest::Url, TtsError> {
    let mut url = reqwest::Url::parse(base.trim()).map_err(|_| {
        (
            ProviderErrorClass::Configuration,
            "invalid TTS endpoint".into(),
        )
    })?;
    url.set_fragment(None);
    let path = url.path().trim_end_matches('/');
    let suffix = if path.ends_with("/v1") {
        "/audio/speech"
    } else {
        "/v1/audio/speech"
    };
    url.set_path(&format!("{path}{suffix}"));
    Ok(url)
}
// Hash the actual destination including query without exposing it in keys.
fn cache_namespace(tier: &TierConfig, revision: &str) -> Result<Sha256, TtsError> {
    let url = speech_url(&tier.base_url)?;
    let mut hash = Sha256::new();
    for field in [url.as_str(), &tier.model_id, revision] {
        hash.update((field.len() as u64).to_le_bytes());
        hash.update(field.as_bytes());
    }
    let secret = tier.resolve_secret().unwrap_or_default();
    // Keep the original disk namespace stable across both cache modes.
    for field in ["disk-v1", &tier.tier_id, &tier.secret_env, &secret] {
        hash.update((field.len() as u64).to_le_bytes());
        hash.update(field.as_bytes());
    }
    Ok(hash)
}
fn speech_key(mut prefix: Sha256, voice: &str, language: &str, spoken: &str) -> String {
    // Disambiguate embedded delimiters in the legacy content key.
    for field in [voice, language, spoken] {
        prefix.update((field.len() as u64).to_le_bytes());
    }
    let content = tts_cache_key(voice, language, spoken, "1.0");
    format!(
        "tts_v2:{}",
        hex::encode(prefix.chain_update(content).finalize())
    )
}

// The worker serializes batches under its cache lock. Three specialist workers
// with PGRUST_TTS_MAX_IN_FLIGHT=1 therefore issue at most three concurrent
// requests. Unset preserves the original six-wide waves and dispatch order.
fn batch_policy(value: Option<&str>) -> (usize, bool) {
    match value {
        None => (6, false),
        Some(raw) => (raw.trim().parse::<usize>().unwrap_or(1).clamp(1, 6), true),
    }
}

fn order_pending(pending: &mut [(String, String, String)], limit: usize, rolling: bool) {
    // Only reorder independent misses when there is a queue behind the first wave.
    if rolling && limit > 1 && pending.len() > limit {
        pending.sort_by_cached_key(|(_, _, spoken)| std::cmp::Reverse(spoken.chars().count()));
    }
}

#[cfg(test)]
#[path = "tts_scheduling_tests.rs"]
mod scheduling_tests;

#[path = "tts_disk.rs"]
mod disk;

#[path = "tts_gate.rs"]
mod gate;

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
    synthesize_batch_cached_with_ffmpeg_typed(client, tier, items, cache, ffmpeg_bin)
        .await.map_err(|e| e.to_string())
}

pub async fn synthesize_batch_cached_with_ffmpeg_typed(
    client: &RemoteTtsClient,
    tier: &TierConfig,
    items: &[TtsBatchItem],
    cache: &mut HashMap<String, Vec<u8>>,
    ffmpeg_bin: &str,
) -> Result<Vec<TtsSynthResult>, crate::ProviderFailure> {
    let configured = std::env::var_os("PGRUST_TTS_MAX_IN_FLIGHT");
    let policy = batch_policy(configured.as_ref().map(|v| v.to_str().unwrap_or("")));
    run_batch(
        client,
        tier,
        items,
        cache,
        ffmpeg_bin,
        policy,
        disk::Disk::configured(),
    )
    .await
}

// Count staged audio and all copies required in the final output.
fn charge_batch(left: &mut usize, bytes: usize, copies: usize) -> Result<(), crate::ProviderFailure> {
    *left = bytes
        .checked_mul(copies)
        .and_then(|n| left.checked_sub(n))
        .ok_or_else(|| invalid("TTS batch exceeds WAV size limit".into()))?;
    Ok(())
}

#[cfg(test)]
async fn synthesize_scheduled(
    client: &RemoteTtsClient,
    tier: &TierConfig,
    items: &[TtsBatchItem],
    cache: &mut HashMap<String, Vec<u8>>,
    ffmpeg_bin: &str,
    policy: (usize, bool),
) -> Result<Vec<TtsSynthResult>, crate::ProviderFailure> {
    run_batch(client, tier, items, cache, ffmpeg_bin, policy, None).await
}

// A permanent failure prevents retry. Otherwise honor every completed sibling's cooldown.
fn failure_priority(err: &crate::ProviderFailure) -> (u8, Option<u64>) {
    match err.class {
        ProviderErrorClass::TtsCapacityBusy => (0, None),
        ProviderErrorClass::Transient => (1, None),
        ProviderErrorClass::Quota => (2, err.retry_after_ms),
        ProviderErrorClass::Authentication
        | ProviderErrorClass::Configuration
        | ProviderErrorClass::InvalidResponse => (3, None),
    }
}

#[tokio::test]
async fn drain_preserves_permanent_errors_and_longest_quota_in_either_order() {
    use ProviderErrorClass::*;
    let short = (Quota, Some(10_000));
    let long = (Quota, Some(120_000));
    let permanent = (Authentication, None);
    for (a, b, expected) in [
        ((TtsCapacityBusy, None), (Transient, None), (Transient, None)),
        (short, long, long),
        ((Quota, None), long, long),
        ((Transient, None), short, short),
        (permanent, long, permanent),
    ] {
        for (first, second) in [(a, b), (b, a)] {
            let error = |(class, retry_after_ms)| crate::ProviderFailure {
                class,
                retry_after_ms,
                message: String::new(),
            };
            let mut set = tokio::task::JoinSet::<SpeechTask>::new();
            let sibling = set.spawn(async move { Err(error(second)) });
            while !sibling.is_finished() {
                tokio::task::yield_now().await;
            }
            let mut left = 100;
            let err = drain_ready(
                Ok(Err(error(first))),
                &mut set,
                None,
                &mut left,
                &HashMap::new(),
                &mut HashMap::new(),
            )
            .await
            .unwrap_err();
            assert_eq!((err.class, err.retry_after_ms), expected);
        }
    }
}

type SpeechTask<E = crate::ProviderFailure> = Result<(String, Vec<u8>, u64, bool, Option<std::fs::File>), E>;
async fn drain_ready(
    res: Result<SpeechTask<impl Into<crate::ProviderFailure>>, tokio::task::JoinError>,
    set: &mut tokio::task::JoinSet<SpeechTask>,
    disk: Option<&disk::Disk>,
    left: &mut usize,
    copies: &HashMap<String, usize>,
    fetched: &mut HashMap<String, (Vec<u8>, u64, bool)>,
) -> Result<(), crate::ProviderFailure> {
    // Cancel unfinished requests and salvage completed siblings.
    let mut ready = Some(res.map(|task| task.map_err(Into::into)));
    let mut failure: Option<crate::ProviderFailure> = None;
    while let Some(result) = ready {
        let outcome = async {
            let (key, wav, dur, reused, guard) = match result {
                Ok(task) => task?,
                // The first failure called abort_all. Its cancellations carry no retry signal.
                Err(err) if failure.is_some() && err.is_cancelled() => return Ok(()),
                Err(_) => return Err(transient("tts task join failed".into()).into()),
            };
            let wav = match disk {
                Some(disk) if !reused => disk.save(key.clone(), wav, guard).await.map_err(transient)?,
                _ => wav,
            };
            charge_batch(left, wav.len(), copies[&key])?;
            fetched.insert(key, (wav, dur, reused));
            Ok::<_, crate::ProviderFailure>(())
        }
        .await;
        if let Err(err) = outcome {
            if failure.is_none() {
                set.abort_all();
            }
            if failure.as_ref().map(failure_priority) < Some(failure_priority(&err)) {
                failure = Some(err);
            }
        }
        ready = set.try_join_next();
    }
    if let Some(err) = failure {
        return Err(err);
    }
    Ok(())
}

async fn run_batch(
    client: &RemoteTtsClient,
    tier: &TierConfig,
    items: &[TtsBatchItem],
    cache: &mut HashMap<String, Vec<u8>>,
    ffmpeg_bin: &str,
    (limit, rolling): (usize, bool),
    disk: Option<disk::Disk>,
) -> Result<Vec<TtsSynthResult>, crate::ProviderFailure> {
    let mut prepared: Vec<(String, String, bool)> = Vec::with_capacity(items.len());
    let mut pending_unique: Vec<(String, String, String)> = Vec::new();
    let mut copies = HashMap::new();
    let mut left = MAX_WAV;

    let revision = std::env::var("PGRUST_TTS_MODEL_REVISION").unwrap_or_default();
    let namespace = std::sync::OnceLock::new();
    for item in items {
        if crate::tts_text::is_effect_text(&item.text) {
            let key = tts_cache_key(&item.voice_id, &item.language, "__silence__", "1.0");
            prepared.push((key, String::new(), true));
            continue;
        }
        let spoken = crate::tts_text::normalize_tts_text(&item.text, &item.language);
        let prefix = namespace
            .get_or_init(|| cache_namespace(tier, &revision))
            .as_ref()
            .map_err(Clone::clone)?;
        let key = speech_key(prefix.clone(), &item.voice_id, &item.language, &spoken);
        if let Some(hit) = cache.get(&key) {
            charge_batch(&mut left, hit.len(), 1)?;
        } else {
            let count = copies.entry(key.clone()).or_insert(0usize);
            if *count == 0 {
                pending_unique.push((key.clone(), item.voice_id.clone(), spoken.clone()));
            }
            *count += 1;
        }
        prepared.push((key, spoken, false));
    }

    let mut fetched = HashMap::new();
    if let Some(disk) = &disk {
        let mut misses = Vec::new();
        for (key, voice, text) in pending_unique {
            if let Some((wav, dur)) = disk
                .lookup(key.clone())
                .await?
            {
                charge_batch(&mut left, wav.len(), copies[&key])?;
                fetched.insert(key, (wav, dur, true));
            } else {
                misses.push((key, voice, text));
            }
        }
        pending_unique = misses;
    }
    order_pending(&mut pending_unique, limit, rolling);
    let mut pending = pending_unique.into_iter();
    let mut set = tokio::task::JoinSet::new();
    loop {
        if rolling || set.is_empty() {
            for (key, voice, text) in pending.by_ref().take(limit - set.len()) {
                let c = RemoteTtsClient {
                    http: client.http.clone(),
                };
                let tier = tier.clone();
                let ffmpeg = ffmpeg_bin.to_owned();
                let disk = disk.clone();
                set.spawn(async move {
                    let mut guard = None;
                    if let Some(disk) = disk {
                        guard = Some(disk.claim(&key, tier.timeout_ms).await?);
                        if let Some((wav, dur)) = disk.lookup(key.clone()).await? {
                            return Ok((key, wav, dur, true, None));
                        }
                    }
                    let bytes = c.synthesize_one_typed(&tier, &voice, &text).await?;
                    let (wav, dur) = decode_audio(bytes, &ffmpeg).await?;
                    Ok::<_, crate::ProviderFailure>((key, wav, dur, false, guard))
                });
            }
        }
        let Some(res) = set.join_next().await else {
            break;
        };
        drain_ready(
            res,
            &mut set,
            disk.as_ref(),
            &mut left,
            &copies,
            &mut fetched,
        )
        .await?;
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
        if let Some((wav, dur, reused)) = fetched.get(&key) {
            out.push(TtsSynthResult {
                id: item.id.clone(),
                cache_key: key,
                from_cache: *reused || !first_emit,
                duration_ms: *dur,
                wav_bytes: wav.clone(),
            });
        } else if let Some(cached) = cache.get(&key) {
            let duration_ms = verify_wav_bytes(cached).map_err(invalid)?;
            out.push(TtsSynthResult {
                id: item.id.clone(),
                cache_key: key,
                from_cache: true,
                duration_ms,
                wav_bytes: cached.clone(),
            });
        } else {
            return Err(transient("internal TTS batch error: missing synthesized entry".into()).into());
        }
    }
    // Publish after all fallible work, including validation of existing hits.
    // No await separates publication from worker accounting.
    cache.extend(fetched.into_iter().map(|(key, (wav, _, _))| (key, wav)));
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
        assert_eq!(verify_wav_bytes(&wav), Ok(1));
        let fixed = patch_streamed_wav_sizes(wav).unwrap();
        assert_eq!(
            u32::from_le_bytes(fixed[4..8].try_into().unwrap()) as usize,
            fixed.len() - 8
        );
        assert_eq!(u32::from_le_bytes(fixed[40..44].try_into().unwrap()), 16);
        assert!(verify_wav_bytes(&fixed).unwrap() > 0);
        let mut wav = fixed;
        wav[4..8].fill(255);
        for tail in [
            &b"data\x02\0\0\0xx"[..],
            &b"LIST\x03\0\0\0abc"[..],
            b"x",
            b"LIST\xff\xff\xff\xff",
            &wav[12..36],
        ] {
            let bad = patch_streamed_wav_sizes([wav.as_slice(), tail].concat()).unwrap();
            assert!(verify_wav_bytes(&bad).is_err());
        }
        wav[40..44].copy_from_slice(&15u32.to_le_bytes());
        assert!(verify_wav_bytes(&wav).is_err());
        wav[22] = 2;
        wav[28..32].copy_from_slice(&64000u32.to_le_bytes());
        wav[32] = 4;
        wav[40..44].copy_from_slice(&16u32.to_le_bytes());
        assert_eq!(verify_wav_bytes(&wav), Ok(1));
        wav.truncate(58);
        wav[40..44].copy_from_slice(&14u32.to_le_bytes());
        assert!(verify_wav_bytes(&wav).is_err());
    }
}
