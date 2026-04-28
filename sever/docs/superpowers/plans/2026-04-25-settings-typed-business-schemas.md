# Settings Typed Business Schemas Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a typed business/profile settings boundary that validates runtime settings and exposes a sanitized frontend-editable settings snapshot without changing API or worker behavior yet.

**Architecture:** Keep `config/activation.py` as the generic activation/history/rollback authority from Slice 1. Add `config/schemas.py` as the typed schema module for business settings and have `config/runtime_settings.py` call it at the file/env load boundary while preserving existing dict-shaped compatibility readers. This slice does not add `/api/v2/settings` endpoints or frontend/worker migrations; it prepares the stable typed contract they will use.

**Tech Stack:** Python dataclasses, recursive dict/list validation, pytest, pytest-asyncio.

---

## File structure

- Create: `config/schemas.py`
  - Own typed business/profile settings dataclasses, validation helpers, and sanitized frontend-editable snapshot shaping.
- Modify: `config/runtime_settings.py`
  - Delegate runtime settings shape validation to `config.schemas.validate_business_settings(...)` and expose a new compatibility helper for sanitized frontend settings reads.
- Modify: `tests/test_runtime_settings.py`
  - Add schema validation and sanitized frontend snapshot tests while keeping current facade behavior tests intact.
- Modify: `tests/test_config_architecture.py`
  - Guard that typed business settings schema classes live in `config/schemas.py`, not in API routes/services, workers, or runtime settings persistence code.
- Modify: `docs/sever-constitution/sever-v2-completion-checklist.md`
  - Add Slice 2 evidence only after tests pass and tick only typed-schema/fail-fast/regression boxes that this slice actually proves.

---

### Task 1: Add typed schema module and required model names

**Files:**
- Create: `config/schemas.py`
- Modify: `tests/test_runtime_settings.py`

- [ ] **Step 1: Write failing test for required schema classes**

Append this test near the runtime settings validation tests in `tests/test_runtime_settings.py`:

```python
def test_business_settings_schema_module_declares_required_contract_types() -> None:
    from sever.config import schemas

    required_names = {
        "BusinessSettings",
        "WorkerTierConfig",
        "BusinessProfile",
        "RenderProfile",
        "PublishChannel",
        "TTSConfig",
        "STTConfig",
        "TranslationTierConfig",
        "FrontendEditableSettings",
    }

    assert required_names <= set(vars(schemas))
```

- [ ] **Step 2: Run test to verify it fails**

Run:

```bash
pytest tests/test_runtime_settings.py::test_business_settings_schema_module_declares_required_contract_types -q
```

Expected: FAIL with `ImportError` or missing `sever.config.schemas` because `config/schemas.py` does not exist yet.

- [ ] **Step 3: Create minimal schema dataclasses**

Create `config/schemas.py` with exactly this initial content:

```python
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class WorkerTierConfig:
    values: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TTSConfig:
    voice_id: str | None = None
    engine: str | None = None
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class STTConfig:
    values: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TranslationTierConfig:
    values: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PublishChannel:
    values: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RenderProfile:
    values: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BusinessProfile:
    values: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FrontendEditableSettings:
    profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    render_profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    publish: dict[str, Any] = field(default_factory=dict)
    workers: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "profiles": copy.deepcopy(self.profiles),
            "render_profiles": copy.deepcopy(self.render_profiles),
            "publish": copy.deepcopy(self.publish),
            "workers": copy.deepcopy(self.workers),
        }


@dataclass(frozen=True)
class BusinessSettings:
    workers: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    render_profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    publish: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workers": copy.deepcopy(self.workers),
            "profiles": copy.deepcopy(self.profiles),
            "render_profiles": copy.deepcopy(self.render_profiles),
            "publish": copy.deepcopy(self.publish),
        }
```

- [ ] **Step 4: Run test to verify it passes**

Run:

```bash
pytest tests/test_runtime_settings.py::test_business_settings_schema_module_declares_required_contract_types -q
```

Expected: PASS.

---

### Task 2: Move existing shape validation behind typed schema entrypoint

**Files:**
- Modify: `config/schemas.py`
- Modify: `config/runtime_settings.py`
- Modify: `tests/test_runtime_settings.py`

- [ ] **Step 1: Write failing test for typed validation entrypoint**

Append this test in `tests/test_runtime_settings.py` after the schema class test:

```python
def test_validate_business_settings_returns_typed_settings_copy() -> None:
    from sever.config.schemas import BusinessSettings, validate_business_settings

    raw = {
        "workers": {"TRANSLATE_TIER_CONFIGS": [{"name": "balanced"}]},
        "profiles": {"p1": {"tts": {"voice_id": "vi_female"}}},
        "render_profiles": {"0": {"orientation": "vertical"}},
        "publish": {"channels": {"youtube": {"enabled": True}}},
    }

    typed = validate_business_settings(raw, source="unit")
    raw["profiles"]["p1"]["tts"]["voice_id"] = "polluted"

    assert isinstance(typed, BusinessSettings)
    assert typed.to_dict()["profiles"]["p1"]["tts"]["voice_id"] == "vi_female"
```

- [ ] **Step 2: Run test to verify it fails**

Run:

```bash
pytest tests/test_runtime_settings.py::test_validate_business_settings_returns_typed_settings_copy -q
```

Expected: FAIL because `validate_business_settings` is not defined.

- [ ] **Step 3: Implement schema validation helpers**

In `config/schemas.py`, append these helpers below the dataclasses:

```python
def _expect_mapping(value: Any, path: str, *, source: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Invalid {source} settings section '{path}': expected object")
    return value


def _expect_optional_mapping(settings: dict[str, Any], key: str, path: str, *, source: str) -> dict[str, Any] | None:
    value = settings.get(key)
    if value is None:
        return None
    return _expect_mapping(value, path, source=source)


def _expect_worker_lists(workers: dict[str, Any], *, source: str) -> dict[str, list[dict[str, Any]]]:
    normalized: dict[str, list[dict[str, Any]]] = {}
    for setting_name, setting_value in workers.items():
        if not isinstance(setting_value, list):
            raise ValueError(f"Invalid {source} settings section 'workers.{setting_name}': expected list")
        normalized[setting_name] = copy.deepcopy(setting_value)
    return normalized


def _validate_profile(profile_id: str, profile: dict[str, Any], *, source: str) -> dict[str, Any]:
    tts_config = _expect_optional_mapping(profile, "tts", f"profiles.{profile_id}.tts", source=source)
    if tts_config is not None:
        options_config = _expect_optional_mapping(
            tts_config,
            "options",
            f"profiles.{profile_id}.tts.options",
            source=source,
        )
        if options_config is not None:
            _expect_optional_mapping(
                options_config,
                "metadata",
                f"profiles.{profile_id}.tts.options.metadata",
                source=source,
            )

    publish_config = _expect_optional_mapping(profile, "publish", f"profiles.{profile_id}.publish", source=source)
    if publish_config is not None:
        channels_config = _expect_optional_mapping(
            publish_config,
            "channels",
            f"profiles.{profile_id}.publish.channels",
            source=source,
        )
        if channels_config is not None:
            for channel_name, channel_config in channels_config.items():
                _expect_mapping(
                    channel_config,
                    f"profiles.{profile_id}.publish.channels.{channel_name}",
                    source=source,
                )

    render_config = _expect_optional_mapping(profile, "render", f"profiles.{profile_id}.render", source=source)
    if render_config is not None:
        overrides_config = _expect_optional_mapping(
            render_config,
            "overrides",
            f"profiles.{profile_id}.render.overrides",
            source=source,
        )
        if overrides_config is not None:
            for override_name, override_config in overrides_config.items():
                _expect_mapping(
                    override_config,
                    f"profiles.{profile_id}.render.overrides.{override_name}",
                    source=source,
                )

    return copy.deepcopy(profile)


def _validate_render_profile(profile_id: str, profile: dict[str, Any], *, source: str) -> dict[str, Any]:
    sync_config = _expect_optional_mapping(profile, "sync", f"render_profiles.{profile_id}.sync", source=source)
    if sync_config is not None:
        _expect_optional_mapping(sync_config, "timing", f"render_profiles.{profile_id}.sync.timing", source=source)

    logo_config = _expect_optional_mapping(profile, "logo", f"render_profiles.{profile_id}.logo", source=source)
    if logo_config is not None:
        _expect_optional_mapping(logo_config, "position", f"render_profiles.{profile_id}.logo.position", source=source)

    lip_sync_config = _expect_optional_mapping(
        profile,
        "lip_sync",
        f"render_profiles.{profile_id}.lip_sync",
        source=source,
    )
    if lip_sync_config is not None:
        _expect_optional_mapping(
            lip_sync_config,
            "model",
            f"render_profiles.{profile_id}.lip_sync.model",
            source=source,
        )

    return copy.deepcopy(profile)


def _validate_publish(publish: dict[str, Any], *, source: str) -> dict[str, Any]:
    channels = publish.get("channels")
    if channels is not None and not isinstance(channels, dict):
        raise ValueError(f"Invalid {source} settings section 'publish.channels': expected object")
    if isinstance(channels, dict):
        for channel_name, channel_config in channels.items():
            _expect_mapping(channel_config, f"publish.channels.{channel_name}", source=source)
    return copy.deepcopy(publish)


def validate_business_settings(settings: dict[str, Any], *, source: str) -> BusinessSettings:
    for section in ("workers", "profiles", "render_profiles", "publish"):
        value = settings.get(section)
        if value is not None and not isinstance(value, dict):
            raise ValueError(f"Invalid {source} settings section '{section}': expected object")

    raw_workers = settings.get("workers") or {}
    raw_profiles = settings.get("profiles") or {}
    raw_render_profiles = settings.get("render_profiles") or {}
    raw_publish = settings.get("publish") or {}

    workers = _expect_worker_lists(raw_workers, source=source)
    profiles = {
        str(profile_id): _validate_profile(str(profile_id), _expect_mapping(profile, f"profiles.{profile_id}", source=source), source=source)
        for profile_id, profile in raw_profiles.items()
    }
    render_profiles = {
        str(profile_id): _validate_render_profile(
            str(profile_id),
            _expect_mapping(profile, f"render_profiles.{profile_id}", source=source),
            source=source,
        )
        for profile_id, profile in raw_render_profiles.items()
    }

    return BusinessSettings(
        workers=workers,
        profiles=profiles,
        render_profiles=render_profiles,
        publish=_validate_publish(raw_publish, source=source),
    )
```

- [ ] **Step 4: Route runtime settings validation through schema module**

In `config/runtime_settings.py`, add this import near the top:

```python
from sever.config.schemas import validate_business_settings
```

Replace the body of `_validate_settings_shape(...)` with:

```python
def _validate_settings_shape(settings: dict[str, Any], *, source: str) -> dict[str, Any]:
    validate_business_settings(settings, source=source)
    return settings
```

Do not change `_DEFAULT_RUNTIME_SETTINGS`, `_DEFAULT_RENDER_PROFILE`, `_deep_merge(...)`, `_load_settings_file(...)`, `_load_env_settings(...)`, or existing public helper signatures.

- [ ] **Step 5: Run schema and existing validation tests**

Run:

```bash
pytest tests/test_runtime_settings.py -k "schema_module_declares_required_contract_types or validate_business_settings_returns_typed_settings_copy or rejects_invalid" -q
```

Expected: PASS with all selected tests passing.

---

### Task 3: Add stricter typed field validation without changing compatibility shape

**Files:**
- Modify: `config/schemas.py`
- Modify: `tests/test_runtime_settings.py`

- [ ] **Step 1: Write failing tests for typed field boundaries**

Append these tests in `tests/test_runtime_settings.py` after existing invalid-shape tests:

```python
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"profiles": {"p1": {"tts": {"voice_id": 123}}}}, "profiles.p1.tts.voice_id"),
        ({"profiles": {"p1": {"tts": {"engine": []}}}}, "profiles.p1.tts.engine"),
        ({"render_profiles": {"0": {"font_size": "large"}}}, "render_profiles.0.font_size"),
        ({"render_profiles": {"0": {"flip": "yes"}}}, "render_profiles.0.flip"),
        ({"publish": {"channels": {"youtube": {"enabled": "yes"}}}}, "publish.channels.youtube.enabled"),
    ],
)
async def test_runtime_settings_rejects_invalid_typed_business_fields(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict,
    message: str,
) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps(payload))

    with pytest.raises(ValueError, match=message):
        await get_runtime_settings()
```

- [ ] **Step 2: Run tests to verify they fail**

Run:

```bash
pytest tests/test_runtime_settings.py::test_runtime_settings_rejects_invalid_typed_business_fields -q
```

Expected: FAIL because current shape validation accepts these malformed scalar field values.

- [ ] **Step 3: Implement scalar type validation helpers**

In `config/schemas.py`, add these helpers above `_validate_profile(...)`:

```python
def _expect_optional_str(settings: dict[str, Any], key: str, path: str, *, source: str) -> None:
    value = settings.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"Invalid {source} settings section '{path}': expected string")


def _expect_optional_bool(settings: dict[str, Any], key: str, path: str, *, source: str) -> None:
    value = settings.get(key)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"Invalid {source} settings section '{path}': expected boolean")


def _expect_optional_number(settings: dict[str, Any], key: str, path: str, *, source: str) -> None:
    value = settings.get(key)
    if value is not None and not isinstance(value, (int, float)):
        raise ValueError(f"Invalid {source} settings section '{path}': expected number")
    if isinstance(value, bool):
        raise ValueError(f"Invalid {source} settings section '{path}': expected number")
```

Then add the following calls inside existing validators:

Inside `_validate_profile(...)`, immediately after `tts_config` is known to be a dict:

```python
        _expect_optional_str(tts_config, "voice_id", f"profiles.{profile_id}.tts.voice_id", source=source)
        _expect_optional_str(tts_config, "engine", f"profiles.{profile_id}.tts.engine", source=source)
```

Inside `_validate_render_profile(...)`, before returning:

```python
    _expect_optional_number(profile, "font_size", f"render_profiles.{profile_id}.font_size", source=source)
    _expect_optional_number(profile, "outline_width", f"render_profiles.{profile_id}.outline_width", source=source)
    _expect_optional_number(profile, "output_scale", f"render_profiles.{profile_id}.output_scale", source=source)
    _expect_optional_number(profile, "zoom", f"render_profiles.{profile_id}.zoom", source=source)
    _expect_optional_bool(profile, "flip", f"render_profiles.{profile_id}.flip", source=source)
    _expect_optional_str(profile, "font_color", f"render_profiles.{profile_id}.font_color", source=source)
    _expect_optional_str(profile, "outline_color", f"render_profiles.{profile_id}.outline_color", source=source)
    _expect_optional_str(profile, "orientation", f"render_profiles.{profile_id}.orientation", source=source)
```

Inside `_validate_publish(...)`, inside the `for channel_name, channel_config in channels.items():` loop, after `_expect_mapping(...)`:

```python
            _expect_optional_bool(channel_config, "enabled", f"publish.channels.{channel_name}.enabled", source=source)
```

- [ ] **Step 4: Run typed field tests**

Run:

```bash
pytest tests/test_runtime_settings.py::test_runtime_settings_rejects_invalid_typed_business_fields -q
```

Expected: PASS.

- [ ] **Step 5: Run facade compatibility tests**

Run:

```bash
pytest tests/test_runtime_settings.py -k "loads_from_env_json or missing_sections_keep_declared_defaults or helpers_share_single_authority or render_profile_returns_isolated_nested_defaults" -q
```

Expected: PASS. If this fails, do not broaden validation further; fix only the regression in the typed schema integration.

---

### Task 4: Add sanitized frontend-editable settings snapshot

**Files:**
- Modify: `config/schemas.py`
- Modify: `config/runtime_settings.py`
- Modify: `tests/test_runtime_settings.py`

- [ ] **Step 1: Write failing sanitized snapshot tests**

Add `get_frontend_editable_settings` to the import list from `sever.config.runtime_settings` in `tests/test_runtime_settings.py`.

Append these tests near the runtime settings helper tests:

```python
@pytest.mark.asyncio
async def test_frontend_editable_settings_masks_secret_bearing_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        json.dumps(
            {
                "workers": {"TRANSLATE_TIER_CONFIGS": [{"name": "balanced", "api_key": "raw-worker-key"}]},
                "profiles": {
                    "p1": {
                        "tts": {
                            "voice_id": "vi_female",
                            "options": {"api_key": "raw-profile-key", "metadata": {"safe": "yes"}},
                        }
                    }
                },
                "publish": {
                    "channels": {
                        "youtube": {
                            "enabled": True,
                            "token": "raw-token",
                            "secret_ref": "secret://youtube-token",
                        }
                    }
                },
            }
        ),
    )

    frontend_settings = await get_frontend_editable_settings()

    assert frontend_settings["workers"]["TRANSLATE_TIER_CONFIGS"][0]["api_key"] == "********"
    assert frontend_settings["profiles"]["p1"]["tts"]["options"]["api_key"] == "********"
    assert frontend_settings["profiles"]["p1"]["tts"]["options"]["metadata"] == {"safe": "yes"}
    assert frontend_settings["publish"]["channels"]["youtube"]["token"] == "********"
    assert frontend_settings["publish"]["channels"]["youtube"]["secret_ref"] == "secret://youtube-token"


@pytest.mark.asyncio
async def test_frontend_editable_settings_returns_isolated_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"p1": {}}}))

    first = await get_frontend_editable_settings()
    first["profiles"]["p1"]["polluted"] = True
    second = await get_frontend_editable_settings()

    assert second["profiles"] == {"p1": {}}
```

- [ ] **Step 2: Run tests to verify they fail**

Run:

```bash
pytest tests/test_runtime_settings.py -k "frontend_editable_settings" -q
```

Expected: FAIL because `get_frontend_editable_settings` does not exist.

- [ ] **Step 3: Implement sanitization in schema module**

In `config/schemas.py`, add this near the top after imports:

```python
_SECRET_FIELD_NAMES = frozenset({"api_key", "password", "secret", "token", "access_token", "refresh_token"})
_MASKED_SECRET = "********"
```

Append these helpers below `validate_business_settings(...)`:

```python
def _mask_secret_values(value: Any) -> Any:
    if isinstance(value, dict):
        masked: dict[str, Any] = {}
        for key, item in value.items():
            if key in _SECRET_FIELD_NAMES and item is not None:
                masked[key] = _MASKED_SECRET
            else:
                masked[key] = _mask_secret_values(item)
        return masked
    if isinstance(value, list):
        return [_mask_secret_values(item) for item in value]
    return copy.deepcopy(value)


def frontend_editable_settings(settings: dict[str, Any]) -> FrontendEditableSettings:
    typed = validate_business_settings(settings, source="runtime")
    return FrontendEditableSettings(
        profiles=_mask_secret_values(typed.profiles),
        render_profiles=_mask_secret_values(typed.render_profiles),
        publish=_mask_secret_values(typed.publish),
        workers=_mask_secret_values(typed.workers),
    )
```

- [ ] **Step 4: Expose runtime facade helper**

In `config/runtime_settings.py`, update the schema import to:

```python
from sever.config.schemas import frontend_editable_settings, validate_business_settings
```

Append this public helper near the existing runtime settings helper functions:

```python
async def get_frontend_editable_settings() -> dict[str, Any]:
    settings = await get_runtime_settings()
    return frontend_editable_settings(settings).to_dict()
```

- [ ] **Step 5: Run sanitized snapshot tests**

Run:

```bash
pytest tests/test_runtime_settings.py -k "frontend_editable_settings" -q
```

Expected: PASS.

---

### Task 5: Add architecture guard for schema ownership

**Files:**
- Modify: `tests/test_config_architecture.py`

- [ ] **Step 1: Write architecture test**

Append this test to `tests/test_config_architecture.py`:

```python
def _class_names(path: Path) -> set[str]:
    return {node.name for node in ast.walk(_parse(path)) if isinstance(node, ast.ClassDef)}


def test_business_settings_schema_types_stay_in_config_schema_module() -> None:
    schema_classes = {
        "BusinessSettings",
        "WorkerTierConfig",
        "BusinessProfile",
        "RenderProfile",
        "PublishChannel",
        "TTSConfig",
        "STTConfig",
        "TranslationTierConfig",
        "FrontendEditableSettings",
    }

    assert schema_classes <= _class_names(CONFIG_DIR / "schemas.py")

    violations: list[tuple[str, str]] = []
    for path in _python_paths():
        if path == CONFIG_DIR / "schemas.py":
            continue
        duplicate_classes = schema_classes & _class_names(path)
        violations.extend((str(path.relative_to(REPO_ROOT)), class_name) for class_name in duplicate_classes)

    assert violations == []
```

- [ ] **Step 2: Run architecture test**

Run:

```bash
pytest tests/test_config_architecture.py::test_business_settings_schema_types_stay_in_config_schema_module -q
```

Expected: PASS.

---

### Task 6: Full settings schema regression and checklist evidence

**Files:**
- Modify: `docs/sever-constitution/sever-v2-completion-checklist.md`

- [ ] **Step 1: Run full regression for this slice**

Run:

```bash
pytest tests/test_runtime_settings.py tests/test_config_architecture.py -q
```

Expected: PASS.

Then run API no-regression checks:

```bash
pytest tests/test_api_architecture.py tests/test_api_v2_routes.py -q
```

Expected: PASS; this slice should not alter API route behavior.

- [ ] **Step 2: Update checklist status note**

In `docs/sever-constitution/sever-v2-completion-checklist.md`, under `### 20.1 Settings/config track`, append a status note using the exact commands and pass counts from Step 1:

```markdown
- Slice 2 evidence 2026-04-25: typed business/profile settings schemas now live in `config/schemas.py`; `config/runtime_settings.py` validates through that schema boundary and exposes a sanitized frontend-editable snapshot that masks raw secret-bearing fields while preserving compatibility readers. Evidence: `<commands and pass counts>`.
```

- [ ] **Step 3: Tick only boxes proved by this slice**

Tick these boxes only if Step 1 passed:

```markdown
- [x] Define typed schemas for business/profile settings that cover workers, render profiles, publish channels, TTS/STT/translation choices, and frontend-editable fields.
- [x] Make invalid explicit settings fail fast at the boundary while preserving only intentional compatibility fallbacks for bootstrap/dev system config.
- [x] Add regression tests for settings activation, rollback, history, schema validation, and API error contracts.
```

Do not tick API v2 settings endpoint, compatibility re-export migration, frontend, or worker cleanup boxes in this slice.

- [ ] **Step 4: Recount Phase 2 progress**

Run:

```bash
python - <<'PY'
from pathlib import Path
text=Path('docs/sever-constitution/sever-v2-completion-checklist.md').read_text()
phase=text.split('## 20. Phase 2',1)[1]
checked=phase.count('- [x]')+phase.count('- [X]')
unchecked=phase.count('- [ ]')
print(f'phase2 checked={checked} unchecked={unchecked} total={checked+unchecked}')
PY
```

Expected: checked count increases by exactly 3 from the pre-slice count if all three boxes are ticked.

---

## Final verification

Run:

```bash
pytest tests/test_runtime_settings.py tests/test_config_architecture.py -q
pytest tests/test_api_architecture.py tests/test_api_v2_routes.py -q
```

Expected: PASS for both commands.

## Commit guidance

Do not commit unless the user explicitly requests it. If committing later, use a new commit, not amend, and include only files changed by this slice.
