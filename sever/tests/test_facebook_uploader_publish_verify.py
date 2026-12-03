from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from sever.upload_queue.facebook_uploader import FacebookManifestUploader


def test_click_publish_confirmation_popup_detects_scheduled_and_returns_url() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakePage:
        url = "https://business.facebook.com/latest/reels_composer/?asset_id=61565768766719"

        def evaluate(self, script: str) -> bool:
            if "đã được lên lịch" in script:
                return True
            return False

    page = FakePage()
    def fake_find(label: str) -> Any:
        class Btn:
            def is_visible(self) -> bool: return True
            def click(self) -> None: page.url = "https://business.facebook.com/latest/posts/scheduled_posts?asset_id=61565768766719"
        return Btn()

    uploader._page = page  # type: ignore[assignment]
    uploader._find_button = fake_find  # type: ignore[method-assign]
    uploader._confirm_story_share_dialog = lambda *a: False  # type: ignore[method-assign]

    res = uploader._click_publish_confirmation_popup()
    assert res == page.url


def test_click_publish_confirmation_popup_detects_processing_and_returns_url() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakePage:
        url = "https://business.facebook.com/latest/reels_composer/?asset_id=61565768766719"

        def evaluate(self, script: str) -> bool:
            if "đang xử lý thước phim" in script:
                return True
            return False

    page = FakePage()
    def fake_find(label: str) -> Any:
        class Btn:
            def is_visible(self) -> bool: return True
            def click(self) -> None: page.url = "https://business.facebook.com/latest/posts/published_posts?asset_id=61565768766719"
        return Btn()

    uploader._page = page  # type: ignore[assignment]
    uploader._find_button = fake_find  # type: ignore[method-assign]
    uploader._confirm_story_share_dialog = lambda *a: False  # type: ignore[method-assign]

    res = uploader._click_publish_confirmation_popup()
    assert res == page.url


def test_wait_publish_success_returns_url_on_schedule_dialog() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakeBtn:
        def __init__(self, label: str) -> None:
            self.label = label
            self.clicked = False

        def is_visible(self) -> bool:
            return True

        def click(self) -> None:
            self.clicked = True

    btn = FakeBtn("Xong")

    class FakePage:
        url = "https://business.facebook.com/latest/reels_composer/?asset_id=61565768766719"

        def evaluate(self, script: str) -> str | None:
            if "đã được lên lịch" in script:
                return "success"
            return None

    uploader._page = FakePage()  # type: ignore[assignment]
    uploader._extract_post_url = lambda target: None  # type: ignore[method-assign]
    uploader._find_button = lambda *labels: btn  # type: ignore[method-assign]
    uploader._confirm_story_share_dialog = lambda *a: False  # type: ignore[method-assign]

    res = uploader._wait_publish_success("61565768766719", timeout_seconds=2)
    assert res == FakePage.url
    assert btn.clicked is True


def test_step_publish_confirm_scheduled_does_not_scrape_wall() -> None:
    uploader = FacebookManifestUploader("profile")
    wall_scraped = False

    def fake_verify_wall(target: str, caption: str) -> str | None:
        nonlocal wall_scraped
        wall_scraped = True
        return None

    uploader._click_blue_publish_button = lambda: True  # type: ignore[method-assign]
    uploader._click_publish_confirmation_popup = lambda: None  # type: ignore[method-assign]
    uploader._wait_publish_success = lambda target, timeout_seconds: None  # type: ignore[method-assign]
    uploader._dismiss_processing_notification = lambda: None  # type: ignore[method-assign]
    uploader._verify_published_on_wall = fake_verify_wall  # type: ignore[method-assign]
    uploader._page = None  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="could not be verified"):
        uploader._step_publish_confirm(
            page_target="61565768766719",
            caption="Sample caption",
            privacy="schedule",
            scheduled_time="18:00",
        )

    assert wall_scraped is False


def test_step_publish_confirm_scheduled_maps_composer_url_to_scheduled_posts() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakePage:
        url = "https://business.facebook.com/latest/reels_composer/?asset_id=61565768766719"

    uploader._page = FakePage()  # type: ignore[assignment]
    uploader._click_blue_publish_button = lambda: True  # type: ignore[method-assign]
    uploader._click_publish_confirmation_popup = lambda: FakePage.url  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="could not be verified"):
        uploader._step_publish_confirm(
            page_target="61565768766719",
            caption="Sample caption",
            privacy="schedule",
            scheduled_time="18:00",
        )


def test_step_publish_confirm_detects_composer_accepted_dialog_before_wall() -> None:
    uploader = FacebookManifestUploader("profile")
    wall_scraped = False

    def fake_verify_wall(target: str, caption: str) -> str | None:
        nonlocal wall_scraped
        wall_scraped = True
        return None

    class FakePage:
        url = "https://business.facebook.com/latest/reels_composer/?asset_id=123"

        def evaluate(self, script: str) -> bool:
            if "đang xử lý thước phim" in script or "đã được lên lịch" in script:
                return True
            return False

    uploader._page = FakePage()  # type: ignore[assignment]
    uploader._click_blue_publish_button = lambda: True  # type: ignore[method-assign]
    uploader._click_publish_confirmation_popup = lambda: None  # type: ignore[method-assign]
    uploader._wait_publish_success = lambda target, timeout_seconds: None  # type: ignore[method-assign]
    uploader._dismiss_processing_notification = lambda: None  # type: ignore[method-assign]
    uploader._extract_post_url = lambda target: None  # type: ignore[method-assign]
    uploader._verify_published_on_wall = fake_verify_wall  # type: ignore[method-assign]

    res = uploader._step_publish_confirm(page_target="123", caption="Test caption")
    assert res == FakePage.url
    assert wall_scraped is False


def test_fallback_verify_wall_matches_recent_post() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakeWallPage:
        url = "https://www.facebook.com/123"

        def evaluate(self, script: str, arg: Any = None) -> dict[str, Any]:
            return {"ok": True, "url": "https://www.facebook.com/reel/999888777?s=xyz"}

    uploader._page = FakeWallPage()  # type: ignore[assignment]

    verified = uploader._fallback_verify_wall("123", "Video title\u200b with zero-width space")
    assert verified == "https://www.facebook.com/reel/999888777"


def test_verify_published_on_wall_extracts_reel_url() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakeWallPage:
        def __init__(self) -> None:
            self.visited: list[str] = []

        def goto(self, url: str, timeout: int = 0, wait_until: str = "") -> None:
            self.visited.append(url)

        def evaluate(self, script: str, arg: Any = None) -> Any:
            if "scrollBy" in script:
                return None
            return [True, "https://www.facebook.com/reel/1122334455?s=share"]

    fake_page = FakeWallPage()
    uploader._page = fake_page  # type: ignore[assignment]
    uploader._dismiss_all_popups = lambda: None  # type: ignore[method-assign]

    caption = "Thước phim mới\u200b cực hấp dẫn\ufeff #trend"
    verified = uploader._verify_published_on_wall("fanpage123", caption)

    assert verified == "https://www.facebook.com/reel/1122334455"
    assert "https://www.facebook.com/fanpage123/reels/" in fake_page.visited[0]


def test_scheduled_row_verification_rejects_unrelated_processing() -> None:
    source = Path(__file__).resolve().parents[1] / "upload_queue" / "facebook_uploader.py"
    scripts = re.findall(r'self\._page\.evaluate\("""(\(args\) => \{.*?\})""", \{"key": key, "target_date": target_date_str, "target_time": target_time_str\}\)', source.read_text(encoding="utf-8"), re.S)
    assert len(scripts) == 2
    rows = [
        "đang xử lý 14 tháng 11 10:00 unrelated video",
        "video chính xác 14 tháng 11 11:00",
        "video chính xác 15 tháng 11 10:00",
        "video chính xác 14 tháng 11 10:00 đang xử lý",
    ]
    args = {"key": "video chính xác", "target_date": "14 Tháng 11", "target_time": "10:00"}
    for script in scripts:
        js = "const fn = " + script + "; const args = " + json.dumps(args) + "; const rows = " + json.dumps(rows) + "; for (const text of rows) { global.document = {querySelectorAll: () => [{innerText: text}]}; console.log(fn(args)); }"
        result = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True)
        assert result.stdout.splitlines() == ["false", "false", "false", "true"]


def test_verify_scheduled_posts_returns_scheduled_posts_url() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakeSchedPage:
        def __init__(self) -> None:
            self.visited: list[str] = []

        def goto(self, url: str, timeout: int = 0, wait_until: str = "") -> None:
            self.visited.append(url)

        def evaluate(self, script: str, arg: Any = None) -> Any:
            return True

    fake_page = FakeSchedPage()
    uploader._page = fake_page  # type: ignore[assignment]
    uploader._dismiss_all_popups = lambda: None  # type: ignore[method-assign]
    uploader._active_scheduled_time = "2026-11-14T10:00:00+07:00"

    sched_url = uploader._verify_scheduled_posts("61565768766719", "Caption here")
    assert sched_url == "https://business.facebook.com/latest/posts/scheduled_posts?asset_id=61565768766719"
    assert "scheduled_posts?asset_id=61565768766719" in fake_page.visited[0]


def test_step_publish_confirm_refuses_double_click_on_replay() -> None:
    uploader = FacebookManifestUploader("profile")
    clicks = 0
    def fake_click() -> bool:
        nonlocal clicks
        clicks += 1
        return True
    uploader._assert_target_page_active = lambda *a, **kw: None  # type: ignore[method-assign]
    uploader._click_blue_publish_button = fake_click  # type: ignore[method-assign]
    uploader._click_publish_confirmation_popup = lambda: (_ for _ in ()).throw(RuntimeError("popup timeout"))  # type: ignore[method-assign]
    uploader._publish_clicked_for_current_upload = False
    with pytest.raises(RuntimeError, match="popup timeout"):
        uploader._step_publish_confirm("123", "cap", privacy="schedule", scheduled_time="2026-12-05T10:00:00+07:00")
    with pytest.raises(RuntimeError, match="already clicked"):
        uploader._step_publish_confirm("123", "cap", privacy="schedule", scheduled_time="2026-12-05T10:00:00+07:00")
    assert clicks == 1


def test_video_already_uploaded_public_ignores_slot_rows_without_caption_match() -> None:
    uploader = FacebookManifestUploader("profile")
    class FakePage:
        def goto(self, *a: Any, **kw: Any) -> None: pass
        def evaluate(self, script: str, arg: Any = None) -> Any:
            return {"captionHit": 0, "slotRows": 3} if isinstance(arg, dict) else False
    uploader._page = FakePage()  # type: ignore[assignment]
    uploader._dismiss_all_popups = lambda: None  # type: ignore[method-assign]
    uploader._navigate_composer = lambda *a, **kw: None  # type: ignore[method-assign]
    uploader._active_privacy = "public"
    uploader._active_scheduled_time = None
    assert uploader._video_already_uploaded("123", "Video moi chua tung dang") is None
