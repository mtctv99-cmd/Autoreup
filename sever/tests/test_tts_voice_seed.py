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
    names = {voice["voice_id"]: voice["name"] for voice in voices}
    assert names["vi-VN-NamMinhNeural"] == "Edge - Giọng nam Việt Nam"
    assert names["vi-VN-HoaiMyNeural"] == "Edge - Giọng nữ Việt Nam"
