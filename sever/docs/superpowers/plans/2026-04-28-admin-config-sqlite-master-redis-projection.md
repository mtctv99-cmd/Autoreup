# Admin Config SQLite Master + Redis Projection Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make SQLite the durable source of truth for admin/business configuration, with Redis used only as runtime/cache projection, so saving one Settings section can never erase render profiles, browser profiles, tiers, or publish config.

**Architecture:** Durable admin config lives in SQLite (`data/sever.db`) through focused repository/service APIs. Redis keeps runtime state and optional projected copies for worker fast reads. Full-snapshot settings activation remains only for legacy/history compatibility during migration; UI routes switch to section-specific persistence and merge-safe reads.

**Tech Stack:** Python 3.12, FastAPI, SQLite via `sqlite3`, Redis asyncio, pytest, React/Vite/Vitest.

---

## File Structure

- Modify `data/db.py`
  - Keep existing table schema.
  - Add upsert/list helpers where missing.
  - Use `settings` table for key/value admin config: `shared_tier_configs`, `worker_profile_overrides`, `pipeline_output`, `publish_channels`.
- Create `services/admin_config.py`
  - Single service boundary for durable admin config.
  - Reads/writes SQLite first.
  - Projects selected records to Redis when a Redis client is supplied.
  - Hydrates Redis projections from SQLite at startup.
- Modify `config/runtime_settings.py`
  - Read render profile from SQLite through `services.admin_config`.
  - Compose frontend-editable settings from SQLite settings + profiles instead of treating config history as authority.
- Modify `api/services/settings.py`
  - Preserve read API shape.
  - Add section/key activation helpers that merge from SQLite and never overwrite unrelated sections.
- Modify `api/routes/api.py`
  - Route `/api/v2/settings/activate` through merge-safe section handling.
  - Keep response contract stable.
- Modify `api/routes/crud.py`
  - Render profile CRUD uses `RenderProfilesDB`/admin service, not config history.
  - Browser profile CRUD uses `BrowserProfilesDB`/admin service as durable source.
- Modify `api/app.py`
  - On startup, hydrate Redis admin projections after Redis connects and before workers start.
- Modify `../Fontend/src/pages/SettingsPage.tsx`
  - Save Tiers, worker profile overrides, and pipeline settings with section-specific payloads or merge-safe server endpoint.
- Modify `../Fontend/src/pages/RenderStudioPage.tsx`
  - Keep existing render profile CRUD contract; no full settings snapshot writes.
- Add/modify tests:
  - `tests/test_admin_config_service.py`
  - `tests/test_api_routes.py`
  - `tests/test_runtime_settings.py`
  - `tests/test_integration.py` if startup hydration needs coverage
  - `../Fontend/src/__tests__/api.test.ts`
  - `../Fontend/src/__tests__/ux-copy.test.tsx`

---

## Task 1: Prove render profile CRUD must persist in SQLite, not config history

**Files:**
- Test: `tests/test_api_routes.py`
- Modify later: `api/routes/crud.py`, `data/db.py`

- [ ] **Step 1: Write failing tests for render profile persistence isolation**

Add these tests near the existing render profile route tests in `tests/test_api_routes.py`:

```python
@pytest.mark.asyncio
async def test_render_profile_crud_uses_sqlite_not_settings_activation(monkeypatch) -> None:
    from sever.api.routes import crud
    from sever.data.db import RenderProfilesDB

    calls: list[tuple[str, dict]] = []

    def fail_if_activate_config(*args, **kwargs):
        calls.append(("activate", kwargs))
        raise AssertionError("render profile CRUD must not activate full settings snapshots")

    monkeypatch.setattr(crud, "activate_config", fail_if_activate_config)
    monkeypatch.setattr(RenderProfilesDB, "list", staticmethod(lambda: []))

    created: dict[str, object] = {}

    def fake_create(profile_id: str, name: str, config: dict, enabled: bool = True) -> None:
        created[profile_id] = {"id": profile_id, "name": name, "config": config, "enabled": enabled}

    monkeypatch.setattr(RenderProfilesDB, "create", staticmethod(fake_create))

    response = await crud.create_render_profile(
        {
            "id": "shorts",
            "name": "Shorts",
            "enabled": True,
            "config": {"final_speed": 1.25, "video": {"zoom": 1.4}},
        }
    )

    assert response["success"] is True
    assert response["data"]["id"] == "shorts"
    assert created["shorts"]["config"] == {"final_speed": 1.25, "video": {"zoom": 1.4}}
    assert calls == []


@pytest.mark.asyncio
async def test_saving_tiers_does_not_delete_sqlite_render_profiles(monkeypatch) -> None:
    from sever.api.routes import crud
    from sever.api.services.settings import activate_settings_payload
    from sever.data.db import RenderProfilesDB, SettingsDB

    monkeypatch.setattr(
        RenderProfilesDB,
        "list",
        staticmethod(
            lambda: [
                {
                    "id": "shorts",
                    "name": "Shorts",
                    "enabled": True,
                    "config": {"final_speed": 1.25, "video": {"zoom": 1.4}},
                    "created_at": None,
                    "updated_at": None,
                }
            ]
        ),
    )

    stored_settings: dict[str, object] = {}
    monkeypatch.setattr(SettingsDB, "get", staticmethod(lambda key: stored_settings.get(key)))
    monkeypatch.setattr(SettingsDB, "set", staticmethod(lambda key, value: stored_settings.__setitem__(key, value)))

    activate_settings_payload(
        {
            "shared_tier_configs": [
                {"provider": "proxyapi", "model": "gpt", "enabled": True, "batch_size": 100}
            ]
        },
        actor="admin_ui",
        reason="update_shared_tier_configs",
    )

    listed = await crud.list_render_profiles()
    assert listed["data"]["profiles"][0]["id"] == "shorts"
    assert listed["data"]["profiles"][0]["config"]["video"]["zoom"] == 1.4
```

- [ ] **Step 2: Run tests to verify they fail**

Run:

```bash
pytest tests/test_api_routes.py -k "render_profile_crud_uses_sqlite_not_settings_activation or saving_tiers_does_not_delete_sqlite_render_profiles" -q
```

Expected:
- First test fails because current render profile CRUD calls `activate_config`.
- Second test fails because `activate_settings_payload` still treats incoming payload as full settings or validation rejects partial section payload.

---

## Task 2: Add SQLite upsert helpers for durable admin config

**Files:**
- Modify: `data/db.py`
- Test: `tests/test_admin_config_service.py`

- [ ] **Step 1: Write failing DB helper tests**

Create `tests/test_admin_config_service.py`:

```python
from __future__ import annotations

from sever.data.db import RenderProfilesDB, SettingsDB


def test_settings_db_round_trips_json_values() -> None:
    SettingsDB.set("shared_tier_configs", [{"provider": "proxyapi", "model": "gpt", "enabled": True}])

    assert SettingsDB.get("shared_tier_configs") == [
        {"provider": "proxyapi", "model": "gpt", "enabled": True}
    ]


def test_render_profiles_db_upserts_enabled_and_config() -> None:
    RenderProfilesDB.upsert(
        "shorts",
        "Shorts",
        {"final_speed": 1.25, "video": {"zoom": 1.4}},
        enabled=True,
    )
    RenderProfilesDB.upsert(
        "shorts",
        "Shorts Updated",
        {"final_speed": 1.5, "video": {"zoom": 1.8}},
        enabled=False,
    )

    profile = RenderProfilesDB.get("shorts")
    assert profile is not None
    assert profile["name"] == "Shorts Updated"
    assert profile["enabled"] is False
    assert profile["config"] == {"final_speed": 1.5, "video": {"zoom": 1.8}}
```

- [ ] **Step 2: Run tests to verify failure**

Run:

```bash
pytest tests/test_admin_config_service.py -q
```

Expected:
- Fails with `AttributeError: type object 'RenderProfilesDB' has no attribute 'upsert'`.

- [ ] **Step 3: Add `RenderProfilesDB.upsert` and `BrowserProfilesDB.upsert`**

In `data/db.py`, add this method to `RenderProfilesDB` after `create`:

```python
    @staticmethod
    def upsert(profile_id: str, name: str, config: dict, enabled: bool = True) -> None:
        with get_db() as conn:
            conn.execute(
                """INSERT INTO render_profiles (id, name, config, enabled, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                   name = excluded.name,
                   config = excluded.config,
                   enabled = excluded.enabled,
                   updated_at = excluded.updated_at""",
                (profile_id, name, json_dumps(config), 1 if enabled else 0, now_iso()),
            )
            conn.commit()
```

Add this method to `BrowserProfilesDB` after `create`:

```python
    @staticmethod
    def upsert(
        profile_id: str,
        name: str,
        platform: str | None = None,
        type: str | None = None,
        config: dict | None = None,
    ) -> None:
        with get_db() as conn:
            conn.execute(
                """INSERT INTO browser_profiles (id, name, platform, type, config, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                   name = excluded.name,
                   platform = excluded.platform,
                   type = excluded.type,
                   config = excluded.config,
                   updated_at = excluded.updated_at""",
                (profile_id, name, platform, type, json_dumps(config or {}), now_iso()),
            )
            conn.commit()
```

- [ ] **Step 4: Run DB tests**

Run:

```bash
pytest tests/test_admin_config_service.py -q
```

Expected: all tests pass.

---

## Task 3: Create admin config service with SQLite master and Redis projection

**Files:**
- Create: `services/admin_config.py`
- Test: `tests/test_admin_config_service.py`

- [ ] **Step 1: Add failing service tests**

Append to `tests/test_admin_config_service.py`:

```python
import json

from sever.services.admin_config import AdminConfigService


class FakeRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.sets: dict[str, set[str]] = {}

    async def hset(self, key: str, mapping: dict[str, str]) -> None:
        self.hashes.setdefault(key, {}).update(mapping)

    async def sadd(self, key: str, value: str) -> None:
        self.sets.setdefault(key, set()).add(value)


@pytest.mark.asyncio
async def test_admin_config_projects_render_profiles_to_redis() -> None:
    redis = FakeRedis()
    service = AdminConfigService(redis=redis)

    service.save_render_profile(
        "shorts",
        "Shorts",
        {"final_speed": 1.25, "video": {"zoom": 1.4}},
        enabled=True,
    )
    await service.project_render_profile("shorts")

    assert "render_profile:shorts" in redis.hashes
    assert redis.hashes["render_profile:shorts"]["name"] == "Shorts"
    assert json.loads(redis.hashes["render_profile:shorts"]["config"])["video"]["zoom"] == 1.4
    assert "shorts" in redis.sets["render_profiles:all"]


@pytest.mark.asyncio
async def test_admin_config_hydrates_all_sqlite_profiles_to_redis() -> None:
    redis = FakeRedis()
    service = AdminConfigService(redis=redis)
    service.save_render_profile("a", "A", {"final_speed": 1}, enabled=True)
    service.save_render_profile("b", "B", {"final_speed": 2}, enabled=False)

    await service.hydrate_redis_projection()

    assert {"a", "b"} <= redis.sets["render_profiles:all"]
    assert redis.hashes["render_profile:b"]["enabled"] == "false"
```

Add `import pytest` near the top if missing.

- [ ] **Step 2: Run tests to verify failure**

Run:

```bash
pytest tests/test_admin_config_service.py -q
```

Expected: fails with `ModuleNotFoundError: No module named 'sever.services.admin_config'`.

- [ ] **Step 3: Create `services/admin_config.py`**

Create file:

```python
from __future__ import annotations

import json
from typing import Any

import redis.asyncio as aioredis

from sever.api.services.profiles import flatten_browser_profile
from sever.data.db import BrowserProfilesDB, RenderProfilesDB, SettingsDB

RENDER_PROFILES_ALL_KEY = "render_profiles:all"
BROWSER_PROFILES_ALL_KEY = "browser_profiles:all"
TTS_SETTINGS_KEY = "admin_config:settings"


def render_profile_key(profile_id: str) -> str:
    return f"render_profile:{profile_id}"


def browser_profile_key(profile_id: str) -> str:
    return f"browser_profile:{profile_id}"


class AdminConfigService:
    def __init__(self, redis: aioredis.Redis | None = None):
        self.redis = redis

    def get_setting(self, key: str, default: Any = None) -> Any:
        value = SettingsDB.get(key)
        return default if value is None else value

    def set_setting(self, key: str, value: Any) -> None:
        SettingsDB.set(key, value)

    def list_render_profiles(self) -> list[dict[str, Any]]:
        return RenderProfilesDB.list()

    def get_render_profile_record(self, profile_id: str) -> dict[str, Any] | None:
        return RenderProfilesDB.get(profile_id)

    def save_render_profile(self, profile_id: str, name: str, config: dict[str, Any], *, enabled: bool = True) -> None:
        RenderProfilesDB.upsert(profile_id, name, config, enabled=enabled)

    def delete_render_profile(self, profile_id: str) -> None:
        RenderProfilesDB.delete(profile_id)

    def list_browser_profiles(self, type_filter: str | None = None) -> list[dict[str, Any]]:
        return [flatten_browser_profile(profile) for profile in BrowserProfilesDB.list(type_filter=type_filter)]

    def get_browser_profile_record(self, profile_id: str) -> dict[str, Any] | None:
        profile = BrowserProfilesDB.get(profile_id)
        return flatten_browser_profile(profile) if profile else None

    def save_browser_profile(self, profile: dict[str, Any]) -> None:
        config = dict(profile.get("config", {}) if isinstance(profile.get("config"), dict) else {})
        for key in (
            "channel_name",
            "path",
            "profile_path",
            "schedule",
            "upload_window",
            "privacy",
            "tiktok_mode",
            "facebook_mode",
            "page_target",
        ):
            if key in profile and profile[key] is not None:
                config[key] = profile[key]
        BrowserProfilesDB.upsert(
            str(profile["id"]),
            str(profile.get("name") or profile.get("channel_name") or profile["id"]),
            profile.get("platform"),
            profile.get("type") or "upload",
            config,
        )

    def delete_browser_profile(self, profile_id: str) -> None:
        BrowserProfilesDB.delete(profile_id)

    async def project_render_profile(self, profile_id: str) -> None:
        if self.redis is None:
            return
        profile = RenderProfilesDB.get(profile_id)
        if not profile:
            return
        await self.redis.hset(
            render_profile_key(profile_id),
            mapping={
                "id": profile_id,
                "name": str(profile.get("name") or profile_id),
                "enabled": "true" if profile.get("enabled", True) else "false",
                "config": json.dumps(profile.get("config") or {}, ensure_ascii=False),
            },
        )
        await self.redis.sadd(RENDER_PROFILES_ALL_KEY, profile_id)

    async def project_browser_profile(self, profile_id: str) -> None:
        if self.redis is None:
            return
        profile = BrowserProfilesDB.get(profile_id)
        if not profile:
            return
        flattened = flatten_browser_profile(profile)
        await self.redis.hset(
            browser_profile_key(profile_id),
            mapping={
                "id": profile_id,
                "name": str(flattened.get("name") or profile_id),
                "platform": str(flattened.get("platform") or ""),
                "type": str(flattened.get("type") or "upload"),
                "config": json.dumps(flattened.get("config") or {}, ensure_ascii=False),
            },
        )
        await self.redis.sadd(BROWSER_PROFILES_ALL_KEY, profile_id)

    async def hydrate_redis_projection(self) -> None:
        if self.redis is None:
            return
        for profile in RenderProfilesDB.list():
            await self.project_render_profile(str(profile["id"]))
        for profile in BrowserProfilesDB.list():
            await self.project_browser_profile(str(profile["id"]))
```

- [ ] **Step 4: Run service tests**

Run:

```bash
pytest tests/test_admin_config_service.py -q
```

Expected: all tests pass.

---

## Task 4: Switch render profile API routes to SQLite master

**Files:**
- Modify: `api/routes/crud.py:229-322`
- Test: `tests/test_api_routes.py`

- [ ] **Step 1: Update imports in `api/routes/crud.py`**

Add imports:

```python
from sever.data.db import RenderProfilesDB
from sever.services.admin_config import AdminConfigService
```

Remove direct render-profile route dependence on `get_runtime_settings`, `ConfigClass`, and `activate_config` where no longer used by other functions. If those imports are still used by settings/tier routes, keep them.

- [ ] **Step 2: Replace render profile helpers**

Replace `_render_profiles_snapshot` and `_activate_render_profiles` with:

```python
def _render_profile_service() -> AdminConfigService:
    return AdminConfigService()
```

Update `_render_profile_payload` to preserve API shape:

```python
def _render_profile_payload(profile_id: str, profile: dict[str, Any]) -> dict[str, Any]:
    config = profile.get("config") if isinstance(profile.get("config"), dict) else profile
    return {
        "id": profile_id,
        "name": str(profile.get("name") or profile_id),
        "config": dict(config),
        "enabled": bool(profile.get("enabled", True)),
    }
```

- [ ] **Step 3: Rewrite route functions**

Use this implementation:

```python
@router.get("/render-profiles/")
async def list_render_profiles() -> dict:
    profiles = _render_profile_service().list_render_profiles()
    items = [_render_profile_payload(str(profile["id"]), profile) for profile in profiles]
    return _envelope(data={"render_profiles": items, "profiles": items})


@router.post("/render-profiles/")
async def create_render_profile(request: dict) -> dict:
    profile_id = request.get("id") or request.get("profile_id") or str(uuid.uuid4())[:8]
    name = request.get("name") or "New Profile"
    config = request.get("config", request.get("settings", {}))
    enabled = bool(request.get("enabled", True))
    if not isinstance(config, dict):
        config = {}

    _render_profile_service().save_render_profile(str(profile_id), str(name), config, enabled=enabled)
    return _envelope(data={"id": str(profile_id)}, message="Profile created")


@router.get("/render-profiles/{profile_id}")
async def get_render_profile(profile_id: str) -> dict:
    profile = _render_profile_service().get_render_profile_record(profile_id)
    if not isinstance(profile, dict):
        return _envelope(success=False, message="Profile not found")
    return _envelope(data=_render_profile_payload(profile_id, profile))


@router.patch("/render-profiles/{profile_id}")
async def update_render_profile(profile_id: str, request: dict) -> dict:
    service = _render_profile_service()
    profile = service.get_render_profile_record(profile_id)
    if not isinstance(profile, dict):
        return _envelope(success=False, message="Profile not found")

    name = str(request.get("name", profile.get("name") or profile_id))
    config = request.get("config", request.get("settings", profile.get("config") or {}))
    enabled = bool(request.get("enabled", profile.get("enabled", True)))
    if not isinstance(config, dict):
        config = {}

    service.save_render_profile(profile_id, name, config, enabled=enabled)
    return _envelope(message="Profile updated")


@router.delete("/render-profiles/{profile_id}")
async def delete_render_profile(profile_id: str) -> dict:
    service = _render_profile_service()
    if service.get_render_profile_record(profile_id) is None:
        return _envelope(success=False, message="Profile not found")

    service.delete_render_profile(profile_id)
    return _envelope(message="Profile deleted")
```

- [ ] **Step 4: Run render route tests**

Run:

```bash
pytest tests/test_api_routes.py -k "render_profile" -q
```

Expected: all render profile tests pass.

---

## Task 5: Make settings activation section-aware and merge-safe

**Files:**
- Modify: `api/services/settings.py`
- Test: `tests/test_api_routes.py`, `tests/test_admin_config_service.py`

- [ ] **Step 1: Write failing tests for section settings**

Append to `tests/test_admin_config_service.py`:

```python
from sever.api.services.settings import activate_settings_payload, build_current_settings_payload


def test_activate_tiers_only_updates_shared_tier_setting() -> None:
    payload = activate_settings_payload(
        {
            "shared_tier_configs": [
                {"provider": "proxyapi", "model": "gpt", "enabled": True, "batch_size": 100}
            ]
        },
        actor="admin_ui",
        reason="update_shared_tier_configs",
    )

    assert payload["settings"]["shared_tier_configs"] == [
        {"provider": "proxyapi", "model": "gpt", "enabled": True, "batch_size": 100}
    ]


@pytest.mark.asyncio
async def test_current_settings_payload_includes_sqlite_render_profiles() -> None:
    RenderProfilesDB.upsert("shorts", "Shorts", {"final_speed": 1.25}, enabled=True)

    payload = await build_current_settings_payload()

    assert payload["settings"]["render_profiles"]["shorts"]["config"]["final_speed"] == 1.25
```

- [ ] **Step 2: Run tests to verify failure**

Run:

```bash
pytest tests/test_admin_config_service.py -k "activate_tiers_only_updates_shared_tier_setting or current_settings_payload_includes_sqlite_render_profiles" -q
```

Expected: failures because settings service still returns config-history-derived payload.

- [ ] **Step 3: Add settings composition helpers**

In `api/services/settings.py`, add imports:

```python
from sever.data.db import RenderProfilesDB, SettingsDB
```

Add helper functions above `build_current_settings_payload`:

```python
SETTING_KEYS = (
    "shared_tier_configs",
    "worker_profile_overrides",
    "pipeline_output",
    "publish_channels",
)


def _sqlite_settings_overlay() -> dict[str, Any]:
    shared_tier_configs = SettingsDB.get("shared_tier_configs") or []
    worker_overrides = SettingsDB.get("worker_profile_overrides") or {}
    pipeline_output = SettingsDB.get("pipeline_output") or {}
    publish_channels = SettingsDB.get("publish_channels") or {}
    render_profiles = {
        str(profile["id"]): {
            "name": profile["name"],
            "enabled": profile.get("enabled", True),
            "config": profile.get("config") or {},
        }
        for profile in RenderProfilesDB.list()
    }
    return {
        "shared_tier_configs": shared_tier_configs,
        "metadata_tier_configs": shared_tier_configs,
        "translate_tier_configs": shared_tier_configs,
        "watcher_bilibili_profile": worker_overrides.get("watcher_bilibili_profile", ""),
        "metadata_bilibili_profile": worker_overrides.get("metadata_bilibili_profile", ""),
        "downloader_bilibili_profile": worker_overrides.get("downloader_bilibili_profile", ""),
        "keep_job_output_artifacts": bool(pipeline_output.get("keep_job_output_artifacts", False)),
        "render_profiles": render_profiles,
        "publish": {"channels": publish_channels},
    }


def _compose_settings_snapshot(base: dict[str, Any]) -> dict[str, Any]:
    composed = dict(base)
    composed.update(_sqlite_settings_overlay())
    return composed
```

- [ ] **Step 4: Update `build_current_settings_payload`**

Change:

```python
settings = await get_runtime_settings()
```

to:

```python
settings = _compose_settings_snapshot(await get_runtime_settings())
```

Keep the version logic unchanged.

- [ ] **Step 5: Update `activate_settings_payload` to write section keys**

Replace body with:

```python
def activate_settings_payload(snapshot: dict[str, Any], *, actor: str, reason: str) -> dict[str, Any]:
    if "shared_tier_configs" in snapshot:
        SettingsDB.set("shared_tier_configs", snapshot.get("shared_tier_configs") or [])
    if any(key in snapshot for key in ("watcher_bilibili_profile", "metadata_bilibili_profile", "downloader_bilibili_profile")):
        SettingsDB.set(
            "worker_profile_overrides",
            {
                "watcher_bilibili_profile": str(snapshot.get("watcher_bilibili_profile") or ""),
                "metadata_bilibili_profile": str(snapshot.get("metadata_bilibili_profile") or ""),
                "downloader_bilibili_profile": str(snapshot.get("downloader_bilibili_profile") or ""),
            },
        )
    if "keep_job_output_artifacts" in snapshot:
        SettingsDB.set(
            "pipeline_output",
            {"keep_job_output_artifacts": bool(snapshot.get("keep_job_output_artifacts"))},
        )
    publish = snapshot.get("publish") if isinstance(snapshot.get("publish"), dict) else None
    if publish and isinstance(publish.get("channels"), dict):
        SettingsDB.set("publish_channels", publish["channels"])

    composed = _compose_settings_snapshot({})
    return settings_payload_from_snapshot(composed, version={"actor": actor, "reason": reason})
```

- [ ] **Step 6: Run settings tests**

Run:

```bash
pytest tests/test_admin_config_service.py tests/test_api_routes.py -k "settings or render_profile" -q
```

Expected: all selected tests pass except any existing unrelated capabilities expectation; if that appears, update only if the test is clearly stale and capabilities implementation exposes logs.

---

## Task 6: Switch runtime render profile reads to SQLite master

**Files:**
- Modify: `config/runtime_settings.py:289-298`
- Test: `tests/test_runtime_settings.py`

- [ ] **Step 1: Write failing runtime test**

Append to `tests/test_runtime_settings.py`:

```python
@pytest.mark.asyncio
async def test_get_render_profile_reads_sqlite_render_profiles(monkeypatch) -> None:
    from sever.data.db import RenderProfilesDB

    monkeypatch.setattr(
        RenderProfilesDB,
        "get",
        staticmethod(
            lambda profile_id: {
                "id": profile_id,
                "name": "Shorts",
                "enabled": True,
                "config": {"sync": {"max_additional_speed": 1.4}, "zoom": 1.5},
            }
        ),
    )

    profile = await get_render_profile("shorts")

    assert profile["sync"]["max_additional_speed"] == 1.4
    assert profile["zoom"] == 1.5
```

- [ ] **Step 2: Run test to verify failure**

Run:

```bash
pytest tests/test_runtime_settings.py -k "get_render_profile_reads_sqlite_render_profiles" -q
```

Expected: fails because `get_render_profile` currently reads config-history settings.

- [ ] **Step 3: Update `get_render_profile`**

In `config/runtime_settings.py`, replace `get_render_profile` body with:

```python
async def get_render_profile(profile_id: str = "0") -> dict[str, Any]:
    from sever.data.db import RenderProfilesDB

    profile = RenderProfilesDB.get(str(profile_id))
    if isinstance(profile, dict):
        config = profile.get("config") if isinstance(profile.get("config"), dict) else {}
        return _deep_merge(_DEFAULT_RENDER_PROFILE, config)
    return copy.deepcopy(_DEFAULT_RENDER_PROFILE)
```

- [ ] **Step 4: Run runtime tests**

Run:

```bash
pytest tests/test_runtime_settings.py -q
```

Expected: all runtime settings tests pass. If old tests assert `settings["render_profiles"]` from active config, update them to assert `build_current_settings_payload()` includes SQLite profiles instead.

---

## Task 7: Switch browser profile CRUD to SQLite master while preserving API shape

**Files:**
- Modify: `api/routes/crud.py:325-430`
- Test: `tests/test_api_routes.py`

- [ ] **Step 1: Write failing browser profile overwrite test**

Add near browser profile tests in `tests/test_api_routes.py`:

```python
@pytest.mark.asyncio
async def test_browser_profile_crud_does_not_activate_full_settings(monkeypatch) -> None:
    from sever.api.routes import crud
    from sever.data.db import BrowserProfilesDB

    def fail_if_activate_config(*args, **kwargs):
        raise AssertionError("browser profile CRUD must not activate full settings snapshots")

    monkeypatch.setattr(crud, "activate_config", fail_if_activate_config)

    saved: dict[str, dict] = {}
    monkeypatch.setattr(BrowserProfilesDB, "list", staticmethod(lambda type_filter=None: list(saved.values())))
    monkeypatch.setattr(
        BrowserProfilesDB,
        "upsert",
        staticmethod(
            lambda profile_id, name, platform=None, type=None, config=None: saved.__setitem__(
                profile_id,
                {"id": profile_id, "name": name, "platform": platform, "type": type, "config": config or {}},
            )
        ),
    )

    response = await crud.create_browser_profile(
        {"id": "bili", "name": "Bili", "platform": "bilibili", "type": "system", "profile_path": "/tmp/p"}
    )

    assert response["success"] is True
    listed = await crud.list_browser_profiles(type="system")
    assert listed["data"]["system_profiles"][0]["id"] == "bili"
```

- [ ] **Step 2: Run test to verify failure**

Run:

```bash
pytest tests/test_api_routes.py -k "browser_profile_crud_does_not_activate_full_settings" -q
```

Expected: fails because route uses settings activation.

- [ ] **Step 3: Rewrite browser profile route helpers to use `AdminConfigService`**

In `api/routes/crud.py`, replace `_browser_profiles_snapshot` and `_activate_browser_profiles` usage with `AdminConfigService` methods. Implement create/update/delete via `service.save_browser_profile()` and `service.delete_browser_profile()`.

Use this shape for list:

```python
@router.get("/profiles/browser")
async def list_browser_profiles(type: Optional[str] = None) -> dict:
    profiles = _render_profile_service().list_browser_profiles(type_filter=type)
    profiles = sorted(profiles, key=lambda profile: profile.get("name", ""))
    upload_profiles = [profile for profile in profiles if profile.get("type") == "upload"]
    return _envelope(data={"system_profiles": profiles, "upload_profiles": upload_profiles})
```

Use this shape for create:

```python
@router.post("/profiles/browser")
async def create_browser_profile(request: dict) -> dict:
    profile_id = request.get("id") or str(uuid.uuid4())[:8]
    profile = {
        "id": profile_id,
        "name": request.get("name") or request.get("channel_name") or profile_id,
        "platform": request.get("platform"),
        "type": request.get("type") or "upload",
        "config": _browser_profile_config(request),
    }
    _render_profile_service().save_browser_profile(profile)
    return _envelope(data={"id": profile_id}, message="Browser profile created")
```

Update PUT and DELETE analogously: get existing via `get_browser_profile_record`, merge fields with `_browser_profile_config`, save/delete through service.

- [ ] **Step 4: Run browser profile tests**

Run:

```bash
pytest tests/test_api_routes.py -k "browser_profile or profiles_browser" -q
```

Expected: all selected tests pass.

---

## Task 8: Hydrate Redis projections on startup

**Files:**
- Modify: `api/app.py`
- Test: `tests/test_runtime_entrypoint.py` or `tests/test_integration.py`

- [ ] **Step 1: Write failing startup hydration test**

Add to `tests/test_runtime_entrypoint.py`:

```python
@pytest.mark.asyncio
async def test_initialize_runtime_hydrates_admin_config_projection(monkeypatch) -> None:
    from sever.api import app as api_app

    hydrated: list[bool] = []

    class FakeAdminConfigService:
        def __init__(self, redis=None):
            self.redis = redis

        async def hydrate_redis_projection(self) -> None:
            hydrated.append(True)

    monkeypatch.setattr(api_app, "AdminConfigService", FakeAdminConfigService)
    monkeypatch.setattr(api_app, "startup_sanitize", lambda redis: {"ok": True})
    monkeypatch.setattr(api_app, "startup_resume", lambda redis, event_emitter=None: {"ok": True})

    async def fake_from_url(*args, **kwargs):
        return object()

    # If api_app uses aioredis.from_url directly as sync constructor, monkeypatch it to return object.
    monkeypatch.setattr(api_app.aioredis, "from_url", lambda *args, **kwargs: object())

    await api_app.initialize_runtime(redis_url="redis://example")

    assert hydrated == [True]
```

- [ ] **Step 2: Run test to verify failure**

Run:

```bash
pytest tests/test_runtime_entrypoint.py -k "hydrates_admin_config_projection" -q
```

Expected: fails because startup does not call admin config hydration.

- [ ] **Step 3: Update `api/app.py`**

Import:

```python
from sever.services.admin_config import AdminConfigService
```

After startup sanitize/resume in `initialize_runtime`, add:

```python
    await AdminConfigService(redis=redis).hydrate_redis_projection()
```

Place it after Redis is connected and before runtime manager is returned.

- [ ] **Step 4: Run startup test**

Run:

```bash
pytest tests/test_runtime_entrypoint.py -k "hydrates_admin_config_projection" -q
```

Expected: pass.

---

## Task 9: Update frontend saves to avoid full-snapshot overwrite

**Files:**
- Modify: `../Fontend/src/pages/SettingsPage.tsx`
- Test: `../Fontend/src/__tests__/api.test.ts`, `../Fontend/src/__tests__/ux-copy.test.tsx`

- [ ] **Step 1: Write failing frontend payload test**

In `../Fontend/src/__tests__/api.test.ts`, add a small exported helper if not already available is not ideal. Prefer extracting payload builders from `SettingsPage` only if needed. If no helper exists, add integration-style test to `ux-copy.test.tsx` that mocks `apiRequest` and verifies clicking Save Tiers sends only `shared_tier_configs`.

Add test:

```tsx
it('saves tiers without sending unrelated render profile snapshots', async () => {
  const calls: Array<{ path: string; body?: unknown }> = [];
  vi.mocked(apiRequest).mockImplementation(async (path: string, options?: { body?: unknown }) => {
    calls.push({ path, body: options?.body });
    if (path === '/api/v2/workers') return { items: [] };
    if (path === '/api/v2/settings') return { settings: { shared_tier_configs: [] } };
    if (path === '/api/profiles/browser?type=system') return { system_profiles: [] };
    if (path === '/api/providers/') return [];
    if (path === '/api/v2/settings/activate') return { settings: {} };
    return {};
  });

  render(<SettingsPage />);
  await userEvent.click(await screen.findByRole('button', { name: 'Tiers' }));
  await userEvent.click(screen.getByRole('button', { name: /Add Tier/i }));
  await userEvent.click(screen.getByRole('button', { name: /Save Tiers/i }));

  const saveCall = calls.find((call) => call.path === '/api/v2/settings/activate');
  expect(saveCall?.body).toEqual({
    settings: { shared_tier_configs: expect.any(Array) },
    actor: 'admin_ui',
    reason: 'update_shared_tier_configs',
  });
});
```

Adjust imports to match existing test setup.

- [ ] **Step 2: Run frontend test to verify failure**

Run:

```bash
npm --prefix ../Fontend test -- --run src/__tests__/ux-copy.test.tsx
```

Expected: fails because current `saveTierSettings` sends `{...settings, shared_tier_configs: ...}`.

- [ ] **Step 3: Update SettingsPage save payloads**

In `../Fontend/src/pages/SettingsPage.tsx`, change `saveTierSettings` activation call to:

```ts
await activateSettings(
  {
    shared_tier_configs: ensureSharedTierConfigs(settings.shared_tier_configs, []),
  },
  'update_shared_tier_configs'
);
```

Change `saveWorkerProfileOverrides` activation call to:

```ts
await activateSettings(
  {
    watcher_bilibili_profile: String(settings.watcher_bilibili_profile || ''),
    metadata_bilibili_profile: String(settings.metadata_bilibili_profile || ''),
    downloader_bilibili_profile: String(settings.downloader_bilibili_profile || ''),
  },
  'update_worker_bilibili_profiles'
);
```

Change `savePipelineOutputSettings` activation call to:

```ts
await activateSettings(
  {
    keep_job_output_artifacts: settings.keep_job_output_artifacts === true,
  },
  'update_pipeline_settings'
);
```

- [ ] **Step 4: Run frontend targeted tests and build**

Run:

```bash
npm --prefix ../Fontend test -- --run src/__tests__/api.test.ts src/__tests__/ux-copy.test.tsx
npm --prefix ../Fontend run build
```

Expected: tests pass and build succeeds.

---

## Task 10: Migration safety and one-time DB backfill

**Files:**
- Modify: `services/admin_config.py`
- Test: `tests/test_admin_config_service.py`

- [ ] **Step 1: Write failing migration test**

Append:

```python
from sever.services.admin_config import backfill_sqlite_from_active_settings


def test_backfill_sqlite_from_active_settings_imports_render_profiles() -> None:
    snapshot = {
        "render_profiles": {
            "legacy": {
                "name": "Legacy",
                "enabled": True,
                "config": {"final_speed": 1.2, "video": {"zoom": 1.3}},
            }
        },
        "shared_tier_configs": [{"provider": "proxyapi", "model": "gpt", "enabled": True}],
        "publish": {"channels": {"bili": {"enabled": True}}},
    }

    backfill_sqlite_from_active_settings(snapshot)

    assert RenderProfilesDB.get("legacy")["config"]["video"]["zoom"] == 1.3
    assert SettingsDB.get("shared_tier_configs") == [{"provider": "proxyapi", "model": "gpt", "enabled": True}]
    assert SettingsDB.get("publish_channels") == {"bili": {"enabled": True}}
```

- [ ] **Step 2: Run test to verify failure**

Run:

```bash
pytest tests/test_admin_config_service.py -k "backfill_sqlite_from_active_settings" -q
```

Expected: fails because function does not exist.

- [ ] **Step 3: Implement migration helper**

Add to `services/admin_config.py`:

```python
def backfill_sqlite_from_active_settings(snapshot: dict[str, Any]) -> None:
    render_profiles = snapshot.get("render_profiles") if isinstance(snapshot.get("render_profiles"), dict) else {}
    for profile_id, profile in render_profiles.items():
        if not isinstance(profile, dict):
            continue
        config = profile.get("config") if isinstance(profile.get("config"), dict) else profile
        RenderProfilesDB.upsert(
            str(profile_id),
            str(profile.get("name") or profile_id),
            dict(config),
            enabled=bool(profile.get("enabled", True)),
        )

    if "shared_tier_configs" in snapshot:
        SettingsDB.set("shared_tier_configs", snapshot.get("shared_tier_configs") or [])
    publish = snapshot.get("publish") if isinstance(snapshot.get("publish"), dict) else None
    if publish and isinstance(publish.get("channels"), dict):
        SettingsDB.set("publish_channels", publish["channels"])
```

- [ ] **Step 4: Call migration on startup before hydration**

In `api/app.py`, import:

```python
from sever.config.activation import get_active_config
from sever.config.runtime_settings import ConfigClass
from sever.services.admin_config import AdminConfigService, backfill_sqlite_from_active_settings
```

Before `hydrate_redis_projection()`, add:

```python
    active_business_settings = get_active_config(ConfigClass.BUSINESS_PROFILE)
    if isinstance(active_business_settings, dict):
        backfill_sqlite_from_active_settings(active_business_settings)
```

- [ ] **Step 5: Run migration tests**

Run:

```bash
pytest tests/test_admin_config_service.py tests/test_runtime_entrypoint.py -q
```

Expected: all tests pass.

---

## Task 11: Full verification and known stale test cleanup

**Files:**
- Modify tests only if failures expose stale expectations inconsistent with implemented API surfaces.

- [ ] **Step 1: Run backend targeted suite**

Run:

```bash
pytest tests/test_admin_config_service.py tests/test_api_routes.py tests/test_runtime_settings.py tests/test_runtime_entrypoint.py -q
```

Expected: all pass. If `test_api_system_capabilities_match_implemented_api_surfaces` fails only because `logs` implementation returns `True`, update the expected capability to `"logs": True` because `/system/logs` exists in `api/routes/api.py`.

- [ ] **Step 2: Run frontend targeted suite**

Run:

```bash
npm --prefix ../Fontend test -- --run src/__tests__/api.test.ts src/__tests__/ux-copy.test.tsx
```

Expected: all pass.

- [ ] **Step 3: Run frontend build**

Run:

```bash
npm --prefix ../Fontend run build
```

Expected: TypeScript and Vite build succeed.

- [ ] **Step 4: Run full backend tests if targeted suite is clean**

Run:

```bash
pytest -q
```

Expected: pass or only pre-existing environment-dependent failures documented with exact failure output.

---

## Task 12: Browser verification

**Files:**
- No code changes unless browser testing finds a regression.

- [ ] **Step 1: Start backend with authenticated Redis**

Use the actual Redis URL from the user environment. If not available, ask the user to run:

```bash
! REDIS_URL='redis://:<password>@localhost:6379/0' PYTHONPATH=/media/reup/Data_sv/SVRV/sever_v2 python -m sever.runtime stack
```

Expected: FastAPI starts on `0.0.0.0:8001`.

- [ ] **Step 2: Start frontend**

Run:

```bash
npm --prefix ../Fontend run dev -- --host 0.0.0.0
```

Expected: Vite prints a local URL.

- [ ] **Step 3: Verify Render Studio persistence**

In browser:
1. Open `/settings?section=render_studio`.
2. Create profile `Smoke Render Profile`.
3. Set `Final Speed = 1.25`, `Zoom = 1.4`, `Output Scale = 1080`, `Orientation = vertical`.
4. Save.
5. Navigate away to `Settings → Tiers`.
6. Add or edit a tier and save tiers.
7. Return to `Render Studio`.
8. Open `Smoke Render Profile`.

Expected:
- Profile still exists.
- Final Speed remains `1.25`.
- Zoom remains `1.4`.
- Output scale remains `1080`.
- No console errors.

- [ ] **Step 4: Verify Browser Identity persistence**

In browser:
1. Open `Settings → Browser Identities`.
2. Create or edit a system profile.
3. Save.
4. Save tiers.
5. Return to Browser Identities.

Expected:
- Browser profile still exists.
- Saved fields remain intact.
- No console errors.

---

## Self-Review

**Spec coverage:**
- SQLite master for render profiles: Tasks 1, 2, 4, 6, 10.
- Redis projection/cache: Tasks 3, 8, 12.
- Section-specific Settings saves: Tasks 5, 9.
- Browser profile fragmentation cleanup: Task 7.
- Migration/backfill safety: Task 10.
- Verification: Tasks 11, 12.

**Placeholder scan:** No TBD/TODO placeholders. Each implementation task includes exact files, code, and commands.

**Type consistency:** `AdminConfigService`, `RenderProfilesDB.upsert`, `BrowserProfilesDB.upsert`, `backfill_sqlite_from_active_settings`, and settings keys are introduced before use in later tasks.
