from __future__ import annotations

import json
import logging

from fastapi import HTTPException

from sever.config.activation import (
    ConfigActivationRecord,
    activate_config,
    get_active_config,
    get_config_history,
    rollback_config,
)

logger = logging.getLogger(__name__)
from sever.config.runtime_settings import ConfigClass, get_runtime_settings
from sever.config.schemas import _mask_secret_values, frontend_editable_settings, validate_business_settings
from sever.data.db import ProvidersDB, SettingsDB


def _record_payload(record: ConfigActivationRecord) -> dict[str, object]:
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


def settings_payload_from_snapshot(snapshot: dict[str, object], *, version: dict[str, object] | None = None) -> dict[str, object]:
    payload = frontend_editable_settings(snapshot).to_dict()

    # Include SQLite-managed fields that the frontend needs for display
    sqlite_overlay = _sqlite_settings_overlay()
    payload["shared_tier_configs"] = _mask_secret_values(sqlite_overlay.get("shared_tier_configs", []))
    payload["metadata_tier_configs"] = _mask_secret_values(sqlite_overlay.get("metadata_tier_configs", []))
    payload["translate_tier_configs"] = _mask_secret_values(sqlite_overlay.get("translate_tier_configs", []))
    payload["ai_providers"] = _mask_secret_values(sqlite_overlay.get("ai_providers", []))
    payload["watcher_bilibili_profile"] = sqlite_overlay.get("watcher_bilibili_profile", "")
    payload["metadata_bilibili_profile"] = sqlite_overlay.get("metadata_bilibili_profile", "")
    payload["downloader_bilibili_profile"] = sqlite_overlay.get("downloader_bilibili_profile", "")
    payload["keep_job_output_artifacts"] = sqlite_overlay.get("keep_job_output_artifacts", False)

    return {
        "settings": payload,
        "version": version,
    }


def hydrated_shared_tier_configs() -> list[dict[str, object]]:
    return SettingsDB.hydrated_shared_tier_configs()


def _sqlite_settings_overlay() -> dict[str, object]:
    shared_tier_configs = SettingsDB.hydrated_shared_tier_configs()
    worker_overrides = SettingsDB.get("worker_profile_overrides") or {}
    pipeline_output = SettingsDB.get("pipeline_output") or {}
    publish_channels = SettingsDB.get("publish_channels") or {}
    # Fetch actual AI providers from SQLite database
    ai_providers = ProvidersDB.list()
    return {
        "workers": {
            "SHARED_TIER_CONFIGS": shared_tier_configs,
            "METADATA_TIER_CONFIGS": shared_tier_configs,
            "TRANSLATE_TIER_CONFIGS": shared_tier_configs,
        },
        "shared_tier_configs": shared_tier_configs,
        "metadata_tier_configs": shared_tier_configs,
        "translate_tier_configs": shared_tier_configs,
        "ai_providers": ai_providers,
        "watcher_bilibili_profile": worker_overrides.get("watcher_bilibili_profile", ""),
        "metadata_bilibili_profile": worker_overrides.get("metadata_bilibili_profile", ""),
        "downloader_bilibili_profile": worker_overrides.get("downloader_bilibili_profile", ""),
        "keep_job_output_artifacts": bool(pipeline_output.get("keep_job_output_artifacts", False)),
        "publish": {"channels": publish_channels},
    }


def _compose_settings_snapshot(base: dict[str, object]) -> dict[str, object]:
    composed = dict(base)
    overlay = _sqlite_settings_overlay()
    # Deep-merge workers sub-dict instead of shallow replace, so existing
    # worker settings (BILIBILI_TIER_CONFIG, etc.) survive the overlay.
    if isinstance(overlay.get("workers"), dict) and isinstance(composed.get("workers"), dict):
        merged_workers = dict(composed["workers"])
        merged_workers.update(overlay["workers"])
        composed["workers"] = merged_workers
    else:
        composed.update(overlay)
    # For non-worker top-level keys, shallow update is safe (overlay wins).
    for k, v in overlay.items():
        if k != "workers":
            composed[k] = v
    return composed


def _redact_secrets(snapshot: dict[str, object]) -> dict[str, object]:
    """Strip secret fields before a snapshot is written to config history.

    Secrets live authoritatively in SQLite (providers / hydrated tiers) and
    are re-injected at read time by SettingsDB.hydrated_shared_tier_configs(),
    so persisting them here only creates a plaintext copy on disk. Masked
    values are never read back as credentials because hydration always
    overwrites api_key from the provider row.
    """
    redacted = json.loads(json.dumps(snapshot))  # deep copy

    def _scrub(node: object) -> None:
        if isinstance(node, dict):
            for key in list(node.keys()):
                if key in ("api_key", "apiKey", "password", "secret", "token", "access_token", "refresh_token"):
                    node[key] = ""
                else:
                    _scrub(node[key])
        elif isinstance(node, list):
            for item in node:
                _scrub(item)

    _scrub(redacted)
    return redacted


async def build_current_settings_payload() -> dict[str, object]:
    settings = _compose_settings_snapshot(await get_runtime_settings())
    history = get_config_history(ConfigClass.BUSINESS_PROFILE, limit=1)
    version = _record_payload(history[0]) if history else None

    # Start with the structured editable settings (workers, profiles, publish)
    payload = frontend_editable_settings(settings).to_dict()

    # Overlay SQLite-managed fields that the frontend needs but aren't part of
    # the BusinessSettings schema (worker profile overrides, pipeline settings, tier configs).
    sqlite_overlay = _sqlite_settings_overlay()
    payload["shared_tier_configs"] = _mask_secret_values(sqlite_overlay.get("shared_tier_configs", []))
    payload["metadata_tier_configs"] = _mask_secret_values(sqlite_overlay.get("metadata_tier_configs", []))
    payload["translate_tier_configs"] = _mask_secret_values(sqlite_overlay.get("translate_tier_configs", []))
    payload["ai_providers"] = _mask_secret_values(sqlite_overlay.get("ai_providers", []))
    payload["watcher_bilibili_profile"] = sqlite_overlay.get("watcher_bilibili_profile", "")
    payload["metadata_bilibili_profile"] = sqlite_overlay.get("metadata_bilibili_profile", "")
    payload["downloader_bilibili_profile"] = sqlite_overlay.get("downloader_bilibili_profile", "")
    payload["keep_job_output_artifacts"] = sqlite_overlay.get("keep_job_output_artifacts", False)

    return {
        "settings": payload,
        "version": version,
    }


def build_settings_schema_payload() -> dict[str, object]:
    return {
        "schema_version": 1,
        "sections": ["workers", "profiles", "publish"],
        "editable_sections": ["workers", "profiles", "publish"],
        "secret_mask": "********",
    }


def validate_settings_payload(snapshot: dict[str, object]) -> dict[str, object]:
    validate_business_settings(snapshot, source="api")
    return {"valid": True, "errors": []}


def build_validation_error(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


def activate_settings_payload(snapshot: dict[str, object], *, actor: str, reason: str) -> dict[str, object]:
    # 0. Validate BEFORE persisting anything — a malformed write here would
    #    become the active config and _validate_settings_shape() would then
    #    reject it on every worker's get_runtime_settings() call, bricking
    #    the whole fleet until manual repair.
    validate_business_settings(snapshot, source="api:activate")

    # 1. Merge incoming delta with active config so partial saves don't drop
    #    fields absent from both the delta and SQLite overlay (e.g. defaults).
    #    Keep original_delta for SQLite persistence decisions below — only the
    #    *hydrated* snapshot goes to the config file.
    previous = get_active_config(ConfigClass.BUSINESS_PROFILE)
    original_delta = snapshot
    active = previous
    if active:
        snapshot = {**active, **snapshot}
    else:
        snapshot = dict(snapshot)

    # 2. Synchronize to Global Config Authority (Redis/File) first
    hydrated_snapshot = _compose_settings_snapshot(snapshot)

    record = activate_config(
        ConfigClass.BUSINESS_PROFILE,
        _redact_secrets(hydrated_snapshot),
        source="api:settings",
        actor=actor,
        reason=reason,
    )

    # 3. Update SQLite for persistent relational data.
    #    NOTE: SHARED_TIER_CONFIGS, METADATA_TIER_CONFIGS, TRANSLATE_TIER_CONFIGS
    #    all read from the same source — they are identical keys returning same data.
    try:
        workers = original_delta.get("workers") if isinstance(original_delta.get("workers"), dict) else {}
        if "shared_tier_configs" in original_delta:
            SettingsDB.set("shared_tier_configs", original_delta["shared_tier_configs"] or [])
        elif "translation_tiers" in original_delta:
            SettingsDB.set("shared_tier_configs", original_delta["translation_tiers"] or [])
        elif "SHARED_TIER_CONFIGS" in workers:
            SettingsDB.set("shared_tier_configs", workers["SHARED_TIER_CONFIGS"] or [])

        if any(
            key in original_delta
            for key in (
                "watcher_bilibili_profile",
                "metadata_bilibili_profile",
                "downloader_bilibili_profile",
            )
        ):
            SettingsDB.set(
                "worker_profile_overrides",
                {
                    "watcher_bilibili_profile": str(original_delta.get("watcher_bilibili_profile") or ""),
                    "metadata_bilibili_profile": str(original_delta.get("metadata_bilibili_profile") or ""),
                    "downloader_bilibili_profile": str(original_delta.get("downloader_bilibili_profile") or ""),
                },
            )

        if "keep_job_output_artifacts" in original_delta:
            SettingsDB.set(
                "pipeline_output",
                {"keep_job_output_artifacts": bool(original_delta.get("keep_job_output_artifacts"))},
            )

        # Clear translation tier cooldowns in Redis so new/updated tiers apply immediately
        try:
            import redis
            from sever.config.static import get_redis_url
            sync_r = redis.Redis.from_url(get_redis_url())
            for ck in sync_r.scan_iter("translation:tier:*:cooldown"):
                sync_r.delete(ck)
            sync_r.close()
        except Exception:
            pass

    except Exception:
        # SQLite write failed — restore the PREVIOUS config version so state
        # stays consistent. activate_config always appends a new history entry
        # on top, so plain rollback_config(record.version_id) would re-activate
        # this same broken snapshot; re-activating `previous` is the real undo.
        try:
            if previous is not None:
                activate_config(
                    ConfigClass.BUSINESS_PROFILE,
                    previous,
                    source="api:settings-rollback",
                    actor=actor,
                    reason=f"undo failed save {record.version_id}",
                )
            logger.exception("settings activation SQLite sync failed — restored previous config")
        except Exception:
            logger.exception("settings activation rollback also failed — manual repair required")
        raise

    return settings_payload_from_snapshot(
        _compose_settings_snapshot(record.snapshot),
        version=_record_payload(record),
    )


def build_settings_history_payload(limit: int = 10) -> dict[str, object]:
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


def rollback_settings_payload(target_version_id: str | None = None) -> dict[str, object]:
    target = rollback_config(ConfigClass.BUSINESS_PROFILE, target_version_id)
    if target is None:
        raise HTTPException(status_code=404, detail="No settings version available for rollback")
    latest = get_config_history(ConfigClass.BUSINESS_PROFILE, limit=1)
    latest_record = latest[0] if latest else target
    active = get_active_config(ConfigClass.BUSINESS_PROFILE) or latest_record.snapshot or target.snapshot

    # Sync SQLite tables from the rolled-back snapshot so relational state matches
    if "shared_tier_configs" in active:
        SettingsDB.set("shared_tier_configs", active.get("shared_tier_configs") or [])
    if any(k in active for k in ("watcher_bilibili_profile", "metadata_bilibili_profile", "downloader_bilibili_profile")):
        SettingsDB.set(
            "worker_profile_overrides",
            {
                "watcher_bilibili_profile": str(active.get("watcher_bilibili_profile") or ""),
                "metadata_bilibili_profile": str(active.get("metadata_bilibili_profile") or ""),
                "downloader_bilibili_profile": str(active.get("downloader_bilibili_profile") or ""),
            },
        )
    if "keep_job_output_artifacts" in active:
        SettingsDB.set("pipeline_output", {"keep_job_output_artifacts": bool(active.get("keep_job_output_artifacts"))})

    return settings_payload_from_snapshot(active, version=_record_payload(latest_record))


def settings_payload_response_from_payload(model: type[object], payload: dict[str, object]) -> object:
    return model(**payload)


__all__ = [
    "activate_settings_payload",
    "build_current_settings_payload",
    "build_settings_history_payload",
    "build_settings_schema_payload",
    "build_validation_error",
    "rollback_settings_payload",
    "settings_payload_from_snapshot",
    "settings_payload_response_from_payload",
    "validate_settings_payload",
]
