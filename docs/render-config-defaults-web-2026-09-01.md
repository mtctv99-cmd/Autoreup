# Render-Config Migration & Web Default Settings

Generated: 2026-09-01

## Summary

Two related changes landed together:

1. **Removed the legacy render-profile machinery** (routes, admin service methods, SQLite store, shim layer). Render profiles are gone; channels (`browser_profiles`) and the configured default render config are the only sources of render behavior.
2. **Made the pipeline default render config web-editable.** `get_render_config()` now reads `defaults.render_config` from the active business settings (merged over the hardcoded base `_DEFAULT_RENDER_CONFIG`) instead of returning a static constant. The web **Settings → Defaults** tab exposes those fields.

## Part 1 — Render-profile removal

### Removed

| Component | Location (before) | Notes |
| --- | --- | --- |
| `/api/render-profiles/*` CRUD routes | `sever/api/routes/crud.py` | `list/create/update/delete/get` + `_render_config_payload` helper |
| Admin service render methods | `sever/services/admin_config.py` | `list_render_profiles`, `get_render_profile_record`, `save_render_profile`, `delete_render_profile`, plus `RENDER_CONFIGS_ALL_KEY` / `render_config_key` |
| Render loop in Redis projection | `hydrate_redis_projection` | now projects **browser profiles only** |
| `RenderConfigStore` table store | `sever/data/db.py` | `class RenderConfigStore` (was 384–408) |
| Shim module | `sever/services/render_profiles.py` → `render_config.py` (both deleted) | `services/__init__` and `config/__init__` now re-export `get_render_config` from `sever.config.runtime_settings` |
| Validation helpers | `sever/config/schemas.py` `_validate_render_config`; `runtime_settings.py` `_normalize_render_config`/`_validate_render_config` | `validate_business_settings` no longer references render config |

### Kept intentionally

- **`render_profile_id` data field** on jobs / sources (`sever/core/contracts.py`) — persist + resume/recovery contract, untouched. Uses renamed, field name stable.
- **Legacy route path `/render-profiles`** — no longer registered; per the migration decision the concept was renamed to render config, not re-mapped under a new URL.
- **`fields["render_config"]`** in `sever/core/contracts.py` — a pre-existing, distinct job data field holding a config JSON blob. Not part of the removed machinery.

## Part 2 — Web default render config

### Backend

- `_DEFAULT_RENDER_CONFIG` (`sever/config/runtime_settings.py`) is the hardcoded base. Top-level keys: `sync`, `subtitle`, `encoder`, `background_audio`, `color_grading`, `output_scale`, `zoom`, `flip`, `remove_sub`, `background_blur`, `blur_regions`, `logo`, `lip_sync`, `workflow` (`mode: "tts_dubbed"`), `final_speed`, `render_engine`, `overlay`.
- `_DEFAULT_RUNTIME_SETTINGS["defaults"]` now carries `"render_config": {}` alongside `voice_id` / `upload_immediately`.
- `get_render_config(profile_id="0")` (async):
  - loads `get_runtime_settings()` → `defaults.render_config`
  - if it is a non-empty dict → `_deep_merge(_DEFAULT_RENDER_CONFIG, user_config)` (partial edits keep base values)
  - otherwise returns `copy.deepcopy(_DEFAULT_RENDER_CONFIG)`
  - `profile_id` is accepted for backward compatibility with job-field callers and ignored.
- `get_default_render_config()` is now `async` and delegates to `get_render_config()`; the one production caller (`watcher_worker.py` short-film rewrite path) was updated to `await`.
- The `defaults` dict is **not validated** by `validate_business_settings` — it passes through the settings snapshot unchanged, so malformed `render_config` values are tolerated by `get_render_config` (non-dict → base fallback).

### Persistence flow (untouched, verified)

`GET/activate /api/v2/settings` (`api.py`) → `build_current_settings_payload` / `activate_settings_payload` (`sever/api/services/settings.py`). `defaults` survives `frontend_editable_settings`, `_compose_settings_snapshot`, `_redact_secrets`, rollback, and history because it is a free-form dict with no secret-bearing keys.

### Frontend (`fontend_v3`)

`Settings → Defaults` (`DefaultConfigSection` in `fontend_v3/src/pages/Settings/SettingsSections.tsx`) now edits:

- **General**: default voice, upload immediately
- **Video**: output scale, zoom, final speed, render engine, flip, remove original subtitle, background blur
- **Workflow/TTS**: mode (`tts_dubbed` / `subtitle_only`), lip sync
- **Subtitle**: font family/size/colors, outline, shadow, position, alignment, margins, bold/italic
- **Background audio**: volume, duck db/pad/fade, enabled
- **Encoder**: preset, crf, audio bitrate, fps, use GPU
- **Logo**: path, scale, opacity, position, margins, enabled
- **Speed sync limits**: pre-slow ratio, max/min additional speed
- **Overlay**: max atempo, min gap keep ms, mute original in speech

`RENDER_CONFIG_DEFAULTS` in the frontend mirrors the editable subset of `_DEFAULT_RENDER_CONFIG`; on load it is deep-merged with any stored `defaults.render_config`, and the whole `defaults` object is saved back.

## Audit findings (2026-09-01)

Verified clean: no remaining `RenderConfigStore` / `render_profiles.py` / admin render methods / `RENDER_CONFIGS_ALL_KEY` / `render_config_key` anywhere in `sever/`, `fontend_v3/`, or `Fontend/` source. Backend full suite: **1284 passed** (3 pre-existing failures unrelated — `translate_state` aggregation bug in `translate_worker.py`). `fontend_v3 npm run build` passes.

Known limitations (documented, not regressions):

- **`remove_sub`** is consumed by `watermark_worker` (`profile.get("remove_sub", True)`). It is now declared in `_DEFAULT_RENDER_CONFIG` and editable on web; default `True` preserves prior behavior.
- **`lip_sync`, `render_engine`, `sync.*`** are part of the declared render-config contract and editable on web, but currently have **no production consumer** in this repo (they configure future/optional render paths). Editing them is stored in config but has no effect on today's pipeline.
- **`_default_voice_id_for_render_config`** (`sever/services/watcher.py`) reads `render_config.get("tts")`, which does not exist in the render config — vestigial, returns `""`, and the caller falls through to `defaults.voice_id`. Pre-existing, unchanged.
- **Advanced subtitle ASS fields** (`scale_x/y`, `spacing`, `angle`, `border_style`, `encoding`, `underline`, `strikeout`, `x`, `y`) are not edited on web; the backend merge preserves their base values.