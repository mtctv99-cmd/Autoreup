from __future__ import annotations

from sever.data import db
from sever.data.db import TTSVoicesDB


def test_tts_voices_are_seeded_when_database_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "sever.db")
    db._close_connection()

    voices = TTSVoicesDB.list()

    db._close_connection()
    voice_ids = {voice["voice_id"] for voice in voices}
    assert "vi-VN-NamMinhNeural" in voice_ids
    assert "vi-VN-HoaiMyNeural" in voice_ids
    assert "BV074_streaming" in voice_ids
    assert "gtts:vi" in voice_ids
    assert "BV075_streaming" in voice_ids
    assert "ngoc_huyen" in voice_ids
    names = {voice["voice_id"]: voice["name"] for voice in voices}
    genders = {voice["voice_id"]: voice["gender"] for voice in voices}
    assert names["vi-VN-NamMinhNeural"] == "Edge - Giọng nam Việt Nam"
    assert names["vi-VN-HoaiMyNeural"] == "Edge - Giọng nữ Việt Nam"
    assert names["BV074_streaming"] == "TikTok - Giọng nữ Việt Nam"
    assert genders["BV074_streaming"] == "female"
    assert names["BV075_streaming"] == "TikTok - Giọng nam Việt Nam"
    assert genders["BV075_streaming"] == "male"
    assert names["ngoc_huyen"] == "Ngọc Huyền"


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
