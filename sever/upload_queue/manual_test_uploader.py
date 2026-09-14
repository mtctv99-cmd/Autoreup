#!/usr/bin/env python3
"""Manual CLI Test Harness for Agent Uploaders.

Allows safely testing TikTok, YouTube, or Facebook uploaders against a browser profile
without triggering worker schedule locks or touching production queues.

Usage:
  python -m sever.upload_queue.manual_test_uploader --platform tiktok --profile data/browser_profiles/100fcb36 --video /path/to/video.mp4 --caption "Test Caption"
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from sever.upload_queue.facebook_uploader import FacebookManifestUploader
from sever.upload_queue.tiktok_uploader import TikTokManifestUploader
from sever.upload_queue.youtube_uploader import YouTubeManifestUploader

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("manual_test_uploader")

UPLOADERS = {
    "tiktok": TikTokManifestUploader,
    "youtube": YouTubeManifestUploader,
    "facebook": FacebookManifestUploader,
}


def main() -> int:
    parser = argparse.ArgumentParser(description="Manual Test Harness for Agent Uploaders")
    parser.add_argument("--platform", required=True, choices=["tiktok", "youtube", "facebook"], help="Platform to test")
    parser.add_argument("--profile", required=True, help="Path to browser profile directory")
    parser.add_argument("--video", required=True, help="Path to video file")
    parser.add_argument("--title", default="Test Video Title", help="Video title")
    parser.add_argument("--caption", default="", help="Video caption/description")
    parser.add_argument("--page-target", default="", help="Facebook Page target (Facebook only)")
    parser.add_argument("--channel-name", default="", help="Expected channel name (YouTube/TikTok)")
    parser.add_argument("--page-name", default="", help="Facebook Page name")
    parser.add_argument("--devtools-port", type=int, default=None, help="Chrome devtools port if browser running")
    parser.add_argument("--privacy", default="public", help="Visibility/Privacy")
    parser.add_argument("--scheduled-time", default="", help="Scheduled ISO timestamp (e.g. 2026-09-15T10:00:00+07:00)")

    args = parser.parse_args()

    uploader_cls = UPLOADERS[args.platform]
    kwargs = {}
    if args.devtools_port:
        kwargs["devtools_port"] = args.devtools_port
    uploader = uploader_cls(profile_path=args.profile, log=logger, job_id=f"manual_{args.platform}_test", **kwargs)

    metadata = {
        "title": args.title,
        "caption": args.caption or args.title,
        "description": args.caption or args.title,
        "channel_name": args.channel_name,
        "page_target": args.page_target,
        "page_name": args.page_name or args.channel_name,
        "privacy": args.privacy,
        "scheduled_time": args.scheduled_time or None,
    }

    logger.info("Starting manual test upload for %s using profile %s...", args.platform, args.profile)
    result = uploader.upload(video_path=args.video, metadata=metadata)

    logger.info("Upload result: %s", result)
    if result.get("ok"):
        print("\nSUCCESS! Video published successfully.")
        print(f"URL: {result.get('url')}")
        return 0
    else:
        print("\nFAILED! Check error report and screenshots in data/upload_logs/")
        print(f"Error: {result.get('error')}")
        print(f"UI Error: {result.get('ui_error', 'N/A')}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
