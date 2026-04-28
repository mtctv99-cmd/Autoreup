# Settings/Config Phase 2 Design

## Goal

Make settings/config the stable contract for the next rewrite phase before frontend or worker cleanup begins.

This phase preserves the sever philosophy: clear authorities, narrow runtime responsibilities, thin API routes, auditable activation, and evidence-backed progress.

## Scope

This design covers the settings/config track that must complete before frontend settings UI and worker legacy cleanup move forward.

In scope:
- final authority model for system, runtime-control, and business/profile settings
- convergence of `config/runtime_settings.py` and `config/activation.py`
- typed business/profile settings schemas
- `/api/settings` read/validate/activate/history/rollback contract
- compatibility-reader migration path
- evidence gates for frontend and worker unblock

Out of scope for this spec:
- implementing frontend UI
- removing worker legacy bridges
- replacing external downloader/TTS/translate/publish implementations
- changing runtime-control worker scale semantics

## Authority model

Settings remain split by lifecycle and owner, not collapsed into one global blob.

### System config

Owner: `config/static.py`.

System config includes process/bootstrap values such as Redis URL, paths, log level, startup sanitize/resume flags, tool paths, and other deployment/runtime environment values.

System config is not API-editable. It may be read at process bootstrap or through narrow call-time helpers. Rollback means reverting deployment environment or static config and restarting affected processes. Compatibility fallbacks must remain explicit and warning-backed.

### Runtime-control config

Owner: `control/reconciler.py` and Redis worker-control hashes.

Runtime-control config includes desired worker scale and control state. It activates immediately during supervisor reconciliation and should fail fast on invalid control values. It is controlled through worker/system control APIs, not through business settings.

### Business/profile settings

Owner: unified runtime settings facade backed by `config/activation.py` activation/history storage.

Business/profile settings are the only API-editable durable settings document. They cover worker tier configs, profiles, render profiles, publish channels, and TTS/STT/translation choices. New jobs read the active business snapshot. In-flight jobs keep already-resolved job fields rather than being silently mutated by later settings activation.

## Runtime settings and activation convergence

`config/activation.py` becomes the single activation, active-version, bounded-history, and rollback store.

`config/runtime_settings.py` becomes the schema/defaults/read/validate/resolve facade. It must stop writing a second activation record or activation history path. Any activation or rollback goes through `config/activation.py`.

The active business/profile settings record should use one shape:

```json
{
  "version_id": "business_profile-...",
  "activated_at": 1234567890.0,
  "config_class": "business_profile",
  "source": "api|file|env|rollback",
  "snapshot": {},
  "schema_version": 1,
  "checksum": "sha256:...",
  "actor": "api|startup|system|unknown",
  "reason": "human readable reason"
}
```

Rollback activates a previous snapshot through the same activation path. There must not be a separate runtime-settings activation history file competing with the generic config activation history.

## Business/profile schema

Business/profile settings should be typed at the boundary. The schema can live in `config/runtime_settings.py` initially, but `config/schemas.py` is preferred if the model grows.

Required schema groups:
- `BusinessSettings`
- `WorkerTierConfig`
- `BusinessProfile`
- `RenderProfile`
- `PublishChannel`
- `TTSConfig`
- `STTConfig`
- `TranslationTierConfig`
- `FrontendEditableSettings`

The frontend-editable subset is explicit. It may include:
- profiles
- render profiles
- publish channels
- TTS voice/options
- translation tiers
- default target-channel choices

The frontend-editable subset must exclude:
- Redis URL/password
- filesystem/tool paths
- startup flags
- runtime-control scale
- raw secrets
- system env values

Secret-bearing tier/channel fields may accept secret references or masked placeholders. API reads must not echo raw secrets back to frontend clients.

## API settings contract

Routes stay thin in `api/routes/api.py`. Settings policy, validation, response shaping, and activation calls live in a new service module:

- `api/services/settings.py`

Endpoints:

- `GET /api/settings`
  - returns active sanitized business settings snapshot and current version metadata
- `GET /api/settings/schema`
  - returns schema/form metadata for frontend rendering and client-side hints
- `POST /api/settings/validate`
  - dry-run validation; returns validation result and safe diff without activating
- `POST /api/settings/activate`
  - validates and activates a new business/profile snapshot through `config/activation.py`
- `GET /api/settings/history?limit=10`
  - returns bounded sanitized history records
- `POST /api/settings/rollback`
  - activates a target version or previous active version through the same activation path

`api/services/system.py` should keep `settings` and `profiles` capabilities false until endpoint coverage and regression tests land. They should flip true only when the settings API is usable and tested.

## Compatibility migration

Existing compatibility readers should remain temporarily, but become thin wrappers over the new runtime-settings facade:

- `services/settings.py`
- `services/profiles.py`
- `services/render_profiles.py`
- `config/dynamic.py`
- `adapters_dynamic_config.py`

They must not own persistence, activation, fallback policy, or schema rules.

Known stale or legacy imports such as `app.services.settings_service` in translation-related code should migrate to the new facade or an existing narrow adapter path.

After consumers migrate, compatibility re-exports can be removed in dedicated cleanup slices backed by import scans and regression tests.

## Frontend dependency

Frontend source lives outside this backend package at `/media/reup/Data_sv/SVRV/sever/frontend_v3`. A legacy duplicate exists at `/media/reup/Data_sv/SVRV/sever/legacy/frontend_v3`.

Frontend settings UI must wait for `/api/settings`. It should not invent local settings authority, localStorage persistence, or ad hoc legacy settings endpoints.

Frontend can use existing v2 API surfaces for jobs, workers, metrics, and system state, but settings editing remains blocked until the canonical settings API lands.

## Worker dependency

Worker legacy cleanup waits for the settings contract.

After settings is stable, worker cleanup proceeds in this order:

1. migrate workers from broad `sever.adapters` imports to focused adapter modules
2. shrink or remove `adapters.py` compatibility re-exports after import-usage audit
3. replace the temporary watcher bridge only after source/channel settings are owned by the new contract
4. replace publish/downloader/translate/TTS bridges slice-by-slice with tests
5. ensure workers consume activated settings through the facade rather than direct env reads, API services, or frontend-shaped payloads

Worker responsibility remains narrow: claim work, validate preconditions, execute stage logic through focused adapters/services, persist approved facts, and emit next work.

## Evidence gates

Settings/config implementation is not complete until these checks pass:

- `tests/test_runtime_settings.py`
  - typed validation
  - defaults merge
  - masked sanitized reads
  - activation version/checksum/history
  - rollback reactivation
  - no duplicate runtime-settings activation history path
- `tests/test_api_routes.py`
  - settings read, schema, validate, activate, history, rollback
  - error contracts
  - capability flip after coverage
- `tests/test_config_architecture.py`
  - only approved config modules read environment variables
  - only approved config modules persist settings state
  - compatibility readers remain read-only
  - no stale `app.services.settings_service` imports
- targeted worker/adapter tests after consumer migration

Progress in `docs/sever-constitution/sever-v2-completion-checklist.md` should only be ticked with concrete evidence: test results, import scans, browser verification, or runtime verification as applicable.

## Implementation order

1. Freeze settings authority by making `config/activation.py` the only activation/history/rollback store and turning `config/runtime_settings.py` into schema/defaults/read/validate/resolve facade.
2. Add typed business/profile settings and sanitized frontend reads.
3. Add `/api/settings` endpoints through `api/services/settings.py` and thin route bindings.
4. Migrate compatibility readers to the facade and remove stale settings imports.
5. Use the settings contract to unblock frontend settings UI and worker legacy cleanup.

## Schema placement decision

Typed settings schemas will live in `config/schemas.py`. `config/runtime_settings.py` will import those schemas and remain focused on defaults, validation entrypoints, active snapshot resolution, and compatibility facade functions.
