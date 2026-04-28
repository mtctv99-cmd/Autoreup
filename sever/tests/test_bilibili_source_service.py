from __future__ import annotations

import pytest

from sever.services.bilibili_source_service import BilibiliSourceService


class _BilibiliService:
    def __init__(self) -> None:
        self.min_tiers: list[str] = []

    async def get_account_for_task(self, min_tier: str = "guest"):
        self.min_tiers.append(min_tier)
        return None


@pytest.mark.asyncio
async def test_source_html_fetch_uses_runtime_bilibili_scan_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    service = BilibiliSourceService()
    service._bili_service = _BilibiliService()
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        '{"workers":{"BILIBILI_TIER_CONFIG":{"source_scan":"member"}}}',
    )

    videos = await service.get_videos_from_html("https://www.bilibili.com/video/BV1234567890")

    assert videos == []
    assert service._bili_service.min_tiers == ["member"]
