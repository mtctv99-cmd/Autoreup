import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch

from sever.upload_queue.youtube_uploader import YouTubeManifestUploader
from sever.upload_queue.tiktok_uploader import TikTokManifestUploader


def test_youtube_uploader_does_not_backup_on_auth_failure(tmp_path: Path):
    """Ensure YouTube uploader does not overwrite Cookies.last_valid.bak
    when _open_studio fails with unauthenticated/signed-out state.
    """
    profile = tmp_path / "yt_test"
    default_dir = profile / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    cookie_file = default_dir / "Cookies"
    backup_file = default_dir / "Cookies.last_valid.bak"

    # Pre-existing good backup
    backup_file.write_bytes(b"good_backup_data")
    cookie_file.write_bytes(b"bad_signed_out_data")

    uploader = YouTubeManifestUploader(
        profile_path=str(profile),
        job_id="job1",
    )

    # Simulate page that exists but open_studio fails
    uploader.page = MagicMock()
    uploader._session_verified = False

    # Closing page must NOT overwrite the backup
    uploader._close_page()

    assert backup_file.read_bytes() == b"good_backup_data", "Backup was overwritten on failed session!"


def test_tiktok_uploader_does_not_backup_on_auth_failure(tmp_path: Path):
    """Ensure TikTok uploader does not overwrite Cookies.last_valid.bak
    when upload page fails auth.
    """
    profile = tmp_path / "tt_test"
    default_dir = profile / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    cookie_file = default_dir / "Cookies"
    backup_file = default_dir / "Cookies.last_valid.bak"

    backup_file.write_bytes(b"good_tiktok_backup")
    cookie_file.write_bytes(b"bad_logged_out_cookie")

    uploader = TikTokManifestUploader(
        profile_path=str(profile),
        job_id="job2",
    )

    uploader.page = MagicMock()
    uploader._session_verified = False

    uploader._close_page()

    assert backup_file.read_bytes() == b"good_tiktok_backup", "TikTok backup was overwritten on failed session!"
