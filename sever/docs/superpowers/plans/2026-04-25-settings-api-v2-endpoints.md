# Settings API v2 Endpoints Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add thin `/api/v2/settings` endpoints for reading, schema metadata, validation, activation, history, and rollback of business/profile settings.

**Architecture:** `api/routes/v2.py` remains HTTP wiring only. Settings policy, validation, activation calls, sanitized snapshots, and history/rollback payload shaping live in `api/services/v2_settings.py`, using `config/runtime_settings.py`, `config/schemas.py`, and `config/activation.py` as the settings authorities.

**Tech Stack:** Python, FastAPI, Pydantic, pytest, existing `ApiResponse[T]` wrapper.

---

## File Structure

- Create: `api/services/v2_settings.py`
  - Owns all v2 settings service logic: current sanitized settings payload, schema metadata payload, validation, activation, history shaping, rollback shaping, and HTTP-facing error translation.
- Modify: `api/routes/v2.py`
  - Adds request/response models and route handlers for `/api/v2/settings*` only. Route bodies delegate to `api/services/v2_settings.py` and wrap with `ok(...)`.
- Modify: `api/services/v2_system.py`
  - Flips `SYSTEM_CAPABILITIES["settings"]` and `SYSTEM_CAPABILITIES["profiles"]` to `True` only after settings routes and tests exist.
- Modify: `tests/test_api_v2_routes.py`
  - Adds direct route-call tests matching existing API v2 test style.
- Modify: `tests/test_api_architecture.py`
  - Adds anti-drift tests proving v2 settings route policy lives in `api/services/v2_settings.py`, not in `api/routes/v2.py`.
- Modify: `docs/sever-constitution/sever-v2-completion-checklist.md`
  - Adds evidence for the settings API endpoint slice and checks the API v2 settings endpoint item only after full verification.

---

### Task 1: Add v2 settings service payload helpers

**Files:**
- Create: `api/services/v2_settings.py`
- Test: `tests/test_api_v2_routes.py`

- [ ] **Step 1: Write failing service-helper tests**

Append near the existing service helper tests in `tests/test_api_v2_routes.py`:

```python
def test_settings_payload_helpers_preserve_sanitized_route_contract(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))

    from sever.api.services.settings import (
        build_settings_schema_payload,
        settings_payload_from_snapshot,
        validate_settings_payload,
    )

    snapshot = {
        "profiles": {"default": {"tts": {"voice_id": "v1", "api_key": "secret", "secret_ref": "tts/main"}}},
        "render_profiles": {"default": {"font_size": 42}},
        "publish": {"channels": {"youtube": {"enabled": True, "token": "raw"}}},
        "workers": {"stt": [{"engine": "base"}]},
    }

    payload = settings_payload_from_snapshot(snapshot, version={"version_id": "v1"})

    assert payload == {
        "settings": {
            "profiles": {"default": {"tts": {"voice_id": "v1", "api_key": "********", "secret_ref": "tts/main"}}},
            "render_profiles": {"default": {"font_size": 42}},
            "publish": {"channels": {"youtube": {"enabled": True, "token": "********"}}},
            "workers": {"stt": [{"engine": "base"}]},
        },
        "version": {"version_id": "v1"},
    }
    assert validate_settings_payload(snapshot) == {"valid": True, "errors": []}
    assert build_settings_schema_payload()["sections"] == ["workers", "profiles", "render_profiles", "publish"]
```

- [ ] **Step 2: Run test to verify it fails**

Run:

```bash
pytest tests/test_api_v2_routes.py::test_settings_payload_helpers_preserve_sanitized_route_contract -q
```

Expected: FAIL with `ModuleNotFoundError: No module named 'sever.api.services.settings'`.

- [ ] **Step 3: Create service helper module**

Create `api/services/v2_settings.py`:

```python
from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from sever.config.activation import (
    ConfigActivationRecord,
    activate_config,
    get_active_config,
    get_config_history,
    rollback_config,
)
from sever.config.runtime_settings import ConfigClass, get_frontend_editable_settings, get_runtime_settings
from sever.config.schemas import frontend_editable_settings, validate_business_settings


def _record_payload(record: ConfigActivationRecord) -> dict[str, Any]:
    return {
        "version_id": record.version_id,
        "activated_at": record.activated_at,
        "config_class": record.config_class,
        "source": record.source,
        "schema_version": record.schema_version,
        "checksum": record.checksum,
        "actor": record.actor,
        "reason": record.reason,
    }


def settings_payload_from_snapshot(snapshot: dict[str, Any], *, version: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "settings": frontend_editable_settings(snapshot).to_dict(),
        "version": version,
    }


async def build_current_settings_payload() -> dict[str, Any]:
    settings = await get_runtime_settings()
    history = get_config_history(ConfigClass.BUSINESS_PROFILE, limit=1)
    version = _record_payload(history[0]) if history else None
    return {
        "settings": await get_frontend_editable_settings(),
        "version": version,
    }


def build_settings_schema_payload() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "sections": ["workers", "profiles", "render_profiles", "publish"],
        "editable_sections": ["workers", "profiles", "render_profiles", "publish"],
        "secret_mask": "********",
    }


def validate_settings_payload(snapshot: dict[str, Any]) -> dict[str, Any]:
    validate_business_settings(snapshot, source="api")
    return {"valid": True, "errors": []}


def build_validation_error(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


def activate_settings_payload(snapshot: dict[str, Any], *, actor: str, reason: str) -> dict[str, Any]:
    typed = validate_business_settings(snapshot, source="api")
    record = activate_config(
        ConfigClass.BUSINESS_PROFILE,
        typed.to_dict(),
        source="api:v2/settings/activate",
        actor=actor,
        reason=reason,
    )
    return settings_payload_from_snapshot(typed.to_dict(), version=_record_payload(record))


def build_settings_history_payload(limit: int = 10) -> dict[str, Any]:
    records = get_config_history(ConfigClass.BUSINESS_PROFILE, limit=limit)
    return {
        "items": [
            {
                **_record_payload(record),
                "settings": frontend_editable_settings(record.snapshot).to_dict(),
            }
            for record in records
        ],
        "limit": limit,
    }


def rollback_settings_payload(target_version_id: str | None = None) -> dict[str, Any]:
    target = rollback_config(ConfigClass.BUSINESS_PROFILE, target_version_id)
    if target is None:
        raise HTTPException(status_code=404, detail="No settings version available for rollback")
    active = get_active_config(ConfigClass.BUSINESS_PROFILE) or target.snapshot
    return settings_payload_from_snapshot(active, version=_record_payload(target))
```

- [ ] **Step 4: Run test to verify it passes**

Run:

```bash
pytest tests/test_api_v2_routes.py::test_settings_payload_helpers_preserve_sanitized_route_contract -q
```

Expected: PASS.

---

### Task 2: Add validation and activation service behavior

**Files:**
- Modify: `tests/test_api_v2_routes.py`
- Modify: `api/services/v2_settings.py`

- [ ] **Step 1: Write failing tests for invalid validation and activation metadata**

Append to `tests/test_api_v2_routes.py`:

```python
def test_settings_validation_error_uses_v2_http_contract() -> None:
    from sever.api.services.settings import build_validation_error, validate_settings_payload

    with pytest.raises(ValueError) as exc:
        validate_settings_payload({"publish": {"channels": {"youtube": {"enabled": "yes"}}}})

    error = build_validation_error(exc.value)

    assert error.status_code == 400
    assert "publish.channels.youtube.enabled" in error.detail


def test_activate_settings_payload_records_business_profile_version(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))

    from sever.api.services.settings import activate_settings_payload, build_settings_history_payload

    payload = activate_settings_payload(
        {"profiles": {"default": {"tts": {"voice_id": "v1"}}}},
        actor="tester",
        reason="test activation",
    )
    history = build_settings_history_payload(limit=10)

    assert payload["settings"]["profiles"]["default"]["tts"]["voice_id"] == "v1"
    assert payload["version"]["config_class"] == "business_profile"
    assert payload["version"]["actor"] == "tester"
    assert history["items"][0]["reason"] == "test activation"
```

- [ ] **Step 2: Run tests to verify behavior**

Run:

```bash
pytest tests/test_api_v2_routes.py -k "settings_validation_error_uses_v2_http_contract or activate_settings_payload_records_business_profile_version" -q
```

Expected: PASS if Task 1 implementation is complete; otherwise fix the service functions without adding route logic.

- [ ] **Step 3: Self-review service scope**

Confirm `api/services/v2_settings.py` imports no FastAPI route objects except `HTTPException`, and that it does not import `api.routes.v2`.

- [ ] **Step 4: Run focused API service tests**

Run:

```bash
pytest tests/test_api_v2_routes.py -k "settings_payload_helpers_preserve_sanitized_route_contract or settings_validation_error_uses_v2_http_contract or activate_settings_payload_records_business_profile_version" -q
```

Expected: PASS.

---

### Task 3: Add thin `/api/v2/settings` route bindings

**Files:**
- Modify: `api/routes/v2.py`
- Modify: `tests/test_api_v2_routes.py`

- [ ] **Step 1: Write failing route tests**

Update the import list in `tests/test_api_v2_routes.py` to include:

```python
    ActivateSettingsRequest,
    RollbackSettingsRequest,
    SettingsPayloadRequest,
    activate_settings_v2,
    get_settings_history_v2,
    get_settings_schema_v2,
    get_settings_v2,
    rollback_settings_v2,
    validate_settings_v2,
```

Append tests:

```python
@pytest.mark.asyncio
async def test_v2_settings_read_schema_validate_and_activate_routes(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"default": {"tts": {"voice_id": "v1"}}}}))

    current = await get_settings_v2()
    schema = await get_settings_schema_v2()
    validation = await validate_settings_v2(SettingsPayloadRequest(settings={"profiles": {"default": {"tts": {"voice_id": "v2"}}}}))
    activated = await activate_settings_v2(
        ActivateSettingsRequest(
            settings={"profiles": {"default": {"tts": {"voice_id": "v3"}}}},
            actor="tester",
            reason="route test",
        )
    )

    assert current.data.settings["profiles"]["default"]["tts"]["voice_id"] == "v1"
    assert schema.data["sections"] == ["workers", "profiles", "render_profiles", "publish"]
    assert validation.data == {"valid": True, "errors": []}
    assert activated.data.settings["profiles"]["default"]["tts"]["voice_id"] == "v3"
    assert activated.data.version["actor"] == "tester"


@pytest.mark.asyncio
async def test_v2_settings_history_and_rollback_routes(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))

    first = await activate_settings_v2(
        ActivateSettingsRequest(settings={"profiles": {"default": {"tts": {"voice_id": "first"}}}}, actor="tester", reason="first")
    )
    await activate_settings_v2(
        ActivateSettingsRequest(settings={"profiles": {"default": {"tts": {"voice_id": "second"}}}}, actor="tester", reason="second")
    )

    history = await get_settings_history_v2(limit=10)
    rolled_back = await rollback_settings_v2(RollbackSettingsRequest(target_version_id=first.data.version["version_id"]))

    assert history.data["items"][0]["reason"] == "second"
    assert rolled_back.data.settings["profiles"]["default"]["tts"]["voice_id"] == "first"
```

- [ ] **Step 2: Run route tests to verify they fail**

Run:

```bash
pytest tests/test_api_v2_routes.py -k "v2_settings_read_schema_validate_and_activate_routes or v2_settings_history_and_rollback_routes" -q
```

Expected: FAIL because route models/functions do not exist yet.

- [ ] **Step 3: Add route models and handlers**

In `api/routes/v2.py`, add imports from `api.services.v2_settings`:

```python
from sever.api.services.settings import (
    activate_settings_payload,
    build_current_settings_payload,
    build_settings_history_payload,
    build_settings_schema_payload,
    build_validation_error,
    rollback_settings_payload,
    settings_payload_response_from_payload,
    validate_settings_payload,
)
```

If `settings_payload_response_from_payload` does not exist yet, add it to `api/services/v2_settings.py`:

```python
def settings_payload_response_from_payload(model: type[Any], payload: dict[str, Any]) -> Any:
    return model(**payload)
```

In `api/routes/v2.py`, add models after `SystemControlResponse`:

```python
class SettingsPayload(BaseModel):
    settings: dict[str, Any]
    version: Optional[dict[str, Any]] = None


class SettingsPayloadRequest(BaseModel):
    settings: dict[str, Any]


class ActivateSettingsRequest(BaseModel):
    settings: dict[str, Any]
    actor: str = "api"
    reason: str = "settings activation"


class RollbackSettingsRequest(BaseModel):
    target_version_id: Optional[str] = None
```

Also add `Any` to the typing imports.

Add handlers before the system routes:

```python
@router.get("/settings", response_model=ApiResponse[SettingsPayload])
async def get_settings_v2() -> ApiResponse[SettingsPayload]:
    return ok(settings_payload_response_from_payload(SettingsPayload, await build_current_settings_payload()))


@router.get("/settings/schema", response_model=ApiResponse[dict[str, Any]])
async def get_settings_schema_v2() -> ApiResponse[dict[str, Any]]:
    return ok(build_settings_schema_payload())


@router.post("/settings/validate", response_model=ApiResponse[dict[str, Any]])
async def validate_settings_v2(body: SettingsPayloadRequest) -> ApiResponse[dict[str, Any]]:
    try:
        return ok(validate_settings_payload(body.settings))
    except ValueError as exc:
        raise build_validation_error(exc) from exc


@router.post("/settings/activate", response_model=ApiResponse[SettingsPayload])
async def activate_settings_v2(body: ActivateSettingsRequest) -> ApiResponse[SettingsPayload]:
    try:
        payload = activate_settings_payload(body.settings, actor=body.actor, reason=body.reason)
    except ValueError as exc:
        raise build_validation_error(exc) from exc
    return ok(settings_payload_response_from_payload(SettingsPayload, payload))


@router.get("/settings/history", response_model=ApiResponse[dict[str, Any]])
async def get_settings_history_v2(limit: int = Query(default=10, ge=1, le=100)) -> ApiResponse[dict[str, Any]]:
    return ok(build_settings_history_payload(limit=limit))


@router.post("/settings/rollback", response_model=ApiResponse[SettingsPayload])
async def rollback_settings_v2(body: RollbackSettingsRequest) -> ApiResponse[SettingsPayload]:
    return ok(settings_payload_response_from_payload(SettingsPayload, rollback_settings_payload(body.target_version_id)))
```

- [ ] **Step 4: Run route tests to verify they pass**

Run:

```bash
pytest tests/test_api_v2_routes.py -k "v2_settings_read_schema_validate_and_activate_routes or v2_settings_history_and_rollback_routes" -q
```

Expected: PASS.

---

### Task 4: Flip settings/profile capabilities after endpoint coverage

**Files:**
- Modify: `api/services/v2_system.py`
- Modify: `tests/test_api_v2_routes.py`

- [ ] **Step 1: Update capability contract test first**

In `tests/test_api_v2_routes.py::test_v2_system_capabilities_match_implemented_api_surfaces`, change:

```python
        "settings": False,
        "profiles": False,
```

to:

```python
        "settings": True,
        "profiles": True,
```

- [ ] **Step 2: Run capability test to verify it fails**

Run:

```bash
pytest tests/test_api_v2_routes.py::test_v2_system_capabilities_match_implemented_api_surfaces -q
```

Expected: FAIL showing `settings` / `profiles` are still `False`.

- [ ] **Step 3: Flip capability payload**

In `api/services/v2_system.py`, update `SYSTEM_CAPABILITIES`:

```python
    "settings": True,
    "profiles": True,
```

- [ ] **Step 4: Run capability test to verify it passes**

Run:

```bash
pytest tests/test_api_v2_routes.py::test_v2_system_capabilities_match_implemented_api_surfaces -q
```

Expected: PASS.

---

### Task 5: Add architecture guards for settings API authority

**Files:**
- Modify: `tests/test_api_architecture.py`

- [ ] **Step 1: Write failing architecture tests**

Append to `tests/test_api_architecture.py`:

```python
def test_v2_settings_policy_lives_in_settings_service() -> None:
    route_imports = _imports(API_ROUTES_DIR / "v2.py")

    assert "sever.api.services.settings" in route_imports

    route_calls = _function_calls(API_ROUTES_DIR / "v2.py")
    assert "activate_config" not in route_calls
    assert "rollback_config" not in route_calls
    assert "get_config_history" not in route_calls
    assert "validate_business_settings" not in route_calls


def test_v2_settings_service_owns_activation_and_schema_boundary() -> None:
    service_imports = _imports(API_SERVICES_DIR / "v2_settings.py")
    service_calls = _function_calls(API_SERVICES_DIR / "v2_settings.py")

    assert "sever.config.activation" in service_imports
    assert "sever.config.schemas" in service_imports
    assert "activate_config" in service_calls
    assert "rollback_config" in service_calls
    assert "validate_business_settings" in service_calls
```

If helper names differ in this file, reuse the existing AST helper names already present instead of creating duplicates.

- [ ] **Step 2: Run architecture tests to verify guard behavior**

Run:

```bash
pytest tests/test_api_architecture.py -k "v2_settings_policy_lives_in_settings_service or v2_settings_service_owns_activation_and_schema_boundary" -q
```

Expected: PASS after Task 3 implementation; if helpers differ, adapt tests to existing helper API without weakening assertions.

- [ ] **Step 3: Run API architecture suite**

Run:

```bash
pytest tests/test_api_architecture.py -q
```

Expected: PASS.

---

### Task 6: Full verification and checklist evidence

**Files:**
- Modify: `docs/sever-constitution/sever-v2-completion-checklist.md`

- [ ] **Step 1: Run settings and API regressions**

Run:

```bash
pytest tests/test_runtime_settings.py tests/test_config_architecture.py -q
pytest tests/test_api_architecture.py tests/test_api_v2_routes.py -q
```

Expected:
- Runtime/settings/config tests pass.
- API architecture and v2 route tests pass.

- [ ] **Step 2: Update checklist API endpoint item**

In `docs/sever-constitution/sever-v2-completion-checklist.md`, in `### 20.1 Settings/config track`, change:

```markdown
- [ ] Add API v2 settings endpoints for read, validate, activate, rollback, and history without letting routes own config policy.
```

to:

```markdown
- [x] Add API v2 settings endpoints for read, validate, activate, rollback, and history without letting routes own config policy.
```

- [ ] **Step 3: Add evidence note**

Append a new evidence bullet under the Settings/config track progress/evidence area:

```markdown
- Slice 3 evidence 2026-04-25: `/api/v2/settings` now exposes read, schema, validate, activate, history, and rollback endpoints through thin FastAPI route handlers backed by `api/services/v2_settings.py`; validation and sanitization flow through `config/schemas.py`, activation/history/rollback flow through `config/activation.py`, and v2 system capabilities now honestly advertise settings/profile support. Evidence: `pytest tests/test_runtime_settings.py tests/test_config_architecture.py -q` passed; `pytest tests/test_api_architecture.py tests/test_api_v2_routes.py -q` passed.
```

- [ ] **Step 4: Count Phase 2 checklist progress**

Run:

```bash
python - <<'PY'
from pathlib import Path
text = Path('docs/sever-constitution/sever-v2-completion-checklist.md').read_text()
start = text.index('## 20. Phase 2')
end = text.index('## 21. Phase 3')
section = text[start:end]
checked = section.count('- [x]')
unchecked = section.count('- [ ]')
print({'checked': checked, 'unchecked': unchecked, 'total': checked + unchecked})
PY
```

Expected: checked count increases by 1 from the previous Phase 2 count.

- [ ] **Step 5: Final self-review**

Confirm:
- No frontend files were changed.
- No worker legacy cleanup began.
- `api/routes/v2.py` does not call config activation/schema functions directly.
- `api/services/v2_settings.py` is the only API service owning settings activation/schema policy.
- Checklist evidence includes exact commands run and pass status.

---

## Execution Notes

- Keep the team at 5 members maximum.
- Reuse the existing implementer before spawning a new one.
- Use one reviewer at a time after each task: combined spec + quality review is acceptable for this slice because the team-size constraint is explicit.
- Do not start frontend or worker cleanup until this plan is implemented, reviewed, and evidenced.
