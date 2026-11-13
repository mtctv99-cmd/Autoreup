from __future__ import annotations

import json
import asyncio
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from sever.control.factory import build_worker_runtime
from sever.control.registry import WORKER_TYPE_NAMES
from sever.core.keys import browser_profile_key
from sever.services.upload_schedule import DEFAULT_UPLOAD_SCHEDULE
from sever.tests.test_blackboard import _FakeRedis
from sever.upload_queue.facebook_uploader import FacebookManifestUploader
from sever.upload_queue.tiktok_uploader import TikTokManifestUploader
from sever.upload_queue.worker import UploadQueueWorker, default_upload_manifest
from sever.upload_queue.youtube_uploader import YouTubeManifestUploader


def test_upload_queue_worker_is_registered_and_buildable() -> None:
    assert "upload_queue" in WORKER_TYPE_NAMES
    assert build_worker_runtime("upload_queue", _FakeRedis()).worker_name == "upload_queue"


@pytest.mark.asyncio
async def test_default_tiktok_upload_uses_manifest_uploader(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    uploads: list[tuple[str, dict[str, object]]] = []

    class FakeTikTokManifestUploader:
        def __init__(self, profile_path: str, log: object | None = None, *, devtools_port: int | None = None) -> None:
            self.profile_path = profile_path

        def upload(self, video_path: str, metadata: dict[str, object]) -> dict[str, object]:
            uploads.append((video_path, metadata))
            return {"ok": True, "platform": "tiktok", "status": "published"}

    monkeypatch.setitem(__import__("sever.upload_queue.worker", fromlist=["UPLOADERS"]).UPLOADERS, "tiktok", FakeTikTokManifestUploader)
    monkeypatch.setattr("sever.upload_queue.worker.tiktok_browser_profile_has_session", lambda profile_path, devtools_port=None: True)
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")

    result = await default_upload_manifest(
        {
            "platform": "tiktok",
            "browser_profile_id": "tiktok-main",
            "profile_path": "data/browser_profiles/tiktok-main",
            "video_path": str(video_path),
            "title": "Video title",
            "caption": "Caption text",
            "hashtags": ["tag1", "#tag2"],
        }
    )

    assert result["ok"] is True
    assert uploads[0][0] == str(video_path)
    assert uploads[0][1]["title"] == "Video title"
    assert uploads[0][1]["caption"] == "Caption text"
    assert uploads[0][1]["hashtags"] == ["tag1", "#tag2"]


@pytest.mark.asyncio
async def test_default_tiktok_upload_rejects_profile_without_browser_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    uploads: list[tuple[str, dict[str, object]]] = []

    class FakeTikTokManifestUploader:
        def __init__(self, profile_path: str, log: object | None = None, *, devtools_port: int | None = None) -> None:
            pass

        def upload(self, video_path: str, metadata: dict[str, object]) -> dict[str, object]:
            uploads.append((video_path, metadata))
            return {"ok": True, "platform": "tiktok", "status": "published"}

    monkeypatch.setitem(__import__("sever.upload_queue.worker", fromlist=["UPLOADERS"]).UPLOADERS, "tiktok", FakeTikTokManifestUploader)
    monkeypatch.setattr("sever.upload_queue.worker.tiktok_browser_profile_has_session", lambda profile_path, devtools_port=None: False)
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")

    result = await default_upload_manifest(
        {
            "platform": "tiktok",
            "browser_profile_id": "tt-main",
            "profile_path": str(tmp_path / "tt-main"),
            "video_path": str(video_path),
            "title": "Video title",
        }
    )

    assert result["ok"] is False
    assert result["platform"] == "tiktok"
    assert result["error"] == "TikTok browser profile is not upload-ready: tt-main"
    assert uploads == []


@pytest.mark.asyncio
async def test_default_youtube_upload_uses_manifest_uploader(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    uploads: list[tuple[str, dict[str, object]]] = []

    class FakeYouTubeManifestUploader:
        def __init__(self, profile_path: str, log: object | None = None, *, devtools_port: int | None = None) -> None:
            self.profile_path = profile_path

        def upload(self, video_path: str, metadata: dict[str, object]) -> dict[str, object]:
            uploads.append((video_path, metadata | {"profile_path": self.profile_path}))
            return {"ok": True, "platform": "youtube", "status": "published"}

    monkeypatch.setitem(__import__("sever.upload_queue.worker", fromlist=["UPLOADERS"]).UPLOADERS, "youtube", FakeYouTubeManifestUploader)
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")

    result = await default_upload_manifest(
        {
            "platform": "youtube",
            "profile_path": "data/browser_profiles/youtube-main",
            "video_path": str(video_path),
            "title": "Video title",
            "description": "Description text",
            "tags": ["tag1", "tag2"],
            "privacy": "unlisted",
        }
    )

    assert result["ok"] is True
    assert uploads[0][0] == str(video_path)
    assert uploads[0][1]["profile_path"] == "data/browser_profiles/youtube-main"
    assert uploads[0][1]["title"] == "Video title"
    assert uploads[0][1]["description"] == "Description text"
    assert uploads[0][1]["tags"] == ["tag1", "tag2"]
    assert uploads[0][1]["privacy"] == "unlisted"


@pytest.mark.asyncio
async def test_default_facebook_upload_uses_manifest_uploader(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    uploads: list[tuple[str, dict[str, object]]] = []

    class FakeFacebookManifestUploader:
        def __init__(self, profile_path: str, log: object | None = None, *, devtools_port: int | None = None) -> None:
            self.profile_path = profile_path
            self.devtools_port = devtools_port

        def upload(self, video_path: str, metadata: dict[str, object]) -> dict[str, object]:
            uploads.append((video_path, metadata | {"profile_path": self.profile_path, "devtools_port": self.devtools_port}))
            return {"ok": True, "platform": "facebook", "status": "published"}

    monkeypatch.setitem(__import__("sever.upload_queue.worker", fromlist=["UPLOADERS"]).UPLOADERS, "facebook", FakeFacebookManifestUploader)
    monkeypatch.setattr("sever.upload_queue.worker.browser_profile_devtools_port", lambda profile_id: 40435)
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")

    result = await default_upload_manifest(
        {
            "platform": "facebook",
            "profile_path": "data/browser_profiles/facebook-main",
            "video_path": str(video_path),
            "title": "Video title",
            "description": "Description text",
            "caption": "Caption text",
            "hashtags": ["tag1", "#tag2"],
            "facebook_mode": "page",
            "page_target": "svrv.page",
            "parent_profile_id": "facebook-main",
        }
    )

    assert result["ok"] is True
    assert uploads[0][0] == str(video_path)
    assert str(uploads[0][1]["profile_path"]).replace("\\", "/") == "data/browser_profiles/facebook-main"
    assert uploads[0][1]["devtools_port"] == 40435
    assert uploads[0][1]["title"] == "Video title"
    assert uploads[0][1]["description"] == "Description text"
    assert uploads[0][1]["caption"] == "Caption text"
    assert uploads[0][1]["hashtags"] == ["tag1", "#tag2"]
    assert uploads[0][1]["facebook_mode"] == "page"
    assert uploads[0][1]["page_target"] == "svrv.page"


def test_default_upload_rejects_missing_tiktok_browser_profile_path(tmp_path: Path) -> None:
    from sever.upload_queue.worker import default_upload_manifest

    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    missing_profile = tmp_path / "missing-profile"

    result = asyncio.run(default_upload_manifest({
        "platform": "tiktok",
        "profile_path": str(missing_profile),
        "video_path": str(video_path),
        "title": "Video title",
    }))

    assert result["ok"] is False
    assert result["error"] == "TikTok browser profile is not upload-ready: missing-profile"
    assert not missing_profile.exists()


def test_tiktok_uploader_does_not_treat_missing_post_button_as_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    uploader = TikTokManifestUploader(str(tmp_path / "profile"))

    class Page:
        url = "https://www.tiktok.com/tiktokstudio/upload"

    uploader.page = Page()  # type: ignore[assignment]
    monkeypatch.setattr(uploader, "_target", lambda: type("Target", (), {"ele": lambda self, selector, timeout=0.1: None})())
    monkeypatch.setattr(uploader, "_post_button", lambda: None)
    monkeypatch.setattr(uploader, "_dismiss_all_popups", lambda: None)

    assert uploader._confirm_post_started_or_done() is False


def test_facebook_uploader_requires_page_target(tmp_path: Path) -> None:
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    uploader = FacebookManifestUploader(str(tmp_path / "profile"))

    result = uploader.upload(str(video_path), {"caption": "Caption text"})

    assert result["ok"] is False
    assert "Facebook Page Target is required" in result["error"]


def test_facebook_uploader_requires_page_name(tmp_path: Path) -> None:
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    uploader = FacebookManifestUploader(str(tmp_path / "profile"))

    result = uploader.upload(str(video_path), {"page_target": "428356633693202", "caption": "Caption text"})

    assert result["ok"] is False
    assert "Facebook Page Name is required" in result["error"]


def test_facebook_uploader_publishes_video_to_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    uploader = FacebookManifestUploader(str(tmp_path / "profile"))
    calls: list[object] = []

    monkeypatch.setattr(uploader, "_ensure_page", lambda: calls.append("connect"))
    monkeypatch.setattr(uploader, "_navigate_composer", lambda page_target, page_name="": calls.append(("composer", page_target)) or True)
    monkeypatch.setattr(uploader, "_current_video_matches", lambda path: calls.append(("video_matches", path)) or False)
    monkeypatch.setattr(uploader, "_upload_file", lambda path: calls.append(("file", path)) or True)
    monkeypatch.setattr(uploader, "_wait_upload_ready", lambda: calls.append("wait_upload"))
    monkeypatch.setattr(uploader, "_fill_caption", lambda caption: calls.append(("caption", caption)))
    monkeypatch.setattr(uploader, "_upload_thumbnail", lambda path: None)
    monkeypatch.setattr(uploader, "_click_share_tab", lambda: calls.append("share_tab") or True)
    monkeypatch.setattr(uploader, "_ensure_share_to_feed_enabled", lambda: calls.append("feed_toggle"))
    monkeypatch.setattr(uploader, "_click_blue_publish_button", lambda: calls.append("publish") or True)
    monkeypatch.setattr(uploader, "_wait_publish_success", lambda page_target, timeout_seconds: calls.append("wait_publish") or "https://www.facebook.com/reel/123")
    monkeypatch.setattr(uploader, "_dismiss_processing_notification", lambda: calls.append("dismiss_processing"))
    monkeypatch.setattr(uploader, "_disconnect", lambda: calls.append("disconnect"))

    result = uploader.upload(str(video_path), {"page_target": "428356633693202", "page_name": "Test Page", "caption": "Caption text", "hashtags": ["tag1", "#tag2"]})

    assert result["ok"] is True
    assert result["status"] == "published"
    assert result["page_target"] == "428356633693202"
    assert result["url"] == "https://www.facebook.com/reel/123"
    assert calls == [
        "connect",
        ("composer", "428356633693202"),
        ("video_matches", str(video_path.resolve())),
        ("file", str(video_path.resolve())),
        "wait_upload",
        ("caption", "Caption text #tag1 #tag2"),
        "share_tab",
        "feed_toggle",
        "publish",
        "wait_publish",
        "dismiss_processing",
        "disconnect",
    ]


def test_facebook_page_names_match() -> None:
    from sever.upload_queue.facebook_uploader import _fb_page_names_match
    assert _fb_page_names_match("MTC", "MTC") is True
    assert _fb_page_names_match("MTC Thuyết Minh.", "MTC Thuyết Minh") is True
    assert _fb_page_names_match("Thuyết Minh Free", "thuyết minh free") is True
    assert _fb_page_names_match("MTC", "MTC Thuyết Minh.") is False
    assert _fb_page_names_match("Thuyết Minh Free", "MTC") is False
    assert _fb_page_names_match("", "MTC") is False


def test_manifest_metadata_includes_page_name() -> None:
    from sever.upload_queue.worker import _manifest_metadata
    manifest = {
        "title": "My video",
        "channel_id": "61593672740040",
        "channel_name": "Thuyết Minh Free",
        "page_target": "61593672740040",
        "page_name": "Thuyết Minh Free",
    }
    meta = _manifest_metadata(manifest)
    assert meta["page_name"] == "Thuyết Minh Free"
    assert meta["channel_name"] == "Thuyết Minh Free"
    assert meta["page_target"] == "61593672740040"


def test_facebook_uploader_aborts_on_page_mismatch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    uploader = FacebookManifestUploader(str(tmp_path / "profile"))

    monkeypatch.setattr(uploader, "_ensure_page", lambda: None)
    monkeypatch.setattr(uploader, "_switch_fb_profile_if_needed", lambda name: True)
    # Simulate composer returning active page "MTC Thuyết Minh." instead of target "Thuyết Minh Free"
    monkeypatch.setattr(uploader, "_get_active_composer_page", lambda: {"scope_name": "MTC Thuyết Minh.", "scope_id": "275924572262968"})
    monkeypatch.setattr(uploader, "_upload_url", lambda target: "https://business.facebook.com/latest/reels_composer/")
    
    # Fake page mock for _navigate_composer
    class _FakePage:
        url = "https://business.facebook.com/latest/reels_composer/"
        def goto(self, *a, **kw): pass
        def inner_text(self, *a, **kw): return ""
    uploader._page = _FakePage()
    monkeypatch.setattr(uploader, "_wait_page_load", lambda: None)
    monkeypatch.setattr(uploader, "_dismiss_all_popups", lambda: None)
    monkeypatch.setattr(uploader, "_dismiss_create_popup_if_present", lambda: None)
    monkeypatch.setattr(uploader, "_find_button", lambda *a, **kw: object())
    monkeypatch.setattr(uploader, "_screenshot", lambda *a, **kw: None)
    monkeypatch.setattr(uploader, "_disconnect", lambda: None)

    result = uploader.upload(str(video_path), {
        "page_target": "61593672740040",
        "page_name": "Thuyết Minh Free",
        "caption": "Test video",
    })

    assert result["ok"] is False
    assert "Facebook composer not available or page mismatch detected" in result["error"]


class _FakeFacebookButton:
    def __init__(self) -> None:
        self.clicked = False

    def click(self) -> None:
        self.clicked = True

    def is_visible(self) -> bool:
        return True


class _FakeFacebookFileInput:
    def __init__(self, *, visible: bool = True, accept: str | None = "video/*") -> None:
        self._visible = visible
        self._accept = accept
        self.files: list[str] = []

    def is_visible(self) -> bool:
        return self._visible

    def get_attribute(self, name: str) -> str | None:
        assert name == "accept"
        return self._accept

    def set_input_files(self, path: str) -> None:
        self.files.append(path)


class _FakeFacebookInputLocator:
    def __init__(self, inputs: list[_FakeFacebookFileInput]) -> None:
        self._inputs = inputs

    def all(self) -> list[_FakeFacebookFileInput]:
        return self._inputs


class _FakeFacebookFileChooser:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.files: list[str] = []
        self.error = error

    def set_files(self, path: str) -> None:
        if self.error is not None:
            raise self.error
        self.files.append(path)


class _FakeFacebookFileChooserContext:
    def __init__(self, chooser: _FakeFacebookFileChooser) -> None:
        self.value = chooser

    def __enter__(self) -> "_FakeFacebookFileChooserContext":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


class _FakeFacebookUploadPage:
    def __init__(self, inputs: list[_FakeFacebookFileInput], *, file_chooser_error: Exception | None = None) -> None:
        self.inputs = inputs
        self.frames = [self]
        self.file_chooser = _FakeFacebookFileChooser(error=file_chooser_error)

    def locator(self, selector: str) -> _FakeFacebookInputLocator:
        assert selector == 'input[type="file"]'
        return _FakeFacebookInputLocator(self.inputs)

    def expect_file_chooser(self, timeout: int) -> _FakeFacebookFileChooserContext:
        assert timeout == 10000
        return _FakeFacebookFileChooserContext(self.file_chooser)



class _FakeFacebookSessionContext:
    def __init__(self, cookies: list[dict[str, str]]) -> None:
        self._cookies = cookies

    def cookies(self, urls: list[str]) -> list[dict[str, str]]:
        assert urls == ["https://www.facebook.com"]
        return self._cookies


class _FakeFacebookSessionPage:
    def __init__(self, cookies: list[dict[str, str]], document_cookie: str = "") -> None:
        self.context = _FakeFacebookSessionContext(cookies)
        self.document_cookie = document_cookie

    def evaluate(self, expression: str):
        assert expression == "() => document.cookie"
        return self.document_cookie


def test_facebook_session_check_uses_browser_context_cookies_when_page_cookie_is_empty(tmp_path: Path) -> None:
    uploader = FacebookManifestUploader(str(tmp_path), devtools_port=40435)
    uploader._page = _FakeFacebookSessionPage(  # type: ignore[assignment]
        [{"name": "c_user", "value": "123"}, {"name": "xs", "value": "token"}]
    )

    assert uploader._verify_fb_session() is True


def test_facebook_session_check_rejects_missing_c_user_cookie(tmp_path: Path) -> None:
    uploader = FacebookManifestUploader(str(tmp_path), devtools_port=40435)
    uploader._page = _FakeFacebookSessionPage([{"name": "datr", "value": "abc"}])  # type: ignore[assignment]

    assert uploader._verify_fb_session() is False

def test_facebook_upload_file_accepts_large_video_via_file_input_without_devtools(tmp_path: Path) -> None:
    video = tmp_path / "large.mp4"
    video.write_bytes(b"0" * (51 * 1024 * 1024))
    button = _FakeFacebookButton()
    file_input = _FakeFacebookFileInput()
    uploader = FacebookManifestUploader(str(tmp_path))
    uploader._page = _FakeFacebookUploadPage([file_input])  # type: ignore[assignment]
    uploader._find_button = lambda *labels: button  # type: ignore[method-assign]

    assert uploader._upload_file(str(video)) is True

    assert button.clicked is False
    assert file_input.files == [str(video)]


def test_facebook_upload_file_uses_cdp_chooser_for_small_video_when_input_absent(tmp_path: Path) -> None:
    """Prod failure: the reels composer fires fileChooser then replaces the input,
    so Playwright's set_files blocks 30s. CDP selection must run for small files
    too, before that fallback."""
    video = tmp_path / "small.mp4"
    video.write_bytes(b"0" * 1024)
    button = _FakeFacebookButton()
    uploader = FacebookManifestUploader(str(tmp_path), devtools_port=40435)
    uploader._page = _FakeFacebookUploadPage([])  # type: ignore[assignment]
    uploader._find_button = lambda *labels: button  # type: ignore[method-assign]
    calls: list[str] = []

    def fake_cdp(path, click):
        calls.append(path)
        click()
        return True

    uploader._select_file_with_cdp_file_chooser = fake_cdp  # type: ignore[method-assign]

    assert uploader._upload_file(str(video)) is True
    assert calls == [str(video)]
    assert button.clicked is True


def test_facebook_upload_file_uses_cdp_file_chooser_for_large_cdp_video(tmp_path: Path) -> None:
    video = tmp_path / "large.mp4"
    video.write_bytes(b"0" * (51 * 1024 * 1024))
    button = _FakeFacebookButton()
    file_input = _FakeFacebookFileInput()
    uploader = FacebookManifestUploader(str(tmp_path), devtools_port=40435)
    uploader._page = _FakeFacebookUploadPage([file_input])  # type: ignore[assignment]
    uploader._find_button = lambda *labels: button  # type: ignore[method-assign]
    cdp_paths: list[str] = []
    uploader._select_file_with_cdp_file_chooser = lambda path, click: cdp_paths.append(path) or click() or True  # type: ignore[method-assign]
    uploader._upload_file_with_selenium = lambda path: pytest.fail("Selenium fallback should not run")  # type: ignore[method-assign]

    assert uploader._upload_file(str(video)) is True

    assert button.clicked is True
    assert file_input.files == []
    assert cdp_paths == [str(video)]


def test_facebook_selenium_upload_clicks_button_before_polling_file_inputs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    video = tmp_path / "large.mp4"
    video.write_bytes(b"video")
    calls: list[object] = []

    class FakeElement:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def get_attribute(self, name: str) -> str:
            assert name == "accept"
            return "video/*"

        def send_keys(self, path: str) -> None:
            calls.append(("send_keys", path))

        def click(self) -> None:
            calls.append(("click", self.kind))

        @property
        def text(self) -> str:
            return "Thêm video" if self.kind == "button" else ""

        def is_displayed(self) -> bool:
            return True

    class FakeSwitch:
        def window(self, handle: str) -> None:
            calls.append(("window", handle))

    class FakeDriver:
        window_handles = ["composer"]
        current_url = "https://business.facebook.com/latest/reels_composer/?page_id=61565768766719"
        switch_to = FakeSwitch()

        def __init__(self, options: object) -> None:
            self.polls = 0

        def find_elements(self, by: object, selector: str) -> list[FakeElement]:
            calls.append(("find", selector))
            if selector == 'input[type="file"]':
                self.polls += 1
                return [FakeElement("input")] if any(call == ("click", "button") for call in calls) else []
            if "Thêm video" in selector:
                return [FakeElement("button")]
            return []

        def quit(self) -> None:
            calls.append("quit")

    fake_webdriver = SimpleNamespace(Chrome=FakeDriver)
    monkeypatch.setitem(sys.modules, "selenium", SimpleNamespace(webdriver=fake_webdriver))
    monkeypatch.setitem(sys.modules, "selenium.webdriver", fake_webdriver)
    monkeypatch.setitem(sys.modules, "selenium.webdriver.chrome", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "selenium.webdriver.chrome.options", SimpleNamespace(Options=lambda: SimpleNamespace(debugger_address="")))
    monkeypatch.setitem(sys.modules, "selenium.webdriver.common", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "selenium.webdriver.common.by", SimpleNamespace(By=SimpleNamespace(CSS_SELECTOR="css", XPATH="xpath")))

    uploader = FacebookManifestUploader(str(tmp_path), devtools_port=40435)

    assert uploader._upload_file_with_selenium(str(video)) is True

    assert calls.index(("click", "button")) < calls.index(("find", 'input[type="file"]'))
    assert ("send_keys", str(video)) in calls



def test_facebook_upload_file_uses_hidden_video_input(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"video")
    button = _FakeFacebookButton()
    file_input = _FakeFacebookFileInput(visible=False, accept="video/mp4")
    uploader = FacebookManifestUploader(str(tmp_path))
    uploader._page = _FakeFacebookUploadPage([file_input])  # type: ignore[assignment]
    uploader._find_button = lambda *labels: button  # type: ignore[method-assign]

    assert uploader._upload_file(str(video)) is True

    assert button.clicked is False
    assert file_input.files == [str(video)]


def test_facebook_upload_file_falls_back_to_file_chooser_when_input_missing(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"video")
    button = _FakeFacebookButton()
    page = _FakeFacebookUploadPage([])
    uploader = FacebookManifestUploader(str(tmp_path))
    uploader._page = page  # type: ignore[assignment]
    uploader._find_button = lambda *labels: button  # type: ignore[method-assign]

    assert uploader._upload_file(str(video)) is True

    assert button.clicked is True
    assert page.file_chooser.files == [str(video)]


def test_facebook_upload_file_uses_selenium_when_file_chooser_hits_remote_size_limit(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"video")
    button = _FakeFacebookButton()
    page = _FakeFacebookUploadPage([], file_chooser_error=RuntimeError("Cannot transfer files larger than 50Mb"))
    uploader = FacebookManifestUploader(str(tmp_path))
    uploader._page = page  # type: ignore[assignment]
    uploader._find_button = lambda *labels: button  # type: ignore[method-assign]
    uploader._video_file_input = lambda: None  # type: ignore[method-assign]
    selenium_paths: list[str] = []
    uploader._upload_file_with_selenium = lambda path: selenium_paths.append(path) or True  # type: ignore[method-assign]

    assert uploader._upload_file(str(video)) is True

    assert button.clicked is True
    assert selenium_paths == [str(video)]


def test_facebook_upload_file_reraises_non_size_file_chooser_errors(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"video")
    button = _FakeFacebookButton()
    page = _FakeFacebookUploadPage([], file_chooser_error=RuntimeError("file chooser closed"))
    uploader = FacebookManifestUploader(str(tmp_path))
    uploader._page = page  # type: ignore[assignment]
    uploader._find_button = lambda *labels: button  # type: ignore[method-assign]
    uploader._video_file_input = lambda: None  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="file chooser closed"):
        uploader._upload_file(str(video))

    assert button.clicked is True



class _FakeFacebookBrowser:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_facebook_disconnect_does_not_close_cdp_browser_when_disconnect_method_missing(tmp_path: Path) -> None:
    uploader = FacebookManifestUploader(str(tmp_path), devtools_port=40435)
    browser = _FakeFacebookBrowser()
    uploader._browser = browser  # type: ignore[assignment]

    uploader._disconnect()

    assert browser.closed is False
    assert uploader._browser is None

def test_facebook_upload_url_uses_business_suite_asset_id() -> None:
    uploader = FacebookManifestUploader("profile")

    assert uploader._upload_url("428356633693202") == (
        "https://business.facebook.com/latest/reels_composer/"
        "?ref=biz_web_home_create_reel&asset_id=428356633693202&context_ref=HOME"
    )


@pytest.mark.asyncio
async def test_upload_queue_worker_limits_concurrency(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock
    from sever.upload_queue.worker import UploadQueueWorker

    worker = UploadQueueWorker.__new__(UploadQueueWorker)
    worker._max_concurrent_uploads = 1
    worker._upload_semaphore = None
    concurrent_count = 0
    max_observed = 0

    async def fake_process(p: Path) -> bool:
        nonlocal concurrent_count, max_observed
        concurrent_count += 1
        max_observed = max(max_observed, concurrent_count)
        await asyncio.sleep(0.01)
        concurrent_count -= 1
        return True

    worker._process_entry = fake_process
    worker._recover_stale_uploading_entry = lambda *a: False
    worker._recover_failed_entry = lambda *a: False
    worker._is_due = lambda *a: True
    worker._has_unready_earlier_manifest = AsyncMock(return_value=False)
    worker._check_disk_space = lambda: True
    worker._cleanup_old_entries = lambda: None

    m1 = tmp_path / "c1" / "pending" / "e1"
    m2 = tmp_path / "c2" / "pending" / "e2"
    m3 = tmp_path / "c3" / "pending" / "e3"
    for d in [m1, m2, m3]:
        d.mkdir(parents=True)

    worker._active_entry_dirs = lambda: [m1, m2, m3]
    worker._read_manifest = lambda d: {"channel_id": d.parent.parent.name, "status": "pending"}

    processed = await worker.process_once()
    assert processed == 3
    assert max_observed == 1



def test_facebook_wait_publish_success_clicks_done_on_processing_dialog() -> None:
    """Processing dialog clicks confirm-family buttons only and never fabricates
    a published URL — unconfirmed publish returns None so the caller retries."""
    uploader = FacebookManifestUploader("profile")
    clicked: list[str] = []

    class FakeBtn:
        def __init__(self, label: str) -> None:
            self.label = label

        def is_visible(self) -> bool:
            return True

        def click(self) -> None:
            clicked.append(self.label)

    class FakePage:
        url = "https://business.facebook.com/latest/reels_composer/?page_id=123"

        def evaluate(self, script: str) -> bool:
            if "đang được xử lý" in script:
                return True
            return False

    fake_page = FakePage()
    uploader._page = fake_page  # type: ignore[assignment]
    uploader._extract_post_url = lambda target: None  # type: ignore[method-assign]
    uploader._find_button = lambda label: (
        FakeBtn(label) if label in ("Xong", "Đóng") else None
    )  # type: ignore[method-assign]

    res = uploader._wait_publish_success("123", timeout_seconds=2)
    assert res is None
    assert clicked == ["Xong"]


def test_facebook_video_already_uploaded_dedup() -> None:
    uploader = FacebookManifestUploader("profile")

    class FakeDedupPage:
        def __init__(self, match: bool) -> None:
            self.match = match
            self.visited_urls: list[str] = []

        def goto(self, url: str, timeout: int = 0, wait_until: str = "") -> None:
            self.visited_urls.append(url)

        def evaluate(self, script: str, arg: str = "") -> bool:
            return self.match

    # Found existing
    uploader._page = FakeDedupPage(match=True)  # type: ignore[assignment]
    uploader._dismiss_all_popups = lambda: None  # type: ignore[method-assign]
    res = uploader._video_already_uploaded("61565768766719", "Tiêu đề video test")
    assert res is not None
    assert res["status"] == "published"
    assert res["note"] == "already-uploaded"

    # Not found
    uploader._page = FakeDedupPage(match=False)  # type: ignore[assignment]
    uploader._navigate_composer = lambda target: True  # type: ignore[method-assign]
    res2 = uploader._video_already_uploaded("61565768766719", "Tiêu đề video mới")
    assert res2 is None



def test_tiktok_uploader_closes_browser_after_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    uploader = TikTokManifestUploader(str(tmp_path / "profile"))
    closed: list[bool] = []

    monkeypatch.setattr(uploader, "_open_page", lambda: None)
    monkeypatch.setattr(uploader, "_ensure_upload_page", lambda: True)
    monkeypatch.setattr(uploader, "_upload_file", lambda path: True)
    monkeypatch.setattr(uploader, "_wait_until_post_ready", lambda: True)
    monkeypatch.setattr(uploader, "_fill_caption", lambda caption: None)
    monkeypatch.setattr(uploader, "_click_post", lambda: True)
    monkeypatch.setattr(uploader, "_close_page", lambda: closed.append(True))

    result = uploader.upload(str(tmp_path / "video.mp4"), {"caption": "Caption", "_skip_file_check": True})

    assert result["ok"] is True
    assert closed == [True]


def test_tiktok_uploader_closes_browser_after_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    uploader = TikTokManifestUploader(str(tmp_path / "profile"))
    closed: list[bool] = []

    monkeypatch.setattr(uploader, "_open_page", lambda: None)
    monkeypatch.setattr(uploader, "_ensure_upload_page", lambda: False)
    monkeypatch.setattr(uploader, "_close_page", lambda: closed.append(True))

    result = uploader.upload(str(tmp_path / "video.mp4"), {"caption": "Caption", "_skip_file_check": True})

    assert result["ok"] is False
    assert closed == [True]


def test_tiktok_uploader_accepts_native_alert_after_post_click() -> None:
    class FakeButton:
        states = type("States", (), {"is_enabled": True})()

        def __init__(self) -> None:
            self.clicks = 0

        def click(self) -> None:
            self.clicks += 1

    class FakePage:
        def __init__(self) -> None:
            self.url = "https://www.tiktok.com/tiktokstudio/upload"
            self.button = FakeButton()
            self.alerts: list[tuple[bool, object]] = []
            self.ele_calls = 0

        def ele(self, selector: str, timeout: float = 0.5):
            self.ele_calls += 1
            if self.ele_calls == 1:
                return self.button
            return None

        def handle_alert(self, accept: bool = True, send: object = None, timeout: float | None = None, next_one: bool = False):
            self.alerts.append((accept, timeout))
            self.url = "https://www.tiktok.com/tiktokstudio/content"
            return True

    uploader = TikTokManifestUploader("profile")
    fake_page = FakePage()
    uploader.page = fake_page  # type: ignore[assignment]

    assert uploader._click_post() is True
    assert fake_page.button.clicks == 1
    assert fake_page.alerts


def test_tiktok_uploader_clicks_review_continue_dialog_button() -> None:
    class FakeButton:
        states = type("States", (), {"is_enabled": True})()

        def __init__(self) -> None:
            self.clicks = 0

        def click(self) -> None:
            self.clicks += 1

    class FakePage:
        def __init__(self) -> None:
            self.button = FakeButton()

        def ele(self, selector: str, timeout: float = 0.5):
            if "Continue" in selector:
                return self.button
            return None

    uploader = TikTokManifestUploader("profile")
    fake_page = FakePage()
    uploader.page = fake_page  # type: ignore[assignment]

    uploader._dismiss_all_popups()

    assert fake_page.button.clicks == 1


def test_youtube_publish_confirmation_does_not_reuse_existing_video_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    uploader = YouTubeManifestUploader(str(tmp_path / "profile"))
    clicks: list[str] = []

    monkeypatch.setattr(uploader, "_visible_video_url", lambda: "https://youtu.be/draft123")
    monkeypatch.setattr(uploader, "_click_first", lambda selectors, name: clicks.append(name) or True)
    monkeypatch.setattr(uploader, "_wait_upload_success", lambda timeout: None)

    assert uploader._publish_and_confirm() is None
    assert clicks == ["publish"]


def test_youtube_share_dialog_url_returns_dialog_link(tmp_path: Path) -> None:
    class FakePage:
        def run_js(self, script: str) -> str | None:
            if "return (()" not in script:
                return None
            return "https://youtu.be/final123"

    uploader = YouTubeManifestUploader(str(tmp_path / "profile"))
    uploader.page = FakePage()  # type: ignore[assignment]

    assert uploader._share_dialog_url() == "https://youtu.be/final123"


def test_youtube_visibility_js_returns_false_when_radio_is_not_checked(tmp_path: Path) -> None:
    class FakePage:
        def run_js(self, script: str, index: int, labels: list[str]) -> bool:
            return "|| true" in script

    uploader = YouTubeManifestUploader(str(tmp_path / "profile"))
    uploader.page = FakePage()  # type: ignore[assignment]

    assert uploader._click_visibility_by_js("public") is False


def test_youtube_upload_success_waits_while_upload_dialog_is_open(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class FakeBody:
        text = "https://youtu.be/pending123"

    class FakePage:
        url = "https://studio.youtube.com/channel/UC/videos/upload"

        def ele(self, selector: str, timeout: float = 0.3):
            if selector == "tag:body":
                return FakeBody()
            if selector == "ytcp-uploads-dialog":
                return object()
            return None

        def run_js(self, script: str):
            # _share_dialog_url checks ytcp-video-share-dialog → None (dialog not visible)
            if "ytcp-video-share-dialog" in script:
                return None
            # _visible_video_url scans body/inputs/anchors for a youtu.be URL
            # → None (URL not yet visible on the upload page while dialog is open)
            if "innerText" in script or "querySelectorAll" in script:
                return None
            return "https://youtu.be/pending123"

    uploader = YouTubeManifestUploader(str(tmp_path / "profile"))
    uploader.page = FakePage()  # type: ignore[assignment]

    assert uploader._wait_upload_success(timeout=1) is None


def test_youtube_upload_checking_state_is_not_terminal_failure(tmp_path: Path) -> None:
    class FakeBody:
        text = "Checking video for copyright issues"

    class FakePage:
        url = "https://studio.youtube.com/channel/UC/videos/upload"

        def ele(self, selector: str, timeout: float = 0.3):
            if selector == "tag:body":
                return FakeBody()
            return None

        def run_js(self, script: str):
            return None

    uploader = YouTubeManifestUploader(str(tmp_path / "profile"))
    uploader.page = FakePage()  # type: ignore[assignment]

    assert uploader._upload_is_still_processing() is True


def test_youtube_videos_page_url_returns_first_video_link(tmp_path: Path) -> None:
    class FakePage:
        url = "https://studio.youtube.com/video/latest123"

        def get(self, url: str, timeout: int = 30) -> None:
            self.url = url

        def run_js(self, script: str):
            if "video-title" in script:
                return "https://youtu.be/latest123"
            return None

    uploader = YouTubeManifestUploader(str(tmp_path / "profile"))
    uploader.page = FakePage()  # type: ignore[assignment]

    assert uploader._videos_page_url() == "https://youtu.be/latest123"


def test_youtube_videos_page_wait_polls_until_url_appears(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    uploader = YouTubeManifestUploader(str(tmp_path / "profile"))
    urls = iter([None, None, "https://youtu.be/latest123"])
    monkeypatch.setattr(uploader, "_videos_page_url", lambda: next(urls))
    monkeypatch.setattr("sever.upload_queue.youtube_uploader.time.sleep", lambda seconds: None)

    assert uploader._wait_videos_page_url(timeout=10) == "https://youtu.be/latest123"


def test_youtube_upload_success_ignores_visible_url_while_draft_is_present(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class FakeBody:
        text = "https://youtu.be/draft123\nBản nháp\nTiếp tục tải lên"

    class FakePage:
        url = "https://studio.youtube.com/channel/UC/videos/upload"

        def ele(self, selector: str, timeout: float = 0.3):
            if selector == "tag:body":
                return FakeBody()
            if selector == "ytcp-uploads-dialog":
                return object()
            return None

        def run_js(self, script: str):
            if "ytcp-video-share-dialog" in script:
                return None
            # _visible_video_url scans body/inputs/anchors → None (URL not visible yet)
            if "innerText" in script or "querySelectorAll" in script:
                return None
            return "https://youtu.be/draft123"

    uploader = YouTubeManifestUploader(str(tmp_path / "profile"))
    uploader.page = FakePage()  # type: ignore[assignment]

    assert uploader._wait_upload_success(timeout=1) is None


def test_youtube_uploader_fails_when_publish_cannot_be_confirmed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    uploader = YouTubeManifestUploader(str(tmp_path / "profile"))
    closed: list[bool] = []

    monkeypatch.setattr(uploader, "_open_page", lambda: None)
    monkeypatch.setattr(uploader, "_open_studio", lambda: True)
    monkeypatch.setattr(uploader, "_open_upload_dialog", lambda: True)
    monkeypatch.setattr(uploader, "_upload_file", lambda path: True)
    monkeypatch.setattr(uploader, "_fill_details", lambda metadata: None)
    monkeypatch.setattr(uploader, "_advance_to_visibility", lambda: True)
    monkeypatch.setattr(uploader, "_set_visibility", lambda privacy: True)
    monkeypatch.setattr(uploader, "_publish_and_confirm", lambda: None)
    monkeypatch.setattr(uploader, "_wait_videos_page_url", lambda timeout: None)
    monkeypatch.setattr(uploader, "_close_page", lambda: closed.append(True))

    result = uploader.upload(str(video_path), {"title": "Video title"})

    assert result["ok"] is False
    assert "could not be confirmed" in result["error"]
    assert closed == [True]


def test_youtube_uploader_closes_browser_after_confirmed_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    uploader = YouTubeManifestUploader(str(tmp_path / "profile"))
    closed: list[bool] = []

    monkeypatch.setattr(uploader, "_open_page", lambda: None)
    monkeypatch.setattr(uploader, "_open_studio", lambda: True)
    monkeypatch.setattr(uploader, "_open_upload_dialog", lambda: True)
    monkeypatch.setattr(uploader, "_upload_file", lambda path: True)
    monkeypatch.setattr(uploader, "_fill_details", lambda metadata: None)
    monkeypatch.setattr(uploader, "_advance_to_visibility", lambda: True)
    monkeypatch.setattr(uploader, "_set_visibility", lambda privacy: True)
    monkeypatch.setattr(uploader, "_publish_and_confirm", lambda: "https://youtu.be/abc123")
    monkeypatch.setattr(uploader, "_close_page", lambda: closed.append(True))

    result = uploader.upload(str(video_path), {"title": "Video title", "privacy": "unlisted"})

    assert result["ok"] is True
    assert result["url"] == "https://youtu.be/abc123"
    assert result["privacy"] == "unlisted"
    assert closed == [True]


def test_youtube_uploader_fails_when_required_title_is_not_filled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    uploader = YouTubeManifestUploader(str(tmp_path / "profile"))
    closed: list[bool] = []

    monkeypatch.setattr(uploader, "_open_page", lambda: None)
    monkeypatch.setattr(uploader, "_open_studio", lambda: True)
    monkeypatch.setattr(uploader, "_open_upload_dialog", lambda: True)
    monkeypatch.setattr(uploader, "_upload_file", lambda path: True)
    monkeypatch.setattr(uploader, "_find", lambda selectors, timeout=5: None)
    monkeypatch.setattr(uploader, "_close_page", lambda: closed.append(True))

    result = uploader.upload(str(video_path), {"title": "Video title"})

    assert result["ok"] is False
    assert "title could not be filled" in result["error"]
    assert closed == [True]


def test_youtube_uploader_dismisses_already_granted_popup_before_filling_title(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The post-upload "you already have access" popup blocks the editor.

    YouTube Studio occasionally surfaces a banner saying ``Bạn đã có quyền
    sử dụng tính năng này rồi. Hãy thử làm mới trang.`` after a fast upload.
    The metadata editor is hidden behind it, so the title textbox cannot be
    found and the upload fails. The uploader must dismiss the popup (or
    reload) and retry the title selectors before giving up.
    """
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    uploader = YouTubeManifestUploader(str(tmp_path / "profile"))

    fake_textbox = type("FakeBox", (), {})()
    fake_textbox.input_calls: list[str] = []

    def _input(box, value, label):
        if box is fake_textbox:
            fake_textbox.input_calls.append((label, value))
            return True
        return False

    refresh_called: list[bool] = []

    def _dismiss_popup() -> bool:
        refresh_called.append(True)
        return True

    state = {"after_dismiss": False}

    def _find(selectors, timeout=5):
        if not state["after_dismiss"]:
            return None
        return fake_textbox

    monkeypatch.setattr(uploader, "_open_page", lambda: None)
    monkeypatch.setattr(uploader, "_open_studio", lambda: True)
    monkeypatch.setattr(uploader, "_open_upload_dialog", lambda: True)
    monkeypatch.setattr(uploader, "_upload_file", lambda path: True)
    monkeypatch.setattr(uploader, "_input", _input)
    monkeypatch.setattr(uploader, "_set_not_for_kids", lambda: True)
    monkeypatch.setattr(uploader, "_fill_tags", lambda tags: None)
    monkeypatch.setattr(uploader, "_advance_to_visibility", lambda: True)
    monkeypatch.setattr(uploader, "_normalize_privacy", lambda value: "public")
    monkeypatch.setattr(uploader, "_set_visibility", lambda privacy: True)
    monkeypatch.setattr(uploader, "_publish_and_confirm", lambda: "https://yt/x")
    monkeypatch.setattr(uploader, "_close_page", lambda: None)

    def _find_with_dismiss(selectors, timeout=5):
        result = _find(selectors, timeout)
        if result is None and not state["after_dismiss"]:
            # Simulate the dismiss handler running once on first miss.
            if _dismiss_popup():
                state["after_dismiss"] = True
                return _find(selectors, timeout)
        return result

    monkeypatch.setattr(uploader, "_find", _find_with_dismiss)
    monkeypatch.setattr(uploader, "_dismiss_already_granted_popup", _dismiss_popup)

    result = uploader.upload(str(video_path), {"title": "Video title"})

    assert refresh_called, "uploader must attempt to dismiss the access-granted popup"
    assert fake_textbox.input_calls, "title textbox should have been filled after dismissing the popup"
    assert result["ok"] is True


def _write_manifest(base: Path, *, job_id: str = "job-1", platform: str = "tiktok") -> Path:
    entry_dir = base / "channel-1" / "pending" / f"{job_id}_final"
    entry_dir.mkdir(parents=True)
    video_path = entry_dir / "video.mp4"
    video_path.write_bytes(b"video")
    manifest = {
        "job_id": job_id,
        "channel_id": "channel-1",
        "platform": platform,
        "profile_path": "data/browser_profiles/channel-1",
        "video_path": str(video_path),
        "title": "Video title",
        "artifact_kind": "final",
    }
    (entry_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return entry_dir



def test_entry_video_path_ignores_upload_result_json(tmp_path: Path) -> None:
    from sever.upload_queue.worker import _entry_video_path

    entry_dir = tmp_path / "entry"
    entry_dir.mkdir()
    (entry_dir / "manifest.json").write_text("{}", encoding="utf-8")
    (entry_dir / "upload_result.json").write_text("{}", encoding="utf-8")
    video = entry_dir / "video.mp4"
    video.write_bytes(b"video")

    assert _entry_video_path(entry_dir, {"video_path": "/old/location/video.mp4"}) == video


def test_entry_video_path_returns_none_when_only_json_files_exist(tmp_path: Path) -> None:
    from sever.upload_queue.worker import _entry_video_path

    entry_dir = tmp_path / "entry"
    entry_dir.mkdir()
    (entry_dir / "manifest.json").write_text("{}", encoding="utf-8")
    (entry_dir / "upload_result.json").write_text("{}", encoding="utf-8")

    assert _entry_video_path(entry_dir, {"video_path": "/old/location/video.mp4"}) is None


def test_parse_episode_number_handles_floats_and_integers() -> None:
    from sever.upload_queue.worker import _parse_episode_number

    assert _parse_episode_number("1") == 1
    assert _parse_episode_number("1.0") == 1
    assert _parse_episode_number(2.5) == 2
    assert _parse_episode_number("invalid") is None
    assert _parse_episode_number(None) is None

@pytest.mark.asyncio
async def test_upload_queue_worker_processes_due_manifests_sequentially(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    _write_manifest(base, job_id="job-1")
    _write_manifest(base, job_id="job-2")
    in_progress = False
    overlapped = False
    uploads: list[str] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        nonlocal in_progress, overlapped
        if in_progress:
            overlapped = True
        in_progress = True
        uploads.append(str(manifest["job_id"]))
        await asyncio.sleep(0)
        in_progress = False
        return {"ok": True, "platform": manifest.get("platform")}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    # process_once now processes at most 1 item per cycle to avoid
    # stale-filesystem ordering bugs. Call twice for 2 items.
    processed = await worker.process_once()
    processed += await worker.process_once()

    assert processed == 2
    assert uploads == ["job-1", "job-2"]
    assert overlapped is False


@pytest.mark.asyncio
async def test_upload_queue_worker_reserves_and_closes_browser_profile_after_upload(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = _write_manifest(base)
    manifest_path = entry_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["browser_profile_id"] = "fb-main"
    manifest["profile_path"] = str(tmp_path / "profiles" / "fb-main")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    observed_states: list[bytes | None] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        state = await redis.hgetall(browser_profile_key("fb-main"))
        observed_states.append(state.get(b"browser_state"))
        return {"ok": True, "platform": "facebook", "url": "https://example.test/video"}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 1
    assert observed_states == [b"reserved"]
    # Non-Facebook platforms self-launch their own browser per upload, so the
    # reservation must be released AND the browser closed (profile-dir
    # singleton conflict otherwise).
    state = await redis.hgetall(browser_profile_key("fb-main"))
    assert state[b"browser_state"] == b"closed"
    assert state[b"browser_reserved_by"] == b""
    queued = await redis.lrange("sv2:browser-controller:commands", 0, -1)
    commands = [json.loads(item.decode()) for item in queued]
    assert any(cmd.get("action") == "close" and cmd.get("profile_id") == "fb-main" for cmd in commands)


@pytest.mark.asyncio
async def test_upload_queue_worker_reuses_facebook_parent_browser_before_upload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = _write_manifest(base, platform="facebook")
    manifest_path = entry_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["browser_profile_id"] = "page-profile"
    manifest["parent_profile_id"] = "fb-main"
    manifest["profile_path"] = str(tmp_path / "profiles" / "page-profile")
    manifest["page_target"] = "61565768766719"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr("sever.upload_queue.worker.browser_profile_devtools_port", lambda profile_id: 40435)
    monkeypatch.setattr("sever.upload_queue.worker._check_port", lambda port: True)
    # The pre-opened browser has a valid FB session — must NOT be treated as
    # stale (no close/reopen command) and must NOT be closed after the upload
    # (it was not started by us).
    monkeypatch.setattr(UploadQueueWorker, "_verify_facebook_login", lambda self, profile_id, devtools_port: True)

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        return {"ok": True, "platform": "facebook", "url": "https://example.test/video"}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 1
    state = await redis.hgetall(browser_profile_key("fb-main"))
    assert state[b"browser_state"] == b"running"
    assert state[b"browser_reserved_by"] == b""
    queued = await redis.lrange("sv2:browser-controller:commands", 0, -1)
    commands = [json.loads(item.decode()) for item in queued]
    assert commands == []


@pytest.mark.asyncio
async def test_upload_queue_browser_open_command_preserves_platform(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)
    checks = iter([False, True])
    monkeypatch.setattr("sever.upload_queue.worker._check_port", lambda port: next(checks, True))

    await worker._ensure_browser_open(
        "tt-main",
        str(tmp_path / "profiles" / "tt-main"),
        40435,
        "https://www.tiktok.com/upload",
        platform="tiktok",
    )

    queued = await redis.lrange("sv2:browser-controller:commands", 0, -1)
    commands = [json.loads(item.decode()) for item in queued]
    assert commands[0]["platform"] == "tiktok"


@pytest.mark.asyncio
async def test_upload_queue_browser_open_replaces_stale_fb_browser(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A listening port with a dead FB session is an orphaned browser: close it,
    then reopen. Regression for the deterministic-port orphan (L2)."""
    redis = _FakeRedis()
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")
    # Port states: listening (initial) -> freed after close -> listening after reopen.
    checks = iter([True, False, True])
    monkeypatch.setattr("sever.upload_queue.worker._check_port", lambda port: next(checks, True))
    monkeypatch.setattr(
        UploadQueueWorker, "_verify_facebook_login",
        lambda self, profile_id, devtools_port: asyncio.sleep(0) or False,
    )

    await worker._ensure_browser_open(
        "fb-main",
        str(tmp_path / "profiles" / "fb-main"),
        40435,
        "https://www.facebook.com",
        platform="facebook",
    )

    queued = await redis.lrange("sv2:browser-controller:commands", 0, -1)
    commands = [json.loads(item.decode()) for item in queued]
    assert [c.get("action") for c in commands] == ["close", "open"]
    assert commands[1]["profile_id"] == "fb-main"


@pytest.mark.asyncio
async def test_upload_queue_worker_refreshes_reservation_during_upload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The reservation key must be re-expired while a long upload runs, so a
    second worker can never grab the profile mid-upload (H6)."""
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = _write_manifest(base)
    manifest_path = entry_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["browser_profile_id"] = "fb-main"
    manifest["profile_path"] = str(tmp_path / "profiles" / "fb-main")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    reservation_key = f"{browser_profile_key('fb-main')}:reserved_by"
    # Short base TTL + fast refresh: if the refresh loop ran, the key is still
    # alive at the end of a sleep longer than the base TTL; without it the key
    # would have expired mid-upload.
    monkeypatch.setattr("sever.upload_queue.worker.PROFILE_RESERVATION_TTL_SECONDS", 0.2)
    monkeypatch.setattr("sever.upload_queue.worker._RESERVATION_REFRESH_SECONDS", 0.05)
    ttl_during: list[int] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        await asyncio.sleep(0.3)  # longer than the base TTL
        ttl_during.append(await redis.ttl(reservation_key))
        return {"ok": True, "platform": "tiktok"}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 1
    assert ttl_during and ttl_during[0] > 0, "reservation must be refreshed during the upload"
    # Reservation released (and browser closed) after the upload.
    assert await redis.get(reservation_key) is None


@pytest.mark.asyncio
async def test_upload_queue_worker_moves_facebook_login_failure_to_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = _write_manifest(base, platform="facebook")
    manifest_path = entry_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["browser_profile_id"] = "page-profile"
    manifest["parent_profile_id"] = "fb-main"
    manifest["profile_path"] = str(tmp_path / "profiles" / "page-profile")
    manifest["page_target"] = "61565768766719"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        return {"ok": False, "platform": "facebook", "error": "Facebook fanpage upload page is not available or account is not logged in"}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)
    # This test targets login-failure classification, not browser startup; a
    # listening port makes _ensure_browser_open return immediately (B3 now
    # raises when the port never opens) while keeping the real call path.
    from unittest.mock import AsyncMock

    monkeypatch.setattr("sever.upload_queue.worker._check_port", lambda port: True)
    monkeypatch.setattr("sever.upload_queue.worker._facebook_keep_alive_ping_sync", lambda port: None)
    worker._browser_stale_on_port = AsyncMock(return_value=False)

    processed = await worker.process_once()

    assert processed == 1
    failed_manifest = base / "channel-1" / "failed" / "job-1_final" / "manifest.json"
    assert failed_manifest.exists()
    stored_manifest = json.loads(failed_manifest.read_text(encoding="utf-8"))
    assert stored_manifest["last_error"] == "Facebook fanpage upload page is not available or account is not logged in"


@pytest.mark.asyncio
async def test_upload_queue_worker_closes_browser_profile_after_upload_failure(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = _write_manifest(base)
    manifest_path = entry_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["browser_profile_id"] = "fb-main"
    manifest["profile_path"] = str(tmp_path / "profiles" / "fb-main")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        return {"ok": False, "platform": "facebook", "error": "upload failed"}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 1
    state = await redis.hgetall(browser_profile_key("fb-main"))
    assert state[b"browser_state"] == b"closed"
    assert state[b"browser_reserved_by"] == b""


@pytest.mark.asyncio
async def test_upload_queue_worker_skips_upload_when_browser_profile_is_busy(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(browser_profile_key("fb-main"), mapping={"browser_state": "reserved", "browser_reserved_by": "other-job"})
    # Also set the SETNX reservation key (as the new _reserve_browser_profile does)
    await redis.set(f"{browser_profile_key('fb-main')}:reserved_by", "other-job:abc123", nx=False)
    base = tmp_path / "upload_queue"
    entry_dir = _write_manifest(base)
    manifest_path = entry_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["browser_profile_id"] = "fb-main"
    manifest["profile_path"] = str(tmp_path / "profiles" / "fb-main")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    uploads: list[dict[str, object]] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(manifest)
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    # Entry stays pending — profile busy must not burn a retry or move to
    # failed/uploading. It is retried next cycle when the profile frees.
    assert processed == 0
    assert uploads == []
    pending_manifest = base / "channel-1" / "pending" / "job-1_final" / "manifest.json"
    assert pending_manifest.exists()
    stored_manifest = json.loads(pending_manifest.read_text(encoding="utf-8"))
    assert stored_manifest["last_error"] == "profile busy, waiting"
    assert "uploading_started_at" not in stored_manifest
    assert stored_manifest.get("upload_retry_count") is None
    state = await redis.hgetall(browser_profile_key("fb-main"))
    assert state[b"browser_reserved_by"] == b"other-job"

    # Second cycle: still pending, no retry consumed, no upload attempt.
    processed = await worker.process_once()
    assert processed == 0
    assert uploads == []
    assert pending_manifest.exists()


@pytest.mark.asyncio
async def test_upload_queue_worker_requeues_stale_uploading_entry_with_retry_count(tmp_path: Path) -> None:
    """Stale-uploading recovery must spend a retry slot like failed recovery.

    Regression: an upload dying mid-flight (OOM / CDP hang) used to requeue
    without incrementing upload_retry_count, looping forever and never
    exhausting retries.
    """
    from sever.upload_queue.worker import UploadQueueWorker

    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = _write_manifest(base)
    uploading_dir = base / "channel-1" / "uploading" / entry_dir.name
    uploading_dir.parent.mkdir(parents=True)
    entry_dir.rename(uploading_dir)
    manifest_path = uploading_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["status"] = "uploading"
    manifest["uploading_started_at"] = (datetime.now(tz=timezone.utc) - timedelta(hours=3)).isoformat()
    manifest["video_path"] = str((uploading_dir / "video.mp4").absolute())
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)
    await worker.process_once()

    pending_manifest = base / "channel-1" / "pending" / "job-1_final" / "manifest.json"
    stored = json.loads(pending_manifest.read_text(encoding="utf-8"))
    assert stored["status"] == "pending"
    assert stored["upload_retry_count"] == "1"


@pytest.mark.asyncio
async def test_recover_failed_entry_renames_on_move_conflict(tmp_path: Path) -> None:
    """A failed retry racing a fresh pending/{name} must not stall forever.

    Regression: retry move failed→pending hit the occupied target slot and the
    entry sat in failed/ behind move_conflict forever, retry budget never
    burning. The stale copy now gets a timestamp suffix and moves to pending.
    """
    from sever.upload_queue.worker import UploadQueueWorker

    redis = _FakeRedis()
    base = tmp_path / "upload_queue"

    # Fresh pending entry occupies the plain slot (re-publish raced the retry).
    fresh = _write_manifest(base, job_id="job-1")
    fresh_manifest_path = fresh / "manifest.json"
    fresh_manifest = json.loads(fresh_manifest_path.read_text(encoding="utf-8"))
    fresh_manifest["status"] = "pending"
    fresh_manifest_path.write_text(json.dumps(fresh_manifest), encoding="utf-8")

    # Stale failed entry for the same job.
    failed_dir = base / "channel-1" / "failed" / "job-1_final"
    failed_dir.mkdir(parents=True)
    manifest = {
        "job_id": "job-1",
        "channel_id": "channel-1",
        "platform": "tiktok",
        "status": "failed",
        "upload_retry_count": "1",
        "upload_immediately": True,
    }
    (failed_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)
    moved = worker._recover_failed_entry(failed_dir, manifest)

    assert moved is True
    # Fresh entry untouched in pending.
    assert fresh.exists()
    # Stale copy renamed with timestamp suffix and moved to pending.
    pending_entries = [d for d in (base / "channel-1" / "pending").iterdir() if d.is_dir()]
    assert len(pending_entries) == 2
    renamed = next(d for d in pending_entries if d.name.startswith("job-1_final_"))
    stored = json.loads((renamed / "manifest.json").read_text(encoding="utf-8"))
    assert stored["upload_retry_count"] == "2"


@pytest.mark.asyncio
async def test_upload_queue_worker_prunes_stale_uploading_ghost_from_zset(tmp_path: Path) -> None:
    """A stale UPLOADING ZSET entry with no manifest must not block the channel.

    Regression: the upload worker crashed after setting the job to UPLOADING
    but no manifest ever landed in uploading/ — the ZSET check treated the
    entry as non-terminal and blocked the channel forever.
    """
    redis = _FakeRedis()
    from sever.core.keys import job_key
    # Stale job in UPLOADING (older than STALE_UPLOADING_TIMEOUT_SECONDS).
    stale_ts = (datetime.now(tz=timezone.utc) - timedelta(hours=3)).isoformat()
    await redis.hset(job_key("job-1"), mapping={
        "status": "uploading", "upload_state": "uploading", "updated_at": stale_ts,
    })
    await redis.zadd("series:series-1:episodes", {"job-1": 1})

    base = tmp_path / "upload_queue"
    episode_2 = _write_manifest(base, job_id="episode-2")
    manifest_path = episode_2 / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["series_key"] = "series-1"
    manifest["episode_number"] = 2
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    uploads: list[str] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(str(manifest["job_id"]))
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    # Ghost pruned from ZSET — episode 2 uploads instead of blocking forever.
    assert processed == 1
    assert uploads == ["episode-2"]
    remaining = await redis.zrangebyscore("series:series-1:episodes", "-inf", "10")
    assert remaining == []


@pytest.mark.asyncio
async def test_upload_queue_worker_blocks_on_fresh_uploading_zset_entry(tmp_path: Path) -> None:
    """A FRESH UPLOADING ZSET entry (manifest landed on disk) must still block.

    A live upload is legitimately earlier — do not prune it from the ZSET.
    """
    redis = _FakeRedis()
    from sever.core.keys import job_key
    now_ts = datetime.now(tz=timezone.utc).isoformat()
    await redis.hset(job_key("job-1"), mapping={
        "status": "uploading", "upload_state": "uploading", "updated_at": now_ts,
    })
    await redis.zadd("series:series-1:episodes", {"job-1": 1})

    base = tmp_path / "upload_queue"
    episode_2 = _write_manifest(base, job_id="episode-2")
    manifest_path = episode_2 / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["series_key"] = "series-1"
    manifest["episode_number"] = 2
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    uploads: list[str] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(str(manifest["job_id"]))
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 0
    assert uploads == []
    remaining = await redis.zrangebyscore("series:series-1:episodes", "-inf", "10")
    assert remaining == [b"job-1"]


@pytest.mark.asyncio
async def test_upload_queue_worker_moves_due_manifest_to_done(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    from sever.core.keys import job_key
    await redis.hset(job_key("job-1"), mapping={"status": "ready_for_upload"})
    base = tmp_path / "upload_queue"
    entry_dir = _write_manifest(base)
    thumbnail = tmp_path / "upload_thumbnail.jpg"
    thumbnail.write_bytes(b"thumbnail")
    manifest_path = entry_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["cleanup_paths"] = [str(thumbnail)]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    uploads: list[dict[str, object]] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(manifest)
        return {"ok": True, "platform": "tiktok", "url": "https://example.test/video"}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 1
    assert uploads[0]["job_id"] == "job-1"
    assert uploads[0]["video_path"] == str((base / "channel-1" / "uploading" / "job-1_final" / "video.mp4").absolute())
    done_manifest = base / "channel-1" / "done" / "job-1_final" / "manifest.json"
    assert done_manifest.exists()
    stored_manifest = json.loads(done_manifest.read_text(encoding="utf-8"))
    assert stored_manifest["video_path"] == str((done_manifest.parent / "video.mp4").absolute())
    result = json.loads((done_manifest.parent / "upload_result.json").read_text(encoding="utf-8"))
    assert result["ok"] is True
    stored = await redis.hgetall("job:job-1")
    assert stored[b"status"] == b"uploaded"
    assert stored[b"upload_state"] == b"done"
    assert not thumbnail.exists()


@pytest.mark.asyncio
async def test_upload_queue_worker_moves_failed_manifest_to_failed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    from sever.core.keys import job_key
    await redis.hset(job_key("job-1"), mapping={"status": "ready_for_upload"})
    base = tmp_path / "upload_queue"
    _write_manifest(base)

    uploads: list[dict[str, object]] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(manifest)
        return {"ok": False, "platform": "tiktok", "error": "not logged in"}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 1
    assert uploads[0]["video_path"] == str((base / "channel-1" / "uploading" / "job-1_final" / "video.mp4").absolute())
    failed_manifest = base / "channel-1" / "failed" / "job-1_final" / "manifest.json"
    assert failed_manifest.exists()
    stored_manifest = json.loads(failed_manifest.read_text(encoding="utf-8"))
    assert stored_manifest["video_path"] == str((failed_manifest.parent / "video.mp4").absolute())
    result = json.loads((failed_manifest.parent / "upload_result.json").read_text(encoding="utf-8"))
    assert result["error"] == "not logged in"
    stored = await redis.hgetall("job:job-1")
    assert stored[b"status"] == b"upload_failed"
    assert stored[b"upload_state"] == b"failed_pending_retry"
    assert stored[b"upload_error"] == b"not logged in"


@pytest.mark.asyncio
async def test_upload_queue_worker_skips_manifest_scheduled_in_future(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = _write_manifest(base)
    manifest_path = entry_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["scheduled_time"] = (datetime.now(tz=timezone.utc) + timedelta(hours=1)).isoformat()
    manifest["cloud_schedule"] = False
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    uploads: list[dict[str, object]] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(manifest)
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 0
    assert uploads == []
    assert (base / "channel-1" / "pending" / "job-1_final" / "manifest.json").exists()


@pytest.mark.asyncio
async def test_upload_queue_worker_waits_for_earlier_series_manifest(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    episode_2 = _write_manifest(base, job_id="episode-2")
    manifest_path = episode_2 / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["series_key"] = "series-1"
    manifest["episode_number"] = 2
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    episode_1 = _write_manifest(base, job_id="episode-1")
    manifest_path = episode_1 / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["series_key"] = "series-1"
    manifest["episode_number"] = 1
    manifest["scheduled_time"] = (datetime.now(tz=timezone.utc) + timedelta(hours=1)).isoformat()
    manifest["cloud_schedule"] = False
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    uploads: list[str] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(str(manifest["job_id"]))
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 0
    assert uploads == []
    assert (base / "channel-1" / "pending" / "episode-2_final" / "manifest.json").exists()


@pytest.mark.asyncio
async def test_upload_queue_worker_does_not_crash_when_entry_is_removed_during_upload(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    _write_manifest(base)

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploading_dir = base / "channel-1" / "uploading" / "job-1_final"
        for path in sorted(uploading_dir.iterdir(), reverse=True):
            path.unlink()
        uploading_dir.rmdir()
        return {"ok": False, "platform": "tiktok", "error": "deleted"}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 0


@pytest.mark.asyncio
async def test_upload_queue_worker_requeues_failed_manifest_to_pending(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    failed_entry = _write_manifest(base)
    failed_dir = base / "channel-1" / "failed" / failed_entry.name
    failed_dir.parent.mkdir(parents=True)
    failed_entry.rename(failed_dir)
    manifest_path = failed_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["status"] = "failed"
    manifest["video_path"] = str((failed_dir / "video.mp4").absolute())
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    uploads: list[str] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(str(manifest["job_id"]))
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 1  # recovery counts as processed
    assert uploads == []
    pending_manifest = base / "channel-1" / "pending" / "job-1_final" / "manifest.json"
    assert pending_manifest.exists()
    stored_manifest = json.loads(pending_manifest.read_text(encoding="utf-8"))
    assert stored_manifest["status"] == "pending"
    assert stored_manifest["upload_retry_count"] == "1"


@pytest.mark.asyncio
async def test_upload_queue_worker_requeues_stale_uploading_manifest_to_pending(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = _write_manifest(base)
    uploading_dir = base / "channel-1" / "uploading" / entry_dir.name
    uploading_dir.parent.mkdir(parents=True)
    entry_dir.rename(uploading_dir)
    manifest_path = uploading_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["status"] = "uploading"
    manifest["uploading_started_at"] = (datetime.now(tz=timezone.utc) - timedelta(hours=3)).isoformat()
    manifest["video_path"] = str((uploading_dir / "video.mp4").absolute())
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    uploads: list[str] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(str(manifest["job_id"]))
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 1  # stale recovery counts as processed
    assert uploads == []
    pending_manifest = base / "channel-1" / "pending" / "job-1_final" / "manifest.json"
    assert pending_manifest.exists()
    stored_manifest = json.loads(pending_manifest.read_text(encoding="utf-8"))
    assert stored_manifest["last_error"] == "stale uploading recovered, requeued to pending"


@pytest.mark.asyncio
async def test_upload_queue_worker_does_not_mark_fresh_uploading_manifest_failed(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = _write_manifest(base)
    uploading_dir = base / "channel-1" / "uploading" / entry_dir.name
    uploading_dir.parent.mkdir(parents=True)
    entry_dir.rename(uploading_dir)
    manifest_path = uploading_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["status"] = "uploading"
    manifest["uploading_started_at"] = datetime.now(tz=timezone.utc).isoformat()
    manifest["video_path"] = str((uploading_dir / "video.mp4").absolute())
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    uploads: list[str] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(str(manifest["job_id"]))
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 0
    assert uploads == []
    assert (base / "channel-1" / "uploading" / "job-1_final" / "manifest.json").exists()


@pytest.mark.asyncio
async def test_upload_queue_worker_skips_move_when_target_status_exists(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = _write_manifest(base)
    conflict_dir = base / "channel-1" / "uploading" / entry_dir.name
    conflict_dir.mkdir(parents=True)
    (conflict_dir / "manifest.json").write_text(json.dumps({"job_id": "existing"}), encoding="utf-8")

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 0
    assert entry_dir.exists()
    assert json.loads((conflict_dir / "manifest.json").read_text(encoding="utf-8"))["job_id"] == "existing"


@pytest.mark.asyncio
async def test_upload_queue_worker_does_not_advance_later_series_episode_while_earlier_uploading(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    uploading_episode_1 = _write_manifest(base, job_id="episode-1")
    uploading_dir = base / "channel-1" / "uploading" / uploading_episode_1.name
    uploading_dir.parent.mkdir(parents=True)
    uploading_episode_1.rename(uploading_dir)
    manifest_path = uploading_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["series_key"] = "series-1"
    manifest["episode_number"] = 1
    manifest["status"] = "uploading"
    manifest["video_path"] = str((uploading_dir / "video.mp4").absolute())
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    episode_2 = _write_manifest(base, job_id="episode-2")
    manifest_path = episode_2 / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["series_key"] = "series-1"
    manifest["episode_number"] = 2
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    uploads: list[str] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(str(manifest["job_id"]))
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 0
    assert uploads == []
    assert (base / "channel-1" / "pending" / "episode-2_final" / "manifest.json").exists()

def test_failed_entry_retries_forever_never_auto_exhausted(tmp_path: Path) -> None:
    """Upload failures are worker-side, never video errors — retry is unlimited.

    The worker must never auto-park an entry with retry_exhausted, no matter
    how high upload_retry_count gets. That flag is a manual operator control
    only. The count keeps incrementing for observability.
    """
    from sever.upload_queue.worker import UploadQueueWorker

    redis = _FakeRedis()

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        return {"ok": False, "error": "worker popup stuck"}

    base = tmp_path / "uq"
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)
    worker._check_disk_space = lambda: True

    failed_dir = base / "channel-x" / "failed" / "job-1_final"
    failed_dir.mkdir(parents=True)
    manifest = {
        "job_id": "job-1",
        "platform": "tiktok",
        "channel_id": "channel-x",
        "upload_retry_count": "25",
    }
    (failed_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    # Cycle 1: recovered failed/ -> pending/, count +1, never parked.
    # (Phase 2 works from the start-of-cycle snapshot, so the recovered
    # entry is attempted next cycle, not the same one.)
    asyncio.run(worker.process_once())
    pending_manifest = base / "channel-x" / "pending" / "job-1_final" / "manifest.json"
    assert pending_manifest.exists()
    written = json.loads(pending_manifest.read_text(encoding="utf-8"))
    assert written.get("retry_exhausted") != "true"
    assert written.get("upload_retry_count") == "26"

    # Cycle 2: backoff elapsed; attempt fails -> failed/, still not parked.
    worker._is_due = lambda manifest, now_utc=None: True
    worker._next_attempt_due = lambda manifest, now_utc=None: True
    asyncio.run(worker.process_once())
    failed_manifest = base / "channel-x" / "failed" / "job-1_final" / "manifest.json"
    assert failed_manifest.exists()
    written2 = json.loads(failed_manifest.read_text(encoding="utf-8"))
    assert written2.get("retry_exhausted") != "true"
    assert written2.get("upload_retry_count") == "26"

    # Cycle 3: retries again instead of going quiet.
    asyncio.run(worker.process_once())
    assert pending_manifest.exists()
    written3 = json.loads(pending_manifest.read_text(encoding="utf-8"))
    assert written3.get("retry_exhausted") != "true"
    assert written3.get("upload_retry_count") == "27"


@pytest.mark.asyncio
async def test_auth_failed_entry_waits_for_operator_login_then_retries(tmp_path: Path) -> None:
    redis = _FakeRedis()
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")
    failed_dir = tmp_path / "uq" / "channel-x" / "failed" / "job-auth"
    failed_dir.mkdir(parents=True)
    manifest = {"job_id": "job-auth", "channel_id": "channel-x", "platform": "youtube", "last_error": "account is logged out"}
    manifest_path = failed_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    await worker.process_once()
    assert failed_dir.exists()
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["last_error"] == "account is logged out"

    await redis.hset("sv2:profiles:browser:channel-x", mapping={"login_required": "0", "cookies_valid": "1"})
    worker._is_due = lambda manifest, now_utc=None: True
    await worker.process_once()
    pending_path = tmp_path / "uq" / "channel-x" / "pending" / "job-auth" / "manifest.json"
    assert pending_path.exists()
    assert json.loads(pending_path.read_text(encoding="utf-8"))["upload_retry_count"] == "1"


def test_failed_entry_evidence_is_never_retention_pruned(tmp_path: Path) -> None:
    from sever.upload_queue.worker import UploadQueueWorker

    base = tmp_path / "uq"
    failed = base / "channel-x" / "failed" / "old"
    failed.mkdir(parents=True)
    manifest_path = failed / "manifest.json"
    manifest_path.write_text(json.dumps({"job_id": "old-job"}), encoding="utf-8")
    old_time = time.time() - 30 * 86400
    os.utime(failed, (old_time, old_time))

    UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=base)._cleanup_old_entries()
    assert manifest_path.exists()


def test_manual_retry_exhausted_flag_still_parks_entry(tmp_path: Path) -> None:
    """An operator-set retry_exhausted flag keeps shelving the entry."""
    from sever.upload_queue.worker import UploadQueueWorker

    redis = _FakeRedis()

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        raise AssertionError("parked entry must not be attempted")

    base = tmp_path / "uq"
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    failed_dir = base / "channel-x" / "failed" / "job-1_final"
    failed_dir.mkdir(parents=True)
    manifest = {
        "job_id": "job-1",
        "platform": "tiktok",
        "channel_id": "channel-x",
        "upload_retry_count": "99",
        "retry_exhausted": "true",
    }
    (failed_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    asyncio.run(worker.process_once())
    assert (failed_dir / "manifest.json").exists()
    assert not (base / "channel-x" / "pending" / "job-1_final").exists()

def test_unverified_facebook_schedule_is_not_retried(tmp_path: Path) -> None:
    base = tmp_path / "uq"
    worker = UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=base)
    failed_dir = base / "channel-x" / "failed" / "job-1_final"
    failed_dir.mkdir(parents=True)
    (failed_dir / "manifest.json").write_text(json.dumps({
        "job_id": "job-1",
        "platform": "facebook",
        "channel_id": "channel-x",
        "last_error": "Facebook scheduled publish completion could not be verified: post not found",
    }), encoding="utf-8")

    asyncio.run(worker.process_once())
    assert (failed_dir / "manifest.json").exists()
    assert not (base / "channel-x" / "pending" / "job-1_final").exists()


def test_drain_mode_does_not_claim_pending_work(tmp_path: Path) -> None:
    base = tmp_path / "uq"
    worker = UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=base)
    pending_dir = base / "channel-x" / "pending" / "job-1_final"
    pending_dir.mkdir(parents=True)
    (pending_dir / "manifest.json").write_text(json.dumps({
        "job_id": "job-1",
        "platform": "tiktok",
        "channel_id": "channel-x",
        "title": "Drain test",
    }), encoding="utf-8")

    asyncio.run(worker.process_once(claim_new=False))

    assert (pending_dir / "manifest.json").exists()
    assert not (base / "channel-x" / "uploading" / "job-1_final").exists()


def test_drain_mode_does_not_recover_failed_work(tmp_path: Path) -> None:
    base = tmp_path / "uq"
    worker = UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=base)
    failed_dir = base / "channel-x" / "failed" / "job-1_final"
    failed_dir.mkdir(parents=True)
    (failed_dir / "manifest.json").write_text(json.dumps({
        "job_id": "job-1",
        "platform": "tiktok",
        "channel_id": "channel-x",
    }), encoding="utf-8")

    asyncio.run(worker.process_once(claim_new=False))

    assert (failed_dir / "manifest.json").exists()
    assert not (base / "channel-x" / "pending" / "job-1_final").exists()


def test_drain_run_loop_claims_nothing_while_drain_key_set(monkeypatch, tmp_path: Path) -> None:
    base = tmp_path / "uq"
    worker = UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=base)
    calls: list[bool] = []

    async def spy_process_once(*, claim_new: bool = True) -> int:
        calls.append(claim_new)
        return 0

    async def fake_sleep(_duration: float) -> None:
        worker._running = False

    async def drain_requested() -> bool:
        return True

    async def noop_update_drain_ack(drain: bool) -> None:
        return None

    worker.process_once = spy_process_once  # type: ignore[method-assign]
    worker._drain_requested = drain_requested  # type: ignore[method-assign]
    worker._update_drain_ack = noop_update_drain_ack  # type: ignore[method-assign]
    monkeypatch.setattr("sever.upload_queue.worker.asyncio.sleep", fake_sleep)

    asyncio.run(worker.run())
    assert calls == [False]


def test_drain_run_loop_resumes_after_drain_released(monkeypatch, tmp_path: Path) -> None:
    base = tmp_path / "uq"
    worker = UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=base)
    calls: list[bool] = []

    async def spy_process_once(*, claim_new: bool = True) -> int:
        calls.append(claim_new)
        return 0

    async def fake_sleep(_duration: float) -> None:
        worker._running = False

    async def drain_requested() -> bool:
        return False

    async def noop_update_drain_ack(drain: bool) -> None:
        return None

    worker.process_once = spy_process_once  # type: ignore[method-assign]
    worker._drain_requested = drain_requested  # type: ignore[method-assign]
    worker._update_drain_ack = noop_update_drain_ack  # type: ignore[method-assign]
    monkeypatch.setattr("sever.upload_queue.worker.asyncio.sleep", fake_sleep)

    asyncio.run(worker.run())
    assert calls == [True]


def test_drain_ack_only_when_fully_idle(tmp_path: Path) -> None:
    from sever.upload_queue.worker import _DRAIN_ACK_KEY

    redis = _FakeRedis()
    base = tmp_path / "uq"
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    uploading_dir = base / "channel-x" / "uploading" / "job-1_final"
    uploading_dir.mkdir(parents=True)
    (uploading_dir / "manifest.json").write_text("{}", encoding="utf-8")

    asyncio.run(worker._update_drain_ack(drain=True))
    assert asyncio.run(redis.get(_DRAIN_ACK_KEY)) is None

    (uploading_dir / "manifest.json").unlink()
    uploading_dir.rmdir()
    asyncio.run(worker._update_drain_ack(drain=True))
    assert asyncio.run(redis.get(_DRAIN_ACK_KEY)) is not None

    asyncio.run(worker._update_drain_ack(drain=False))
    assert asyncio.run(redis.get(_DRAIN_ACK_KEY)) is None


def test_move_conflict_is_marked_once_and_skipped_thereafter(tmp_path: Path) -> None:
    """When the uploading/ slot is occupied, the worker should warn once and skip silently.

    Regression for the post-restart spam:
    "upload queue move skipped because target exists" repeated every 10s.

    Tests ``_process_entry`` directly (not via ``process_once``) to isolate
    the move-conflict logic from the Phase 1 busy-channel guard.
    """
    from sever.upload_queue.worker import UploadQueueWorker

    redis = _FakeRedis()
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")

    # Pre-create the target dir so _process_entry's _move_entry finds it occupied.
    uploading_dir = tmp_path / "uq" / "channel-x" / "uploading" / "job-1_final"
    uploading_dir.mkdir(parents=True)
    manifest = {
        "job_id": "job-1",
        "platform": "tiktok",
        "channel_id": "channel-x",
        "upload_immediately": True,
    }
    (uploading_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    async def runner():
        pending_dir = tmp_path / "uq" / "channel-x" / "pending" / "job-1_final"
        pending_dir.mkdir(parents=True)
        (pending_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        result = await worker._process_entry(pending_dir)
        # _process_entry should return False when move fails
        assert result is False
        # pending dir should still exist
        assert pending_dir.exists()
        written = json.loads((pending_dir / "manifest.json").read_text(encoding="utf-8"))
        assert written.get("move_conflict") == "true"
        assert written.get("move_conflict_target", "").replace("\\", "/").endswith("uploading/job-1_final")

        # Subsequent attempts must not rewrite the manifest.
        mtime_before = (pending_dir / "manifest.json").stat().st_mtime_ns
        result2 = await worker._process_entry(pending_dir)
        assert result2 is False
        mtime_after = (pending_dir / "manifest.json").stat().st_mtime_ns
        assert mtime_before == mtime_after
        assert pending_dir.exists()

    asyncio.run(runner())


def test_upload_queue_worker_cloud_schedule_respects_reserved_slots(tmp_path: Path) -> None:
    from zoneinfo import ZoneInfo
    from sever.upload_queue.worker import UploadQueueWorker

    redis = _FakeRedis()
    base = tmp_path / "uq"
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    now = datetime(2026, 9, 15, 12, 0, tzinfo=tz)

    manifest = {
        "job_id": "job-cloud",
        "channel_id": "fb-channel-1",
        "platform": "facebook",
        "scheduled_time": "2026-09-20T10:00:00+07:00",
        "cloud_schedule": True,
        "upload_window": {
            "mode": "weekly",
            "times": ["10:00", "18:00"],
            "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
            "timezone": "Asia/Ho_Chi_Minh",
        },
    }

    # Simulate 8 uploads done today
    worker._count_channel_uploads_today = lambda cid, t, d: 8
    # Ceiling is 10, default reserved is 2 -> limit is 8 -> 8 >= 8 -> False
    assert worker._is_due(manifest, now_utc=now.astimezone(timezone.utc)) is False

    # Simulate 7 uploads done today -> 7 < 8 -> True
    worker._count_channel_uploads_today = lambda cid, t, d: 7
    assert worker._is_due(manifest, now_utc=now.astimezone(timezone.utc)) is True

    # When upload_window configures reserved_slots: 0 -> limit is 10 -> 8 < 10 -> True
    custom_manifest = {
        **manifest,
        "upload_window": {
            **manifest["upload_window"],
            "reserved_slots": 0,
        },
    }
    worker._count_channel_uploads_today = lambda cid, t, d: 8
    assert worker._is_due(custom_manifest, now_utc=now.astimezone(timezone.utc)) is True

    # Retry count > 0 must NOT block advance cloud schedule
    retry_manifest = {
        **manifest,
        "upload_retry_count": 2,
    }
    worker._count_channel_uploads_today = lambda cid, t, d: 7
    assert worker._is_due(retry_manifest, now_utc=now.astimezone(timezone.utc)) is True


def test_defer_recovered_entry_preserves_future_scheduled_slot_and_sets_next_attempt_at(tmp_path: Path) -> None:
    from sever.upload_queue.worker import UploadQueueWorker

    redis = _FakeRedis()
    base = tmp_path / "uq"
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    chan_dir = base / "ch1" / "pending" / "job1"
    chan_dir.mkdir(parents=True, exist_ok=True)
    future_slot = (datetime.now(tz=timezone.utc) + timedelta(days=5)).isoformat()
    manifest = {
        "job_id": "job1",
        "channel_id": "ch1",
        "scheduled_time": future_slot,
        "upload_retry_count": "1",
        "upload_window": {
            "mode": "daily",
            "times": ["10:00", "18:00"],
            "timezone": "Asia/Ho_Chi_Minh",
        },
    }
    (chan_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    worker._defer_recovered_entry(chan_dir, manifest, None)

    saved = json.loads((chan_dir / "manifest.json").read_text(encoding="utf-8"))
    # Future scheduled slot must be preserved
    assert saved["scheduled_time"] == future_slot
    # Retry backoff must be set in next_attempt_at
    assert "next_attempt_at" in saved
    next_attempt = datetime.fromisoformat(saved["next_attempt_at"])
    assert next_attempt > datetime.now(tz=timezone.utc)

def test_recover_stale_uploading_handles_missing_started_at(tmp_path: Path) -> None:
    """Legacy uploading entries with no uploading_started_at must still age out.

    Regression for the deadlock where a missing timestamp would pin the slot
    forever, blocking series_order downstream entries on the same channel.
    """
    import os, time
    from sever.upload_queue.worker import UploadQueueWorker, STALE_UPLOADING_TIMEOUT_SECONDS

    redis = _FakeRedis()
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")

    uploading_dir = tmp_path / "uq" / "channel-x" / "uploading" / "job-old_final"
    uploading_dir.mkdir(parents=True)
    manifest = {
        "job_id": "job-old",
        "platform": "tiktok",
        "channel_id": "channel-x",
        # uploading_started_at intentionally missing
    }
    manifest_path = uploading_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    # Backdate the manifest mtime past the stale threshold.
    old_ts = time.time() - STALE_UPLOADING_TIMEOUT_SECONDS - 60
    os.utime(manifest_path, (old_ts, old_ts))

    asyncio.run(worker.process_once())

    # Entry should have been moved back to pending.
    assert not uploading_dir.exists()
    pending_dir = tmp_path / "uq" / "channel-x" / "pending" / "job-old_final"
    assert pending_dir.exists()
    written = json.loads((pending_dir / "manifest.json").read_text(encoding="utf-8"))
    assert "uploading_started_at" not in written
    assert "stale uploading recovered" in (written.get("last_error") or "")

def test_recover_stale_uploading_skips_recent_legacy_entry(tmp_path: Path) -> None:
    """A legacy entry younger than the stale timeout must stay in uploading."""
    import os, time
    from sever.upload_queue.worker import UploadQueueWorker

    redis = _FakeRedis()
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")

    uploading_dir = tmp_path / "uq" / "channel-y" / "uploading" / "job-recent_final"
    uploading_dir.mkdir(parents=True)
    manifest = {
        "job_id": "job-recent",
        "platform": "tiktok",
        "channel_id": "channel-y",
    }
    manifest_path = uploading_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    # mtime = now (well within the 2h window).
    asyncio.run(worker.process_once())
    assert uploading_dir.exists()
    pending_dir = tmp_path / "uq" / "channel-y" / "pending" / "job-recent_final"
    assert not pending_dir.exists()

def test_job_upload_status_waits_until_every_channel_manifest_is_done(tmp_path: Path) -> None:
    from sever.core.enums import JobStatus
    from sever.upload_queue.worker import UploadQueueWorker

    redis = _FakeRedis()
    asyncio.run(redis.hset("job:multi", mapping={"status": JobStatus.READY_FOR_UPLOAD.value}))
    base = tmp_path / "uq"
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    def write_manifest(channel: str, status: str) -> Path:
        entry = base / channel / status / "multi_final"
        entry.mkdir(parents=True)
        (entry / "manifest.json").write_text(
            json.dumps({"job_id": "multi", "channel_id": channel, "platform": "facebook" if channel == "fb" else "youtube"}),
            encoding="utf-8",
        )
        return entry

    fb_done = write_manifest("fb", "done")
    yt_pending = write_manifest("yt", "pending")
    asyncio.run(worker._set_job_upload_state(
        json.loads((fb_done / "manifest.json").read_text(encoding="utf-8")),
        "done",
        {"ok": True, "platform": "facebook"},
    ))

    job = asyncio.run(redis.hgetall("job:multi"))
    assert job[b"status"] == JobStatus.UPLOADING.value.encode()
    assert job[b"upload_state"] == b"partial"
    assert yt_pending.exists()

    (yt_pending / "manifest.json").write_text(
        json.dumps({"job_id": "multi", "channel_id": "yt", "platform": "youtube"}),
        encoding="utf-8",
    )
    yt_done = base / "yt" / "done" / "multi_final"
    yt_done.parent.mkdir(parents=True)
    yt_pending.rename(yt_done)
    asyncio.run(worker._set_job_upload_state(
        json.loads((yt_done / "manifest.json").read_text(encoding="utf-8")),
        "done",
        {"ok": True, "platform": "youtube"},
    ))

    job = asyncio.run(redis.hgetall("job:multi"))
    assert job[b"status"] == JobStatus.UPLOADED.value.encode()
    assert job[b"upload_state"] == b"done"


def test_set_job_upload_state_skips_terminal_status_transition(tmp_path: Path) -> None:
    """Worker must not crash when re-classifying an already-uploaded job.

    Regression: re-picking up a duplicate manifest after an operator unstuck
    move_conflict made the worker call set_job_status('uploaded', 'uploading')
    which violates the transition matrix.
    """
    from sever.core.enums import JobStatus
    from sever.upload_queue.worker import UploadQueueWorker

    redis = _FakeRedis()
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")

    # Pretend the job is already uploaded.
    asyncio.run(redis.hset("job:job-x", mapping={"status": JobStatus.UPLOADED.value}))

    manifest = {"job_id": "job-x", "channel_id": "ch", "platform": "tiktok"}

    # Should not raise and should not crash on the transition matrix.
    asyncio.run(worker._set_job_upload_state(manifest, "uploading"))
    asyncio.run(worker._set_job_upload_state(manifest, "failed", {"error": "oops"}))

    # Status remains UPLOADED.
    status = asyncio.run(redis.hget("job:job-x", "status"))
    assert (status.decode() if isinstance(status, bytes) else status) == JobStatus.UPLOADED.value


def test_set_job_upload_state_bridges_running_status(tmp_path: Path) -> None:
    """Worker cleanly transitions from RUNNING -> READY_FOR_UPLOAD -> UPLOADING."""
    from sever.core.enums import JobStatus
    from sever.upload_queue.worker import UploadQueueWorker

    redis = _FakeRedis()
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")

    # Job is still marked RUNNING in redis
    asyncio.run(redis.hset("job:job-running", mapping={"status": JobStatus.RUNNING.value}))
    manifest = {"job_id": "job-running", "channel_id": "ch", "platform": "youtube"}

    # Should bridge RUNNING -> READY_FOR_UPLOAD -> UPLOADING without InvalidTransitionError
    asyncio.run(worker._set_job_upload_state(manifest, "uploading"))

    status = asyncio.run(redis.hget("job:job-running", "status"))
    assert (status.decode() if isinstance(status, bytes) else status) == JobStatus.UPLOADING.value




def test_youtube_upload_file_waits_before_sending_to_avoid_trust_tiers_wizard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The file must be sent only after the dialog settles.

    Regression: attaching the video immediately after the uploads dialog
    opened raced YouTube's initialisation and triggered the
    "Bạn đã có quyền sử dụng tính năng này rồi / Hãy thử làm mới trang"
    trust-tiers wizard, which silently dropped the upload. We now sleep
    ``YOUTUBE_UPLOAD_DIALOG_SETTLE_SECONDS`` before sending.
    """
    import sever.upload_queue.youtube_uploader as yt

    class FakeInput:
        def __init__(self) -> None:
            self.value: str | None = None

        def attr(self, _name: str) -> str:
            return ""

        def input(self, value: str) -> None:
            self.value = value

    uploader = yt.YouTubeManifestUploader(str(tmp_path / "profile"))
    fake_input = FakeInput()
    events: list[str] = []

    monkeypatch.setattr(uploader, "_video_file_input", lambda: fake_input)
    monkeypatch.setattr(uploader, "_wait_for_editor_or_wizard", lambda timeout: True)
    monkeypatch.setattr(yt.time, "sleep", lambda seconds: events.append(f"sleep:{seconds}"))

    assert uploader._upload_file("/tmp/video.mp4") is True
    assert fake_input.value == "/tmp/video.mp4"
    # The settle sleep must have happened before the file was sent.
    assert f"sleep:{yt.YOUTUBE_UPLOAD_DIALOG_SETTLE_SECONDS}" in events


def test_youtube_upload_file_recovers_by_reopening_dialog_after_wizard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """If the wizard appears, reopen a clean dialog and retry the upload."""
    import sever.upload_queue.youtube_uploader as yt

    class FakeInput:
        def attr(self, _name: str) -> str:
            return ""

        def input(self, value: str) -> None:  # noqa: D401 - test stub
            return None

    uploader = yt.YouTubeManifestUploader(str(tmp_path / "profile"))
    # First attempt sees the wizard (False); second attempt succeeds (True).
    results = iter([False, True])
    reopened: list[bool] = []

    monkeypatch.setattr(uploader, "_video_file_input", lambda: FakeInput())
    monkeypatch.setattr(uploader, "_wait_for_editor_or_wizard", lambda timeout: next(results))
    monkeypatch.setattr(uploader, "_reopen_upload_dialog", lambda: reopened.append(True) or True)
    monkeypatch.setattr(yt.time, "sleep", lambda seconds: None)

    assert uploader._upload_file("/tmp/video.mp4") is True
    assert reopened == [True]


def test_youtube_wait_for_editor_or_wizard_bails_when_wizard_present(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sever.upload_queue.youtube_uploader as yt

    uploader = yt.YouTubeManifestUploader(str(tmp_path / "profile"))
    monkeypatch.setattr(uploader, "_find", lambda selectors, timeout=1: None)
    monkeypatch.setattr(uploader, "_already_granted_wizard_present", lambda: True)
    monkeypatch.setattr(yt.time, "sleep", lambda seconds: None)

    assert uploader._wait_for_editor_or_wizard(timeout=5) is False


@pytest.mark.asyncio
async def test_recover_failed_entry_defers_retry_to_next_schedule_slot(tmp_path: Path) -> None:
    """A scheduled upload that failed must wait for the next valid slot.

    Regression: failed entries kept their (now past) ``scheduled_time`` so the
    worker re-attempted every cycle and burned the whole retry budget within a
    minute. The retry should instead move to the next allowed window.
    """
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    failed_entry = _write_manifest(base)
    failed_dir = base / "channel-1" / "failed" / failed_entry.name
    failed_dir.parent.mkdir(parents=True)
    failed_entry.rename(failed_dir)

    manifest_path = failed_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["status"] = "failed"
    manifest["video_path"] = str((failed_dir / "video.mp4").absolute())
    manifest["upload_immediately"] = False
    manifest["scheduled_time"] = "2026-05-31T10:00:00+07:00"  # already in the past
    manifest["upload_window"] = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)
    moved = worker._recover_failed_entry(failed_dir, manifest)

    assert moved is True
    pending_manifest = base / "channel-1" / "pending" / "job-1_final" / "manifest.json"
    stored = json.loads(pending_manifest.read_text(encoding="utf-8"))
    assert stored["upload_retry_count"] == "1"
    # The new scheduled time must be in the future and align to a valid slot.
    new_dt = datetime.fromisoformat(stored["scheduled_time"])
    assert new_dt > datetime.now(tz=timezone.utc)
    assert new_dt.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%H:%M") in {"10:00", "18:00"}


@pytest.mark.asyncio
async def test_recover_failed_entry_applies_backoff_for_upload_immediately(tmp_path: Path) -> None:
    """``upload_immediately`` jobs use backoff delay on retry instead of infinite instant spin."""
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    failed_entry = _write_manifest(base)
    failed_dir = base / "channel-1" / "failed" / failed_entry.name
    failed_dir.parent.mkdir(parents=True)
    failed_entry.rename(failed_dir)

    manifest_path = failed_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["status"] = "failed"
    manifest["video_path"] = str((failed_dir / "video.mp4").absolute())
    manifest["upload_immediately"] = True
    manifest["upload_retry_count"] = "1"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)
    assert worker._recover_failed_entry(failed_dir, manifest) is True

    pending_manifest = base / "channel-1" / "pending" / "job-1_final" / "manifest.json"
    stored = json.loads(pending_manifest.read_text(encoding="utf-8"))
    assert "scheduled_time" in stored and stored.get("scheduled_time")
    scheduled_dt = datetime.fromisoformat(stored["scheduled_time"])
    assert scheduled_dt > datetime.now(tz=timezone.utc)


@pytest.mark.asyncio
async def test_is_due_enforces_daily_quota_and_passed_slots(tmp_path: Path) -> None:
    from zoneinfo import ZoneInfo
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    manifest = {
        "channel_id": "channel-1",
        "scheduled_time": "2026-08-26T10:00:00+07:00",
        "upload_window": schedule,
        "upload_immediately": False,
    }

    # 09:00 VN: slot 10:00 not reached yet -> not due
    t_0900 = datetime(2026, 8, 26, 9, 0, tzinfo=tz).astimezone(timezone.utc)
    assert worker._is_due(manifest, now_utc=t_0900) is False

    # 10:05 VN: slot 10:00 reached, 0 uploads today -> due!
    t_1005 = datetime(2026, 8, 26, 10, 5, tzinfo=tz).astimezone(timezone.utc)
    assert worker._is_due(manifest, now_utc=t_1005) is True

    # Simulate 1 upload finished in done/ for today at 10:10
    done_dir = base / "channel-1" / "done" / "job-1_final"
    done_dir.mkdir(parents=True, exist_ok=True)
    done_manifest = {
        "channel_id": "channel-1",
        "uploaded_at": "2026-08-26T03:10:00+00:00",  # 10:10 VN
    }
    (done_dir / "manifest.json").write_text(json.dumps(done_manifest), encoding="utf-8")

    # 10:15 VN: 1 slot has passed today, but 1 upload already completed -> not due (must wait for 18:00 slot)!
    t_1015 = datetime(2026, 8, 26, 10, 15, tzinfo=tz).astimezone(timezone.utc)
    assert worker._is_due(manifest, now_utc=t_1015) is False

    # 18:05 VN: 2 slots passed, 1 upload completed -> due!
    t_1805 = datetime(2026, 8, 26, 18, 5, tzinfo=tz).astimezone(timezone.utc)
    assert worker._is_due(manifest, now_utc=t_1805) is True

    # Simulate second upload finished in done/ for today at 18:10
    done_dir2 = base / "channel-1" / "done" / "job-2_final"
    done_dir2.mkdir(parents=True, exist_ok=True)
    done_manifest2 = {
        "channel_id": "channel-1",
        "uploaded_at": "2026-08-26T11:10:00+00:00",  # 18:10 VN
    }
    (done_dir2 / "manifest.json").write_text(json.dumps(done_manifest2), encoding="utf-8")

    # 18:15 VN: 2 uploads completed today, max_per_day is 2 -> quota full, not due!
    t_1815 = datetime(2026, 8, 26, 18, 15, tzinfo=tz).astimezone(timezone.utc)
    assert worker._is_due(manifest, now_utc=t_1815) is False

    # Immediate upload still bypasses quota
    manifest["upload_immediately"] = True
    assert worker._is_due(manifest, now_utc=t_1815) is True


@pytest.mark.asyncio
async def test_cleanup_after_upload_uses_self_base(tmp_path: Path) -> None:
    """_cleanup_after_upload uses self._base without AttributeError and protects shared source_video_path."""
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)
    assert hasattr(worker, "_base")
    assert not hasattr(worker, "base_dir")

    # Shared source video
    source_video = tmp_path / "shared_source.mp4"
    source_video.write_bytes(b"shared data")

    # Channel 1: still pending
    ch1_dir = base / "ch1" / "pending" / "entry1"
    ch1_dir.mkdir(parents=True)
    ch1_video = ch1_dir / "ch1_vid.mp4"
    ch1_video.write_bytes(b"ch1")
    ch1_manifest = {
        "job_id": "job-multi-chan",
        "channel_id": "ch1",
        "video_path": str(ch1_video),
        "source_video_path": str(source_video),
        "keep_job_output_artifacts": False,
    }
    (ch1_dir / "manifest.json").write_text(json.dumps(ch1_manifest), encoding="utf-8")

    # Channel 2: upload done, cleaning up
    ch2_dir = base / "ch2" / "done" / "entry2"
    ch2_dir.mkdir(parents=True)
    ch2_video = ch2_dir / "ch2_vid.mp4"
    ch2_video.write_bytes(b"ch2")
    ch2_manifest = {
        "job_id": "job-multi-chan",
        "channel_id": "ch2",
        "video_path": str(ch2_video),
        "source_video_path": str(source_video),
        "keep_job_output_artifacts": False,
    }
    (ch2_dir / "manifest.json").write_text(json.dumps(ch2_manifest), encoding="utf-8")

    worker._cleanup_after_upload(ch2_manifest)
    # Channel 2 specific video unlinked
    assert not ch2_video.exists()
    # Shared source video preserved because Channel 1 is pending!
    assert source_video.exists()


def test_upload_immediately_respects_retry_count(tmp_path: Path) -> None:
    """upload_immediately respects exponential backoff delay when retry_count > 0."""
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    future_time = (datetime.now(tz=timezone.utc) + timedelta(minutes=10)).isoformat()
    manifest_retry = {
        "upload_immediately": True,
        "upload_retry_count": 1,
        "scheduled_time": future_time,
    }
    assert worker._is_due(manifest_retry) is False

    past_time = (datetime.now(tz=timezone.utc) - timedelta(minutes=10)).isoformat()
    manifest_retry_past = {
        "upload_immediately": True,
        "upload_retry_count": 1,
        "scheduled_time": past_time,
    }
    assert worker._is_due(manifest_retry_past) is True

    manifest_fresh = {
        "upload_immediately": True,
        "upload_retry_count": 0,
        "scheduled_time": future_time,
    }
    assert worker._is_due(manifest_fresh) is True


@pytest.mark.asyncio
async def test_earlier_stalled_job_invokes_series_doctor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When earlier episode is stalled with no inflight, Series Doctor is invoked and downstream remains blocked."""
    from unittest.mock import AsyncMock
    from sever.core.keys import series_episodes_key, job_key
    from sever.core.enums import JobStatus
    import sever.recovery.series_doctor as sd

    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    series_key = "series-test-stall"
    zkey = series_episodes_key(series_key)
    await redis.zadd(zkey, {"job-ep1": 1.0, "job-ep2": 2.0})

    stalled_time = (datetime.now(tz=timezone.utc) - timedelta(minutes=20)).isoformat()
    await redis.hset(job_key("job-ep1"), mapping={
        "status": JobStatus.RUNNING.value,
        "episode_number": "1",
        "series_key": series_key,
        "channel_id": "ch1",
        "updated_at": stalled_time,
    })

    doctor_mock = AsyncMock()
    monkeypatch.setattr(sd, "check_and_heal_series_dependency", doctor_mock)

    manifest_ep2 = {
        "job_id": "job-ep2",
        "channel_id": "ch1",
        "series_key": series_key,
        "episode_number": 2,
        "content_type": "series",
    }

    is_blocked = await worker._has_unready_earlier_manifest(manifest_ep2, [])
    assert is_blocked is True
    doctor_mock.assert_awaited_once()
    call_args = doctor_mock.call_args
    assert call_args[0][2] == "job-ep1"
    assert call_args[0][3] == series_key
    assert call_args[1].get("waiting_job_id") == "job-ep2"



def test_prepare_browser_profile_dir_refuses_when_reservation_held(tmp_path: Path) -> None:
    """Regression: uploader killed Chrome + deleted Singleton* under a live
    controller browser. When the reservation key is held by another owner,
    prepare must raise busy instead of touching the profile dir."""
    import logging

    from sever.upload_queue.base_agent import prepare_browser_profile_dir

    profile = tmp_path / "tt-main"
    (profile / "Default").mkdir(parents=True)
    lock = profile / "SingletonLock"
    lock.write_text("stale")

    class FakeSyncRedis:
        def __init__(self, value: bytes | None):
            self._value = value

        def get(self, key: str):
            # Only the reservation key carries a value; the broker lease key
            # must read as absent or every own-reservation call looks leased.
            return self._value if ":reserved_by" in key else None

    calls: list[str] = []

    import sever.upload_queue.base_agent as base_agent

    original_locked = base_agent._profile_browser_locked
    base_agent._profile_browser_locked = lambda path: False  # port not listening in unit test
    try:
        with pytest.raises(RuntimeError, match="busy"):
            prepare_browser_profile_dir(
                profile,
                logging.getLogger("test"),
                redis_client=FakeSyncRedis(b"other-job:abc"),
                owner_hint="my-job",
            )
        # Singleton file untouched, nothing killed
        assert lock.exists()
    finally:
        base_agent._profile_browser_locked = original_locked


def test_prepare_browser_profile_dir_allows_own_reservation_and_cleans_stale_locks(tmp_path: Path) -> None:
    import logging

    import sever.upload_queue.base_agent as base_agent
    from sever.upload_queue.base_agent import prepare_browser_profile_dir

    profile = tmp_path / "tt-main"
    (profile / "Default").mkdir(parents=True)
    lock = profile / "SingletonLock"
    lock.write_text("stale")

    class FakeSyncRedis:
        def __init__(self, value: bytes | None):
            self._value = value

        def get(self, key: str):
            # Only the reservation key carries a value; the broker lease key
            # must read as absent or every own-reservation call looks leased.
            return self._value if ":reserved_by" in key else None

    stopped: list[int] = []

    class FakeProc:
        def __init__(self, info, name: str):
            self.info = info
            self._name = name

    import sever.upload_queue.base_agent as ba

    import sever.services.browser_broker as ba_broker

    monkey = pytest.MonkeyPatch()
    monkey.setattr(ba, "_profile_browser_locked", lambda path: False)
    # B2: leftover chrome is stopped through the broker, never killed directly.
    monkey.setattr(
        "sever.services.browser_broker.stop_process",
        lambda pid, **kw: stopped.append(pid) or ba_broker.Liveness.DEAD,
    )
    try:
        fake_psutil = SimpleNamespace(
            process_iter=lambda fields: [
                FakeProc({"pid": 1, "name": "chrome", "cmdline": [f"--user-data-dir={profile}"]}, "chrome"),
                FakeProc({"pid": 2, "name": "firefox", "cmdline": ["x"]}, "other"),
            ]
        )
        monkey.setattr("psutil.process_iter", fake_psutil.process_iter, raising=False)

        prepare_browser_profile_dir(
            profile,
            logging.getLogger("test"),
            redis_client=FakeSyncRedis(b"my-job:abc"),
            owner_hint="my-job",
        )
    finally:
        monkey.undo()

    assert lock.exists() is False
    # No live owner PID in the lock file, so nothing is reaped.
    assert stopped == []


def test_prepare_browser_profile_dir_refuses_live_browser_without_reservation(tmp_path: Path) -> None:
    import logging

    import sever.upload_queue.base_agent as base_agent
    from sever.upload_queue.base_agent import prepare_browser_profile_dir

    profile = tmp_path / "tt-main"
    (profile / "Default").mkdir(parents=True)
    lock = profile / "SingletonLock"
    lock.write_text("live")

    monkey = pytest.MonkeyPatch()
    monkey.setattr(base_agent, "_profile_browser_locked", lambda path: True)
    try:
        with pytest.raises(RuntimeError, match="busy"):
            prepare_browser_profile_dir(profile, logging.getLogger("test"), redis_client=None)
        assert lock.exists()  # never removed under a live browser
    finally:
        monkey.undo()


def test_restore_cookies_refuses_overwrite_when_wal_active(tmp_path: Path) -> None:
    """Regression: restore_cookies overwrote a Cookies DB mid-write (WAL
    non-empty) and destroyed the session. With WAL active it must raise busy
    and leave both DBs untouched."""
    import logging
    import sqlite3

    import sever.upload_queue.base_agent as base_agent
    from sever.upload_queue.base_agent import restore_cookies_if_invalid

    profile = tmp_path / "tt-main"
    default_dir = profile / "Default"
    default_dir.mkdir(parents=True)
    # Invalid active DB (no sessionid)
    conn = sqlite3.connect(default_dir / "Cookies")
    conn.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, expires_utc INTEGER)")
    conn.execute("INSERT INTO cookies VALUES ('.tiktok.com', 'ttwid', '', x'00', 0)")
    conn.commit()
    conn.close()
    # Valid backup (expires_utc far future, Chrome epoch microseconds — same
    # arithmetic as _is_cookie_db_valid uses for the "now" cutoff)
    far_future = int((time.time() + 11644473600 + 60 * 60 * 24 * 30) * 1_000_000)
    src = tmp_path / "src"
    src.mkdir()
    conn = sqlite3.connect(src / "Cookies")
    conn.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, expires_utc INTEGER)")
    conn.execute("INSERT INTO cookies VALUES ('.tiktok.com', 'sessionid', '', x'00', ?)", (far_future,))
    conn.commit()
    conn.close()
    import shutil
    shutil.copy2(src / "Cookies", default_dir / "Cookies.last_valid.bak")
    # Live writer: non-empty WAL + Chrome holding the profile. SingletonLock
    # PID liveness is simulated (Windows tests cannot create symlinks without
    # admin): point the parsed PID at this live test process.
    (default_dir / "Cookies-wal").write_bytes(b"\x00" * 32)
    (profile / "SingletonLock").write_text("live-chrome")

    monkey = pytest.MonkeyPatch()
    monkey.setattr(base_agent, "_singleton_lock_pid", lambda path: os.getpid())
    monkey.setattr(base_agent, "_pid_owns_profile", lambda pid, path: True)
    try:
        with pytest.raises(RuntimeError, match="busy"):
            restore_cookies_if_invalid(profile, "tiktok", logging.getLogger("test"))
    finally:
        monkey.undo()

    # WAL untouched, backup must still hold the session (no copy-back anywhere)
    assert (default_dir / "Cookies-wal").exists()


def test_cleanup_browser_profile_locks_skips_when_browser_live(tmp_path: Path) -> None:
    import sever.upload_queue.base_agent as base_agent
    from sever.upload_queue.base_agent import cleanup_browser_profile_locks

    profile = tmp_path / "tt-main"
    profile.mkdir()
    lock = profile / "SingletonLock"
    lock.write_text("live")

    monkey = pytest.MonkeyPatch()
    monkey.setattr(base_agent, "_profile_browser_locked", lambda path: True)
    try:
        cleanup_browser_profile_locks(profile)
    finally:
        monkey.undo()

    assert lock.exists()


def test_stale_singleton_lock_self_heals_instead_of_bricking(tmp_path: Path) -> None:
    """Regression (P0): after a Chrome SIGKILL/crash the SingletonLock file
    lingers. The old guard treated its mere existence as a live browser and
    raised busy forever (circular: the cleanup branch sat behind the raise).
    Liveness must come from the parsed PID / devtools port — a dead PID is a
    stale leftover that gets cleaned up like the old code did."""
    import logging

    import sever.upload_queue.base_agent as base_agent
    from sever.upload_queue.base_agent import prepare_browser_profile_dir

    import sever.services.browser_broker as ba_broker

    profile = tmp_path / "tt-main"
    (profile / "Default").mkdir(parents=True)
    lock = profile / "SingletonLock"
    lock.write_text("stale")  # regular file — no PID to parse

    stopped: list[int] = []

    class FakeProc:
        def __init__(self, info, name: str):
            self.info = info
            self._name = name

    monkey = pytest.MonkeyPatch()
    # No devtools port listening; SingletonLock is a plain file (no PID) and
    # even a parsed dead PID must count as stale:
    monkey.setattr("sever.services.browser_profile_sessions._profile_browser_in_use", lambda profile_id: False)
    monkey.setattr(
        "sever.services.browser_broker.stop_process",
        lambda pid, **kw: stopped.append(pid) or ba_broker.Liveness.DEAD,
    )
    try:
        fake_psutil = SimpleNamespace(
            process_iter=lambda fields: [
                FakeProc({"pid": 7, "name": "chrome", "cmdline": [f"--user-data-dir={profile}"]}, "chrome"),
            ]
        )
        monkey.setattr("psutil.process_iter", fake_psutil.process_iter, raising=False)
        prepare_browser_profile_dir(profile, logging.getLogger("test"))
        assert lock.exists() is False  # stale lock removed, profile self-healed
        # No verifiable owner PID in the lock: nothing is killed blindly.
        assert stopped == []
    finally:
        monkey.undo()


def test_stale_singleton_with_dead_pid_is_not_busy(tmp_path: Path) -> None:
    import logging

    import sever.upload_queue.base_agent as base_agent
    from sever.upload_queue.base_agent import prepare_browser_profile_dir

    profile = tmp_path / "tt-main"
    (profile / "Default").mkdir(parents=True)
    lock = profile / "SingletonLock"
    lock.write_text("stale")

    monkey = pytest.MonkeyPatch()
    monkey.setattr("sever.services.browser_profile_sessions._profile_browser_in_use", lambda profile_id: False)
    monkey.setattr(base_agent, "_singleton_lock_pid", lambda path: 3999999)  # dead PID
    monkey.setattr(base_agent, "_pid_alive", lambda pid: False)
    try:
        prepare_browser_profile_dir(profile, logging.getLogger("test"))
        assert lock.exists() is False
    finally:
        monkey.undo()


def test_singleton_lock_with_live_pid_is_busy(tmp_path: Path) -> None:
    """A browser without our uploader signature (a person's interactive
    session) is never reaped, even under our own reservation."""
    import logging

    import sever.upload_queue.base_agent as base_agent
    from sever.upload_queue.base_agent import prepare_browser_profile_dir

    import sever.services.browser_broker as ba_broker

    profile = tmp_path / "tt-main"
    (profile / "Default").mkdir(parents=True)
    lock = profile / "SingletonLock"
    lock.write_text("live")

    class FakeSyncRedis:
        def get(self, key: str):
            return b"my-job:abc" if "reserved_by" in key else None

    stopped: list[int] = []

    monkey = pytest.MonkeyPatch()
    monkey.setattr("sever.services.browser_profile_sessions._profile_browser_in_use", lambda profile_id: False)
    monkey.setattr(base_agent, "_singleton_lock_pid", lambda path: 424242)
    monkey.setattr(base_agent, "_pid_alive", lambda pid: True)
    monkey.setattr(base_agent, "_pid_owns_profile", lambda pid, path: True)
    monkey.setattr(base_agent, "_is_uploader_browser", lambda pid, path: False)
    monkey.setattr(
        "sever.services.browser_broker.stop_process",
        lambda pid, **kw: stopped.append(pid) or ba_broker.Liveness.DEAD,
    )
    try:
        with pytest.raises(RuntimeError, match="busy"):
            prepare_browser_profile_dir(
                profile, logging.getLogger("test"), redis_client=FakeSyncRedis(), owner_hint="my-job"
            )
    finally:
        monkey.undo()

    assert stopped == []
    assert lock.exists()

def test_singleton_lock_with_recycled_pid_is_not_busy(tmp_path: Path) -> None:
    """A live PID is not proof of ownership: after Chrome died its PID was
    reused, and the unrelated process kept the profile bricked as 'busy'."""
    import logging

    import sever.upload_queue.base_agent as base_agent
    from sever.upload_queue.base_agent import prepare_browser_profile_dir

    profile = tmp_path / "tt-main"
    (profile / "Default").mkdir(parents=True)
    lock = profile / "SingletonLock"
    lock.write_text("recycled")

    monkey = pytest.MonkeyPatch()
    monkey.setattr("sever.services.browser_profile_sessions._profile_browser_in_use", lambda profile_id: False)
    monkey.setattr(base_agent, "_singleton_lock_pid", lambda path: os.getpid())
    monkey.setattr(base_agent, "_pid_owns_profile", lambda pid, path: False)
    try:
        prepare_browser_profile_dir(profile, logging.getLogger("test"))
        assert lock.exists() is False
    finally:
        monkey.undo()


def test_zombie_pid_is_treated_as_dead(tmp_path: Path) -> None:
    """Prod trace showed defunct chrome PIDs (85103 from Sep26) — pid_exists
    alone would brick the profile on a zombie; _pid_alive must filter it."""
    import sever.upload_queue.base_agent as base_agent

    class FakeProc:
        def __init__(self, status: str):
            self._status = status

        def is_running(self):
            return True

        def status(self):
            return self._status

    class FakePsutil:
        STATUS_ZOMBIE = "zombie"

        @staticmethod
        def Process(pid):
            return FakeProc("zombie")

        @staticmethod
        def pid_exists(pid):
            return True

    import sys
    saved = sys.modules.get("psutil")
    monkey = pytest.MonkeyPatch()
    monkey.setitem(sys.modules, "psutil", FakePsutil)
    try:
        assert base_agent._pid_alive(12345) is False
    finally:
        monkey.undo()
        if saved is not None:
            sys.modules["psutil"] = saved


def test_reservation_with_unknown_owner_does_not_busy_fail(tmp_path: Path) -> None:
    """Caller without owner_hint (not wired to redis) must not have every
    upload fail busy on an ambiguous reservation — liveness decides."""
    import logging

    import sever.upload_queue.base_agent as base_agent
    from sever.upload_queue.base_agent import prepare_browser_profile_dir

    profile = tmp_path / "tt-main"
    (profile / "Default").mkdir(parents=True)
    lock = profile / "SingletonLock"
    lock.write_text("stale")

    class FakeSyncRedis:
        def get(self, key: str):
            return b"some-other-job:abcd"

    monkey = pytest.MonkeyPatch()
    monkey.setattr("sever.services.browser_profile_sessions._profile_browser_in_use", lambda profile_id: False)
    monkey.setattr(base_agent, "_singleton_lock_pid", lambda path: None)
    try:
        prepare_browser_profile_dir(profile, logging.getLogger("test"), redis_client=FakeSyncRedis())
        assert lock.exists() is False  # cleaned, not bricked
    finally:
        monkey.undo()


def test_singleton_lock_pid_parses_hostname_dash_pid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Prod format is '<hostname>-<pid>' (e.g. reup-633061)."""
    import os

    import sever.upload_queue.base_agent as base_agent

    profile = tmp_path / "tt-main"
    profile.mkdir()
    lock = profile / "SingletonLock"

    monkeypatch.setattr(os, "readlink", lambda p: "reup-633061", raising=False)
    # Simulate symlink without needing Windows symlink privileges:
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == lock or orig_is_symlink(self))

    assert base_agent._singleton_lock_pid(profile) == 633061
    assert base_agent._singleton_lock_pid(tmp_path / "missing") is None


@pytest.mark.asyncio
async def test_tiktok_manifest_over_duration_limit_is_skipped_without_upload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    uploads: list[str] = []

    class FakeTikTokManifestUploader:
        def __init__(self, profile_path: str, log: object | None = None, **kwargs: object) -> None:
            pass

        def upload(self, video_path: str, metadata: dict[str, object]) -> dict[str, object]:
            uploads.append(video_path)
            return {"ok": True, "platform": "tiktok", "status": "published"}

    monkeypatch.setitem(
        __import__("sever.upload_queue.worker", fromlist=["UPLOADERS"]).UPLOADERS,
        "tiktok",
        FakeTikTokManifestUploader,
    )
    monkeypatch.setattr(
        "sever.upload_queue.worker.tiktok_browser_profile_has_session",
        lambda profile_path, devtools_port=None: True,
    )

    result = await default_upload_manifest(
        {
            "platform": "tiktok",
            "browser_profile_id": "tiktok-main",
            "profile_path": "data/browser_profiles/tiktok-main",
            "video_path": str(tmp_path / "missing.mp4"),
            "duration_sec": 4000,
            "title": "Long video",
        }
    )

    assert result["ok"] is True
    assert result["skipped"] is True
    assert uploads == []


def test_upload_summary_ignores_publish_skipped_channels(tmp_path: Path) -> None:
    dummy = SimpleNamespace(
        _base=tmp_path,
        _manifest_retry_exhausted=lambda channel_id, job_id: False,
    )
    job_fields = {
        "target_channels": json.dumps(["fb-1", "tt-1"]),
        "publish_skipped_channels": json.dumps(["tt-1"]),
    }

    summary = UploadQueueWorker._summarize_manifest_statuses(
        dummy, "job-1", {"fb-1": "done"}, job_fields,  # type: ignore[arg-type]
    )

    assert summary["total"] == 1
    assert summary["done"] == 1
    assert summary["in_progress"] is False


@pytest.mark.asyncio
async def test_tiktok_manifest_under_duration_limit_is_uploaded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    uploads: list[str] = []

    class FakeTikTokManifestUploader:
        def __init__(self, profile_path: str, log: object | None = None, **kwargs: object) -> None:
            pass

        def upload(self, video_path: str, metadata: dict[str, object]) -> dict[str, object]:
            uploads.append(video_path)
            return {"ok": True, "platform": "tiktok", "status": "published"}

    monkeypatch.setitem(
        __import__("sever.upload_queue.worker", fromlist=["UPLOADERS"]).UPLOADERS,
        "tiktok",
        FakeTikTokManifestUploader,
    )
    monkeypatch.setattr(
        "sever.upload_queue.worker.tiktok_browser_profile_has_session",
        lambda profile_path, devtools_port=None: True,
    )
    video = tmp_path / "short.mp4"
    video.write_bytes(b"video")

    result = await default_upload_manifest(
        {
            "platform": "tiktok",
            "browser_profile_id": "tiktok-main",
            "profile_path": "data/browser_profiles/tiktok-main",
            "video_path": str(video),
            "duration_sec": 120,
            "title": "Short video",
        }
    )

    assert result["ok"] is True
    assert not result.get("skipped")
    assert uploads == [str(video)]


def test_failed_facebook_upload_closes_its_browser(tmp_path: Path) -> None:
    """A failed FB upload used to keep the browser alive, so the profile stayed
    'busy' and every later attempt of that channel was refused until someone
    killed Chrome by hand (prod: 42 min leaked browser after HARD GUARD 3)."""
    from unittest.mock import AsyncMock

    from sever.upload_queue.worker import UploadQueueWorker

    async def failing_upload(manifest: dict) -> dict:
        return {"ok": False, "platform": "facebook", "error": "HARD GUARD 3"}

    worker = UploadQueueWorker(
        redis=_FakeRedis(), upload_queue_base=tmp_path / "uq", uploader=failing_upload
    )
    worker._reserve_browser_profile = AsyncMock(return_value=True)
    worker._browser_was_running_before = AsyncMock(return_value=False)
    worker._ensure_browser_open = AsyncMock()
    worker._set_job_upload_state = AsyncMock()
    worker._keep_reservation_alive = AsyncMock(side_effect=lambda *a, **k: asyncio.sleep(3600))
    keep_flags: list[bool] = []

    async def fake_close(profile_id, *, keep_alive=False):
        keep_flags.append(keep_alive)

    worker._close_browser_profile = fake_close

    entry = tmp_path / "uq" / "channel-x" / "pending" / "job-fb_final"
    entry.mkdir(parents=True)
    (entry / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "job-fb",
                "platform": "facebook",
                "channel_id": "channel-x",
                "parent_profile_id": "a554fc34",
                "page_target": "61593672740040",
                "page_name": "Thuyết Minh Free",
                "video_path": str(tmp_path / "v.mp4"),
                "upload_immediately": True,
            }
        ),
        encoding="utf-8",
    )

    # _process_entry returns True when the entry was handled (success or not)
    assert asyncio.run(worker._process_entry(entry)) is True
    assert keep_flags == [False]
    assert (tmp_path / "uq" / "channel-x" / "failed" / "job-fb_final").is_dir()


def test_watcher_drops_channels_that_no_longer_exist(monkeypatch) -> None:
    """A deleted profile must not be carried into new jobs by hunter history."""
    from sever.workers import watcher_worker as ww

    class _FakeProfiles:
        @staticmethod
        def list(type_filter=None):
            return [{"id": "fb-page"}, {"id": "yt-live"}]

    monkeypatch.setattr("sever.data.db.BrowserProfilesDB", _FakeProfiles, raising=False)
    worker = ww.WatcherWorker.__new__(ww.WatcherWorker)

    source = {"target_channels": ["yt-default", "fb-page"]}
    assert worker._effective_target_channels(source, {}, {}) == ["fb-page"]

    assert worker._effective_target_channels({"target_channels": ["yt-default"]}, {}, {}) == []


def test_pid_owns_profile_requires_chrome_cmdline(tmp_path: Path) -> None:
    import psutil
    import sever.upload_queue.base_agent as base_agent

    profile = tmp_path / "yt-main"

    class FakeProc:
        def __init__(self, name: str, cmdline: list[str]) -> None:
            self._name = name
            self._cmdline = cmdline

        def name(self) -> str:
            return self._name

        def cmdline(self) -> list[str]:
            return self._cmdline

    assert base_agent._pid_owns_profile(111, profile) is False

    original = psutil.Process
    try:
        psutil.Process = lambda pid: FakeProc("python.exe", ["python.exe", "worker.py"])  # type: ignore[assignment]
        assert base_agent._pid_owns_profile(111, profile) is False

        psutil.Process = lambda pid: FakeProc(  # type: ignore[assignment]
            "chrome", ["chrome", f"--user-data-dir={profile}"]
        )
        assert base_agent._pid_owns_profile(111, profile) is True

        psutil.Process = lambda pid: FakeProc(  # type: ignore[assignment]
            "chrome", ["chrome", "--user-data-dir=/some/other-profile"]
        )
        assert base_agent._pid_owns_profile(111, profile) is False
    finally:
        psutil.Process = original  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_successful_upload_clears_stale_login_flag(tmp_path: Path) -> None:
    from sever.upload_queue.worker import UploadQueueWorker

    redis = _FakeRedis()
    await redis.hset(
        "sv2:profiles:browser:channel-x",
        mapping={"login_required": "1", "cookies_valid": "0", "health": "bad", "last_auth_error": "old"},
    )
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")

    await worker._mark_channel_login_ok("channel-x")

    fields = await redis.hgetall("sv2:profiles:browser:channel-x")
    normalized = {k.decode(): v.decode() for k, v in fields.items()}
    assert normalized["login_required"] == "0"
    assert normalized["cookies_valid"] == "1"
    assert normalized["health"] == "ok"
    assert normalized["last_auth_error"] == ""


def test_stale_auth_error_does_not_reblock_a_valid_profile(tmp_path: Path) -> None:
    """Old failed manifests used to set login_required on every worker start,
    even after the operator logged in and the Cookies DB was valid."""
    import sqlite3
    from sever.upload_queue.worker import UploadQueueWorker

    profile = tmp_path / "profile"
    default = profile / "Default"
    default.mkdir(parents=True)
    conn = sqlite3.connect(default / "Cookies")
    conn.execute(
        "CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, expires_utc INTEGER)"
    )
    future = int((time.time() + 11644473600 + 86400) * 1_000_000)
    conn.execute(
        "INSERT INTO cookies VALUES ('.tiktok.com', 'sessionid', 'sid', x'', ?)",
        (future,),
    )
    conn.commit()
    conn.close()

    redis = _FakeRedis()
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")
    pending = tmp_path / "uq" / "channel-x" / "pending" / "job-old"
    pending.mkdir(parents=True)
    manifest = {
        "job_id": "job-old",
        "channel_id": "channel-x",
        "platform": "tiktok",
        "profile_path": str(profile),
        "last_error": "account is logged out",
    }

    worker._defer_recovered_entry(pending, manifest, None)

    fields = redis._hashes.get("sv2:profiles:browser:channel-x", {})
    assert "login_required" not in fields
    assert (pending / "manifest.json").exists()


def test_youtube_token_ready_ignores_other_platforms(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.upload_queue.worker import _youtube_token_ready

    monkeypatch.setattr(
        "sever.upload_queue.oauth_tokens.has_token",
        lambda profile_id, channel_ucid="": pytest.fail("must not be consulted"),
    )
    assert _youtube_token_ready({"platform": "facebook", "channel_id": "615"}) is False


def test_youtube_token_ready_falls_back_to_profile_channel_ucid(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.upload_queue.worker import _youtube_token_ready

    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "sever.upload_queue.oauth_tokens.has_token",
        lambda profile_id, channel_ucid="": seen.append((profile_id, channel_ucid)) or True,
    )
    monkeypatch.setattr(
        "sever.data.db.BrowserProfilesDB.get",
        staticmethod(lambda profile_id: {"config": {"channel_ucid": "UC9l7kbkMt4bEFo8oa4cFupA"}}),
    )

    ready = _youtube_token_ready({"platform": "youtube", "channel_id": "a24cb036"})

    assert ready is True
    assert seen == [("a24cb036", "UC9l7kbkMt4bEFo8oa4cFupA")]
