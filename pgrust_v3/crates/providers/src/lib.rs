//! Client & multi-tier router for **external** AI services (TTS server `:18080`, LLM proxy `:20128`).
//!
//! This crate does NOT host or manage external provider server processes; it only routes calls,
//! retries/fails over across tiers, validates outputs, classifies `429`/timeout, and redacts secrets.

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
    synthesize_batch_cached_with_ffmpeg, tts_cache_key, verify_wav_bytes, RemoteTtsClient,
    TtsBatchItem, TtsFitDecision, TtsFitPolicy, TtsSynthResult,
};
pub use tts_text::{is_effect_text, normalize_tts_text};
