# Phase 4 Evidence: Translation, TTS & AI Tier Routing

Date: 2026-12-23
Workspace: `pgrust_v3/`

## Components Implemented
1. **`crates/providers`** (Rust):
   - `router.rs`: `RoleTier` (`Economical`, `Balanced`, `HighReasoning`, `Reviewer`, `Speech`), `TierRouter` with explicit requested-vs-actual tier tracking (`allow_failover`), per-tier cooldowns by `ProviderErrorClass` (`Quota`, `Authentication`, `Configuration`, `Transient`, `InvalidResponse`), SSRF-validated outbound URLs, and secret redaction across logs/errors (`redact_error`).
   - `translate.rs`: `OpenAiTranslateClient` & `translate_batch_with_repair` implementing isolated missing-ID & validation-failure retry (`T06`), negation preservation checks (`不`/`没`/`别`/`不能` -> target negation), TTS digit/symbol normalization validation, confirmed glossary enforcement, passthrough/leftover-CJK rejection, and duplicate-ID neutralization.
   - `tts.rs`: `RemoteTtsClient`, `synthesize_batch_cached` (content-addressed SHA-256 WAV caching), `verify_wav_bytes` (strict PCM16 RIFF/WAVE header & non-silent payload check), and `compute_tts_fit` (`Strict` <=1.4x, `Stretch` <=1.4x with 1.5x slack, `Lenient` <=1.65x).
2. **`python_worker_sdk/piper_local.py`**:
   - Extended `speech_tempo` with `policy="strict"|"stretch"|"lenient"` matching Rust `compute_tts_fit`.

## Measured Real-Model & Mock Lab Evidence
- **WSL2 Local Piper ONNX (`ngoc_huyen.onnx`, CPU)**:
  - Synthesized 3 real Vietnamese sentences (`[3065ms, 2577ms, 2461ms]`, total `8103ms` speech) in **`0.955s`** (~8.5x faster than realtime).
- **Mock HTTP LLM + TTS Integration (`crates/providers/tests/providers_tests.rs`)**:
  - `t06_t17_translation_isolated_missing_id_and_negation_repair_plus_secret_redaction`: verified automatic repair of dropped index `1` and lost negation on index `2` in 1 repair round without silent tier downgrade, and verified inline secret scrubbing.
  - `t07_tts_batch_cache_and_fit_policies`: verified repeated line hits content-addressed WAV cache (1 HTTP call for 2 items, valid non-silent PCM16 WAV) and verified `Strict` vs `Stretch` fit rules.
- **External 117 Endpoints**: Isolated per non-production rule (`evidence/ai-tier-inventory.md`).

## Test Results
- `cargo test --workspace --offline -- --test-threads=1`: **77 passed, 0 failed** (`providers_tests` 2/2 added).
- `cargo clippy --workspace --all-targets --offline -- -D warnings`: **0 warnings**.
- `cargo fmt --all -- --check`: **clean**.
- Python suites (`tests/` + `python_worker_sdk/tests/`): **24 + 5 = 29 passed**.
