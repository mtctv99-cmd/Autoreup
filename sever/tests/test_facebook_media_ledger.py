"""Checks for the Facebook content-identity dedup ledger."""
from __future__ import annotations

import logging
from pathlib import Path

from sever.upload_queue.facebook_uploader import FacebookManifestUploader


class _Stub:
    _media_key = FacebookManifestUploader._media_key
    _media_ledger_path = FacebookManifestUploader._media_ledger_path
    _media_key_uploaded = FacebookManifestUploader._media_key_uploaded
    _remember_media_key = FacebookManifestUploader._remember_media_key
    logger = logging.getLogger("test-facebook-media-ledger")


def test_media_key_is_stable_and_content_sensitive(tmp_path: Path) -> None:
    stub = _Stub()
    first = tmp_path / "a.mp4"
    first.write_bytes(b"scene-one" * 500)
    same = tmp_path / "copy.mp4"
    same.write_bytes(first.read_bytes())
    other = tmp_path / "b.mp4"
    other.write_bytes(b"scene-two" * 500)

    assert stub._media_key(first) == stub._media_key(same)
    assert stub._media_key(first) != stub._media_key(other)
    assert stub._media_key(tmp_path / "missing.mp4") == ""


def test_ledger_round_trip(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    stub = _Stub()
    assert stub._media_key_uploaded("page-1", "key-1") is None

    result = {"ok": True, "url": "https://facebook.com/reel/1"}
    stub._remember_media_key("page-1", "key-1", result)

    assert stub._media_key_uploaded("page-1", "key-1") == result
    assert stub._media_key_uploaded("page-2", "key-1") is None
    assert (tmp_path / "data" / "upload_queue" / ".uploaded_media.json").exists()
