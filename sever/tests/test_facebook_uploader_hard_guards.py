from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
import pytest

from sever.upload_queue.facebook_uploader import FacebookManifestUploader


def test_hard_guard_1_pre_publish_gate_stops_on_scope_mismatch() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakeRealPage:
        url = "https://business.facebook.com/latest/reels_composer/?asset_id=999999"

        def __init__(self) -> None:
            self.context = MagicMock()
            self.context.cookies.return_value = [{"name": "c_user", "value": "111111"}]

        def evaluate(self, script: str) -> Any:
            return {"scope_name": "Wrong Page", "scope_id": "999999", "ui_name": "Wrong Page"}

        def screenshot(self, path: str) -> None:
            pass

    uploader._page = FakeRealPage()  # type: ignore[assignment]
    uploader._click_blue_publish_button = MagicMock()

    with pytest.raises(RuntimeError, match="Page ID mismatch|HARD GUARD TRIGGERED"):
        uploader._step_publish_confirm(
            page_target="123456",
            page_name="Correct Page",
            caption="test",
        )

    # Publish button must NEVER be clicked when pre-publish guard triggers
    assert uploader._click_blue_publish_button.called is False


def test_hard_guard_1_pre_publish_gate_stops_on_personal_profile() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakeRealPage:
        url = "https://business.facebook.com/latest/reels_composer/?asset_id=111111"

        def __init__(self) -> None:
            self.context = MagicMock()
            self.context.cookies.return_value = [{"name": "c_user", "value": "111111"}]

        def evaluate(self, script: str) -> Any:
            # scope_id matches c_user -> personal profile!
            return {"scope_name": "Personal Name", "scope_id": "111111", "ui_name": "Personal Name"}

        def screenshot(self, path: str) -> None:
            pass

    uploader._page = FakeRealPage()  # type: ignore[assignment]
    uploader._click_blue_publish_button = MagicMock()

    with pytest.raises(RuntimeError, match="Personal Profile"):
        uploader._step_publish_confirm(
            page_target="123456",
            page_name="Target Fanpage",
            caption="test",
        )

    assert uploader._click_blue_publish_button.called is False


def test_hard_guard_2_input_integrity_missing_page_target(tmp_path: Path) -> None:
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"content")
    uploader = FacebookManifestUploader(str(tmp_path / "profile"))

    res = uploader.upload(str(video_path), {"page_name": "Target Page", "caption": "test"})
    assert res["ok"] is False
    assert "Facebook Page Target is required" in res["error"]


def test_hard_guard_2_input_integrity_missing_page_name(tmp_path: Path) -> None:
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"content")
    uploader = FacebookManifestUploader(str(tmp_path / "profile"))

    res = uploader.upload(str(video_path), {"page_target": "123456", "caption": "test"})
    assert res["ok"] is False
    assert "Facebook Page Name is required" in res["error"]


def test_hard_guard_3_fail_closed_profile_switch_failure() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakePage:
        url = "https://www.facebook.com"
        def screenshot(self, path: str) -> None: pass

    uploader._page = FakePage()  # type: ignore[assignment]
    uploader._switch_fb_profile_if_needed = MagicMock(return_value=False)  # type: ignore[method-assign]
    # A live session whose switcher menu failed is HARD GUARD 3; a dead
    # session gets the explicit "logged out" error instead.
    uploader._verify_fb_session = MagicMock(return_value=True)  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="Failed to switch Facebook profile"):
        uploader._navigate_composer(page_target="123456", page_name="Target Page")


def test_hard_guard_4_fail_closed_no_soft_fallback() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakePage:
        url = "https://business.facebook.com/latest/reels_composer/?asset_id=123456"

        def __init__(self) -> None:
            self.context = MagicMock()
            self.context.cookies.return_value = []

        def evaluate(self, script: str) -> Any:
            # Cannot extract scope_id or scope_name or ui_name
            return {"scope_name": None, "scope_id": None, "ui_name": None}

        def screenshot(self, path: str) -> None: pass

    uploader._page = FakePage()  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="Cannot reliably verify active Facebook Page identity"):
        uploader._assert_target_page_active(page_target="123456", page_name="Target Page", stage="test")


def test_hard_guard_5_clean_composer_fallback_aborts_on_page_mismatch() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakePage:
        url = "https://business.facebook.com/latest/reels_composer/"

        def __init__(self) -> None:
            self.context = MagicMock()
            self.context.cookies.return_value = [{"name": "c_user", "value": "111111"}]

        def goto(self, url: str, **kw: Any) -> None: pass
        def screenshot(self, path: str) -> None: pass

        def evaluate(self, script: str) -> Any:
            # Active composer opened Wrong Page
            return {"scope_name": "Wrong Page", "scope_id": "999999", "ui_name": "Wrong Page"}

    uploader._page = FakePage()  # type: ignore[assignment]
    uploader._wait_page_load = MagicMock()  # type: ignore[method-assign]
    uploader._switch_fb_profile_if_needed = MagicMock(return_value=True)  # type: ignore[method-assign]
    uploader._find_button = MagicMock(return_value=MagicMock())  # type: ignore[method-assign]

    # When composer opens wrong page, Hard Guard must trigger and abort
    with pytest.raises(RuntimeError, match="Page Name mismatch|HARD GUARD TRIGGERED"):
        uploader._navigate_composer(page_target="123456", page_name="Target Page")


def test_hard_guard_6_multi_source_extraction_reversed_key_order() -> None:
    uploader = FacebookManifestUploader("profile")

    script_content = '{"current_scope":{"scope_name":"My Fanpage","scope_id":"61570011223344"}}'

    class FakeScriptPage:
        def evaluate(self, js_code: str) -> Any:
            # Test JS snippet execution logic in Python simulation
            import json, re
            t = script_content
            scope_id = None
            scope_name = None
            mId = re.search(r'"scope_id"\s*:\s*"(\d+)"', t)
            if mId: scope_id = mId.group(1)
            mName = re.search(r'"scope_name"\s*:\s*"((?:\\.|[^"\\])+)"', t)
            if mName: scope_name = mName.group(1)
            return {"scope_name": scope_name, "scope_id": scope_id, "ui_name": None}

    uploader._page = FakeScriptPage()  # type: ignore[assignment]
    res = uploader._get_active_composer_page()
    assert res["scope_id"] == "61570011223344"
    assert res["scope_name"] == "My Fanpage"


def test_hard_guard_7_ai_gate1_hard_enforcement(tmp_path: Path) -> None:
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"content")
    uploader = FacebookManifestUploader(str(tmp_path / "profile"))

    uploader._ensure_page = MagicMock()  # type: ignore[method-assign]
    uploader._step_navigate_composer = MagicMock()  # type: ignore[method-assign]
    uploader._disconnect = MagicMock()  # type: ignore[method-assign]

    class FakePage:
        url = "https://business.facebook.com"
        def inner_text(self, *a: Any, **kw: Any) -> str: return "page text"
        def screenshot(self, path: str) -> None: pass

    uploader._page = FakePage()  # type: ignore[assignment]

    # AI Sentinel detects channel mismatch with confidence 0.95
    uploader.ai_verify_channel = MagicMock(return_value={  # type: ignore[method-assign]
        "matched": False,
        "detected_channel": "Wrong Personal Profile",
        "confidence": 0.95,
    })

    res = uploader.upload(str(video_path), {
        "page_target": "123456",
        "page_name": "Target Page",
        "caption": "test",
    })

    assert res["ok"] is False
    assert "HARD GUARD 7 TRIGGERED" in res["error"]
    assert "AI Gate 1 Sentinel detected channel mismatch" in res["error"]
