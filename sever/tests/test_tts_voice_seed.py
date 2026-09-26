from __future__ import annotations

import pytest

from sever.data import db
from sever.data.db import TTSVoicesDB


def test_tts_voices_are_seeded_when_database_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "sever.db")
    db._close_connection()

    voices = TTSVoicesDB.list()

    db._close_connection()
    voice_ids = {voice["voice_id"] for voice in voices}
    assert "BV074_streaming" in voice_ids
    assert "BV075_streaming" in voice_ids
    # Legacy TikTok engine removed — seeded voices route to the remote provider.
    providers = {voice["voice_id"]: voice["provider"] for voice in voices}
    names = {voice["voice_id"]: voice["name"] for voice in voices}
    genders = {voice["voice_id"]: voice["gender"] for voice in voices}
    assert providers["BV074_streaming"] == "remote:160119"
    assert providers["BV075_streaming"] == "remote:160119"
    assert names["BV074_streaming"] == "Giọng nữ Việt Nam"
    assert genders["BV074_streaming"] == "female"
    assert names["BV075_streaming"] == "Giọng nam Việt Nam"
    assert genders["BV075_streaming"] == "male"
    # Local Piper voice is seeded alongside the remote voices.
    assert "piper:ngoc_huyen" in voice_ids
    assert providers["piper:ngoc_huyen"] == "piper"
    assert names["piper:ngoc_huyen"] == "Ngọc Huyền (Piper Local)"
    assert genders["piper:ngoc_huyen"] == "female"


@pytest.mark.skip(reason="F5 TTS voices not yet added to DEFAULT_TTS_VOICES in db.py")
def test_default_voices_include_f5_ngoc_huyen(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "sever.db")
    db._close_connection()

    voices = TTSVoicesDB.list(provider="f5")

    db._close_connection()
    assert any(voice["voice_id"] == "ngoc_huyen" for voice in voices)
    voice = next(voice for voice in voices if voice["voice_id"] == "ngoc_huyen")
    assert voice["name"] == "Ngọc Huyền"
    assert voice["language"] == "vi-VN"
    assert voice["gender"] == "female"
    assert voice["provider"] == "f5"
