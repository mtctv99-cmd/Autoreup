from __future__ import annotations

import json
from pathlib import Path

import pytest

from sever.api.services.jobs import build_job_detail_payload, read_job_detail_payload
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.tests.test_blackboard import _FakeRedis
from sever.api.services.profiles import flatten_browser_profile, upload_target_from_browser_profile
from sever.api.services.upload_queue import delete_upload_queue_entry, read_upload_queue_entries, read_upload_queue_stats


def test_job_detail_payload_includes_pipeline_meta() -> None:
    payload = build_job_detail_payload(
        "job-1",
        {
            "status": "running",
            "source_url": "https://example.test/a",
            "title": "A",
            "created_at": "2026-04-27T00:00:00+00:00",
            "updated_at": "2026-04-27T00:00:00+00:00",
            "render_total_segments": "3",
            "render_done_segments": "2",
            "render_progress": "66.67",
            "stt_state": "done",
            "translate_state": "done",
            "tts_state": "running",
            "overlay_chunk_state": "",
            "final_concat_state": "",
            "render_first_missing": "chunk:1:segment:0",
            "final_video_path": "/out/final.mp4",
            "queued_for_upload": "true",
            "published_dirs": json.dumps(["/queue/yt-main/job-1"]),
        },
    )

    assert payload["pipeline_meta"] == {
        "render_total_segments": "3",
        "render_done_segments": "2",
        "render_missing_count": "",
        "render_progress": "66.67",
        "stt_state": "done",
        "translate_state": "done",
        "tts_state": "running",
        "overlay_chunk_state": "",
        "final_concat_state": "",
        "render_first_missing": "chunk:1:segment:0",
        "final_video_path": "/out/final.mp4",
        "queued_for_upload": "true",
        "published_dirs": ["/queue/yt-main/job-1"],
    }


@pytest.mark.asyncio
async def test_job_detail_payload_keeps_missing_chunk_pending() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": "running",
            "source_url": "https://example.test/a",
            "created_at": "2026-04-27T00:00:00+00:00",
            "updated_at": "2026-04-27T00:00:00+00:00",
            "num_chunks": "2",
            "stt_state": StageState.PENDING.value,
            "translate_state": StageState.PENDING.value,
            "tts_state": StageState.PENDING.value,
            "overlay_chunk_state": StageState.PENDING.value,
            "final_concat_state": StageState.PENDING.value,
        },
    )
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={
            "stt_state": StageState.DONE.value,
            "translate_state": StageState.DONE.value,
            "overlay_chunk_state": StageState.DONE.value,
            "total_segments": "1",
        },
    )
    await redis.hset(segment_key("job-1", 0, 0), mapping={"tts_state": StageState.DONE.value})

    payload = await read_job_detail_payload(redis, "job-1")

    assert payload["pipeline_meta"]["stt_state"] == StageState.RUNNING.value
    assert payload["pipeline_meta"]["translate_state"] == StageState.RUNNING.value
    assert payload["pipeline_meta"]["overlay_chunk_state"] == StageState.RUNNING.value
    assert payload["pipeline_meta"]["render_first_missing"] == "chunk:1"


@pytest.mark.asyncio
async def test_job_detail_payload_rolls_up_chunk_and_segment_state() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": "running",
            "source_url": "https://example.test/a",
            "created_at": "2026-04-27T00:00:00+00:00",
            "updated_at": "2026-04-27T00:00:00+00:00",
            "num_chunks": "2",
            "stt_state": StageState.PENDING.value,
            "translate_state": StageState.PENDING.value,
            "tts_state": StageState.PENDING.value,
            "overlay_chunk_state": StageState.PENDING.value,
            "final_concat_state": StageState.PENDING.value,
        },
    )
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={
            "stt_state": StageState.DONE.value,
            "translate_state": StageState.DONE.value,
            "overlay_chunk_state": StageState.DONE.value,
            "total_segments": "1",
        },
    )
    await redis.hset(
        chunk_key("job-1", 1),
        mapping={
            "stt_state": StageState.DONE.value,
            "translate_state": StageState.DONE.value,
            "overlay_chunk_state": StageState.DONE.value,
            "total_segments": "1",
        },
    )
    await redis.hset(segment_key("job-1", 0, 0), mapping={"tts_state": StageState.DONE.value})
    await redis.hset(segment_key("job-1", 1, 0), mapping={"tts_state": StageState.DONE.value})

    payload = await read_job_detail_payload(redis, "job-1")

    assert payload["pipeline_meta"] | {"published_dirs": []} == {
        "render_total_segments": "2",
        "render_done_segments": "2",
        "render_missing_count": "0",
        "render_progress": "100.00",
        "stt_state": "done",
        "translate_state": "done",
        "tts_state": "done",
        "overlay_chunk_state": "done",
        "final_concat_state": "pending",
        "render_first_missing": "",
        "final_video_path": "",
        "queued_for_upload": "",
        "published_dirs": [],
    }



def test_flatten_browser_profile_exposes_upload_target_fields() -> None:
    profile = flatten_browser_profile(
        {
            "id": "yt-main",
            "name": "YouTube Main",
            "platform": "youtube",
            "type": "upload",
            "config": {
                "path": "/profiles/youtube-main",
                "schedule": {"start": "19:00", "end": "23:00", "timezone": "Asia/Ho_Chi_Minh"},
                "privacy": "unlisted",
            },
        }
    )

    assert profile["channel_name"] == "YouTube Main"
    assert profile["profile_path"] == "/profiles/youtube-main"
    assert profile["upload_window"]["start"] == "19:00"
    assert profile["upload_window"]["end"] == "23:00"
    assert profile["upload_window"]["timezone"] == "Asia/Ho_Chi_Minh"
    assert profile["privacy"] == "unlisted"


def test_flatten_browser_profile_exposes_tiktok_tts_profile_link() -> None:
    profile = flatten_browser_profile(
        {
            "id": "tt-main",
            "name": "TikTok Main",
            "platform": "tiktok",
            "type": "upload",
            "config": {"tts_profile_id": 42, "profile_path": "/profiles/tt-main"},
        }
    )

    assert profile["tts_profile_id"] == 42
    assert profile["profile_path"] == "/profiles/tt-main"


def test_tiktok_browser_profile_readiness_separates_upload_from_tts_session() -> None:
    target = upload_target_from_browser_profile(
        {
            "id": "tt-main",
            "name": "TikTok Main",
            "platform": "tiktok",
            "type": "upload",
            "config": {
                "tts_profile_id": 42,
                "profile_path": "/profiles/tt-main",
                "upload_ready": False,
                "tts_session_ready": True,
                "auth_source": "tts_session_only",
                "cookies_valid": False,
            },
        }
    )

    assert target["browser_profile_id"] == "tt-main"
    assert target["tts_profile_id"] == 42
    assert target["upload_ready"] is False
    assert target["tts_session_ready"] is True
    assert target["auth_source"] == "tts_session_only"
    assert "sessionid" not in target


def test_tiktok_browser_profile_upload_ready_uses_browser_cookie_state() -> None:
    target = upload_target_from_browser_profile(
        {
            "id": "tt-main",
            "name": "TikTok Main",
            "platform": "tiktok",
            "type": "upload",
            "config": {
                "tts_profile_id": 42,
                "profile_path": "/profiles/tt-main",
                "upload_ready": True,
                "tts_session_ready": True,
                "auth_source": "browser_cookie",
                "cookies_valid": True,
            },
        }
    )

    assert target["browser_profile_id"] == "tt-main"
    assert target["tts_profile_id"] == 42
    assert target["upload_ready"] is True
    assert target["tts_session_ready"] is True
    assert target["auth_source"] == "browser_cookie"


def test_upload_target_from_browser_profile_matches_publish_worker_contract() -> None:
    target = upload_target_from_browser_profile(
        {
            "id": "tt-main",
            "name": "TikTok Main",
            "platform": "tiktok",
            "type": "upload",
            "config": {
                "path": "/profiles/tiktok-main",
                "tiktok_mode": "direct",
                "schedule": {"start": "09:00", "end": "12:00", "timezone": "Asia/Ho_Chi_Minh"},
            },
        }
    )

    assert target["enabled"] is True
    assert target["platform"] == "tiktok"
    assert target["channel_name"] == "TikTok Main"
    assert target["profile_path"] == "/profiles/tiktok-main"
    assert target["upload_window"]["start"] == "09:00"
    assert target["upload_window"]["end"] == "12:00"
    assert target["upload_window"]["timezone"] == "Asia/Ho_Chi_Minh"
    assert target["privacy"] == "public"
    assert target["tiktok_mode"] == "direct"
    assert target["facebook_mode"] == "placeholder"


def test_upload_queue_delete_removes_manifest_folder(tmp_path: Path) -> None:
    video_path = tmp_path / "upload_queue" / "yt-main" / "pending" / "job-1_final" / "video.mp4"
    video_path.parent.mkdir(parents=True)
    video_path.write_bytes(b"video")
    (video_path.parent / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "job-1",
                "channel_id": "yt-main",
                "title": "Final title",
                "video_path": str(video_path),
            }
        )
    )

    deleted = delete_upload_queue_entry("yt-main", "job-1", tmp_path / "upload_queue")

    assert deleted["job_id"] == "job-1"
    assert not video_path.parent.exists()
    assert read_upload_queue_entries(tmp_path / "upload_queue") == []


def test_upload_queue_reads_manifest_folders(tmp_path: Path) -> None:
    video_path = tmp_path / "upload_queue" / "yt-main" / "pending" / "job-1_final" / "video.mp4"
    video_path.parent.mkdir(parents=True)
    video_path.write_bytes(b"video")
    (video_path.parent / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "job-1",
                "channel_id": "yt-main",
                "channel_name": "YouTube Main",
                "platform": "youtube",
                "title": "Final title",
                "video_path": str(video_path),
            }
        )
    )

    entries = read_upload_queue_entries(tmp_path / "upload_queue")
    stats = read_upload_queue_stats(tmp_path / "upload_queue")

    assert entries == [
        {
            "job_id": "job-1",
            "channel_id": "yt-main",
            "channel_name": "YouTube Main",
            "platform": "youtube",
            "title": "Final title",
            "video_path": str(video_path),
            "queue_status": "pending",
            "queue_dir": str(video_path.parent),
            "uploaded_video_url": "",
            "channel_url": "https://studio.youtube.com/channel/UC/videos/upload",
        }
    ]
    assert stats == {"totals": {"pending": 1, "uploading": 0, "done": 0, "failed": 0, "cancelled": 0}}
