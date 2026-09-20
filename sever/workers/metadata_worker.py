"""MetadataWorker — fetch video metadata và dịch tiêu đề.

Logic kế thừa từ workers/metadata/main.py:
- Nhận job_id từ queue:metadata
- Load metadata qua MetadataService
- Dịch tiêu đề qua TranslationService  
- Download thumbnail
- Ghi metadata lên Redis
- Push sang queue:download

Constitution-compliant: worker chỉ delegate, không own business logic.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sever.adapters import MetadataAdapter
from sever.config.dynamic import get_worker_bilibili_profile_override
from sever.config.runtime_settings import get_bilibili_tier_config
from sever.core.stage_worker_base import StageWorkerBase
from sever.services.bilibili_service import BilibiliService
from sever.services.translation_service import translate_title

logger = logging.getLogger(__name__)


def clean_series_base_title(title: str | None) -> str:
    """Normalize series title by stripping episode numbers/suffixes.

    The bare-number rule only fires when the number looks like an episode
    index: a separator followed by a short number run (1-3 digits, including
    zero-padded forms like '02'). Meaningful numbers that belong to the title
    itself ('Blade Runner 2049', 'Apollo 13') must survive — a wrong strip
    here gets cached as the series title forever.
    """
    if not title:
        return ""
    t = title.strip()
    # 1. Chinese episode markers '第2集'
    t = re.sub(r"第\s*\d+\s*[集话頁页].*$", "", t)
    # 2. Bracketed episode patterns like '(Tập 2)', '[Tập 02]', '(Ep 2)', '[02]'
    t = re.sub(r"\s*[\(\[\{](?:Tập|Tap|Ep|Episode|Phần|Part|P)?\s*\d+[\s\w]*[\)\]\}]$", "", t, flags=re.IGNORECASE)
    # 3. Trailing episode patterns with an explicit keyword:
    #    ' - Tập 2', ' : Tập 02', ' | Ep 2', ' P2', ' Part 1', ' - Phần 2'
    t = re.sub(r"[\s\-_|:–—~•]+(?:Tập|Tap|Ep|Episode|Phần|Part|P)\s*\d+[\s\w\-_|:–—~•]*$", "", t, flags=re.IGNORECASE)
    # 4. Trailing bare numbers ONLY when they are unambiguous episode
    #    indices: single digits ('Tên phim 2') or zero-padded runs
    #    (' - 02'). Two-digit numbers like '13'/'45' are kept — they may be
    #    meaningful title words (Apollo 13) and real episode markers almost
    #    always carry a keyword (Tập/Ep/Part), handled by rule 3.
    t = re.sub(r"[\s\-_|:–—~•]+\d$", "", t)
    t = re.sub(r"[\s\-_|:–—~•]+0\d{1,2}$", "", t)
    # Clean trailing punctuation and whitespace
    t = re.sub(r"[\s\-_|:–—~•]+$", "", t).strip()
    return t or title.strip()


def _safe_output_title(title: str | None, *, fallback: str) -> str:
    if not title:
        return fallback
    safe_title = re.sub(r'[<>:"/\\|?*]', "-", title)
    safe_title = re.sub(r"\s+", " ", safe_title).strip().strip("- .")
    # Cap at 100 chars first for readability
    safe_title = safe_title[:100].strip("- .")
    # Then cap by UTF-8 byte length (path component fits in 255 bytes with UUID prefix)
    while len(safe_title.encode("utf-8")) > 190:
        safe_title = safe_title[:-1].strip("- .")
    return safe_title or fallback


@dataclass
class MetadataInput:
    job_id: str
    video_url: str
    cookie_path: Optional[str]
    profile_id: Optional[str]
    platform: str
    profile_name: str
    target_language: str = "vi"
    title_context: Optional[str] = None


@dataclass
class MetadataOutput:
    job_id: str
    original_title: str
    translated_title: str
    output_dir: str
    duration: int
    thumbnail_path: Optional[str]
    raw_metadata: dict[str, Any]
    cookie_path: Optional[str]
    profile_id: Optional[str]
    source_language: str = "zh"


class MetadataWorker(StageWorkerBase):
    """Worker fetch metadata video — stage thứ 2 trong pipeline.

    Constitution-compliant: narrow, delegate business logic to services.
    """

    def __init__(self, *args, metadata: MetadataAdapter | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._metadata = metadata or MetadataAdapter()
        self._bili_service = BilibiliService()

    async def _read_job_fields(self, job_id: str) -> dict[str, str]:
        return await self._blackboard.get_job_fields(job_id)

    async def load_input(self, item: dict) -> MetadataInput:
        """Load job data từ Redis và chuẩn bị input."""
        job_id: str = item.get("job_id") or item.get("item_id", "")
        if not job_id:
            raise ValueError(f"Missing job_id in queue item: {item}")

        job_data = await self._read_job_fields(job_id)

        video_url = job_data.get("video_url", "")
        if not video_url:
            raise ValueError(f"Job {job_id} has no video_url")

        platform = job_data.get("platform", "bilibili").lower()
        profile_name = job_data.get("profile_name", "default")
        override = await get_worker_bilibili_profile_override("metadata")
        if override:
            profile_name = override

        cookie_path = job_data.get("cookie_path")
        profile_id = job_data.get("profile_id")
        
        if platform == "bilibili" and not cookie_path:
            tier_config = await get_bilibili_tier_config()
            account = await self._bili_service.get_account_for_task(min_tier=tier_config["metadata"])
            if account:
                cookie_path = self._bili_service.get_cookie_path(account, format="netscape")
                profile_id = str(account["id"])
                logger.info("metadata: using pooled bilibili account %s (id=%s)", account["name"], profile_id)

        raw_languages = job_data.get("target_languages", '["vi"]')
        try:
            target_languages = json.loads(raw_languages) if isinstance(raw_languages, str) else list(raw_languages)
        except (json.JSONDecodeError, TypeError):
            target_languages = ["vi"]
        # translated_title chính luôn là "vi" nếu có, fallback về ngôn ngữ đầu
        target_lang = "vi" if "vi" in target_languages else (target_languages[0] if target_languages else "vi")

        # Build context from recent titles in same series (up to 10)
        title_context = None
        series_key = job_data.get("series_key") or job_data.get("playlist_id") or job_data.get("source_playlist_id")
        if series_key:
            try:
                from sever.core.keys import series_episodes_key, job_key
                recent_ids = await self.redis.zrevrange(series_episodes_key(series_key), 0, 9)
                recent = []
                for rid in recent_ids:
                    rid = rid.decode() if isinstance(rid, bytes) else rid
                    t = await self.redis.hget(job_key(rid), "translated_title")
                    if t:
                        t = t.decode() if isinstance(t, bytes) else t
                        recent.append(t)
                if recent:
                    title_context = " | ".join(reversed(recent))
            except Exception:
                logger.debug("failed to build title context for series %s", series_key, exc_info=True)

        return MetadataInput(
            job_id=job_id,
            video_url=video_url,
            cookie_path=cookie_path,
            profile_id=profile_id,
            platform=platform,
            profile_name=profile_name,
            target_language=target_lang,
            title_context=title_context,
        )

    async def validate_preconditions(self, stage_input: MetadataInput) -> None:
        """Kiểm tra video_url hợp lệ."""
        if not stage_input.video_url.startswith(("http://", "https://")):
            raise ValueError(
                f"Job {stage_input.job_id} has invalid video_url: {stage_input.video_url!r}"
            )

    async def _resolve_series_title(self, job_id: str, translated_title: str) -> str:
        job_data = await self._read_job_fields(job_id)
        if str(job_data.get("series_title_reuse", "")).lower() not in {"1", "true", "yes", "on"}:
            return translated_title

        series_key = job_data.get("series_key") or job_data.get("playlist_id") or job_data.get("source_playlist_id")
        if not series_key:
            return translated_title

        cached_title = await self._blackboard.get_series_title(series_key)
        if cached_title:
            return cached_title

        clean_title = clean_series_base_title(translated_title)
        await self._blackboard.set_series_title(series_key, clean_title)

        # Update source metadata title if this is a watched playlist/series
        try:
            await self._blackboard.sync_playlist_source_title(series_key, clean_title)
        except Exception:
            logger.debug("failed to sync clean series title to source metadata for %s", series_key)

        return clean_title

    def _move_output_dir_to_title(self, output_dir: str, translated_title: str, job_id: str) -> str:
        source = Path(output_dir)
        safe_title = _safe_output_title(translated_title, fallback=source.name)
        # Keep the job_id prefix on the renamed directory. Multi-part videos
        # frequently resolve to the same (100-char truncated) title, so a
        # title-only folder name made several jobs share one directory and
        # overwrite each other's chunks/audio/subtitles. Prefixing with the
        # globally-unique job_id guarantees one directory per job, matching the
        # collision-free name the download adapter originally created.
        target = source.with_name(f"{job_id}_{safe_title}")
        if source == target:
            return str(source)
        if not (source.exists() or source.is_symlink()):
            return str(target)
        if target.exists() or target.is_symlink():
            return str(target)
        source.rename(target)
        return str(target)

    def _relocate_thumbnail(self, thumbnail_path: str | None, old_output_dir: str, new_output_dir: str) -> str | None:
        if not thumbnail_path:
            return thumbnail_path
        thumbnail = Path(thumbnail_path)
        old_dir = Path(old_output_dir)
        new_dir = Path(new_output_dir)
        try:
            return str(new_dir / thumbnail.relative_to(old_dir))
        except ValueError:
            return thumbnail_path

    async def execute_stage(self, stage_input: MetadataInput) -> MetadataOutput:
        """Fetch metadata, dịch tiêu đề, tạo output dir, download thumbnail."""
        result = await self._metadata.prepare_metadata(stage_input)
        translated_title = await self._resolve_series_title(stage_input.job_id, result.translated_title)
        output_dir = self._move_output_dir_to_title(result.output_dir, translated_title, stage_input.job_id)
        thumbnail_path = self._relocate_thumbnail(result.thumbnail_path, result.output_dir, output_dir)

        job_data = await self._blackboard.get_job_fields(stage_input.job_id)
        raw_languages = job_data.get("target_languages", '["vi"]')
        try:
            target_languages = json.loads(raw_languages) if isinstance(raw_languages, str) else list(raw_languages)
        except (json.JSONDecodeError, TypeError):
            target_languages = ["vi"]

        return MetadataOutput(
            job_id=stage_input.job_id,
            original_title=result.original_title,
            translated_title=translated_title,
            output_dir=output_dir,
            duration=result.duration,
            thumbnail_path=thumbnail_path,
            raw_metadata=result.raw_metadata,
            cookie_path=stage_input.cookie_path,
            profile_id=stage_input.profile_id,
            source_language=result.source_language,
        )

    async def persist_done(self, output: MetadataOutput) -> None:
        """Ghi metadata lên Redis job hash.

        KHÔNG ghi ``metadata_state`` ở đây — base ``StageWorkerBase`` sẽ tự
        transition RUNNING → DONE qua transition matrix sau khi persist_done()
        trả về. Ghi raw state ở đây sẽ bypass invariant đó.
        """
        now = datetime.now(tz=timezone.utc).isoformat()
        fields: dict[str, str] = {
            "title": output.original_title,
            "translated_title": output.translated_title,
            "output_dir": output.output_dir,
            "duration": str(output.duration),
            "thumbnail_path": output.thumbnail_path or "",
            "cookie_path": output.cookie_path or "",
            "profile_id": output.profile_id or "",
            "source_language": output.source_language,
            "updated_at": now,
        }

        job_data = await self._blackboard.get_job_fields(output.job_id)
        raw_languages = job_data.get("target_languages", '["vi"]')
        try:
            target_languages = json.loads(raw_languages) if isinstance(raw_languages, str) else list(raw_languages)
        except (json.JSONDecodeError, TypeError):
            target_languages = ["vi"]

        source_lang = output.source_language or "zh"

        # Build context from recent titles in same series (up to 10)
        title_context = None
        series_key = job_data.get("series_key") or job_data.get("playlist_id") or job_data.get("source_playlist_id")
        if series_key:
            try:
                from sever.core.keys import series_episodes_key, job_key
                recent_ids = await self.redis.zrevrange(series_episodes_key(series_key), 0, 9)
                recent = []
                for rid in recent_ids:
                    rid = rid.decode() if isinstance(rid, bytes) else rid
                    t = await self.redis.hget(job_key(rid), "translated_title")
                    if t:
                        t = t.decode() if isinstance(t, bytes) else t
                        recent.append(t)
                if recent:
                    title_context = " | ".join(reversed(recent))
            except Exception:
                logger.debug("failed to build title context for series %s", series_key, exc_info=True)

        for lang in target_languages:
            if lang == "vi":
                fields["translated_title"] = output.translated_title
            else:
                translated = await translate_title(
                    output.original_title,
                    source_language=source_lang,
                    target_language=lang,
                    context=title_context,
                )
                fields[f"translated_title:{lang}"] = translated

        await self._blackboard.set_job_fields(output.job_id, fields)

        # Register in series episodes ZSET so series order is tracked from the start
        if series_key:
            ep_raw = job_data.get("episode_number")
            if ep_raw is not None:
                try:
                    ep_num = int(float(str(ep_raw)))
                    from sever.core.keys import series_episodes_key
                    await self._blackboard.redis_client.zadd(series_episodes_key(series_key), {output.job_id: ep_num})
                except (ValueError, TypeError):
                    pass

    async def persist_failed(self, error: Exception) -> None:
        """Được gọi bởi handle_controlled_error trong StageWorkerBase."""
        pass

    async def emit_next(self, output: MetadataOutput) -> None:
        """Push job sang queue:download."""
        item = {"job_id": output.job_id, "item_id": output.job_id}
        await self._queue_consumer.enqueue("queue:download", item)
        logger.info("metadata: job_id=%s pushed to queue:download", output.job_id)
