from __future__ import annotations

import json
import asyncio

import pytest

from sever.api.routes.api import (
    ActivateSettingsRequest,
    CreateJobRequest,
    RetryRequest,
    RollbackSettingsRequest,
    SettingsPayloadRequest,
    WorkerScaleRequest,
    activate_settings,
    cancel_job,
    control_system,
    create_job,
    get_job_audit,
    get_job,
    get_metrics,
    get_queue_metrics,
    get_settings_history,
    get_settings_schema,
    get_settings,
    get_system_capabilities,
    get_system_status,
    get_worker_metrics,
    get_worker,
    list_jobs,
    list_workers,
    retry_job,
    rollback_settings,
    scale_worker,
    start_worker,
    stop_worker,
    validate_settings,
)
from sever.core.events import AuditTrailRecord
from sever.core.keys import audit_key, job_key, metrics_key, queue_key
from sever.tests.test_blackboard import _FakeRedis
from sever.control.runtime import WorkerRuntimeManager
from sever.control.reconciler import build_worker_control_fields
from sever.api.app import (
    _run_startup_steps,
    get_blackboard,
    get_redis,
    initialize_runtime,
    shutdown_runtime,
)
from fastapi import HTTPException

from sever.api.routes import crud
from sever.api.services.jobs import (
    audit_record_from_payload,
    build_create_job_fields,
    build_missing_job_error,
    job_audit_records_from_payload,
    job_detail_from_payload,
    job_list_from_payload,
    job_summary_from_payload,
)
from sever.api.services.system import (
    worker_scale_target,
    worker_start_target,
    worker_stop_target,
)
from sever.adapters import get_shared_translate_tiers
from sever.config.runtime_settings import get_render_profile as get_runtime_render_profile
from sever.core.enums import JobStatus, StageState


def test_build_worker_control_fields_serializes_desired_scale() -> None:
    fields = build_worker_control_fields(
        "stt",
        desired_state="running",
        desired_scale=2,
        updated_at="2026-01-01T00:00:00+00:00",
    )

    assert fields == {
        "worker_name": "stt",
        "desired_state": "running",
        "desired_scale": "2",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }


async def _assert_worker_control_hash(
    redis: _FakeRedis,
    worker_name: str,
    *,
    desired_state: str,
    desired_scale: str,
) -> None:
    stored = await redis.hgetall(f"sv2:worker-control:{worker_name}")
    assert stored[b"worker_name"] == worker_name.encode()
    assert stored[b"desired_state"] == desired_state.encode()
    assert stored[b"desired_scale"] == desired_scale.encode()


@pytest.mark.asyncio
async def test_api_worker_scale_persists_control_state_payload() -> None:
    redis = _FakeRedis()
    runtime_manager = _FakeRuntimeManager()

    await scale_worker(
        "translate",
        WorkerScaleRequest(desired_scale=3),
        redis=redis,
        runtime_manager=runtime_manager,
    )

    await _assert_worker_control_hash(
        redis,
        "translate",
        desired_state="running",
        desired_scale="3",
    )


@pytest.mark.asyncio
async def test_api_worker_stop_persists_control_state_payload() -> None:
    redis = _FakeRedis()
    runtime_manager = WorkerRuntimeManager(redis)
    await start_worker("stt", redis=redis, runtime_manager=runtime_manager)

    await stop_worker("stt", redis=redis, runtime_manager=runtime_manager)

    await _assert_worker_control_hash(
        redis,
        "stt",
        desired_state="stopped",
        desired_scale="0",
    )

    await runtime_manager.shutdown()


@pytest.mark.asyncio
async def test_api_system_control_stop_persists_control_state_payload() -> None:
    redis = _FakeRedis()
    runtime_manager = _FakeRuntimeManager()

    await scale_worker("stt", WorkerScaleRequest(desired_scale=2), redis=redis, runtime_manager=runtime_manager)
    await control_system("stop", redis=redis, runtime_manager=runtime_manager)

    await _assert_worker_control_hash(
        redis,
        "stt",
        desired_state="stopped",
        desired_scale="0",
    )


class _FakeRuntimeManager:
    def __init__(self) -> None:
        self._counts: dict[str, int] = {}

    def list_managed(self, worker_name: str):
        return [object()] * self._counts.get(worker_name, 0)

    async def reconcile(self, worker_name: str, desired_scale: int):
        self._counts[worker_name] = desired_scale
        return {"worker_name": worker_name, "actual_scale": desired_scale, "desired_scale": desired_scale}


def test_build_create_job_fields_uses_declared_job_and_stage_states() -> None:
    fields = build_create_job_fields(
        source_url="https://example.com/a",
        title="A",
        now="2026-01-01T00:00:00+00:00",
    )

    assert fields["status"] == JobStatus.PENDING.value
    assert fields["metadata_state"] == StageState.PENDING.value
    assert fields["publish_state"] == StageState.PENDING.value


def test_worker_control_targets_keep_worker_route_policy_in_service_layer() -> None:
    assert worker_start_target({}) == ("running", 1)
    assert worker_start_target({"desired_scale": "3"}) == ("running", 3)
    assert worker_stop_target() == ("stopped", 0)
    assert worker_scale_target(0) == ("stopped", 0)
    assert worker_scale_target(4) == ("running", 4)


def test_job_payload_helpers_preserve_api_route_contract_shapes() -> None:
    summary_payload = {
        "job_id": "job-1",
        "status": "pending",
        "created_at": "2026-01-01T00:00:00+00:00",
        "title": "A",
    }
    detail_payload = {
        "job_id": "job-1",
        "status": "running",
        "source_url": "https://example.com/a",
        "title": "A",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T01:00:00+00:00",
        "job_stage_states": {"metadata_state": "done"},
        "chunk_stage_scopes": ["stt"],
        "segment_stage_scopes": ["translate"],
        "capabilities": {"retry": True, "cancel": True, "view_artifacts": False},
    }
    audit_payload = {
        "job_id": "job-1",
        "stage": "metadata",
        "attempt": 1,
        "decision": "retry_same_stage",
        "reason": "test",
        "actor": "tester",
        "ts": "2026-01-01T00:00:00+00:00",
        "chunk_index": None,
        "segment_index": None,
    }

    assert job_summary_from_payload(summary_payload) == summary_payload
    assert job_list_from_payload({"items": [summary_payload], "total": 1, "offset": 0, "limit": 100}) == {
        "items": [summary_payload],
        "total": 1,
        "offset": 0,
        "limit": 100,
    }
    assert job_detail_from_payload(detail_payload) == detail_payload
    assert audit_record_from_payload(audit_payload) == audit_payload
    assert job_audit_records_from_payload([audit_payload]) == [audit_payload]


def test_build_missing_job_error_uses_api_404_contract() -> None:
    error = build_missing_job_error("job-404")

    assert isinstance(error, HTTPException)
    assert error.status_code == 404
    assert error.detail == "Job 'job-404' not found"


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


def test_settings_validation_error_uses_api_http_contract() -> None:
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


@pytest.mark.asyncio
async def test_api_settings_read_schema_validate_and_activate_routes(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"default": {"tts": {"voice_id": "v1"}}}}))

    current = await get_settings()
    schema = await get_settings_schema()
    validation = await validate_settings(SettingsPayloadRequest(settings={"profiles": {"default": {"tts": {"voice_id": "v2"}}}}))
    activated = await activate_settings(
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
async def test_api_settings_read_returns_latest_activated_worker_tiers(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)

    await activate_settings(
        ActivateSettingsRequest(
            settings={"workers": {"SHARED_TIER_CONFIGS": [{"name": "local", "provider": "ollama", "model": "qwen2.5"}]}},
            actor="tester",
            reason="tier update",
        )
    )

    current = await get_settings()

    assert current.data.settings["workers"]["SHARED_TIER_CONFIGS"] == [
        {"name": "local", "provider": "ollama", "model": "qwen2.5"}
    ]


@pytest.mark.asyncio
async def test_api_settings_history_and_rollback_routes(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))

    first = await activate_settings(
        ActivateSettingsRequest(settings={"profiles": {"default": {"tts": {"voice_id": "first"}}}}, actor="tester", reason="first")
    )
    await activate_settings(
        ActivateSettingsRequest(settings={"profiles": {"default": {"tts": {"voice_id": "second"}}}}, actor="tester", reason="second")
    )

    history = await get_settings_history(limit=10)
    rolled_back = await rollback_settings(RollbackSettingsRequest(target_version_id=first.data.version["version_id"]))
    history_after = await get_settings_history(limit=10)

    assert history.data["items"][0]["reason"] == "second"
    assert rolled_back.data.settings["profiles"]["default"]["tts"]["voice_id"] == "first"
    assert rolled_back.data.version["version_id"] == history_after.data["items"][0]["version_id"]
    assert rolled_back.data.version["version_id"] != first.data.version["version_id"]
    assert history_after.data["items"][0]["reason"] == "config_rollback"
    assert history_after.data["items"][0]["actor"] == "rollback"
    assert history_after.data["items"][0]["source"].startswith("rollback:")


@pytest.mark.asyncio
async def test_render_profile_crud_uses_sqlite_not_settings_activation(monkeypatch: pytest.MonkeyPatch) -> None:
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

    monkeypatch.setattr(RenderProfilesDB, "upsert", staticmethod(fake_create))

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
async def test_legacy_render_profile_routes_use_runtime_settings_store(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)

    await activate_settings(
        ActivateSettingsRequest(
            settings={"workers": {"SHARED_TIER_CONFIGS": [{"name": "web-tier", "provider": "custom", "model": "m1"}]}},
            actor="tester",
            reason="seed shared tiers",
        )
    )

    created = await crud.create_render_profile(
        {"id": "rp1", "name": "Vertical", "config": {"orientation": "vertical", "font_size": 72}}
    )
    listed = await crud.list_render_profiles()
    fetched = await crud.get_render_profile("rp1")
    runtime_profile = await get_runtime_render_profile("rp1")

    assert created["data"] == {"id": "rp1"}
    listed_rp1 = next(profile for profile in listed["data"]["render_profiles"] if profile["id"] == "rp1")
    assert listed_rp1 == {
        "id": "rp1",
        "name": "Vertical",
        "config": {"orientation": "vertical", "font_size": 72},
        "enabled": True,
    }
    assert fetched["data"] == {
        "id": "rp1",
        "name": "Vertical",
        "config": {"orientation": "vertical", "font_size": 72},
        "enabled": True,
    }
    assert runtime_profile["orientation"] == "vertical"
    assert runtime_profile["font_size"] == 72

    await crud.update_render_profile("rp1", {"settings": {"orientation": "horizontal", "font_size": 64}, "enabled": False})
    updated = await crud.get_render_profile("rp1")
    updated_runtime = await get_runtime_render_profile("rp1")

    assert updated["data"] == {
        "id": "rp1",
        "name": "Vertical",
        "config": {"orientation": "horizontal", "font_size": 64},
        "enabled": False,
    }
    assert updated_runtime["orientation"] == "horizontal"
    assert updated_runtime["font_size"] == 64

    deleted = await crud.delete_render_profile("rp1")
    missing = await crud.get_render_profile("rp1")
    deleted_runtime = await get_runtime_render_profile("rp1")

    settings_after_render_changes = await get_settings()

    assert deleted["success"] is True
    assert missing["success"] is False
    assert deleted_runtime["orientation"] == "horizontal"
    assert deleted_runtime["font_size"] == 48
    assert settings_after_render_changes.data.settings["render_profiles"].get("rp1") is None


@pytest.mark.asyncio
async def test_legacy_browser_profile_routes_use_runtime_settings_store(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)

    await activate_settings(
        ActivateSettingsRequest(
            settings={"workers": {"SHARED_TIER_CONFIGS": [{"name": "web-tier", "provider": "custom", "model": "m1"}]}},
            actor="tester",
            reason="seed shared tiers",
        )
    )

    created = await crud.create_browser_profile(
        {
            "id": "yt-main",
            "name": "YouTube Main",
            "platform": "youtube",
            "type": "upload",
            "profile_path": "/profiles/yt-main",
            "upload_window": {"start": "08:00", "end": "10:00"},
            "privacy": "private",
        }
    )
    default_created = await crud.create_browser_profile(
        {
            "id": "yt-default",
            "name": "YouTube Default",
            "platform": "youtube",
            "type": "upload",
        }
    )
    listed = await crud.list_browser_profiles()

    assert created["data"] == {"id": "yt-main"}
    assert default_created["data"] == {"id": "yt-default"}
    listed_yt_main = next(profile for profile in listed["data"]["upload_profiles"] if profile["id"] == "yt-main")
    listed_yt_default = next(profile for profile in listed["data"]["upload_profiles"] if profile["id"] == "yt-default")
    assert listed_yt_main["config"] == {
        "profile_path": "/profiles/yt-main",
        "upload_window": {"start": "08:00", "end": "10:00"},
        "privacy": "private",
    }
    assert listed_yt_main["id"] == "yt-main"
    assert listed_yt_main["name"] == "YouTube Main"
    assert listed_yt_main["platform"] == "youtube"
    assert listed_yt_main["type"] == "upload"
    assert listed_yt_main["channel_name"] == "YouTube Main"
    assert listed_yt_main["profile_path"] == "/profiles/yt-main"
    assert listed_yt_main["path"] == "/profiles/yt-main"
    assert listed_yt_main["upload_window"] == {"start": "08:00", "end": "10:00"}
    assert listed_yt_main["schedule"] == {"start": "08:00", "end": "10:00"}
    assert listed_yt_main["privacy"] == "private"
    assert listed_yt_main["tiktok_mode"] == ""
    assert listed_yt_main["facebook_mode"] == "placeholder"
    assert listed_yt_main["page_target"] is None
    assert listed_yt_default["schedule"] == {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
    }
    assert listed_yt_default["upload_window"] == listed_yt_default["schedule"]

    await crud.update_browser_profile("yt-main", {"profile_path": "/profiles/yt-updated", "privacy": "public"})
    updated = await crud.list_browser_profiles()
    updated_yt_main = next(profile for profile in updated["data"]["upload_profiles"] if profile["id"] == "yt-main")
    settings_after_browser_changes = await get_settings()

    assert updated_yt_main["profile_path"] == "/profiles/yt-updated"
    assert updated_yt_main["privacy"] == "public"
    assert settings_after_browser_changes.data.settings["workers"]["SHARED_TIER_CONFIGS"] == [
        {"name": "web-tier", "provider": "custom", "model": "m1"}
    ]
    assert await get_shared_translate_tiers() == [
        {"name": "web-tier", "provider": "custom", "model": "m1"}
    ]

    opened_profiles: list[dict] = []
    offloaded_calls: list[tuple] = []

    def fake_launch(profile: dict) -> None:
        opened_profiles.append(profile)

    async def fake_run_in_threadpool(func, *args, **kwargs):
        offloaded_calls.append((func, args, kwargs))
        return func(*args, **kwargs)

    monkeypatch.setattr(crud, "launch_browser_profile", fake_launch)
    monkeypatch.setattr(crud, "run_in_threadpool", fake_run_in_threadpool)
    opened = await crud.open_browser_profile("yt-default")

    assert opened["success"] is True
    assert opened["data"] == {"profile_id": "yt-default", "profile_path": "data/browser_profiles/yt-default"}
    assert offloaded_calls == [(fake_launch, (opened_profiles[0],), {})]
    assert opened_profiles == [
        {
            **listed_yt_default,
            "profile_path": "data/browser_profiles/yt-default",
            "open_url": "https://studio.youtube.com",
        }
    ]
    assert crud.browser_profile_open_url({"platform": "tiktok"}) == "https://www.tiktok.com/upload"
    assert crud.browser_profile_open_url({"platform": "facebook"}) == "https://www.facebook.com"
    assert crud.browser_profile_open_url({"platform": "bilibili"}) == "https://member.bilibili.com/platform/upload/video/frame"
    assert crud.browser_profile_open_url({"platform": "unknown"}) == "about:blank"

    deleted = await crud.delete_browser_profile("yt-main")
    listed_after_delete = await crud.list_browser_profiles()

    assert deleted["success"] is True
    assert all(profile["id"] != "yt-main" for profile in listed_after_delete["data"]["upload_profiles"])


@pytest.mark.asyncio
async def test_tiktok_upload_profile_create_also_creates_linked_tts_account(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)

    created_tts_accounts: list[dict] = []

    def fake_add(name: str, data: dict, group_name: str = "tts_pool") -> int:
        created_tts_accounts.append({"name": name, "data": data, "group_name": group_name})
        return 42

    monkeypatch.setattr(crud.TikTokAccountDB, "add", fake_add)

    created = await crud.create_browser_profile(
        {
            "id": "tt-main",
            "name": "TikTok Main",
            "platform": "tiktok",
            "type": "upload",
            "sessionid": "sid-123",
            "profile_path": "/profiles/tt-main",
        }
    )
    listed = await crud.list_browser_profiles()
    listed_profile = next(profile for profile in listed["data"]["upload_profiles"] if profile["id"] == "tt-main")

    assert created["data"] == {"id": "tt-main"}
    assert created_tts_accounts == [
        {
            "name": "TikTok Main",
            "data": {"sessionid": "sid-123", "browser_profile_id": "tt-main"},
            "group_name": "tts_pool",
        }
    ]
    assert listed_profile["config"]["tts_profile_id"] == 42
    assert listed_profile["tts_profile_id"] == 42
    assert listed_profile["profile_path"] == "/profiles/tt-main"


@pytest.mark.asyncio
async def test_ollama_provider_connect_reads_local_models(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {"models": [{"name": "llama3.2:latest"}, {"model": "qwen2.5:7b"}]}

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

        async def get(self, url: str, headers: dict | None = None):
            assert url == "http://localhost:11434/api/tags"
            return FakeResponse()

    monkeypatch.setattr(crud.ProvidersDB, "get", staticmethod(lambda provider_id: {
        "id": provider_id,
        "provider_type": "ollama",
        "base_url": "",
        "api_key": "",
    }))
    monkeypatch.setattr(crud.ProvidersDB, "update", staticmethod(lambda provider_id, cached_models=None, **kwargs: None))
    monkeypatch.setattr("httpx.AsyncClient", FakeClient)

    response = await crud.connect_provider(1)

    assert response["success"] is True
    assert response["data"] == {"models": ["llama3.2:latest", "qwen2.5:7b"], "count": 2}


@pytest.mark.asyncio
async def test_ollama_tier_test_uses_generate_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status_code = 200
        text = '{"response":"ok"}'

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

        async def post(self, url: str, json: dict, headers: dict | None = None):
            assert url == "http://localhost:11434/api/generate"
            assert json["model"] == "llama3.2:latest"
            assert json["stream"] is False
            return FakeResponse()

    monkeypatch.setattr("httpx.AsyncClient", FakeClient)

    response = await crud.test_tier({"tier": {"provider": "ollama", "model": "llama3.2:latest"}})

    assert response["success"] is True
    assert response["data"]["test_kind"] == "ollama-local"


@pytest.mark.asyncio
async def test_api_create_and_list_jobs() -> None:
    redis = _FakeRedis()

    created = await create_job(CreateJobRequest(source_url="https://example.com/a", title="A"), redis=redis)
    listed = await list_jobs(redis=redis)

    assert created.data.status == "pending"
    assert listed.data.total == 1
    assert listed.data.items[0].job_id == created.data.job_id


@pytest.mark.asyncio
async def test_api_create_job_persists_pipeline_config_fields() -> None:
    redis = _FakeRedis()

    created = await create_job(
        CreateJobRequest(
            source_url="https://example.com/a",
            title="A",
            download_type="video",
            render_profile_id="fast-cpu",
            voice_id="vi_female_1",
            target_channels=["yt-main", "tt-main"],
            upload_immediately=True,
            series_title_reuse=True,
        ),
        redis=redis,
    )

    job = await redis.hgetall(job_key(created.data.job_id))
    assert job[b"download_type"] == b"video"
    assert job[b"render_profile_id"] == b"fast-cpu"
    assert job[b"voice_id"] == b"vi_female_1"
    assert json.loads(job[b"target_channels"].decode()) == ["yt-main", "tt-main"]
    assert job[b"upload_immediately"] == b"true"
    assert job[b"series_title_reuse"] == b"true"


@pytest.mark.asyncio
async def test_api_list_jobs_supports_status_filter_and_paging() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"status": "pending", "created_at": "2026-01-01T00:00:00+00:00"})
    await redis.hset(job_key("job-2"), mapping={"status": "running", "created_at": "2026-01-02T00:00:00+00:00"})
    await redis.hset(job_key("job-3"), mapping={"status": "running", "created_at": "2026-01-03T00:00:00+00:00"})

    response = await list_jobs(status=["running"], limit=1, offset=0, redis=redis)

    assert response.data.total == 2
    assert response.data.limit == 1
    assert response.data.offset == 0
    assert len(response.data.items) == 1
    assert response.data.items[0].job_id == "job-3"


@pytest.mark.asyncio
async def test_api_get_job_detail_has_capabilities() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": "running",
            "source_url": "https://example.com/a",
            "title": "A",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "metadata_state": "done",
        },
    )

    response = await get_job("job-1", redis=redis)

    assert response.data.job_id == "job-1"
    assert response.data.capabilities["retry"] is True
    assert response.data.capabilities["cancel"] is True
    assert response.data.job_stage_states["metadata_state"] == "done"


@pytest.mark.asyncio
async def test_api_get_completed_job_detail_has_honest_capabilities() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": "completed",
            "source_url": "https://example.com/a",
            "title": "A",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        },
    )

    response = await get_job("job-1", redis=redis)

    assert response.data.capabilities == {
        "retry": False,
        "cancel": False,
        "view_artifacts": False,
    }


@pytest.mark.asyncio
async def test_api_get_failed_job_detail_has_honest_capabilities() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": "failed",
            "source_url": "https://example.com/a",
            "title": "A",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        },
    )

    response = await get_job("job-1", redis=redis)

    assert response.data.capabilities == {
        "retry": True,
        "cancel": False,
        "view_artifacts": False,
    }


@pytest.mark.asyncio
async def test_api_cancel_job_updates_status() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": "running",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        },
    )

    response = await cancel_job("job-1", redis=redis)

    assert response.data["status"] == "cancelled"
    assert (await redis.hget(job_key("job-1"), "status")).decode() == "cancelled"


@pytest.mark.asyncio
async def test_api_cancel_job_preserves_terminal_status() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": "completed",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        },
    )

    response = await cancel_job("job-1", redis=redis)

    assert response.data["status"] == "completed"
    assert (await redis.hget(job_key("job-1"), "status")).decode() == "completed"


@pytest.mark.asyncio
async def test_api_retry_job_enqueues_payload() -> None:
    redis = _FakeRedis()

    response = await retry_job(
        "job-1",
        RetryRequest(stage="stt", item_id="job-1:chunk:0", chunk_index=0),
        redis=redis,
    )

    queued = [item.decode() for item in await redis.lrange(queue_key("stt"), 0, -1)]
    assert response.data["status"] == "queued"
    assert json.loads(queued[0]) == {"job_id": "job-1", "item_id": "job-1:chunk:0", "chunk_index": 0}
    assert await redis.llen(audit_key("job-1")) == 1


@pytest.mark.asyncio
async def test_api_job_audit_returns_records() -> None:
    redis = _FakeRedis()
    record = AuditTrailRecord(
        job_id="job-1",
        stage="metadata",
        attempt=1,
        decision="retry_same_stage",
        reason="test",
        actor="tester",
        ts="2026-01-01T00:00:00+00:00",
    )
    await redis.rpush(audit_key("job-1"), record.to_json())

    response = await get_job_audit("job-1", redis=redis)

    assert len(response.data) == 1
    assert response.data[0].stage == "metadata"


@pytest.mark.asyncio
async def test_api_workers_metrics_and_system_status() -> None:
    redis = _FakeRedis()
    await redis.hset("worker:stt-1", mapping={"name": "stt", "runtime_status": "running"})
    await redis.hset(metrics_key("stt"), mapping={"processed": "3"})
    await redis.rpush(queue_key("stt"), "a")

    workers = await list_workers(redis=redis)
    metrics = await get_metrics(redis=redis)
    system = await get_system_status(redis=redis)

    stt_worker = next(item for item in workers.data.items if item.name == "stt")
    assert stt_worker.actual_scale == 1
    stt_metrics = next(item for item in metrics.data.stages if item.stage == "stt")
    assert stt_metrics.queue_depth == 1
    assert system.data.api_version == "v2"
    assert system.data.capabilities["jobs"] is True
    assert system.data.capabilities["job_cancel"] is True
    assert system.data.capabilities["worker_scale"] is True
    assert system.data.capabilities["worker_runtime_reconcile"] is True


@pytest.mark.asyncio
async def test_api_split_metrics_and_capabilities_routes() -> None:
    redis = _FakeRedis()
    await redis.hset("worker:stt-1", mapping={"name": "stt", "runtime_status": "running"})
    await redis.hset(metrics_key("stt"), mapping={"processed": "5"})
    await redis.rpush(queue_key("stt"), "a", "b")

    queues = await get_queue_metrics(redis=redis)
    workers = await get_worker_metrics(redis=redis)
    capabilities = await get_system_capabilities()

    stt_queue = next(item for item in queues.data.stages if item.stage == "stt")
    assert stt_queue.queue_depth == 2
    assert workers.data.workers[0].worker_key == "worker:stt-1"
    assert capabilities.data["system_control"] is True


@pytest.mark.asyncio
async def test_api_system_capabilities_match_implemented_api_surfaces() -> None:
    capabilities = await get_system_capabilities()

    assert capabilities.data == {
        "jobs": True,
        "workers": True,
        "metrics": True,
        "settings": True,
        "profiles": True,
        "logs": True,
        "worker_scale": True,
        "worker_runtime_reconcile": True,
        "job_cancel": True,
        "job_retry": True,
        "system_control": True,
    }


@pytest.mark.asyncio
async def test_api_worker_unknown_name_returns_404() -> None:
    redis = _FakeRedis()

    with pytest.raises(HTTPException) as exc:
        await get_worker("missing-worker", redis=redis, runtime_manager=None)

    assert exc.value.status_code == 404
    assert exc.value.detail == "Worker 'missing-worker' not found"


@pytest.mark.asyncio
async def test_api_worker_scale_rejects_negative_scale() -> None:
    redis = _FakeRedis()

    with pytest.raises(HTTPException) as exc:
        await scale_worker("stt", WorkerScaleRequest(desired_scale=-1), redis=redis, runtime_manager=None)

    assert exc.value.status_code == 400
    assert exc.value.detail == "desired_scale must be >= 0"


@pytest.mark.asyncio
async def test_api_system_control_unknown_action_returns_404() -> None:
    redis = _FakeRedis()

    with pytest.raises(HTTPException) as exc:
        await control_system("bogus", redis=redis, runtime_manager=None)

    assert exc.value.status_code == 404
    assert exc.value.detail == "Unsupported system control action: bogus"


@pytest.mark.asyncio
async def test_api_system_control_reports_runtime_manager_unavailable() -> None:
    redis = _FakeRedis()

    response = await control_system("start", redis=redis, runtime_manager=None)

    assert response.data.action == "start"
    assert response.data.status == "accepted"
    assert response.data.message == "runtime manager unavailable"


@pytest.mark.asyncio
async def test_api_system_control_restart_uses_running_desired_state_helper() -> None:
    redis = _FakeRedis()
    runtime_manager = _FakeRuntimeManager()

    response = await control_system("restart", redis=redis, runtime_manager=runtime_manager)

    assert response.data.action == "restart"
    await _assert_worker_control_hash(
        redis,
        "stt",
        desired_state="running",
        desired_scale="1",
    )


@pytest.mark.asyncio
async def test_api_system_control_stop_updates_worker_desired_state() -> None:
    redis = _FakeRedis()
    runtime_manager = _FakeRuntimeManager()

    await scale_worker("stt", WorkerScaleRequest(desired_scale=2), redis=redis, runtime_manager=runtime_manager)
    response = await control_system("stop", redis=redis, runtime_manager=runtime_manager)
    worker = await get_worker("stt", redis=redis, runtime_manager=runtime_manager)

    assert response.data.action == "stop"
    assert worker.data.desired_state == "stopped"
    assert worker.data.desired_scale == 0


@pytest.mark.asyncio
async def test_api_worker_start_sets_desired_state() -> None:
    redis = _FakeRedis()
    runtime_manager = WorkerRuntimeManager(redis)

    response = await start_worker("stt", redis=redis, runtime_manager=runtime_manager)

    assert response.data.name == "stt"
    assert response.data.desired_state == "running"
    assert response.data.desired_scale == 1
    assert response.data.actual_scale == 1

    await runtime_manager.shutdown()


@pytest.mark.asyncio
async def test_api_worker_stop_sets_desired_state() -> None:
    redis = _FakeRedis()
    runtime_manager = WorkerRuntimeManager(redis)
    await start_worker("stt", redis=redis, runtime_manager=runtime_manager)

    response = await stop_worker("stt", redis=redis, runtime_manager=runtime_manager)

    assert response.data.desired_state == "stopped"
    assert response.data.desired_scale == 0

    await asyncio.sleep(0)
    assert response.data.actual_scale == 0

    await runtime_manager.shutdown()


@pytest.mark.asyncio
async def test_api_worker_scale_updates_desired_scale() -> None:
    redis = _FakeRedis()
    runtime_manager = _FakeRuntimeManager()

    response = await scale_worker(
        "translate",
        WorkerScaleRequest(desired_scale=3),
        redis=redis,
        runtime_manager=runtime_manager,
    )

    assert response.data.name == "translate"
    assert response.data.desired_state == "running"
    assert response.data.desired_scale == 3
    assert response.data.actual_scale == 3


@pytest.mark.asyncio
async def test_api_worker_detail_reflects_actual_and_desired_state() -> None:
    redis = _FakeRedis()
    runtime_manager = _FakeRuntimeManager()
    await scale_worker("stt", WorkerScaleRequest(desired_scale=2), redis=redis, runtime_manager=runtime_manager)

    response = await get_worker("stt", redis=redis, runtime_manager=runtime_manager)

    assert response.data.actual_scale == 2
    assert response.data.desired_scale == 2
    assert response.data.desired_state == "running"


@pytest.mark.asyncio
async def test_initialize_runtime_applies_startup_hygiene(monkeypatch) -> None:
    class _RuntimeRedis(_FakeRedis):
        async def aclose(self) -> None:
            return None

    fake_redis = _RuntimeRedis()
    await fake_redis.hset("worker:stt-1", mapping={"name": "stt"})
    await fake_redis.set("inflight:stt:job-1:chunk:0", "1")
    await fake_redis.hset(job_key("job-1"), mapping={"status": "running", "metadata_state": "running"})

    monkeypatch.setattr("sever.api.app.aioredis.from_url", lambda *args, **kwargs: fake_redis)

    redis, _blackboard, runtime_manager = await initialize_runtime(redis_url="redis://test")
    try:
        assert redis is fake_redis
        assert await fake_redis.exists("worker:stt-1") == 0
        assert await fake_redis.exists("inflight:stt:job-1:chunk:0") == 0
        queued = [item.decode() for item in await fake_redis.lrange(queue_key("metadata"), 0, -1)]
        assert [json.loads(item) for item in queued] == [{"job_id": "job-1", "item_id": "job-1"}]
        assert runtime_manager is not None
    finally:
        await shutdown_runtime()


@pytest.mark.asyncio
async def test_run_startup_steps_preserves_sanitize_then_resume_order(monkeypatch) -> None:
    redis = _FakeRedis()
    calls: list[str] = []

    async def _fake_sanitize(_redis):
        calls.append("sanitize")
        return {"removed": 1}

    async def _fake_resume(_redis, event_emitter=None):
        calls.append("resume")
        return {"requeued": 1}

    monkeypatch.setattr("sever.api.app.startup_sanitize", _fake_sanitize)
    monkeypatch.setattr("sever.api.app.startup_resume", _fake_resume)

    await _run_startup_steps(
        redis,
        startup_sanitize_enabled=True,
        startup_resume_enabled=True,
    )

    assert calls == ["sanitize", "resume"]


@pytest.mark.asyncio
async def test_initialize_runtime_allows_explicit_startup_flags(monkeypatch) -> None:
    class _RuntimeRedis(_FakeRedis):
        async def aclose(self) -> None:
            return None

    fake_redis = _RuntimeRedis()
    await fake_redis.hset("worker:stt-1", mapping={"name": "stt"})
    await fake_redis.set("inflight:stt:job-1:chunk:0", "1")
    await fake_redis.hset(job_key("job-1"), mapping={"status": "running", "metadata_state": "running"})

    monkeypatch.setattr("sever.api.app.aioredis.from_url", lambda *args, **kwargs: fake_redis)
    monkeypatch.setenv("SEVER_STARTUP_SANITIZE", "true")
    monkeypatch.setenv("SEVER_STARTUP_RESUME", "true")

    redis, _blackboard, runtime_manager = await initialize_runtime(
        redis_url="redis://test",
        startup_sanitize_enabled=False,
        startup_resume_enabled=False,
    )
    try:
        assert redis is fake_redis
        assert await fake_redis.exists("worker:stt-1") == 1
        assert await fake_redis.exists("inflight:stt:job-1:chunk:0") == 1
        assert await fake_redis.llen(queue_key("metadata")) == 0
        assert runtime_manager is not None
    finally:
        await shutdown_runtime()


@pytest.mark.asyncio
async def test_initialize_runtime_parses_bool_env_variants(monkeypatch) -> None:
    class _RuntimeRedis(_FakeRedis):
        async def aclose(self) -> None:
            return None

    fake_redis = _RuntimeRedis()
    await fake_redis.hset("worker:stt-1", mapping={"name": "stt"})
    await fake_redis.set("inflight:stt:job-1:chunk:0", "1")
    await fake_redis.hset(job_key("job-1"), mapping={"status": "running", "metadata_state": "running"})

    monkeypatch.setattr("sever.api.app.aioredis.from_url", lambda *args, **kwargs: fake_redis)
    monkeypatch.setenv("SEVER_STARTUP_SANITIZE", "off")
    monkeypatch.setenv("SEVER_STARTUP_RESUME", "0")

    redis, _blackboard, runtime_manager = await initialize_runtime(redis_url="redis://test")
    try:
        assert redis is fake_redis
        assert await fake_redis.exists("worker:stt-1") == 1
        assert await fake_redis.exists("inflight:stt:job-1:chunk:0") == 1
        assert await fake_redis.llen(queue_key("metadata")) == 0
        assert runtime_manager is not None
    finally:
        await shutdown_runtime()


@pytest.mark.asyncio
async def test_initialize_runtime_invalid_bool_env_fails_fast(monkeypatch) -> None:
    class _RuntimeRedis(_FakeRedis):
        async def aclose(self) -> None:
            return None

    fake_redis = _RuntimeRedis()

    monkeypatch.setattr("sever.api.app.aioredis.from_url", lambda *args, **kwargs: fake_redis)
    monkeypatch.setenv("SEVER_STARTUP_SANITIZE", "maybe")
    monkeypatch.setenv("SEVER_STARTUP_RESUME", "sometimes")

    with pytest.raises(ValueError, match="Invalid SEVER_STARTUP_SANITIZE"):
        await initialize_runtime(redis_url="redis://test")


@pytest.mark.asyncio
async def test_get_redis_reads_static_config_redis_authority_when_runtime_not_initialized(monkeypatch) -> None:
    class _RuntimeRedis(_FakeRedis):
        async def aclose(self) -> None:
            return None

    captured: dict[str, str] = {}

    def _fake_from_url(url: str, **kwargs):
        captured["url"] = url
        return _RuntimeRedis()

    monkeypatch.setattr("sever.api.app.aioredis.from_url", _fake_from_url)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("REDIS_HOST", "dynamic-host")
    monkeypatch.setenv("REDIS_PORT", "6385")
    monkeypatch.setattr("sever.api.app._redis_client", None)

    redis = await get_redis()

    assert captured["url"] == "redis://dynamic-host:6385"
    await redis.aclose()


@pytest.mark.asyncio
async def test_get_blackboard_uses_dynamic_redis_fallback(monkeypatch) -> None:
    class _RuntimeRedis(_FakeRedis):
        async def aclose(self) -> None:
            return None

    captured: dict[str, str] = {}

    def _fake_from_url(url: str, **kwargs):
        captured["url"] = url
        return _RuntimeRedis()

    monkeypatch.setattr("sever.api.app.aioredis.from_url", _fake_from_url)
    monkeypatch.setenv("REDIS_URL", "redis://dynamic-blackboard")
    monkeypatch.setattr("sever.api.app._redis_client", None)
    monkeypatch.setattr("sever.api.app._blackboard", None)

    blackboard = await get_blackboard()

    assert captured["url"] == "redis://dynamic-blackboard"
    await blackboard._redis.aclose()
