"""WatcherCommandHandler — Routes and dispatches watcher commands.

Extracted from WatcherWorker to reduce watcher_worker.py size.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sever.core.keys import (
    playlist_sources_all,
    playlist_source_key,
    playlist_source_queue_key,
    watcher_source_jobs_key,
)

if TYPE_CHECKING:
    from sever.workers.watcher_worker import WatcherWorker

logger = logging.getLogger(__name__)


class WatcherCommandHandler:
    """Handles incoming watcher command messages and dispatches to the worker."""

    def __init__(self, worker: WatcherWorker) -> None:
        self._worker = worker

    # ── static handler metadata ──────────────────────────────────────────────

    @staticmethod
    def string_command_handlers() -> dict[str, str]:
        return {
            "SCAN": "_scan_all_sources",
            "DRIP": "_drip_feed_all",
        }

    @staticmethod
    def json_command_handlers() -> dict[str, str]:
        return {
            "SCAN": "_scan_source",
            "CREATE_JOB": "_create_job_from_command",
            "DRIP": "_drip_feed_all",
        }

    # ── command dispatch ─────────────────────────────────────────────────────

    async def handle_queue_command(self, msg: str) -> None:
        """Parse and dispatch a queued command message."""
        try:
            command = json.loads(msg)
        except json.JSONDecodeError:
            command = None

        if isinstance(command, dict):
            await self._handle_json_command(command)
        elif msg.startswith("SCAN:"):
            source_id = msg.split(":", 1)[1]
            await self._handle_scan(source_id, {})
        elif msg == "SCAN_ALL":
            await self._handle_scan_all()
        elif msg == "DRIP":
            await self._handle_drip_all(force=True)
        elif msg.startswith("ADD_SHORT_FILM:"):
            url = msg.split(":", 1)[1]
            await self._register_and_scan(url, source_type="short_film")

    async def _handle_json_command(self, command: dict[str, Any]) -> None:
        name = str(command.get("command") or "").upper()
        args = command.get("args")
        payload = command.get("payload") or {}

        if name == "SCAN":
            if args:
                await self._handle_scan(str(args), payload)
            else:
                await self._handle_scan_all()
        elif name == "ADD_SHORT_FILM" and args:
            w = self._worker
            await w._scan_short_film_source(str(args), force=True)
            await w._drip_short_film_source(str(args), limit=None)
        elif name == "CREATE_JOB":
            await self._create_job_from_command(payload)
        elif name == "DRIP":
            await self._handle_drip_all(force=True)

    async def _handle_scan(self, source_id: str, payload: dict[str, Any]) -> None:
        """Scan a single source."""
        await self._worker._scan_source(
            str(source_id),
            force=bool(payload.get("force", False)),
        )

    async def _handle_scan_all(self) -> None:
        """Scan all registered sources immediately."""
        await self._worker._scan_all_sources()

    async def _handle_drip_all(self, *, force: bool = False) -> None:
        """Drip-feed all sources."""
        await self._worker._drip_feed_all(force=force)

    async def _handle_add_source(self, url: str, source_type: str = "playlist") -> None:
        """Register a new source and scan it immediately."""
        await self._register_and_scan(url, source_type=source_type)

    async def _handle_remove_source(self, source_id: str) -> None:
        """Remove a source from the watcher registry."""
        w = self._worker
        await w._redis.srem(playlist_sources_all(), source_id)
        await w._redis.delete(playlist_source_key(source_id))
        src_queue_key = playlist_source_queue_key(source_id)
        await w._redis.delete(src_queue_key)
        await w._redis.delete(f"source:queue:{source_id}")
        seen_key = f"source:seen:{source_id}"
        await w._redis.delete(seen_key)
        jobs_index_key = watcher_source_jobs_key(source_id)
        await w._redis.delete(jobs_index_key)
        logger.info("Watcher: removed source %s", source_id)

    async def _create_job_from_command(self, payload: dict[str, Any]) -> None:
        """Create a pipeline job directly from a command payload."""
        from sever.core.contracts import build_job_creation_fields

        w = self._worker
        job_id = str(payload["job_id"])
        if (await w._blackboard.get_job_fields(job_id)).get("recovery_terminal") == "true":
            return
        source_url = str(payload.get("source_url") or payload.get("video_url") or "")
        title = payload.get("title")
        now = datetime.now(tz=timezone.utc).isoformat()
        fields = build_job_creation_fields(
            source_url, title=str(title) if title is not None else None, now=now
        )
        fields.update({
            "job_id": job_id,
            "source": "watcher",
            "video_url": source_url,
            "source_kind": "watcher",
            "download_type": "video",
        })
        if payload.get("series_title_reuse") is not None:
            fields["series_title_reuse"] = str(
                bool(payload.get("series_title_reuse"))
            ).lower()
        if payload.get("series_key"):
            fields["series_key"] = str(payload["series_key"])
        render_profile_id = str(payload.get("render_profile_id") or "")
        from sever.config.runtime_settings import get_render_config, snapshot_workflow_mode
        profile_config = await get_render_config(render_profile_id or "0")
        snapshot_workflow_mode(fields, profile_config)
        if render_profile_id:
            if profile_config:
                fields["render_profile_id"] = render_profile_id
                if profile_config.get("video"):
                    fields["video_config"] = json.dumps(profile_config["video"])
                fields["render_config"] = json.dumps(profile_config)
        # Profile hydration can yield while an operator parks an existing job.
        if (await w._blackboard.get_job_fields(job_id)).get("recovery_terminal") == "true":
            return
        fields["target_channels"] = json.dumps(w._parse_target_channels(payload.get("target_channels")))
        if payload.get("source_id"):
            fields["source_id"] = str(payload["source_id"])
        await w._create_policy_jobs(fields, job_id)

    async def _register_and_scan(
        self, url: str, source_type: str = "playlist"
    ) -> None:
        """Register a new source and scan it immediately."""
        w = self._worker
        source_id = hashlib.md5(url.encode()).hexdigest()[:12]
        await w._watcher_state.register_source(source_id, {
            "id": source_id,
            "url": url,
            "source_type": source_type,
            "short_film_mode": "true" if source_type == "short_film" else "false",
            "active": "true",
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        await w._scan_source(source_id)
