import os

from sever.core.content_identity import content_fingerprint, identity_matches


def test_content_change_same_size_and_mtime_invalidates(tmp_path):
    source = tmp_path / "source.wav"
    source.write_bytes(b"aaaa")
    stat = source.stat()
    original = content_fingerprint("stt", inputs={}, files=[source])
    source.write_bytes(b"bbbb")
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert original != content_fingerprint("stt", inputs={}, files=[source])


def test_settings_and_text_changes_invalidate():
    first = content_fingerprint("tts", inputs={"text": "hello"}, config={"voice": "a"})
    assert first != content_fingerprint("tts", inputs={"text": "hello"}, config={"voice": "b"})
    assert first != content_fingerprint("tts", inputs={"text": "world"}, config={"voice": "a"})
    assert identity_matches(first, first)
    assert not identity_matches(None, first)
    assert not identity_matches("legacy", first)


def test_dict_order_does_not_change_identity():
    assert content_fingerprint("translate", inputs={"a": 1, "b": 2}) == content_fingerprint("translate", inputs={"b": 2, "a": 1})
