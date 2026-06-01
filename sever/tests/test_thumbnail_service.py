from pathlib import Path

import pytest
from PIL import Image

from sever.services.thumbnail_service import TextBox, ThumbnailLayout, ThumbnailRequest, ThumbnailService


@pytest.mark.asyncio
async def test_video_thumbnail_uses_job_output_path(tmp_path: Path) -> None:
    cover = tmp_path / "job" / "cover.jpg"
    cover.parent.mkdir()
    Image.new("RGB", (1280, 720), color="white").save(cover)
    service = ThumbnailService()

    result = await service.prepare_upload_thumbnail(
        ThumbnailRequest(
            job_id="job-1",
            content_type="video",
            episode_number=None,
            series_key="",
            cover_path=str(cover),
            title="Bí mật bị lộ",
            output_dir=str(cover.parent),
        )
    )

    assert Path(result) == cover.parent / "upload_thumbnail.jpg"
    assert Path(result).exists()


@pytest.mark.asyncio
async def test_series_thumbnail_reuses_episode_one_path(tmp_path: Path) -> None:
    cover_1 = tmp_path / "ep1" / "cover.jpg"
    cover_2 = tmp_path / "ep2" / "cover.jpg"
    cover_1.parent.mkdir()
    cover_2.parent.mkdir()
    Image.new("RGB", (1280, 720), color="white").save(cover_1)
    Image.new("RGB", (1280, 720), color="black").save(cover_2)
    service = ThumbnailService()

    first = await service.prepare_upload_thumbnail(
        ThumbnailRequest("episode-1", "playlist", 1, "series-1", str(cover_1), "Cô dâu bị lừa", str(cover_1.parent))
    )
    second = await service.prepare_upload_thumbnail(
        ThumbnailRequest("episode-2", "playlist", 2, "series-1", str(cover_2), "Tập tiếp theo", str(cover_2.parent))
    )

    assert first == second
    assert Path(first).name.endswith(".jpg")
    assert Path(first).parent.name == "series_thumbnails"


@pytest.mark.asyncio
async def test_vision_detector_is_used_before_local_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cover = tmp_path / "cover.jpg"
    Image.new("RGB", (1280, 720), color="white").save(cover)
    calls: list[tuple[str, int, int]] = []

    def detector(path: str, width: int, height: int) -> dict[str, int]:
        calls.append((path, width, height))
        return {"x": 100, "y": 100, "width": 500, "height": 180}

    service = ThumbnailService(vision_detector=detector)
    monkeypatch.setattr(service, "_detect_local_text_box", lambda image: pytest.fail("OCR should not run after a valid vision box"))

    result = await service.prepare_upload_thumbnail(
        ThumbnailRequest("job-1", "video", None, "", str(cover), "Sự thật quá sốc", str(tmp_path))
    )

    assert calls == [(str(cover), 1280, 720)]
    assert Path(result).exists()


def test_invalid_vision_box_is_rejected() -> None:
    service = ThumbnailService()

    box = service._parse_box({"x": 0, "y": 0, "width": -1, "height": 100})

    assert box == TextBox(0, 0, -1, 100)
    assert box.valid_for(1280, 720) is False


def test_thumbnail_vision_service_parses_streamed_chat_content() -> None:
    from sever.services.thumbnail_vision_service import ThumbnailVisionService

    response = """data: {"choices":[{"delta":{"content":"```json\\n{\\\"x\\\": 114, "}}]}

data: {"choices":[{"delta":{"content":"\\\"y\\\": 35, \\\"width\\\": 772, \\\"height\\\": 237}\\n```"}}]}

data: [DONE]
"""
    service = ThumbnailVisionService([])

    box = service._parse_box(service._chat_content(response))

    assert box == TextBox(114, 35, 772, 237)


def test_long_thumbnail_text_wraps_without_truncation() -> None:
    from PIL import Image, ImageDraw

    service = ThumbnailService()
    canvas = Image.new("RGB", (1703, 957), color="white")
    draw = ImageDraw.Draw(canvas)
    text = "Đạo hữu cứ yên tâm, phụ nữ đều do nước làm nên"
    box = TextBox(114, 35, 772, 237)

    font, lines, line_height = service._fit_text(text, draw, box, canvas.height)

    assert " ".join(lines).lower() == text.lower()
    assert line_height * len(lines) <= box.height
    assert all(draw.textbbox((0, 0), line.upper(), font=font)[2] <= box.width for line in lines)


def test_ai_thumbnail_layout_lines_and_font_are_used_when_they_fit() -> None:
    from PIL import Image, ImageDraw

    service = ThumbnailService()
    canvas = Image.new("RGB", (1703, 957), color="white")
    draw = ImageDraw.Draw(canvas)
    box = TextBox(114, 35, 772, 237)
    layout = ThumbnailLayout(box, font_size=36, lines=("ĐẠO HỮU CỨ YÊN TÂM, PHỤ NỮ ĐỀU DO NƯỚC LÀM NÊN",))

    font, lines, line_height = service._fit_text("ignored fallback text", draw, box, canvas.height, layout)

    assert lines == list(layout.lines)
    assert line_height * len(lines) <= box.height
    assert all(draw.textbbox((0, 0), line.upper(), font=font)[2] <= box.width for line in lines)


def test_thumbnail_vision_service_parses_ai_layout() -> None:
    from sever.services.thumbnail_vision_service import ThumbnailVisionService

    service = ThumbnailVisionService([])

    layout = service._parse_layout('{"x":114,"y":35,"width":772,"height":237,"font_size":48,"lines":["A","B"]}')

    assert layout == ThumbnailLayout(TextBox(114, 35, 772, 237), 48, ("A", "B"))


def test_subtitle_band_single_line_uses_most_of_box_height() -> None:
    from PIL import Image, ImageDraw

    service = ThumbnailService()
    canvas = Image.new("RGB", (1920, 1080), color="white")
    draw = ImageDraw.Draw(canvas)
    box = TextBox(145, 740, 1715, 99)

    font, lines, line_height = service._fit_text("Tông Môn Thực Thần Tập 3", draw, box, canvas.height)

    assert len(lines) == 1
    assert line_height >= int(box.height * 0.72)
    assert line_height <= box.height - max(12, int(box.height * 0.16))
    assert all(draw.textbbox((0, 0), line.upper(), font=font)[2] <= box.width - max(16, int(box.width * 0.08)) for line in lines)


@pytest.mark.asyncio
async def test_thumbnail_vision_service_sends_image_to_copilot_default_endpoint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from unittest.mock import Mock

    from sever.services.thumbnail_vision_service import ThumbnailVisionService

    image_path = tmp_path / "cover.jpg"
    Image.new("RGB", (16, 9), color="white").save(image_path)

    class FakeResponse:
        status = 200

        async def text(self) -> str:
            return '{"choices":[{"message":{"content":"{\\"x\\":145,\\"y\\":740,\\"width\\":1715,\\"height\\":99,\\"font_size\\":64,\\"lines\\":[\\"TEST\\"]}"}}]}'

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

        def post(self, url: str, json: dict, headers: dict, timeout: int):
            assert url == "http://localhost:8002/v1/chat/completions"
            assert json["model"] == "copilot"
            assert json["temperature"] == 0
            assert json["response_format"] == {"type": "json_object"}
            content = json["messages"][0]["content"]
            assert content[0]["type"] == "text"
            assert "Return only valid JSON" in content[0]["text"]
            assert content[1]["type"] == "image_url"
            assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
            assert headers == {}
            assert timeout == 60
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = ThumbnailVisionService([{"provider": "copilot"}])

    layout = await service.detect_layout(str(image_path), 1920, 1080)

    assert layout == ThumbnailLayout(TextBox(145, 740, 1715, 99), 64, ("TEST",))


def test_single_line_ai_layout_expands_narrow_text_box() -> None:
    service = ThumbnailService()

    layout = service._parse_layout({"x": 114, "y": 35, "width": 772, "height": 237, "font_size": 36, "lines": ["ĐẠO HỮU CỨ YÊN TÂM, PHỤ NỮ ĐỀU DO NƯỚC LÀM NÊN"]})

    assert layout == ThumbnailLayout(TextBox(74, 35, 1292, 237), 36, ("ĐẠO HỮU CỨ YÊN TÂM, PHỤ NỮ ĐỀU DO NƯỚC LÀM NÊN",))


def test_cover_region_falls_back_to_gradient_when_inpaint_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image

    service = ThumbnailService()
    canvas = Image.new("RGB", (400, 200), color="white")
    monkeypatch.setattr(service, "_inpaint_region", lambda image, box: False)

    service._cover_region(canvas, TextBox(50, 50, 200, 80))

    assert canvas.getpixel((150, 90)) != (255, 255, 255)


def test_local_detection_finds_existing_subtitle_band_on_real_cover() -> None:
    cover = Path("output/Tông Môn Thực Thần Tập 3/cover.jpg")
    if not cover.exists():
        pytest.skip("local real-cover fixture is not present")
    image = Image.open(cover).convert("RGB")
    service = ThumbnailService()

    box = service._detect_local_text_box(image)

    assert box is not None
    assert 690 <= box.y <= 760
    assert 85 <= box.height <= 180
    assert box.x < 240
    assert box.x + box.width > 1050
