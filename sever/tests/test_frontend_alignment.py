from __future__ import annotations

import json
from pathlib import Path

from sever.api.services.jobs import build_job_detail_payload
from sever.api.services.profiles import flatten_browser_profile, upload_target_from_browser_profile
from sever.api.services.upload_queue import read_upload_queue_entries, read_upload_queue_stats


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
            "render_ready_for_merge": "false",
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
        "render_ready_for_merge": "false",
        "render_first_missing": "chunk:1:segment:0",
        "final_video_path": "/out/final.mp4",
        "queued_for_upload": "true",
        "published_dirs": ["/queue/yt-main/job-1"],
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
    assert profile["upload_window"] == {"start": "19:00", "end": "23:00", "timezone": "Asia/Ho_Chi_Minh"}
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

    assert target == {
        "enabled": True,
        "platform": "tiktok",
        "channel_name": "TikTok Main",
        "profile_path": "/profiles/tiktok-main",
        "upload_window": {"start": "09:00", "end": "12:00", "timezone": "Asia/Ho_Chi_Minh"},
        "privacy": "public",
        "tiktok_mode": "direct",
        "facebook_mode": "placeholder",
    }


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
        }
    ]
    assert stats == {"totals": {"pending": 1, "uploading": 0, "done": 0, "failed": 0, "cancelled": 0}}
