"""Test suite for AI Vision Inspector & Self-Healing Sentinel in Upload Queue.
Tests are completely isolated with mocks to guarantee 0% production side-effects.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sever.upload_queue.ai_sentinel import AISentinel
from sever.upload_queue.base_agent import BaseAgentUploader
from sever.upload_queue.facebook_uploader import FacebookManifestUploader
from sever.upload_queue.tiktok_uploader import TikTokManifestUploader


@pytest.fixture(autouse=True)
def isolate_sentinel_provider_calls(monkeypatch):
    """Exercise local detector contracts without contacting configured providers."""
    from unittest.mock import AsyncMock
    monkeypatch.setattr(AISentinel, "_get_tiers", AsyncMock(return_value=[]))


@pytest.mark.asyncio
async def test_ai_sentinel_channel_verification_matching() -> None:
    """Test Gate 1: Channel matches expected name."""
    sentinel = AISentinel()
    page_text = "Chào mừng bạn đến với YouTube Studio. Kênh: ReviewSinhTồn_chu.maitv99 - Thống kê và video mới nhất."
    
    result = await sentinel.verify_channel(
        expected_channel="ReviewSinhTồn_chu.maitv99",
        page_text=page_text,
        platform="youtube",
    )
    assert result["matched"] is True
    assert result["confidence"] >= 0.8


@pytest.mark.asyncio
async def test_ai_sentinel_channel_verification_mismatch() -> None:
    """Test Gate 1: Channel mismatch detected."""
    sentinel = AISentinel()
    page_text = "YouTube Studio - Kênh Hoạt Hình Vui Nhộn 3D - Bảng điều khiển"
    
    result = await sentinel.verify_channel(
        expected_channel="ReviewSinhTồn_chu.maitv99",
        page_text=page_text,
        platform="youtube",
    )
    assert result["matched"] is False


@pytest.mark.asyncio
async def test_ai_sentinel_obstacle_detection_and_healing() -> None:
    """Test Gate 2: Step obstacle detected with dismissal button advice."""
    sentinel = AISentinel()
    popup_text = "Cập nhật điều khoản: YouTube đã cập nhật chính sách cộng đồng. Nhấn [Tôi hiểu rồi] để tiếp tục tải video."
    
    advice = await sentinel.inspect_step_or_heal(
        step_name="open_studio",
        expected_goal="Mở studio tải video",
        page_text=popup_text,
        platform="youtube",
    )
    assert advice["status"] == "BLOCKED"
    assert advice["action"] == "DISMISS"
    assert advice["target_button_text"] in ("Tôi hiểu rồi", "tiếp tục") or bool(advice["target_button_text"])


@pytest.mark.asyncio
async def test_ai_sentinel_final_verification_published() -> None:
    """Test Gate 3: Final confirmation when video is published."""
    sentinel = AISentinel()
    done_text = "Video đã được xuất bản! Liên kết xem video: https://youtu.be/sample999. Video đã sẵn sàng trên kênh."
    
    confirmation = await sentinel.verify_upload_done(
        platform="youtube",
        page_text=done_text,
        current_url="https://studio.youtube.com/video/sample999/edit",
    )
    assert confirmation["is_done"] is True
    assert confirmation["status"] == "PUBLISHED"
    assert confirmation["published_url"] == "https://youtu.be/sample999"


@pytest.mark.asyncio
async def test_ai_sentinel_ignores_unrelated_scheduled_text_and_external_youtube_urls() -> None:
    sentinel = AISentinel()

    for text in (
        "Your upload is processing. Next scheduled check in 5 minutes.",
        "See reference: https://www.youtube.com/watch?v=unrelated",
    ):
        result = await sentinel.verify_upload_done(
            platform="youtube", page_text=text, current_url="https://studio.youtube.com/upload",
        )
        assert result["is_done"] is False
        assert result["status"] == "PROCESSING"


@pytest.mark.asyncio
async def test_ai_sentinel_uses_platform_specific_done_detection() -> None:
    result = await AISentinel().verify_upload_done(
        platform="facebook",
        page_text="Video của bạn đã được lên lịch. https://youtu.be/unrelated",
        current_url="https://business.facebook.com",
    )
    assert result["is_done"] is False


@pytest.mark.asyncio
async def test_ai_sentinel_final_verification_scheduled() -> None:
    """Test Gate 3: Final confirmation when video is scheduled."""
    sentinel = AISentinel()
    scheduled_text = "Video của bạn đã được lên lịch đăng vào 18:00 ngày 15/09/2026. Bạn có thể đóng cửa sổ này."
    
    confirmation = await sentinel.verify_upload_done(
        platform="youtube",
        page_text=scheduled_text,
        current_url="https://studio.youtube.com",
    )
    assert confirmation["is_done"] is True
    assert confirmation["status"] == "SCHEDULED"


def test_base_agent_self_healing_lifecycle(tmp_path: Path) -> None:
    """Test BaseAgentUploader execute_step automatic self-healing on failure."""
    uploader = BaseAgentUploader(
        platform="youtube",
        profile_path=str(tmp_path / "profile"),
        job_id="test_heal_job",
    )

    # Fake sentinel that advises to click "Bỏ qua"
    class FakeSentinel:
        async def inspect_step_or_heal(self, *a, **kw):
            return {
                "status": "BLOCKED",
                "action": "DISMISS",
                "target_button_text": "Bỏ qua",
                "reason": "Popup khảo sát đang che nút",
            }

    uploader.sentinel = FakeSentinel()  # type: ignore[assignment]

    popup_visible = True
    dismissed_buttons: list[str] = []

    def fake_action():
        nonlocal popup_visible
        if popup_visible:
            raise RuntimeError("Element not clickable: overlay is covering target")
        return "SUCCESS_DATA"

    def fake_heal(btn_text: str) -> bool:
        nonlocal popup_visible
        dismissed_buttons.append(btn_text)
        popup_visible = False  # Dismissed!
        return True

    # Execute step with heal_callback
    result = uploader.execute_step(
        step_num=2,
        step_name="upload_dialog",
        action=fake_action,
        expected_goal="Mở hộp thoại upload",
        heal_callback=fake_heal,
    )

    assert result == "SUCCESS_DATA"
    assert dismissed_buttons == ["Bỏ qua"]
    assert uploader.step_history[-1]["status"] == "self_healed"
    assert "Popup khảo sát" in uploader.step_history[-1]["healed_obstacle"]


