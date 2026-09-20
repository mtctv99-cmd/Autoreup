from __future__ import annotations

import asyncio

from sever.adapters_metadata import MetadataResult
from sever.core.blackboard import BlackboardClient
from sever.core.keys import job_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.metadata_worker import MetadataInput, MetadataWorker


class _MetadataAdapter:
    async def prepare_metadata(self, stage_input: MetadataInput) -> MetadataResult:
        return MetadataResult(
            original_title="Original tập 2",
            translated_title="Bản dịch mới không nên dùng",
            output_dir="/tmp/new-title",
            duration=125,
            thumbnail_path="/tmp/new-title/cover.jpg",
            raw_metadata={"id": "episode-2"},
        )


def _worker(redis: _FakeRedis) -> MetadataWorker:
    worker = MetadataWorker.__new__(MetadataWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._metadata = _MetadataAdapter()
    return worker


def test_metadata_worker_reuses_cached_series_title_when_enabled() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    asyncio.run(redis.hset(job_key("job-2"), mapping={
        "series_title_reuse": "true",
        "series_key": "playlist-1",
    }))
    asyncio.run(redis.hset("series_title:playlist-1", mapping={
        "translated_title": "Tên seri đã dịch",
    }))

    output = asyncio.run(worker.execute_stage(MetadataInput(
        job_id="job-2",
        video_url="https://example.com/video-2",
        cookie_path=None,
        profile_id=None,
        platform="youtube",
        profile_name="creator",
    )))

    assert output.original_title == "Original tập 2"
    assert output.translated_title == "Tên seri đã dịch"


def test_metadata_worker_caches_first_series_title_when_enabled() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    asyncio.run(redis.hset(job_key("job-1"), mapping={
        "series_title_reuse": "true",
        "series_key": "playlist-1",
    }))

    output = asyncio.run(worker.execute_stage(MetadataInput(
        job_id="job-1",
        video_url="https://example.com/video-1",
        cookie_path=None,
        profile_id=None,
        platform="youtube",
        profile_name="creator",
    )))
    cached = asyncio.run(redis.hgetall("series_title:playlist-1"))

    assert output.translated_title == "Bản dịch mới không nên dùng"
    assert cached[b"translated_title"] == "Bản dịch mới không nên dùng".encode()


def test_move_output_dir_keeps_job_id_prefix_to_prevent_collisions(tmp_path) -> None:
    """Two jobs with the same translated title must not share an output dir.

    Regression: multi-part videos often resolve to the same (truncated) title.
    Renaming the output dir to a title-only folder made several jobs share one
    directory and overwrite each other's chunks/audio/subtitles. The renamed
    directory must keep the unique job_id prefix.
    """
    from sever.workers.metadata_worker import MetadataWorker

    worker = MetadataWorker.__new__(MetadataWorker)

    title = "Thần Hào Quy Lai- Bị sỉ nhục tại yến hội"

    src_a = tmp_path / "jobA_old"
    src_a.mkdir()
    out_a = worker._move_output_dir_to_title(str(src_a), title, "jobA")

    src_b = tmp_path / "jobB_old"
    src_b.mkdir()
    out_b = worker._move_output_dir_to_title(str(src_b), title, "jobB")

    # Distinct directories, each carrying its own job_id.
    assert out_a != out_b
    from pathlib import Path
    assert Path(out_a).name.startswith("jobA_")
    assert Path(out_b).name.startswith("jobB_")
    # Both directories actually exist on disk (renamed, not collided).
    assert Path(out_a).is_dir()
    assert Path(out_b).is_dir()


def test_move_output_dir_is_idempotent_when_prefix_already_present(tmp_path) -> None:
    """Re-running rename on an already-prefixed dir must be a no-op."""
    from pathlib import Path
    from sever.workers.metadata_worker import MetadataWorker, _safe_output_title

    worker = MetadataWorker.__new__(MetadataWorker)
    title = "Tập 1 xin chào"
    safe = _safe_output_title(title, fallback="x")

    src = tmp_path / f"job1_{safe}"
    src.mkdir()
    out = worker._move_output_dir_to_title(str(src), title, "job1")

    assert Path(out) == src
    assert Path(out).is_dir()


def test_translate_title_truncates_long_titles_while_preserving_episode() -> None:
    """translate_title must enforce <= 90 chars while preserving episode suffix."""
    from unittest.mock import AsyncMock, patch
    from sever.services.translation_service import translate_title, TranslationResult, TranslatedSegment

    fake_result = TranslationResult(
        segments=[TranslatedSegment(
            index=0,
            text="raw",
            translated="Anh Em Có Linh Kiếm Qua Giang Hồ Trận Chiến, Đồng Hành Trả Thù Nhật Ngụy! Tái Khai Thuật - Phần 2 Tập 1-99"
        )],
        success=True,
    )
    with patch("sever.services.translation_service.TranslationService.translate_batch", new=AsyncMock(return_value=fake_result)):
        res = asyncio.run(translate_title("raw"))
        assert len(res) <= 90
        assert "Phần 2 Tập 1-99" in res

