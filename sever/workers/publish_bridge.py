from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

from sever.config.runtime_settings import get_runtime_settings

logger = logging.getLogger(__name__)

TEMPORARY_COMPATIBILITY_EXCEPTIONS: dict[str, dict[str, str]] = {
    "PublishBridgeAdapter": {
        "scope": "legacy/external publish infrastructure",
        "why": "Preserves current manifest + upload-target integration during migration.",
        "limit": "Boundary translation only; no publish policy or config authority.",
    },
}


class PublishBridgeAdapter:
    """Temporary compatibility bridge for legacy/external publish infrastructure.

    This is not the target architecture. Keep it as a narrow translation layer
    only; do not let publish policy or config authority accumulate here.
    """

    def get_upload_target(self, channel_id: str) -> dict[str, Any] | None:
        try:
            from app.services.account_service import account_service  # type: ignore
        except ImportError:
            account_service = None

        if account_service is not None:
            try:
                target = account_service.resolve_upload_target(channel_id)
                if target:
                    return target
            except Exception as exc:
                logger.warning("sever upload target adapter failed for %s: %s", channel_id, exc)

        target = _runtime_upload_target(channel_id)
        if target:
            return target
        return None

    def write_publish_manifest(self, *, manifest: dict[str, Any], channel_id: str) -> bool:
        try:
            from workers.publisher.drop_folder import write_to_drop_folder  # type: ignore

            write_to_drop_folder(manifest, channel_id)
            return True
        except Exception as exc:
            logger.warning("sever publish adapter failed for %s: %s", channel_id, exc)
            return False

    def create_publish_manifest(self, **kwargs: Any) -> dict[str, Any]:
        from workers.publisher.drop_folder import create_manifest  # type: ignore

        return create_manifest(**kwargs)


def _run_coro_sync(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    result: dict[str, Any] = {}
    error: list[BaseException] = []

    def runner() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:
            error.append(exc)

    thread = threading.Thread(target=runner)
    thread.start()
    thread.join()
    if error:
        raise error[0]
    return result.get("value")


def _runtime_upload_target(channel_id: str) -> dict[str, Any] | None:
    settings = _run_coro_sync(get_runtime_settings())
    publish = settings.get("publish", {}) if isinstance(settings, dict) else {}
    channels = publish.get("channels", {}) if isinstance(publish, dict) else {}
    target = channels.get(channel_id) if isinstance(channels, dict) else None
    if not isinstance(target, dict):
        return None
    if target.get("enabled") is False:
        return None
    return dict(target)


_PUBLISH_BRIDGE = PublishBridgeAdapter()


def get_upload_target(channel_id: str) -> dict[str, Any] | None:
    return _PUBLISH_BRIDGE.get_upload_target(channel_id)


def write_publish_manifest(*, manifest: dict[str, Any], channel_id: str) -> bool:
    return _PUBLISH_BRIDGE.write_publish_manifest(manifest=manifest, channel_id=channel_id)


def create_publish_manifest(**kwargs: Any) -> dict[str, Any]:
    return _PUBLISH_BRIDGE.create_publish_manifest(**kwargs)


__all__ = [
    "PublishBridgeAdapter",
    "TEMPORARY_COMPATIBILITY_EXCEPTIONS",
    "create_publish_manifest",
    "get_upload_target",
    "write_publish_manifest",
]
