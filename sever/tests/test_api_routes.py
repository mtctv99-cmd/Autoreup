from __future__ import annotations

import json
import asyncio
import sqlite3
from pathlib import Path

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
    get_browser_profiles,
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
from sever.api.services.artifacts import ArtifactService
from sever.api.services.profiles import ProfileService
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


def test_artifact_path_rejects_sibling_prefix_traversal(tmp_path: Path) -> None:
    output_root = tmp_path / "output"
    sibling = tmp_path / "output-evil"
    output_root.mkdir()
    sibling.mkdir()

    service = ArtifactService(output_root=output_root)

    with pytest.raises(ValueError, match="Insecure artifact path"):
        service.get_artifact_path("../output-evil/leak.mp4")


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

    def count_alive(self, worker_name: str) -> int:
        return self._counts.get(worker_name, 0)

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


def test_build_create_job_fields_seeds_language_suffixed_states_for_non_vi_targets() -> None:
    fields = build_create_job_fields(
        source_url="https://example.com/a",
        title="A",
        now="2026-01-01T00:00:00+00:00",
        target_languages=["vi", "en"],
    )

    assert fields["translate_state"] == StageState.PENDING.value
    assert fields["translate_state:en"] == StageState.PENDING.value
    assert fields["final_concat_state:en"] == StageState.PENDING.value
    assert fields["publish_state:en"] == StageState.PENDING.value
    assert not [key for key in fields if key.endswith("_state:vi")]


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
        "publish": {"channels": {"youtube": {"enabled": True, "token": "raw"}}},
        "workers": {"stt": [{"engine": "base"}]},
    }

    payload = settings_payload_from_snapshot(snapshot, version={"version_id": "v1"})

    # Core structured settings must be present and secrets masked
    assert payload["settings"]["profiles"] == {"default": {"tts": {"voice_id": "v1", "api_key": "********", "secret_ref": "tts/main"}}}
    assert payload["settings"]["publish"] == {"channels": {"youtube": {"enabled": True, "token": "********"}}}
    assert payload["settings"]["workers"]["stt"] == [{"engine": "base"}]
    assert payload["version"] == {"version_id": "v1"}

    # SQLite-managed fields must also be present for frontend consumption
    assert "shared_tier_configs" in payload["settings"]
    assert "watcher_bilibili_profile" in payload["settings"]
    assert "metadata_bilibili_profile" in payload["settings"]
    assert "downloader_bilibili_profile" in payload["settings"]
    assert "keep_job_output_artifacts" in payload["settings"]
    assert validate_settings_payload(snapshot) == {"valid": True, "errors": []}
    assert build_settings_schema_payload()["sections"] == ["workers", "profiles", "render_profiles", "publish"]


def test_settings_validation_error_uses_api_http_contract() -> None:
    from sever.api.services.settings import build_validation_error, validate_settings_payload

    with pytest.raises(ValueError) as exc:
        validate_settings_payload({"workers": {"stt": "not_a_list"}})

    error = build_validation_error(exc.value)

    assert error.status_code == 400
    assert "workers.stt" in error.detail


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
        {"name": "local", "provider": "ollama", "model": "qwen2.5", "tier_key": "ollama:qwen2.5:0"}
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
        {"id": "rp1", "name": "Vertical", "config": {"output_scale": 480, "font_size": 72}}
    )
    listed = await crud.list_render_profiles()
    fetched = await crud.get_render_profile("rp1")
    runtime_profile = await get_runtime_render_profile("rp1")

    assert created["data"] == {"id": "rp1"}
    listed_rp1 = next(profile for profile in listed["data"]["render_profiles"] if profile["id"] == "rp1")
    assert listed_rp1 == {
        "id": "rp1",
        "name": "Vertical",
        "config": {"output_scale": 480, "font_size": 72},
        "enabled": True,
    }
    assert fetched["data"] == {
        "id": "rp1",
        "name": "Vertical",
        "config": {"output_scale": 480, "font_size": 72},
        "enabled": True,
    }
    assert runtime_profile["output_scale"] == 480
    assert runtime_profile["font_size"] == 72

    await crud.update_render_profile("rp1", {"settings": {"output_scale": 720, "font_size": 64}, "enabled": False})
    updated = await crud.get_render_profile("rp1")
    updated_runtime = await get_runtime_render_profile("rp1")

    assert updated["data"] == {
        "id": "rp1",
        "name": "Vertical",
        "config": {"output_scale": 720, "font_size": 64},
        "enabled": False,
    }
    assert updated_runtime["output_scale"] == 720
    assert updated_runtime["font_size"] == 64

    deleted = await crud.delete_render_profile("rp1")
    missing = await crud.get_render_profile("rp1")
    deleted_runtime = await get_runtime_render_profile("rp1")

    settings_after_render_changes = await get_settings()

    assert deleted["success"] is True
    assert missing["success"] is False
    assert deleted_runtime["output_scale"] == 480
    assert deleted_runtime["subtitle"]["font_size"] == 32
    # render_profiles no longer in settings payload — SQLite is source of truth
    assert "render_profiles" not in settings_after_render_changes.data.settings


@pytest.mark.asyncio
async def test_v2_browser_profile_route_returns_upload_profiles_alias() -> None:
    redis = _FakeRedis()
    service = ProfileService(redis)
    await service.save_browser_profile(
        {
            "id": "yt-main",
            "name": "YouTube Main",
            "platform": "youtube",
            "type": "upload",
            "config": {"profile_path": "/profiles/yt-main"},
        }
    )

    response = await get_browser_profiles(type="upload", redis=redis)

    assert response.data["upload_profiles"][0]["id"] == "yt-main"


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
    assert listed["data"]["system_profiles"] == []
    listed_yt_main = next(profile for profile in listed["data"]["upload_profiles"] if profile["id"] == "yt-main")
    listed_yt_default = next(profile for profile in listed["data"]["upload_profiles"] if profile["id"] == "yt-default")
    assert listed_yt_main["config"] == {
        "profile_path": "/profiles/yt-main",
        "schedule": {
            "start": "08:00",
            "end": "10:00",
            "mode": "weekly",
            "times": ["08:00"],
            "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
            "max_per_day": 1,
            "timezone": "Asia/Ho_Chi_Minh",
        },
        "upload_window": {
            "start": "08:00",
            "end": "10:00",
            "mode": "weekly",
            "times": ["08:00"],
            "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
            "max_per_day": 1,
            "timezone": "Asia/Ho_Chi_Minh",
        },
        "privacy": "private",
    }
    assert listed_yt_main["id"] == "yt-main"
    assert listed_yt_main["name"] == "YouTube Main"
    assert listed_yt_main["platform"] == "youtube"
    assert listed_yt_main["type"] == "upload"
    assert listed_yt_main["channel_name"] == "YouTube Main"
    assert listed_yt_main["profile_path"] == "/profiles/yt-main"
    assert listed_yt_main["path"] == "/profiles/yt-main"
    assert listed_yt_main["upload_window"] == listed_yt_main["config"]["upload_window"]
    assert listed_yt_main["schedule"] == listed_yt_main["upload_window"]
    assert listed_yt_main["privacy"] == "private"
    assert listed_yt_main["tiktok_mode"] == ""
    assert listed_yt_main["facebook_mode"] == "placeholder"
    assert listed_yt_main["page_target"] is None
    assert listed_yt_default["schedule"] == {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    assert listed_yt_default["upload_window"] == listed_yt_default["schedule"]

    await crud.update_browser_profile("yt-main", {"profile_path": "/profiles/yt-updated", "privacy": "public"})
    updated = await crud.list_browser_profiles()
    updated_yt_main = next(profile for profile in updated["data"]["upload_profiles"] if profile["id"] == "yt-main")
    settings_after_browser_changes = await get_settings()

    assert updated_yt_main["profile_path"] == "/profiles/yt-updated"
    assert updated_yt_main["privacy"] == "public"
    assert settings_after_browser_changes.data.settings["workers"]["SHARED_TIER_CONFIGS"] == [
        {"name": "web-tier", "provider": "custom", "model": "m1", "tier_key": "custom:m1:0"}
    ]
    assert await get_shared_translate_tiers() == [
        {"name": "web-tier", "provider": "custom", "model": "m1", "tier_key": "custom:m1:0"}
    ]

    queued_commands: list[dict] = []

    async def fake_enqueue(command: dict) -> None:
        queued_commands.append(command)

    monkeypatch.setattr(crud, "enqueue_browser_controller_command", fake_enqueue)
    opened = await crud.open_browser_profile("yt-default")

    assert opened["success"] is True
    assert opened["data"] == {
        "profile_id": "yt-default",
        "profile_path": "data/browser_profiles/yt-default",
        "tiktok_session_synced": False,
        "browser_controller_requested": True,
    }
    assert queued_commands[0]["action"] == "open"
    assert queued_commands[0]["profile_id"] == "yt-default"
    assert queued_commands[0]["open_url"] == "https://studio.youtube.com"
    assert crud.browser_profile_open_url({"platform": "tiktok"}) == "https://www.tiktok.com/upload"
    assert crud.browser_profile_open_url({"platform": "facebook"}) == "https://www.facebook.com"
    assert crud.browser_profile_open_url({"platform": "bilibili"}) == "https://member.bilibili.com/platform/upload/video/frame"
    assert crud.browser_profile_open_url({"platform": "unknown"}) == "about:blank"

    deleted = await crud.delete_browser_profile("yt-main")
    listed_after_delete = await crud.list_browser_profiles()

    assert deleted["success"] is True
    assert all(profile["id"] != "yt-main" for profile in listed_after_delete["data"]["upload_profiles"])


@pytest.mark.asyncio
async def test_facebook_profile_without_page_target_becomes_login_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))

    from sever.data.db import BrowserProfilesDB

    try:
        await crud.create_browser_profile(
            {
                "id": "e8216bf3",
                "name": "e8216bf3",
                "platform": "facebook",
                "type": "upload",
                "profile_path": "data/browser_profiles/e8216bf3",
            }
        )

        listed = await crud.list_browser_profiles()
        profile = next(item for item in listed["data"]["upload_profiles"] if item["id"] == "e8216bf3")

        assert profile["facebook_role"] == "login"
        assert profile["fanpage_ready"] is False
    finally:
        BrowserProfilesDB.delete("e8216bf3")


@pytest.mark.asyncio
async def test_facebook_login_readiness_does_not_require_page_target(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setattr(crud, "read_facebook_session_from_browser_profile", lambda *args, **kwargs: "c_user=1")

    from sever.data.db import BrowserProfilesDB

    try:
        await crud.create_browser_profile(
            {
                "id": "e8216bf3",
                "name": "e8216bf3",
                "platform": "facebook",
                "type": "upload",
                "facebook_role": "login",
                "profile_path": "data/browser_profiles/e8216bf3",
            }
        )

        response = await crud.check_facebook_readiness("e8216bf3")

        assert response["success"] is True
        assert response["data"]["status"] == "login_ready"
        assert response["data"]["logged_in"] is True
        assert response["data"]["page_ready"] is False
    finally:
        BrowserProfilesDB.delete("e8216bf3")


@pytest.mark.asyncio
async def test_facebook_page_target_created_from_scan_is_fanpage_ready(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))

    from sever.data.db import BrowserProfilesDB

    try:
        await crud.create_browser_profile(
            {
                "id": "mtc-page",
                "name": "MTC",
                "platform": "facebook",
                "type": "upload",
                "facebook_role": "page",
                "parent_profile_id": "e8216bf3",
                "page_id": "61565768766719",
                "page_name": "MTC",
                "page_url": "https://www.facebook.com/61565768766719",
                "page_target": "61565768766719",
            }
        )

        listed = await crud.list_browser_profiles()
        profile = next(item for item in listed["data"]["upload_profiles"] if item["id"] == "mtc-page")

        assert profile["fanpage_ready"] is True
    finally:
        BrowserProfilesDB.delete("mtc-page")


def test_normalize_facebook_page_candidates_rejects_facebook_system_routes() -> None:
    assert crud.normalize_facebook_page_candidates(
        [
            {"name": "Thước phim", "url": "https://www.facebook.com/reel/123"},
            {"name": "Video", "url": "https://www.facebook.com/watch/?v=123"},
            {"name": "Friends", "url": "https://www.facebook.com/friends"},
            {"name": "News Page", "url": "https://www.facebook.com/news.page"},
        ]
    ) == [
        {
            "page_id": "news.page",
            "page_name": "News Page",
            "page_url": "https://www.facebook.com/news.page",
            "page_target": "news.page",
        }
    ]


def test_facebook_browser_profile_open_url_prefers_page_target() -> None:
    assert crud.browser_profile_open_url(
        {
            "platform": "facebook",
            "page_target": "https://www.facebook.com/example.page",
        }
    ) == "https://www.facebook.com/example.page"


@pytest.mark.asyncio
async def test_open_facebook_page_target_reuses_login_browser_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))

    from sever.data.db import BrowserProfilesDB

    queued_commands: list[dict] = []

    async def fake_enqueue(command: dict) -> None:
        queued_commands.append(command)

    monkeypatch.setattr(crud, "enqueue_browser_controller_command", fake_enqueue)

    try:
        await crud.create_browser_profile(
            {
                "id": "fb-login",
                "name": "FB Login",
                "platform": "facebook",
                "type": "upload",
                "facebook_role": "login",
                "profile_path": "data/browser_profiles/fb-login",
            }
        )
        await crud.create_browser_profile(
            {
                "id": "fb-page-news",
                "name": "News Page",
                "platform": "facebook",
                "type": "upload",
                "facebook_role": "page",
                "parent_profile_id": "fb-login",
                "page_target": "news.page",
            }
        )

        opened = await crud.open_browser_profile("fb-page-news")

        assert opened["success"] is True
        assert opened["data"]["profile_path"] == "data/browser_profiles/fb-login"
        assert queued_commands[0]["profile_id"] == "fb-page-news"
        assert queued_commands[0]["profile_path"] == "data/browser_profiles/fb-login"
        assert queued_commands[0]["open_url"] == "https://www.facebook.com/news.page"
    finally:
        BrowserProfilesDB.delete("fb-page-news")
        BrowserProfilesDB.delete("fb-login")


def test_facebook_browser_profile_open_url_accepts_page_handle() -> None:
    assert crud.browser_profile_open_url(
        {
            "platform": "facebook",
            "page_target": "example.page",
        }
    ) == "https://www.facebook.com/example.page"


def test_facebook_browser_profile_open_url_accepts_page_handle_with_leading_slash() -> None:
    assert crud.browser_profile_open_url(
        {
            "platform": "facebook",
            "page_target": "/example.page",
        }
    ) == "https://www.facebook.com/example.page"


def test_facebook_browser_profile_open_url_falls_back_for_external_full_url() -> None:
    assert crud.browser_profile_open_url(
        {
            "platform": "facebook",
            "page_target": "https://example.com/some/page",
        }
    ) == "https://www.facebook.com"


def test_facebook_browser_profile_open_url_uses_facebook_home_without_page_target() -> None:
    assert crud.browser_profile_open_url({"platform": "facebook"}) == "https://www.facebook.com"


def test_facebook_readiness_requires_facebook_profile() -> None:
    result = crud.check_facebook_profile_readiness(
        {"id": "yt-main", "platform": "youtube", "profile_path": "data/browser_profiles/yt-main"}
    )
    assert result == {
        "profile_id": "yt-main",
        "platform": "youtube",
        "profile_path": "data/browser_profiles/yt-main",
        "devtools_port": crud.browser_profile_devtools_port("yt-main"),
        "page_target": None,
        "status": "unsupported_platform",
        "logged_in": False,
        "page_target_configured": False,
        "page_ready": False,
        "message": "Profile này không phải Facebook profile.",
    }


def test_facebook_readiness_requires_page_target() -> None:
    result = crud.check_facebook_profile_readiness(
        {"id": "fb-main", "platform": "facebook", "profile_path": "data/browser_profiles/fb-main"}
    )
    assert result["status"] == "page_target_missing"
    assert result["logged_in"] is False
    assert result["page_ready"] is False
    assert result["message"] == "Chưa cấu hình Page Target cho Facebook profile."


def _create_chrome_cookies_db(profile_path, cookies: list[tuple[str, str, bytes]]) -> None:
    cookies_dir = profile_path / "Default"
    cookies_dir.mkdir(parents=True, exist_ok=True)
    cookies_path = cookies_dir / "Cookies"
    connection = sqlite3.connect(cookies_path)
    try:
        connection.execute(
            "CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB)"
        )
        connection.executemany(
            "INSERT INTO cookies (host_key, name, value, encrypted_value) VALUES (?, ?, ?, ?)",
            [(".facebook.com", name, value, encrypted_value) for name, value, encrypted_value in cookies],
        )
        connection.commit()
    finally:
        connection.close()


def test_facebook_readiness_reader_returns_none_with_only_c_user(tmp_path) -> None:
    profile_path = tmp_path / "fb-main"
    _create_chrome_cookies_db(profile_path, [("c_user", "12345", b"")])

    assert crud.read_facebook_session_from_browser_profile(str(profile_path)) is None


def test_facebook_readiness_reader_prefers_devtools_when_available(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sever.services import browser_profile_sessions as bps

    profile_path = tmp_path / "fb-main"
    _create_chrome_cookies_db(profile_path, [("c_user", "sqlite-user", b"")])
    monkeypatch.setattr(bps, "_read_facebook_session_from_devtools", lambda port: "devtools-user")

    assert bps.read_facebook_session_from_browser_profile(str(profile_path), devtools_port=9333) == "devtools-user"


def test_facebook_readiness_reader_falls_back_to_sqlite_when_devtools_unavailable(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sever.services import browser_profile_sessions as bps

    profile_path = tmp_path / "fb-main"
    _create_chrome_cookies_db(
        profile_path,
        [("c_user", "12345", b""), ("xs", "session-xs", b"")],
    )
    monkeypatch.setattr(bps, "_read_facebook_session_from_devtools", lambda port: None)

    assert bps.read_facebook_session_from_browser_profile(str(profile_path), devtools_port=9333) == "12345"


def test_facebook_readiness_reader_returns_none_when_cookie_value_is_encrypted_only(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sever.services import browser_profile_sessions as bps

    profile_path = tmp_path / "fb-main"
    _create_chrome_cookies_db(
        profile_path,
        [("c_user", "12345", b""), ("xs", "", b"v10\x80\x81")],
    )
    monkeypatch.setattr(bps, "_read_facebook_session_from_devtools", lambda port: None)

    assert bps.read_facebook_session_from_browser_profile(str(profile_path), devtools_port=9333) is None


def test_facebook_readiness_reader_returns_none_without_both_required_sqlite_cookies(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sever.services import browser_profile_sessions as bps

    profile_path = tmp_path / "fb-main"
    _create_chrome_cookies_db(profile_path, [("xs", "session-xs", b"")])
    monkeypatch.setattr(bps, "_read_facebook_session_from_devtools", lambda port: None)

    assert bps.read_facebook_session_from_browser_profile(str(profile_path), devtools_port=9333) is None


def test_facebook_readiness_reader_returns_truthy_marker_with_c_user_and_xs(tmp_path) -> None:
    from sever.services import browser_profile_sessions as bps

    profile_path = tmp_path / "fb-main"
    _create_chrome_cookies_db(
        profile_path,
        [("c_user", "12345", b""), ("xs", "session-xs", b"")],
    )

    assert bps.read_facebook_session_from_browser_profile(str(profile_path)) == "12345"


def test_facebook_browser_profile_devtools_port_is_deterministic() -> None:
    assert crud.browser_profile_devtools_port("fb-main") == crud.browser_profile_devtools_port("fb-main")
    assert crud.browser_profile_devtools_port("fb-main") != crud.browser_profile_devtools_port("fb-other")


def test_browser_process_manager_includes_remote_debugging_port(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sever.browser_controller.worker import BrowserProfileProcessManager

    commands: list[list[str]] = []
    monkeypatch.setattr("sever.browser_controller.worker.shutil.which", lambda name: "/usr/bin/google-chrome" if name == "google-chrome" else None)
    monkeypatch.setattr("sever.browser_controller.worker.subprocess.Popen", lambda cmd, **kwargs: commands.append(cmd))

    profile_path = tmp_path / "fb-main"
    (profile_path / "Default").mkdir(parents=True)
    port = crud.browser_profile_devtools_port("fb-main")
    manager = BrowserProfileProcessManager()
    manager._browser_profiles_root = lambda: tmp_path.resolve()
    manager.open_profile("fb-main", str(profile_path), "https://www.facebook.com", port)

    assert any(arg.startswith("--remote-debugging-port=") for arg in commands[0])
    assert "--remote-allow-origins=*" in commands[0]
    assert "--password-store=basic" in commands[0]
    assert "--disable-features=LockProfileCookieDatabase" in commands[0]


def test_facebook_devtools_reader_returns_none_when_target_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.services import browser_profile_sessions as bps

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return None

        def read(self):
            return b"[]"

    class _FakeRequests:
        @staticmethod
        def get(url, timeout=1):
            return _Response()

    monkeypatch.setitem(__import__("sys").modules, "requests", _FakeRequests())

    assert bps._read_facebook_session_from_devtools(9333) is None


def test_facebook_devtools_reader_returns_c_user_when_both_cookies_present(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.services import browser_profile_sessions as bps
    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return None

        def read(self):
            return json.dumps([
                {"url": "https://www.facebook.com/", "webSocketDebuggerUrl": "ws://127.0.0.1/devtools/page/1"}
            ]).encode()

        def json(self):
            return json.loads(self.read())

    class _FakeSocket:
        def send(self, payload: str) -> None:
            message = json.loads(payload)
            assert message["method"] == "Network.getCookies"
            assert message["params"] == {"urls": ["https://www.facebook.com/"]}

        def recv(self) -> str:
            return json.dumps(
                {
                    "id": 1,
                    "result": {
                        "cookies": [
                            {"name": "c_user", "value": "12345"},
                            {"name": "xs", "value": "session-xs"},
                        ]
                    },
                }
            )

        def close(self) -> None:
            return None

    class _FakeWebSocketModule:
        @staticmethod
        def create_connection(url: str, timeout: int = 2):
            assert url == "ws://127.0.0.1/devtools/page/1"
            return _FakeSocket()

    class _FakeRequests:
        @staticmethod
        def get(url, timeout=1):
            return _Response()

    monkeypatch.setitem(__import__("sys").modules, "requests", _FakeRequests())
    monkeypatch.setitem(__import__("sys").modules, "websocket", _FakeWebSocketModule())

    assert bps._read_facebook_session_from_devtools(9333) == "12345"


def test_facebook_devtools_reader_returns_none_without_both_cookies(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.services import browser_profile_sessions as bps
    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return None

        def read(self):
            return json.dumps([
                {"url": "https://www.facebook.com/", "webSocketDebuggerUrl": "ws://127.0.0.1/devtools/page/1"}
            ]).encode()

        def json(self):
            return json.loads(self.read())

    class _FakeSocket:
        def send(self, payload: str) -> None:
            return None

        def recv(self) -> str:
            return json.dumps({"id": 1, "result": {"cookies": [{"name": "c_user", "value": "12345"}]}})

        def close(self) -> None:
            return None

    class _FakeWebSocketModule:
        @staticmethod
        def create_connection(url: str, timeout: int = 2):
            return _FakeSocket()

    class _FakeRequests:
        @staticmethod
        def get(url, timeout=1):
            return _Response()

    monkeypatch.setitem(__import__("sys").modules, "requests", _FakeRequests())
    monkeypatch.setitem(__import__("sys").modules, "websocket", _FakeWebSocketModule())

    assert bps._read_facebook_session_from_devtools(9333) is None


def test_facebook_readiness_detects_missing_session_cookie(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    profile_path = tmp_path / "fb-main"
    monkeypatch.setattr(crud, "read_facebook_session_from_browser_profile", lambda path, devtools_port=None: None)
    result = crud.check_facebook_profile_readiness(
        {"id": "fb-main", "platform": "facebook", "profile_path": str(profile_path), "page_target": "example.page"}
    )
    assert result["profile_path"] == str(profile_path)
    assert result["page_target"] == "example.page"
    assert result["status"] == "auth_required"
    assert result["logged_in"] is False
    assert result["page_ready"] is False
    assert result["message"] == "Cần mở profile và đăng nhập Facebook thủ công."


def test_facebook_readiness_keeps_page_profile_login_ready_until_page_permission_is_verified(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    profile_path = tmp_path / "fb-page"
    monkeypatch.setattr(crud, "read_facebook_session_from_browser_profile", lambda path, devtools_port=None: "cookie-value")
    result = crud.check_facebook_profile_readiness(
        {
            "id": "fb-page",
            "platform": "facebook",
            "profile_path": str(profile_path),
            "type": "upload",
            "facebook_role": "page",
            "parent_profile_id": "fb-login",
            "page_id": "123456",
            "page_target": "example.page",
        }
    )
    assert result["status"] == "login_ready"
    assert result["logged_in"] is True
    assert result["page_target_configured"] is True
    assert result["page_ready"] is True


def test_facebook_readiness_keeps_plain_upload_profile_login_ready_with_session_cookie(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    profile_path = tmp_path / "fb-main"
    monkeypatch.setattr(crud, "read_facebook_session_from_browser_profile", lambda path, devtools_port=None: "cookie-value")
    result = crud.check_facebook_profile_readiness(
        {
            "id": "fb-main",
            "platform": "facebook",
            "profile_path": str(profile_path),
            "type": "upload",
            "page_target": "example.page",
        }
    )
    assert result["status"] == "login_ready"
    assert result["logged_in"] is True
    assert result["page_target_configured"] is True
    assert result["page_ready"] is True


@pytest.mark.asyncio
async def test_facebook_readiness_endpoint_updates_profile_health(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    from sever.data.db import BrowserProfilesDB

    try:
        created = await crud.create_browser_profile(
            {
                "id": "fb-main",
                "name": "Facebook Page",
                "platform": "facebook",
                "type": "upload",
                "facebook_role": "page",
                "parent_profile_id": "fb-login",
                "page_id": "123456",
                "page_target": "example.page",
            }
        )
        assert created["success"] is True
        monkeypatch.setattr(crud, "read_facebook_session_from_browser_profile", lambda path, devtools_port=None: "cookie-value")
        response = await crud.check_facebook_readiness("fb-main")
        assert response["success"] is True
        assert response["data"]["status"] == "login_ready"
        assert response["data"]["logged_in"] is True
        assert response["data"]["page_target_configured"] is True
        assert response["data"]["page_ready"] is True
        listed = await crud.list_browser_profiles()
        profile = next(profile for profile in listed["data"]["upload_profiles"] if profile["id"] == "fb-main")
        assert profile["health"] == "healthy"
        assert profile["cookies_valid"] is True
        assert profile["fanpage_ready"] is True
    finally:
        BrowserProfilesDB.delete("fb-main")


@pytest.mark.asyncio
async def test_list_browser_profiles_preserves_persisted_facebook_fanpage_ready(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))

    from sever.data.db import BrowserProfilesDB

    try:
        created = await crud.create_browser_profile(
            {
                "id": "fb-preserve",
                "name": "Facebook Preserve",
                "platform": "facebook",
                "type": "upload",
                "page_target": "example.page",
                "fanpage_ready": False,
            }
        )

        assert created["success"] is True

        listed = await crud.list_browser_profiles()
        profile = next(profile for profile in listed["data"]["upload_profiles"] if profile["id"] == "fb-preserve")

        assert profile["page_target"] == "example.page"
        assert profile["fanpage_ready"] is False
    finally:
        BrowserProfilesDB.delete("fb-preserve")


def test_normalize_facebook_page_candidates_deduplicates_and_extracts_targets() -> None:
    candidates = crud.normalize_facebook_page_candidates(
        [
            {"name": "Example Page", "url": "https://www.facebook.com/example.page?ref=bookmarks"},
            {"name": "Example Page Duplicate", "url": "https://www.facebook.com/example.page/"},
            {"name": "Not Facebook", "url": "https://example.com/page"},
            {"name": "Profile Link", "url": "https://www.facebook.com/profile.php?id=123456"},
            {"name": "Blank", "url": ""},
        ]
    )

    assert candidates == [
        {
            "page_id": "example.page",
            "page_name": "Example Page",
            "page_url": "https://www.facebook.com/example.page",
            "page_target": "example.page",
        },
        {
            "page_id": "123456",
            "page_name": "Profile Link",
            "page_url": "https://www.facebook.com/profile.php?id=123456",
            "page_target": "123456",
        },
    ]


@pytest.mark.asyncio
async def test_scan_facebook_pages_rejects_non_facebook_profile(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sever.data.db import BrowserProfilesDB

    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))

    try:
        BrowserProfilesDB.upsert(
            "yt-main",
            "YouTube Main",
            platform="youtube",
            type="upload",
            config={},
        )

        response = await crud.scan_facebook_pages("yt-main")

        assert response["success"] is False
        assert response["data"]["status"] == "unsupported_platform"
        assert response["data"]["pages"] == []
    finally:
        BrowserProfilesDB.delete("yt-main")


@pytest.mark.asyncio
async def test_scan_facebook_pages_rejects_page_upload_profile(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sever.data.db import BrowserProfilesDB

    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))

    try:
        BrowserProfilesDB.upsert(
            "fb-page",
            "FB Page",
            platform="facebook",
            type="upload",
            config={"facebook_role": "page", "parent_profile_id": "fb-login", "page_target": "news.page"},
        )

        response = await crud.scan_facebook_pages("fb-page")

        assert response["success"] is False
        assert response["data"]["status"] == "login_identity_required"
        assert response["data"]["pages"] == []
    finally:
        BrowserProfilesDB.delete("fb-page")


@pytest.mark.asyncio
async def test_scan_facebook_pages_returns_normalized_candidates(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sever.data.db import BrowserProfilesDB

    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))

    try:
        BrowserProfilesDB.upsert(
            "fb-login",
            "FB Login",
            platform="facebook",
            type="upload",
            config={"facebook_role": "login", "profile_path": "data/browser_profiles/fb-login"},
        )

        def fake_scan(profile: dict) -> list[dict[str, str]]:
            assert profile["id"] == "fb-login"
            return [
                {"name": "News Page", "url": "https://www.facebook.com/news.page"},
                {"name": "Other Page", "url": "https://www.facebook.com/profile.php?id=98765"},
            ]

        monkeypatch.setattr(crud, "scan_facebook_pages_from_browser", fake_scan)

        response = await crud.scan_facebook_pages("fb-login")

        assert response["success"] is True
        assert response["data"]["status"] == "pages_found"
        assert response["data"]["pages"] == [
            {
                "page_id": "news.page",
                "page_name": "News Page",
                "page_url": "https://www.facebook.com/news.page",
                "page_target": "news.page",
            },
            {
                "page_id": "98765",
                "page_name": "Other Page",
                "page_url": "https://www.facebook.com/profile.php?id=98765",
                "page_target": "98765",
            },
        ]
    finally:
        BrowserProfilesDB.delete("fb-login")


@pytest.mark.asyncio
async def test_request_facebook_login_enqueues_open_command(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sever.data.db import BrowserProfilesDB

    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))

    sent: list[dict] = []

    async def fake_enqueue(command: dict) -> None:
        sent.append(command)

    monkeypatch.setattr(crud, "enqueue_browser_controller_command", fake_enqueue)

    try:
        BrowserProfilesDB.upsert(
            "fb-login",
            "FB Login",
            platform="facebook",
            type="upload",
            config={"facebook_role": "login", "profile_path": "data/browser_profiles/fb-login"},
        )

        response = await crud.request_facebook_login("fb-login")

        assert response["success"] is True
        assert len(sent) == 1
        command = sent[0]
        assert command["action"] == "open"
        assert command["profile_id"] == "fb-login"
        assert command["facebook_login_wait"] is True
        assert command["open_url"] == "https://www.facebook.com"
        assert command["platform"] == "facebook"
        assert response["data"]["wait_seconds"] == 180
    finally:
        BrowserProfilesDB.delete("fb-login")


@pytest.mark.asyncio
async def test_request_facebook_login_rejects_page_profile(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sever.data.db import BrowserProfilesDB

    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))

    try:
        BrowserProfilesDB.upsert(
            "fb-page",
            "FB Page",
            platform="facebook",
            type="upload",
            config={"facebook_role": "page", "parent_profile_id": "fb-login", "page_target": "news.page"},
        )

        response = await crud.request_facebook_login("fb-page")

        assert response["success"] is False
        assert "login" in response["message"].lower()
    finally:
        BrowserProfilesDB.delete("fb-page")


@pytest.mark.asyncio
async def test_save_facebook_pages_creates_page_profiles(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sever.data.db import BrowserProfilesDB

    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))

    try:
        BrowserProfilesDB.upsert(
            "fb-login",
            "FB Login",
            platform="facebook",
            type="upload",
            config={"facebook_role": "login", "profile_path": "data/browser_profiles/fb-login"},
        )

        response = await crud.save_facebook_pages(
            "fb-login",
            {
                "pages": [
                    {"name": "News Page", "url": "https://www.facebook.com/news.page"},
                    {"name": "Other Page", "url": "https://www.facebook.com/profile.php?id=98765"},
                    {"name": "Dup Page", "url": "https://www.facebook.com/news.page?ref=dup"},
                ]
            },
        )

        assert response["success"] is True
        assert response["data"]["saved"] == [
            {
                "id": "news.page",
                "page_id": "news.page",
                "page_name": "News Page",
                "page_url": "https://www.facebook.com/news.page",
                "page_target": "news.page",
            },
            {
                "id": "98765",
                "page_id": "98765",
                "page_name": "Other Page",
                "page_url": "https://www.facebook.com/profile.php?id=98765",
                "page_target": "98765",
            },
        ]

        page_profile = BrowserProfilesDB.get("news.page")
        assert page_profile is not None
        config = page_profile["config"]
        assert config["facebook_role"] == "page"
        assert config["parent_profile_id"] == "fb-login"
        assert config["page_target"] == "news.page"
        assert config["fanpage_ready"] is True

        # Re-save same pages → no duplicates
        response2 = await crud.save_facebook_pages(
            "fb-login",
            {"pages": [{"name": "News Page", "url": "https://www.facebook.com/news.page"}]},
        )
        assert response2["data"]["saved"] == []
    finally:
        BrowserProfilesDB.delete("fb-login")
        BrowserProfilesDB.delete("news.page")
        BrowserProfilesDB.delete("98765")


@pytest.mark.asyncio
async def test_browser_profile_create_update_list_preserves_facebook_page_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))

    from sever.data.db import BrowserProfilesDB

    try:
        created = await crud.create_browser_profile(
            {
                "id": "fb-page",
                "name": "Facebook Page",
                "platform": "facebook",
                "type": "upload",
                "facebook_role": "page",
                "parent_profile_id": "fb-login",
                "page_id": "123456",
                "page_name": "Example Page",
                "page_url": "https://www.facebook.com/example.page",
                "page_target": "example.page",
            }
        )

        assert created["success"] is True

        listed = await crud.list_browser_profiles()
        profile = next(profile for profile in listed["data"]["upload_profiles"] if profile["id"] == "fb-page")

        assert profile["facebook_role"] == "page"
        assert profile["parent_profile_id"] == "fb-login"
        assert profile["page_id"] == "123456"
        assert profile["page_name"] == "Example Page"
        assert profile["page_url"] == "https://www.facebook.com/example.page"
        assert profile["page_target"] == "example.page"
        assert profile["config"]["facebook_role"] == "page"
        assert profile["config"]["parent_profile_id"] == "fb-login"
        assert profile["config"]["page_id"] == "123456"
        assert profile["config"]["page_name"] == "Example Page"
        assert profile["config"]["page_url"] == "https://www.facebook.com/example.page"
        assert profile["config"]["page_target"] == "example.page"
    finally:
        BrowserProfilesDB.delete("fb-page")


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

    from sever.data.db import BrowserProfilesDB

    try:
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
        # sessionid từ API body bị bỏ (planting vector) — chỉ browser sync mới ghi sessionid
        assert created_tts_accounts == [
            {
                "name": "TikTok Main",
                "data": {"browser_profile_id": "tt-main"},
                "group_name": "tts_pool",
            }
        ]
        assert listed_profile["config"]["tts_profile_id"] == 42
        assert listed_profile["tts_profile_id"] == 42
        assert listed_profile["profile_path"] == "/profiles/tt-main"
    finally:
        BrowserProfilesDB.delete("tt-main")


@pytest.mark.asyncio
async def test_tiktok_upload_profile_create_syncs_session_from_browser_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)

    created_accounts: dict[int, dict] = {}
    updated_accounts: list[tuple[int, dict]] = []

    def fake_add(name: str, data: dict, group_name: str = "tts_pool") -> int:
        created_accounts[42] = {"id": 42, "name": name, "data": data, "group_name": group_name, "status": "alive"}
        return 42

    monkeypatch.setattr(crud.TikTokAccountDB, "add", fake_add)
    monkeypatch.setattr(crud.TikTokAccountDB, "get", lambda account_id: created_accounts.get(account_id))
    monkeypatch.setattr(
        crud.TikTokAccountDB,
        "update_data",
        lambda account_id, data: updated_accounts.append((account_id, data)),
        raising=False,
    )
    monkeypatch.setattr(crud, "read_tiktok_session_from_browser_profile", lambda profile_path, **kwargs: "sid-from-profile")

    from sever.data.db import BrowserProfilesDB

    try:
        await crud.create_browser_profile(
            {
                "id": "tt-main",
                "name": "TikTok Main",
                "platform": "tiktok",
                "type": "upload",
                "profile_path": str(tmp_path / "tt-main"),
            }
        )

        assert created_accounts[42]["data"] == {"browser_profile_id": "tt-main"}
        assert updated_accounts == [(42, {"browser_profile_id": "tt-main", "sessionid": "sid-from-profile"})]
    finally:
        BrowserProfilesDB.delete("tt-main")


@pytest.mark.asyncio
async def test_tiktok_browser_open_syncs_session_to_linked_tts_account(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)

    from sever.data.db import BrowserProfilesDB

    queued_commands: list[dict] = []

    async def fake_enqueue(command: dict) -> None:
        queued_commands.append(command)

    updated_accounts: list[tuple[int, dict]] = []
    monkeypatch.setattr(crud, "enqueue_browser_controller_command", fake_enqueue)
    monkeypatch.setattr(crud, "read_tiktok_session_from_browser_profile", lambda profile_path, **kwargs: "sid-from-browser")
    monkeypatch.setattr(crud.TikTokAccountDB, "add", lambda *args, **kwargs: 42)
    monkeypatch.setattr(
        crud.TikTokAccountDB,
        "get",
        lambda account_id: {
            "id": account_id,
            "name": "TikTok Main",
            "data": {"browser_profile_id": "tt-main"},
            "status": "alive",
            "group_name": "tts_pool",
        },
    )
    monkeypatch.setattr(
        crud.TikTokAccountDB,
        "update_data",
        lambda account_id, data: updated_accounts.append((account_id, data)),
        raising=False,
    )

    await crud.create_browser_profile(
        {
            "id": "tt-main",
            "name": "TikTok Main",
            "platform": "tiktok",
            "type": "upload",
            "profile_path": str(tmp_path / "tt-main"),
        }
    )
    updated_accounts.clear()
    opened = await crud.open_browser_profile("tt-main")

    assert opened["success"] is True
    assert opened["data"]["tiktok_session_synced"] is True
    assert queued_commands[0]["action"] == "open"
    assert queued_commands[0]["profile_id"] == "tt-main"
    assert updated_accounts == [
        (42, {"browser_profile_id": "tt-main", "sessionid": "sid-from-browser"})
    ]

    BrowserProfilesDB.delete("tt-main")


def test_browser_profile_devtools_port_is_stable_per_profile() -> None:
    assert crud.browser_profile_devtools_port("tt-main") == crud.browser_profile_devtools_port("tt-main")
    assert 40000 <= crud.browser_profile_devtools_port("tt-main") <= 49999


def test_browser_process_manager_allows_devtools_origin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from sever.browser_controller.worker import BrowserProfileProcessManager

    launches: list[list[str]] = []
    monkeypatch.setattr("sever.browser_controller.worker.shutil.which", lambda name: "/usr/bin/chromium" if name == "chromium" else None)
    monkeypatch.setattr("sever.browser_controller.worker.subprocess.Popen", lambda args, **kwargs: launches.append(args))

    profile_path = tmp_path / "tt-main"
    (profile_path / "Default").mkdir(parents=True)
    port = crud.browser_profile_devtools_port("tt-main")
    manager = BrowserProfileProcessManager()
    manager._browser_profiles_root = lambda: tmp_path.resolve()
    manager.open_profile(
        "tt-main",
        str(profile_path),
        "https://www.tiktok.com/upload",
        port,
    )

    assert launches == [
        [
            "/usr/bin/chromium",
            f"--user-data-dir={profile_path}",
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            "--disable-features=LockProfileCookieDatabase",
            "--password-store=basic",
            "--no-first-run",
            "--new-window",
            "https://www.tiktok.com/upload",
        ]
    ]


@pytest.mark.asyncio
async def test_tiktok_upload_profile_update_syncs_session_to_linked_tts_account(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)

    updated_accounts: list[tuple[int, dict]] = []
    monkeypatch.setattr(crud.TikTokAccountDB, "add", lambda *args, **kwargs: 42)
    monkeypatch.setattr(
        crud.TikTokAccountDB,
        "get",
        lambda account_id: {
            "id": account_id,
            "name": "TikTok Main",
            "data": {"browser_profile_id": "tt-main"},
            "status": "alive",
            "group_name": "tts_pool",
        },
    )
    monkeypatch.setattr(
        crud.TikTokAccountDB,
        "update_data",
        lambda account_id, data: updated_accounts.append((account_id, data)),
        raising=False,
    )
    monkeypatch.setattr(crud, "read_tiktok_session_from_browser_profile", lambda profile_path, **kwargs: "sid-after-update")

    await crud.create_browser_profile(
        {
            "id": "tt-main",
            "name": "TikTok Main",
            "platform": "tiktok",
            "type": "upload",
            "profile_path": str(tmp_path / "tt-main"),
        }
    )
    updated_accounts.clear()

    await crud.update_browser_profile("tt-main", {"name": "TikTok Updated", "profile_path": str(tmp_path / "tt-main")})

    assert updated_accounts == [(42, {"browser_profile_id": "tt-main", "sessionid": "sid-after-update"})]


@pytest.mark.asyncio
async def test_tiktok_browser_open_reports_missing_session_without_overwriting_account(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)

    queued_commands: list[dict] = []

    async def fake_enqueue(command: dict) -> None:
        queued_commands.append(command)

    updated_accounts: list[tuple[int, dict]] = []
    monkeypatch.setattr(crud, "enqueue_browser_controller_command", fake_enqueue)
    monkeypatch.setattr(crud, "read_tiktok_session_from_browser_profile", lambda profile_path, **kwargs: None)
    monkeypatch.setattr(crud.TikTokAccountDB, "add", lambda *args, **kwargs: 42)
    monkeypatch.setattr(
        crud.TikTokAccountDB,
        "get",
        lambda account_id: {
            "id": account_id,
            "name": "TikTok Main",
            "data": {"browser_profile_id": "tt-main", "sessionid": "old-sid"},
            "status": "alive",
            "group_name": "tts_pool",
        },
    )
    monkeypatch.setattr(
        crud.TikTokAccountDB,
        "update_data",
        lambda account_id, data: updated_accounts.append((account_id, data)),
        raising=False,
    )

    await crud.create_browser_profile(
        {
            "id": "tt-main",
            "name": "TikTok Main",
            "platform": "tiktok",
            "type": "upload",
            "profile_path": str(tmp_path / "tt-main"),
        }
    )
    opened = await crud.open_browser_profile("tt-main")

    assert opened["success"] is True
    assert opened["data"]["tiktok_session_synced"] is False
    assert queued_commands[0]["action"] == "open"
    assert queued_commands[0]["profile_id"] == "tt-main"
    assert updated_accounts == []


@pytest.mark.asyncio
async def test_tiktok_upload_profile_delete_removes_linked_tts_account(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)

    deleted_tts_accounts: list[int] = []
    monkeypatch.setattr(crud.TikTokAccountDB, "add", lambda *args, **kwargs: 42)
    monkeypatch.setattr(crud.TikTokAccountDB, "delete", lambda account_id: deleted_tts_accounts.append(account_id))

    await crud.create_browser_profile(
        {
            "id": "tt-main",
            "name": "TikTok Main",
            "platform": "tiktok",
            "type": "upload",
            "sessionid": "sid-123",
        }
    )

    deleted = await crud.delete_browser_profile("tt-main")

    assert deleted["success"] is True
    assert deleted_tts_accounts == [42]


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
        RetryRequest(stage="download", item_id="job-1"),
        redis=redis,
    )

    queued = [item.decode() for item in await redis.lrange(queue_key("download"), 0, -1)]
    assert response.data["status"] == "queued"
    assert json.loads(queued[0]) == {"job_id": "job-1", "item_id": "job-1"}
    assert await redis.llen(audit_key("job-1")) == 1


@pytest.mark.asyncio
async def test_api_retry_download_with_existing_video_queues_watermark(tmp_path) -> None:
    """When download has already produced a video, retry should resume at watermark.

    The pipeline order is download → watermark → audio_chunk; the watermark stage
    sits between download and audio_chunk, so a retry that bypasses download
    should land on watermark, not skip ahead to audio_chunk.
    """
    redis = _FakeRedis()
    video_path = tmp_path / "source.mp4"
    video_path.write_bytes(b"video")
    await redis.hset(
        job_key("job-1"),
        mapping={
            "download_state": StageState.FAILED.value,
            "watermark_state": StageState.FAILED.value,
            "audio_chunk_state": StageState.FAILED.value,
            "video_path": str(video_path),
            "recovery_terminal": "true",
            "recovery_terminal_stage": "download",
            "recovery_terminal_reason": "old failure",
        },
    )

    response = await retry_job(
        "job-1",
        RetryRequest(stage="download", item_id="job-1"),
        redis=redis,
    )

    assert response.data["stage"] == "watermark"
    assert await redis.llen(queue_key("download")) == 0
    queued = [json.loads(item.decode()) for item in await redis.lrange(queue_key("watermark"), 0, -1)]
    assert queued == [{"job_id": "job-1", "item_id": "job-1"}]
    assert await redis.hget(job_key("job-1"), "recovery_terminal") is None


@pytest.mark.asyncio
async def test_api_retry_download_missing_video_queues_download(tmp_path) -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={"download_state": StageState.FAILED.value, "video_path": str(tmp_path / "missing.mp4")},
    )

    response = await retry_job(
        "job-1",
        RetryRequest(stage="download", item_id="job-1"),
        redis=redis,
    )

    assert response.data["stage"] == "download"
    queued = [json.loads(item.decode()) for item in await redis.lrange(queue_key("download"), 0, -1)]
    assert queued == [{"job_id": "job-1", "item_id": "job-1"}]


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
    runtime_manager = _FakeRuntimeManager()

    response = await start_worker("stt", redis=redis, runtime_manager=runtime_manager)

    assert response.data.name == "stt"
    assert response.data.desired_state == "running"
    assert response.data.desired_scale == 1
    assert response.data.actual_scale == 1


@pytest.mark.asyncio
async def test_api_worker_stop_sets_desired_state() -> None:
    redis = _FakeRedis()
    runtime_manager = _FakeRuntimeManager()
    await start_worker("stt", redis=redis, runtime_manager=runtime_manager)

    response = await stop_worker("stt", redis=redis, runtime_manager=runtime_manager)

    assert response.data.desired_state == "stopped"
    assert response.data.desired_scale == 0
    assert response.data.actual_scale == 0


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
    await fake_redis.sadd("jobs:all", "job-1")
    await fake_redis.sadd("jobs:active", "job-1")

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

    # startup_resume is run as a background task, await pending tasks to record order
    await asyncio.sleep(0)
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

    assert captured["url"] == "redis://dynamic-host:6385/0"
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
