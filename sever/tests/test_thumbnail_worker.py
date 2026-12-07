from __future__ import annotations

import base64
import io
import json
import urllib.error
from pathlib import Path

import pytest
from PIL import Image

from sever.control.factory import build_worker_runtime
from sever.control.registry import WORKER_TYPE_NAMES
from sever.core.keys import chunk_key, job_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers import thumbnail_worker
from sever.workers.thumbnail_worker import (
    _parse_chat_json_response,
    _resolve_endpoints_from_tiers,
    compose_drama_thumbnail,
    generate_ai_thumbnail_for_job,
)


def _png_bytes(width: int = 512, height: int = 286, color: tuple[int, int, int] = (30, 50, 80)) -> bytes:
    im = Image.new("RGB", (width, height), color)
    # Paint a bright corner marker at bottom-right to verify crop removes Gemini sparkle
    for x in range(width - 24, width):
        for y in range(height - 24, height):
            im.putpixel((x, y), (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_resolve_endpoints_maps_deprecated_beam_free() -> None:
    tiers = [
        {"base_url": "http://127.0.0.1:18080/v1", "model": "gemini-3.5-flash-lite", "api_key": "k1", "enabled": True},
        {"base_url": "http://localhost:20128/v1", "model": "ocg/beam-free", "enabled": True},
    ]
    url_18080, key_18080, vision_model, opencode = _resolve_endpoints_from_tiers(tiers)
    assert url_18080 == "http://127.0.0.1:18080/v1"
    assert key_18080 == "k1"
    assert vision_model == "gemini-3.5-flash-lite"
    assert opencode == [("http://localhost:20128/v1", "ocg/beam-contributor")]


def test_parse_chat_json_handles_inline_done_suffix() -> None:
    payload = json.dumps(
        {"choices": [{"message": {"content": "```json\n{\"badge\":\"NGƯỢC TÂM\",\"line1\":\"A\",\"line2\":\"B\",\"line3\":\"C\"}\n```"}}]}
    ) + "data: [DONE]\n"
    parsed = _parse_chat_json_response(payload)
    assert parsed["badge"] == "NGƯỢC TÂM"


def test_compose_drama_thumbnail_outputs_1280x720_and_crops_corner(tmp_path: Path) -> None:
    out = compose_drama_thumbnail(
        _png_bytes(512, 286, color=(20, 40, 70)),
        tmp_path / "ai_thumbnail.jpg",
        badge="NGƯỢC TÂM",
        line1="99 LẦN BỊ TỪ CHỐI",
        line2="LẦN THỨ 100",
        line3="TÔI QUAY LƯNG RỜI ĐI!",
        crop_gemini_watermark=True,
    )
    assert out.exists()
    with Image.open(out) as rendered:
        assert rendered.size == (1280, 720)
        # Bottom-right corner must NOT have the white marker from raw image
        r, g, b = rendered.getpixel((1270, 710))
        assert max(r, g, b) < 150


def test_thumbnail_worker_registered_and_buildable() -> None:
    assert "thumbnail" in WORKER_TYPE_NAMES
    runtime = build_worker_runtime("thumbnail", _FakeRedis())
    assert runtime.worker_name == "thumbnail"


@pytest.mark.asyncio
async def test_generate_ai_thumbnail_for_job_happy_path_and_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    redis = _FakeRedis()
    out_dir = tmp_path / "job_out"
    out_dir.mkdir()
    cover = out_dir / "cover.jpg"
    cover.write_bytes(_png_bytes(1280, 720, color=(45, 65, 95)))

    await redis.hset(
        job_key("job-thumb-1"),
        mapping={
            "title": "Orig title",
            "translated_title": "Chê Lời Tỏ Tình",
            "num_chunks": "1",
            "output_dir": str(out_dir),
            "thumbnail_path": str(cover),
        },
    )
    await redis.hset(
        chunk_key("job-thumb-1", 0),
        mapping={"segments": json.dumps([{"index": 0, "text": "99 lần tỏ tình đều bị từ chối"}])},
    )

    monkeypatch.setattr(
        thumbnail_worker.SettingsDB,
        "hydrated_shared_tier_configs",
        staticmethod(
            lambda: [
                {"base_url": "http://127.0.0.1:18080/v1", "model": "gemini-3.5-flash-lite", "api_key": "k18080"},
                {"base_url": "http://127.0.0.1:20128/v1", "model": "ocg/beam-free"},
            ]
        ),
    )

    raw_gen = _png_bytes(512, 286, color=(35, 55, 85))

    def fake_post(url: str, payload: dict, *, api_key: str = "", timeout: int = 90) -> bytes:
        if "20128" in url:
            assert payload["model"] == "ocg/beam-contributor"
            return (
                json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "summary": "Nam chính quay lưng sau 99 lần bị từ chối.",
                                            "badge": "NGƯỢC TÂM",
                                            "line1": "99 LẦN TỪ CHỐI",
                                            "line2": "LẦN THỨ 100",
                                            "line3": "ANH QUAY LƯNG ĐI!",
                                            "image_prompt": "A photorealistic live-action film still photograph of two East Asian actors.",
                                        }
                                    )
                                }
                            }
                        ]
                    }
                )
                + "data: [DONE]"
            ).encode("utf-8")
        if url.endswith("/chat/completions"):
            assert api_key == "k18080"
            return json.dumps({"choices": [{"message": {"content": "Two actors in dramatic night scene."}}]}).encode()
        if url.endswith("/images/generations"):
            assert api_key == "k18080"
            return json.dumps({"data": [{"b64_json": base64.b64encode(raw_gen).decode()}]}).encode()
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(thumbnail_worker, "_post_json_sync", fake_post)
    result = await generate_ai_thumbnail_for_job(redis, "job-thumb-1")
    assert result == str(out_dir / "ai_thumbnail.jpg")
    assert Path(result).exists()
    job_fields = {
        k.decode(): v.decode() for k, v in (await redis.hgetall(job_key("job-thumb-1"))).items()
    }
    assert job_fields["ai_thumbnail_path"] == result
    assert "99 lần" in job_fields["thumbnail_summary"]

    # Fallback when gemini-image returns 503
    await redis.hset(job_key("job-thumb-2"), mapping={
        "translated_title": "Phim Ngắn Hai",
        "num_chunks": "1",
        "output_dir": str(tmp_path / "job_out2"),
        "thumbnail_path": str(cover),
    })
    (tmp_path / "job_out2").mkdir()
    await redis.hset(chunk_key("job-thumb-2", 0), mapping={"segments": json.dumps([{"text": "Nội dung thoại"}])})

    def fake_post_503(url: str, payload: dict, *, api_key: str = "", timeout: int = 90) -> bytes:
        if url.endswith("/images/generations"):
            raise urllib.error.HTTPError(url, 503, "no credential", {}, None)
        return fake_post(url, payload, api_key=api_key, timeout=timeout)

    monkeypatch.setattr(thumbnail_worker, "_post_json_sync", fake_post_503)
    fallback_res = await generate_ai_thumbnail_for_job(redis, "job-thumb-2")
    assert fallback_res == str(tmp_path / "job_out2" / "ai_thumbnail.jpg")
    assert Path(fallback_res).exists()

    # Fallback to 18080 text model when 20128 returns invalid JSON
    await redis.hset(job_key("job-thumb-3"), mapping={
        "translated_title": "Phim Ngắn Ba",
        "num_chunks": "1",
        "output_dir": str(tmp_path / "job_out3"),
        "thumbnail_path": str(cover),
    })
    (tmp_path / "job_out3").mkdir()
    await redis.hset(chunk_key("job-thumb-3", 0), mapping={"segments": json.dumps([{"text": "Thoại ba"}])})
    used_models: list[str] = []

    def fake_post_fallback_18080(url: str, payload: dict, *, api_key: str = "", timeout: int = 90) -> bytes:
        used_models.append(str(payload.get("model") or ""))
        if "20128" in url:
            return json.dumps({"choices": [{"message": {"content": '{"bad": "unterminated'}}]}).encode()
        if url.endswith("/chat/completions") and isinstance(payload["messages"][0]["content"], str):
            return json.dumps({
                "choices": [{"message": {"content": json.dumps({
                    "summary": "Tóm tắt từ 18080.",
                    "badge": "DRAMA",
                    "line1": "DÒNG MỘT",
                    "line2": "DÒNG HAI",
                    "line3": "CHỐT HẠ!",
                    "image_prompt": "A photorealistic live-action film still.",
                })}}]
            }).encode()
        return fake_post(url, payload, api_key=api_key, timeout=timeout)

    monkeypatch.setattr(thumbnail_worker, "_post_json_sync", fake_post_fallback_18080)
    res3 = await generate_ai_thumbnail_for_job(redis, "job-thumb-3")
    assert res3 == str(tmp_path / "job_out3" / "ai_thumbnail.jpg")
    assert "gemini-3.5-flash-lite" in used_models
    assert "gemini-image" in used_models


@pytest.mark.asyncio
async def test_thumbnail_recover_expired_uses_registry_without_scan_iter() -> None:
    redis = _FakeRedis()

    async def fail_scan_iter(*args, **kwargs):
        raise AssertionError("scan_iter must not be called during _recover_expired")
        yield b""

    redis.scan_iter = fail_scan_iter  # type: ignore[method-assign]

    dead_proc = "thumbnail:processing:dead123"
    live_proc = "thumbnail:processing:live456"
    await redis.sadd(thumbnail_worker.THUMBNAIL_PROCESSING_REGISTRY_KEY, dead_proc, live_proc)
    await redis.rpush(dead_proc, json.dumps({"job_id": "job-dead", "attempt": 1}))
    await redis.rpush(live_proc, json.dumps({"job_id": "job-live", "attempt": 1}))
    await redis.set(live_proc + ":lease", "1", ex=60)

    worker = thumbnail_worker.ThumbnailWorker(redis)
    await worker._recover_expired()

    queued = await redis.lrange(thumbnail_worker.THUMBNAIL_QUEUE_KEY, 0, -1)
    assert [json.loads(x.decode())["job_id"] for x in queued] == ["job-dead"]
    assert await redis.llen(dead_proc) == 0
    assert await redis.llen(live_proc) == 1
    members = {m.decode() for m in await redis.smembers(thumbnail_worker.THUMBNAIL_PROCESSING_REGISTRY_KEY)}
    assert dead_proc not in members
    assert live_proc in members


@pytest.mark.asyncio
async def test_thumbnail_worker_run_throttles_recovery_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    worker = thumbnail_worker.ThumbnailWorker(redis)
    worker._RECOVER_INTERVAL_SECONDS = 30.0

    recover_calls = 0

    async def fake_recover() -> None:
        nonlocal recover_calls
        recover_calls += 1

    monkeypatch.setattr(worker, "_recover_expired", fake_recover)

    clock = {"now": 100.0}
    monkeypatch.setattr(thumbnail_worker.time, "monotonic", lambda: clock["now"])

    sleep_calls = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls < 3:
            clock["now"] += 1.0  # Chỉ trôi 1s mỗi vòng -> chưa tới 30s
        elif sleep_calls == 3:
            clock["now"] += 35.0  # Vượt 30s -> cho phép recover lần 2
        else:
            worker._running = False

    monkeypatch.setattr(thumbnail_worker.asyncio, "sleep", fake_sleep)
    worker._running = True
    await worker.run()

    assert recover_calls == 2


def test_fonts_for_language_selects_thai_and_khmer() -> None:
    vi_disp, _ = thumbnail_worker._fonts_for_language("vi")
    th_disp, _ = thumbnail_worker._fonts_for_language("th")
    km_disp, _ = thumbnail_worker._fonts_for_language("km")
    assert any("Charm-Bold.ttf" in p for p in vi_disp)
    assert any("NotoSansThai-Bold.ttf" in p for p in th_disp)
    assert any("NotoSansKhmer-Bold.ttf" in p for p in km_disp)


@pytest.mark.asyncio
async def test_generate_ai_thumbnail_multilang_single_image_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    redis = _FakeRedis()
    out_dir = tmp_path / "job_multi"
    out_dir.mkdir()
    cover = out_dir / "cover.jpg"
    cover.write_bytes(_png_bytes(1280, 720, color=(45, 65, 95)))

    await redis.hset(
        job_key("job-thumb-multi"),
        mapping={
            "title": "Orig",
            "translated_title": "Bí Mật Lôi Đài",
            "target_languages": '["vi", "th", "km"]',
            "num_chunks": "1",
            "output_dir": str(out_dir),
            "thumbnail_path": str(cover),
        },
    )
    await redis.hset(
        chunk_key("job-thumb-multi", 0),
        mapping={"segments": json.dumps([{"index": 0, "text": "Triệu hồi Ngân Giác Đại Vương"}])},
    )
    monkeypatch.setattr(
        thumbnail_worker.SettingsDB,
        "hydrated_shared_tier_configs",
        staticmethod(lambda: [{"base_url": "http://127.0.0.1:18080/v1", "model": "gemini-3.5-flash-lite", "api_key": "k"}]),
    )

    image_calls = 0
    raw_gen = _png_bytes(512, 286, color=(35, 55, 85))

    def fake_post(url: str, payload: dict, *, api_key: str = "", timeout: int = 90) -> bytes:
        nonlocal image_calls
        if url.endswith("/images/generations"):
            image_calls += 1
            return json.dumps({"data": [{"b64_json": base64.b64encode(raw_gen).decode()}]}).encode()
        if isinstance(payload["messages"][0]["content"], list):
            return json.dumps({"choices": [{"message": {"content": "3D fantasy battle scene."}}]}).encode()
        return json.dumps({
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "summary": "Tóm tắt",
                        "badge": "HUYỀN HUYỄN",
                        "line1": "TRIỆU HỒI",
                        "line2": "ĐẠI VƯƠNG",
                        "line3": "BÙNG NỔ!",
                        "copies": {
                            "th": {"badge": "แฟนตาซี", "line1": "อัญเชิญ", "line2": "ราชันย์", "line3": "สุดมันส์!"},
                            "km": {"badge": "រឿងល្បី", "line1": "កោះហៅ", "line2": "ស្តេច", "line3": "ខ្លាំងណាស់!"},
                        },
                        "image_prompt": "A 3D donghua cinematic battle still.",
                    })
                }
            }]
        }).encode()

    monkeypatch.setattr(thumbnail_worker, "_post_json_sync", fake_post)
    result = await generate_ai_thumbnail_for_job(redis, "job-thumb-multi")

    assert image_calls == 1
    assert result == str(out_dir / "ai_thumbnail.jpg")
    assert (out_dir / "ai_thumbnail.jpg").exists()
    assert (out_dir / "ai_thumbnail_th.jpg").exists()
    assert (out_dir / "ai_thumbnail_km.jpg").exists()
    fields = {k.decode(): v.decode() for k, v in (await redis.hgetall(job_key("job-thumb-multi"))).items()}
    assert fields["ai_thumbnail_path"] == str(out_dir / "ai_thumbnail.jpg")
    assert fields["ai_thumbnail_path:th"] == str(out_dir / "ai_thumbnail_th.jpg")
    assert fields["ai_thumbnail_path:km"] == str(out_dir / "ai_thumbnail_km.jpg")


@pytest.mark.asyncio
async def test_generate_ai_thumbnail_embedded_text_via_gemini_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    redis = _FakeRedis()
    out_dir = tmp_path / "job_ai_text"
    out_dir.mkdir()
    cover = out_dir / "cover.jpg"
    cover.write_bytes(_png_bytes(1280, 720, color=(40, 50, 60)))

    await redis.hset(
        job_key("job-thumb-aitext"),
        mapping={
            "title": "Orig title",
            "translated_title": "Mua Nhà Đá Sập",
            "num_chunks": "1",
            "output_dir": str(out_dir),
            "thumbnail_path": str(cover),
        },
    )
    await redis.hset(
        chunk_key("job-thumb-aitext", 0),
        mapping={"segments": json.dumps([{"index": 0, "text": "7 ngày cải tạo ấm như biệt thự"}])},
    )
    monkeypatch.setattr(
        thumbnail_worker.SettingsDB,
        "hydrated_shared_tier_configs",
        staticmethod(
            lambda: [
                {"base_url": "http://127.0.0.1:18080/v1", "model": "gemini-3.5-flash-lite", "api_key": "k18080"},
                {"base_url": "http://127.0.0.1:20128/v1", "model": "ocg/beam-free"},
            ]
        ),
    )

    ai_poster = _png_bytes(512, 286, color=(15, 25, 40))
    chat_img_calls = 0
    fallback_gen_calls = 0

    def fake_post(url: str, payload: dict, *, api_key: str = "", timeout: int = 90) -> bytes:
        nonlocal chat_img_calls, fallback_gen_calls
        if "20128" in url:
            return json.dumps({
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "summary": "Cải tạo nhà đá",
                            "line1": "Mua Nhà Đá Sập",
                            "line2": "7 Ngày Cải Tạo",
                            "line3": "Ấm Như Biệt Thự",
                            "image_prompt": "stone cabin cinematic",
                        })
                    }
                }]
            }).encode()
        if url.endswith("/chat/completions") and payload.get("model") == "gemini-image":
            chat_img_calls += 1
            parts = payload["messages"][0]["content"]
            assert any(p.get("type") == "image_url" for p in parts)
            b64_str = base64.b64encode(ai_poster).decode("ascii")
            return json.dumps({
                "choices": [{
                    "message": {
                        "content": "![generated](/v1/files/test.png)",
                        "images": [{"image_url": {"url": f"data:image/png;base64,{b64_str}"}}],
                    }
                }]
            }).encode()
        if url.endswith("/chat/completions"):
            return json.dumps({"choices": [{"message": {"content": "Stone house in forest"}}]}).encode()
        if url.endswith("/images/generations"):
            fallback_gen_calls += 1
            return json.dumps({"data": [{"b64_json": base64.b64encode(ai_poster).decode()}]}).encode()
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(thumbnail_worker, "_post_json_sync", fake_post)
    result = await generate_ai_thumbnail_for_job(redis, "job-thumb-aitext")
    assert result == str(out_dir / "ai_thumbnail.jpg")
    assert chat_img_calls == 1
    assert fallback_gen_calls == 0
    with Image.open(result) as rendered:
        assert rendered.size == (1280, 720)
        # Góc dưới phải phải sạch dấu sao trắng
        r, g, b = rendered.getpixel((1270, 710))
        assert max(r, g, b) < 150



