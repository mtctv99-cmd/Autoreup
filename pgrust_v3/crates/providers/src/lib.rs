//! Client & multi-tier router for **external** AI services (TTS server `:18080`, LLM proxy `:20128`).
//!
//! This crate does NOT host or manage external provider server processes; it only routes calls,
//! retries/fails over across tiers, validates outputs, classifies `429`/timeout, and redacts secrets.

mod retry_after;
pub use retry_after::ProviderFailure;
pub mod router;
pub mod translate;
pub mod tts;
pub mod tts_text;

pub use router::{ProviderErrorClass, RoleTier, TierAttempt, TierConfig, TierRouter};
pub use translate::{
    translate_batch_with_repair, validate_translated_segment, OpenAiTranslateClient,
    TranslateBatchRequest, TranslateBatchResult, TranslateSegmentInput, TranslatedSegmentOutput,
    TranslationError,
};
pub use tts::{
    compute_tts_fit, normalize_tts_audio, normalize_tts_voice_id, synthesize_batch_cached,
    synthesize_batch_cached_with_ffmpeg, synthesize_batch_cached_with_ffmpeg_typed, tts_cache_key, verify_wav_bytes, RemoteTtsClient,
    TtsBatchItem, TtsFitDecision, TtsFitPolicy, TtsSynthResult,
};
pub use tts_text::{is_effect_text, normalize_tts_text};

/// Classify HTTP quota responses using the same policy as TTS and translation.
pub fn http_rate_limit(resp: &reqwest::Response, prefix: &str) -> Option<ProviderFailure> {
    ProviderFailure::rate_limit(resp, prefix)
}

#[test]
fn stt_http_quota_hints() {
    for (status, hint, expected) in [
        (402, None, Some(None)),
        (429, Some("120"), Some(Some(120_000))),
        (503, Some("10.125"), Some(Some(10_125))),
        (503, None, None),
        (503, Some("invalid"), None),
    ] {
        let mut builder = axum::http::Response::builder().status(status);
        if let Some(value) = hint {
            builder = builder.header("retry-after", value);
        }
        let resp = reqwest::Response::from(builder.body(String::new()).unwrap());
        assert_eq!(
            http_rate_limit(&resp, "STT ").map(|err| err.retry_after_ms),
            expected
        );
    }
}
