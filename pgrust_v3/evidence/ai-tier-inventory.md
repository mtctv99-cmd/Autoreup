# AI Tier Inventory (Sanitized)

> Rules from `AI_TIERS.md`: No secrets/API keys logged. Production 117 endpoints (`192.168.1.117`) are NOT used for live tests unless explicitly authorized; defaults use mock/local providers on loopback (`127.0.0.1`).

## 1. Application AI / Speech Providers Discovered in Repo & Local Environment

| Tier / Role ID | Source | Provider / Engine | Model / Voice | Modalities | Limits / Timeout / Policy | Status in Lab |
|---|---|---|---|---|---|---|
| `stt:funasr_local` | `sever/adapters_stt.py`, local ModelScope cache | FunASR (local Python/PyTorch) | `seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404` + `fsmn_vad` + `punc_ct-transformer_cn-en-common` | Audio 16kHz PCM16 -> zh/en text + token timestamps | Local CPU/CUDA; `no_speech` verified on zero PCM | AVAILABLE locally (WSL2 `.venv-linux` + local ModelScope snapshots) |
| `tts:piper_local` | `sever/data/sever.db`, `Sever_provider/config/models.yaml`, local `.onnx` | Piper ONNX (`piper_local.py`) | `vi_VN-vivos-x_low.onnx`, `ngoc_huyen/ngochuyennew.onnx`, `th_TH-mms_female-medium.onnx`, `khmer_tts_v3.onnx` | Text -> 16k/22k mono PCM WAV | Timeout 120s; `atempo<=1.4` / stretch / lenient policy | AVAILABLE locally (WSL2 `.venv-linux` + local ONNX files) |
| `tts:remote_gateway` | `env:TTS_BASE_URL` (prod ref only), `Sever_provider` | OpenAI-compatible `/v1/audio/speech` & `/v1/audio/speech/batch` | `piper:ngochuyennew`, `tiktok:BV074_streaming`, `tiktok:BV075_streaming`, `piper:th_TH-mms_female-medium`, `piper:khmer_tts_v3` | Text -> audio/wav or audio/mpeg | Batch <= 25 items; `TTS_BASE_URL=http://192.168.1.117:18080/v1` (prod ref) | BLOCKED for 117 live calls (prod isolation); mock HTTP server used in CI, local `Sever_provider` optional |
| `llm:copilot_gateway` | `env:COPILOT_PROVIDER_BASE_URL`, `Sever_provider/config/models.yaml` | OpenAI-compatible `/v1/chat/completions` (`copilot_ws`) | `copilot`, `gpt-5.6`, `gpt-5.6-reasoner`, `gpt-5.4-mini`, `gpt-6.1-sol`, `gpt-6.2-sol` | Chat, structured JSON, vision | Timeout 90–180s; prod ref `http://192.168.1.117:20128/v1` | BLOCKED for 117 live calls (prod isolation); mock OpenAI server used in CI |
| `llm:gemini_web_tiers` | `Sever_provider/config/models.yaml` | `gemini_web` (via `Hub_Provider`) | `gemini-auto` (economical/guest) -> failover `gemini-4-hydrogen` (balanced) -> `gemini-4-neon` / `gemini-4-carbon` (high-reasoning); `gemini-image` | Chat, streaming, vision, image_generation | Timeout 75–120s; explicit `failover_to` chain | Configured in `Hub_Provider` catalog; mock in CI |
| `llm:colab_vllm` | `Sever_provider/config/models.yaml` | `google_colab` | `gemma4-e4b` / `vllm-default` | Chat, vision, reasoning | Timeout 180s | Configured in `Hub_Provider` catalog; mock in CI |
| `translate:google_fallback` | `sever/adapters_translate.py:25` | `google` | Google Translate fallback (only if no shared tiers configured) | Text -> text | Batch 50 | Mocked in CI |
| `db:sever_sqlite_providers` | `sever/data/sever.db` (`providers` table) | SQLite table (0 rows locally) | Empty in local checkout (`settings` also 0 rows; `tts_voices` has 4 seed rows) | — | Secrets redacted; never stored in `config_versions` | Empty locally |

## 2. Coding-Agent Provider Environment (Separate from Application Tiers)
Read from `C:\Users\MaiThanhChu\.zcode\v2\provider_config.json` (secrets redacted):
- `AGY` (`http://192.168.1.117:20128/v1`): `ocg/subq-savant-1.4-free`, `ocg/deepseek-v4.1-flash`, `cx/gpt-6.2-sol`, `ag/gemini-helium-low`, `zcode`.
- `OpenCode Go (Chat)`: `ocg/hy4-flash-free`, `muse-ember-1.1-free` (plus disabled catalog entries).
- `account:zai-start-plan`: `GLM-5.3-Flash`.
- `OpenAI` (`https://api.xingchiapi.com/v1`), `Anthropic` (`https://api.xingchiapi.com`).
Note: Coding-agent credentials are NOT copied into Autoreup V2 runtime config or tests.

## 3. Target Role Mapping in `pgrust_v3`
- **Economical tier** (`economical`): fast normalization, error/slideshow classification, simple fixtures (e.g., `gemini-auto` / `gpt-5.4-mini` in `Hub_Provider` catalog).
- **Balanced tier** (`balanced`): primary segment batch translation & isolated missing-ID repair (`gemini-4-hydrogen` / `gpt-5.6`).
- **High-reasoning tier** (`high_reasoning`): series glossary/context extraction, difficult idioms/ambiguous segments (`gemini-4-neon` / `gpt-5.6-reasoner`).
- **Independent reviewer tier** (`reviewer`): blind rubric quality verification (`deepseek-v4.1-flash` or alternate family).
- **Speech tiers**: `stt:funasr_local`, `tts:piper_local`, `tts:remote_gateway`.
- **Policy**: All requests record `requested_tier` vs `actual_tier` (no silent fallback); mock servers cover deterministic CI (`T17`); live smoke runs ONLY against explicitly authorized loopback/lab endpoints.
