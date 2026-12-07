"""ThumbnailWorker — Generate dramatic Vietnamese YouTube thumbnails from STT + cover art."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import time
import urllib.error
import urllib.request
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

import redis.asyncio as aioredis
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from sever.config.static import get_sever_provider_api_key
from sever.core.contracts import normalize_target_languages
from sever.core.keys import chunk_key, job_key, lang_field, segment_key
from sever.core.worker_runtime import WorkerRuntimeBase
from sever.data.db import SettingsDB

logger = logging.getLogger(__name__)

THUMBNAIL_QUEUE_KEY = "queue:thumbnail"
THUMBNAIL_PROCESSING_REGISTRY_KEY = "thumbnail:processing:registry"
_RECOVER_INTERVAL_SECONDS = 30.0
_DEFAULT_18080_URL = "http://127.0.0.1:18080/v1"
_DEFAULT_20128_URL = "http://127.0.0.1:20128/v1"
_DEPRECATED_OPENCODE_MODELS = {"ocg/beam-free": "ocg/beam-contributor"}


def _decode_map(raw: dict[Any, Any]) -> dict[str, str]:
    return {
        (k.decode() if isinstance(k, bytes) else str(k)): (
            v.decode() if isinstance(v, bytes) else str(v)
        )
        for k, v in (raw or {}).items()
    }


def _resolve_endpoints_from_tiers(
    tiers: list[dict[str, Any]],
) -> tuple[str, str, str, list[tuple[str, str]]]:
    """Return (gateway_18080_url, gateway_18080_key, vision_model, opencode_candidates)."""
    url_18080 = ""
    key_18080 = ""
    vision_model = "gemini-3.5-flash-lite"
    opencode_candidates: list[tuple[str, str]] = []

    for tier in tiers or []:
        if not tier.get("enabled", True):
            continue
        base_url = str(tier.get("base_url") or tier.get("baseUrl") or "").rstrip("/")
        model = str(tier.get("model") or "").strip()
        api_key = str(tier.get("api_key") or tier.get("apiKey") or "").strip()
        if "18080" in base_url:
            if not url_18080:
                url_18080 = base_url
            if api_key and not key_18080:
                key_18080 = api_key
            if "flash-lite" in model:
                vision_model = model
        elif "20128" in base_url or model.startswith(("ocg/", "oc/")):
            mapped = _DEPRECATED_OPENCODE_MODELS.get(model, model)
            if mapped:
                opencode_candidates.append((base_url or _DEFAULT_20128_URL, mapped))

    if not url_18080:
        url_18080 = _DEFAULT_18080_URL
    if not key_18080:
        key_18080 = get_sever_provider_api_key()
    if not opencode_candidates:
        opencode_candidates.append((_DEFAULT_20128_URL, "ocg/beam-contributor"))
    return url_18080, key_18080, vision_model, opencode_candidates


def _post_json_sync(
    url: str,
    payload: dict[str, Any],
    *,
    api_key: str = "",
    timeout: int = 90,
) -> bytes:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _parse_chat_json_response(raw_text: str) -> dict[str, Any]:
    """Extract assistant JSON even when proxy appends `data: [DONE]` without newline."""
    obj, _ = json.JSONDecoder().raw_decode(raw_text.lstrip())
    content = str((obj["choices"][0]["message"].get("content") or "")).strip()
    start, end = content.find("{"), content.rfind("}")
    if start != -1 and end > start:
        content = content[start : end + 1]
    parsed = json.loads(content, strict=False)
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object from LLM response")
    return parsed


def _load_font(font_paths: list[str], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in font_paths:
        if path and Path(path).exists():
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def _fit_font(
    draw: ImageDraw.ImageDraw,
    font_paths: list[str],
    text: str,
    max_w: int,
    start_sz: int,
    min_sz: int = 28,
) -> tuple[Any, int, int]:
    for sz in range(start_sz, min_sz - 1, -2):
        fnt = _load_font(font_paths, sz)
        bbox = draw.textbbox((0, 0), text, font=fnt)
        if (bbox[2] - bbox[0]) <= max_w:
            return fnt, bbox[2] - bbox[0], bbox[3] - bbox[1]
    fnt = _load_font(font_paths, min_sz)
    bbox = draw.textbbox((0, 0), text, font=fnt)
    return fnt, bbox[2] - bbox[0], bbox[3] - bbox[1]


def _fonts_for_language(language: str = "vi") -> tuple[list[str], list[str]]:
    """Trả về danh sách font ưu tiên cho (display_fonts, sans_fonts) theo ngôn ngữ."""
    lang = (language or "vi").strip().lower()
    if lang == "th":
        thai_fonts = [
            "/usr/share/fonts/truetype/noto/NotoSansThai-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoLoopedThai-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ]
        return thai_fonts, thai_fonts
    if lang == "km":
        khmer_fonts = [
            "/usr/share/fonts/truetype/noto/NotoSansKhmer-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSerifKhmer-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ]
        return khmer_fonts, khmer_fonts
    calligraphy_vi = str(Path(__file__).resolve().parents[1] / "assets" / "fonts" / "Charm-Bold.ttf")
    display_fonts = [
        calligraphy_vi,
        "/usr/share/fonts/truetype/noto/NotoSansDisplay-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ]
    sans_fonts = [
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ]
    return display_fonts, sans_fonts


def _thumbnail_filename(language: str = "vi") -> str:
    lang = (language or "vi").strip().lower() or "vi"
    return "ai_thumbnail.jpg" if lang == "vi" else f"ai_thumbnail_{lang}.jpg"


def compose_drama_thumbnail(
    source_image_bytes: bytes,
    output_path: str | Path,
    *,
    badge: str,
    line1: str,
    line2: str,
    line3: str,
    crop_gemini_watermark: bool = True,
    language: str = "vi",
) -> Path:
    """Compose a 1280x720 dramatic YouTube thumbnail without corner tags."""
    with Image.open(io.BytesIO(source_image_bytes)) as opened:
        base = opened.convert("RGBA")

    w, h = base.size
    if crop_gemini_watermark and w >= 128 and h >= 72:
        # Cắt gọn góc dưới-phải để xóa sạch dấu sao Gemini mà không lẹm nhân vật.
        base = base.crop((int(w * 0.02), int(h * 0.02), int(w * 0.91), int(h * 0.89)))

    # Center-crop/fit to 16:9 1280x720 cleanly regardless of cover aspect ratio.
    target_ratio = 1280 / 720
    cw, ch = base.size
    cur_ratio = cw / max(1, ch)
    if abs(cur_ratio - target_ratio) > 0.02:
        if cur_ratio > target_ratio:
            new_w = int(ch * target_ratio)
            left = (cw - new_w) // 2
            base = base.crop((left, 0, left + new_w, ch))
        else:
            new_h = int(cw / target_ratio)
            top = (ch - new_h) // 4
            base = base.crop((0, top, cw, top + new_h))

    base = base.resize((1280, 720), Image.Resampling.LANCZOS)

    rgb = base.convert("RGB")
    rgb = ImageEnhance.Contrast(rgb).enhance(1.22)
    rgb = ImageEnhance.Color(rgb).enhance(1.18)
    rgb = ImageEnhance.Sharpness(rgb).enhance(1.25)
    base = rgb.convert("RGBA")

    overlay = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    for x in range(740):
        alpha = int(215 * (1 - x / 740) ** 1.35)
        od.line([(x, 0), (x, 720)], fill=(10, 8, 18, alpha))
    for y in range(470, 720):
        alpha = int(160 * ((y - 470) / 250) ** 1.5)
        od.line([(0, y), (1280, y)], fill=(12, 4, 8, alpha))
    base = Image.alpha_composite(base, overlay)

    glow = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([20, 140, 560, 620], fill=(180, 20, 35, 85))
    glow = glow.filter(ImageFilter.GaussianBlur(70))
    base = Image.alpha_composite(base, glow)

    display_fonts, sans_fonts = _fonts_for_language(language)

    canvas_w, canvas_h = 680, 560
    txt_canvas = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    sh_canvas = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    td = ImageDraw.Draw(txt_canvas)
    sd = ImageDraw.Draw(sh_canvas)

    lang_norm = (language or "vi").strip().lower()
    def _fmt(val: str, fallback: str) -> str:
        raw = (val or fallback).strip()
        if lang_norm in {"th", "km"}:
            return raw
        if lang_norm == "vi":
            return " ".join(w[:1].upper() + w[1:].lower() for w in raw.split())
        return raw.upper()

    if lang_norm == "th":
        badge_txt = _fmt(badge, "ห้ามพลาด")
        l1 = _fmt(line1, "เรื่องราวสุดเข้มข้น")
        l2 = _fmt(line2, "จุดพลิกผันชวนตะลึง")
        l3 = _fmt(line3, "ห้ามพลาดเด็ดขาด!")
    elif lang_norm == "km":
        badge_txt = _fmt(badge, "រឿងល្បី")
        l1 = _fmt(line1, "សាច់រឿងគួរឱ្យចាប់អារម្មណ៍")
        l2 = _fmt(line2, "ចំណុចកំពូលនៃរឿង")
        l3 = _fmt(line3, "មិនគួររំលងឡើយ!")
    else:
        badge_txt = _fmt(badge, "NỔI BẬT")
        l1 = _fmt(line1, "SỰ THẬT CHẤN ĐỘNG")
        l2 = _fmt(line2, "PHÚT CUỐI ĐỔI THAY")
        l3 = _fmt(line3, "KHÔNG THỂ NGỜ TỚI!")

    max_w = 560
    f_1, _, h1 = _fit_font(td, display_fonts, l1, max_w, 78, 42)
    f_2, _, h2 = _fit_font(td, display_fonts, l2, max_w, 90, 46)
    f_3, _, h3 = _fit_font(td, display_fonts, l3, max_w, 82, 42)

    gap = 30
    total_h = h1 + h2 + h3 + gap * 2
    y = max(36, (canvas_h - total_h) // 2)

    lines_spec = [
        (l1, f_1, h1, (255, 255, 255, 255)),
        (l2, f_2, h2, (255, 212, 38, 255)),
        (l3, f_3, h3, (255, 78, 46, 255)),
    ]
    for txt, fnt, lh, col in lines_spec:
        # Bóng đổ sâu tạo hiệu ứng chữ nổi khối điện ảnh, không dùng hộp nền hay xoay nghiêng làm gãy nét thư pháp
        sd.text((30, y + 10), txt, font=fnt, fill=(0, 0, 0, 248), stroke_width=10, stroke_fill=(0, 0, 0, 248))
        td.text((24, y), txt, font=fnt, fill=col, stroke_width=8, stroke_fill=(10, 10, 14, 255))
        y += lh + gap

    sh_canvas = sh_canvas.filter(ImageFilter.GaussianBlur(7))
    combo = Image.alpha_composite(sh_canvas, txt_canvas)
    base.alpha_composite(combo, dest=(28, 108))

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.jpg")
    base.convert("RGB").save(tmp, format="JPEG", quality=95)
    os.replace(tmp, out)
    return out


async def _collect_transcript_lines(redis: aioredis.Redis, job_id: str, job: dict[str, str]) -> list[str]:
    num_chunks = int(job.get("num_chunks") or job.get("total_chunks") or 0)
    output_dir = job.get("output_dir", "")
    lines: list[str] = []

    for ci in range(num_chunks):
        chunk_lines: list[str] = []
        si = 0
        while True:
            seg = _decode_map(await redis.hgetall(segment_key(job_id, ci, si)))
            if not seg:
                break
            text = (seg.get("translated_text") or seg.get("text") or "").strip()
            if text:
                chunk_lines.append(text)
            si += 1
        if not chunk_lines:
            chunk = _decode_map(await redis.hgetall(chunk_key(job_id, ci)))
            raw_segs = chunk.get("segments")
            if raw_segs:
                try:
                    for item in json.loads(raw_segs):
                        if isinstance(item, dict):
                            text = str(item.get("translated_text") or item.get("text") or "").strip()
                            if text:
                                chunk_lines.append(text)
                except (TypeError, json.JSONDecodeError):
                    pass
        if not chunk_lines and output_dir:
            stt_file = Path(output_dir) / "stt" / f"chunk_{ci}_segments.jsonl"
            if stt_file.exists():
                for raw_line in stt_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                    try:
                        item = json.loads(raw_line)
                        text = str(item.get("text") or "").strip()
                        if text:
                            chunk_lines.append(text)
                    except json.JSONDecodeError:
                        continue
        lines.extend(chunk_lines)
    return lines


def _sample_transcript(lines: list[str]) -> str:
    if len(lines) <= 80:
        return "\n".join(lines)
    mid = len(lines) // 2
    sampled = lines[:40] + ["---"] + lines[mid : mid + 20] + ["---"] + lines[-20:]
    return "\n".join(sampled)


def _default_hook_from_title(title: str, language: str = "vi") -> dict[str, str]:
    clean = " ".join((title or "").split()).strip()
    words = clean.split()
    lang_norm = (language or "vi").strip().lower()
    if lang_norm == "th":
        return {
            "badge": "ห้ามพลาด",
            "line1": clean[:24] or "เรื่องราวสุดเข้มข้น",
            "line2": clean[24:48].strip() or "จุดพลิกผันชวนตะลึง",
            "line3": "ห้ามพลาดเด็ดขาด!",
        }
    if lang_norm == "km":
        return {
            "badge": "រឿងល្បី",
            "line1": clean[:24] or "សាច់រឿងគួរឱ្យចាប់អារម្មណ៍",
            "line2": clean[24:48].strip() or "ចំណុចកំពូលនៃរឿង",
            "line3": "មិនគួររំលងឡើយ!",
        }
    if len(words) >= 6:
        mid = len(words) // 2
        return {
            "badge": "KỊCH TÍNH",
            "line1": " ".join(words[: min(4, mid)]),
            "line2": " ".join(words[min(4, mid) : min(8, mid + 3)]),
            "line3": " ".join(words[min(8, mid + 3) : 12]) or "CÁI KẾT BẤT NGỜ!",
        }
    return {
        "badge": "NỔI BẬT",
        "line1": clean or "CÂU CHUYỆN BẤT NGỜ",
        "line2": "DIỄN BIẾN CỰC CĂNG",
        "line3": "KHÔNG THỂ NGỜ TỚI!",
    }


class ThumbnailAlreadyClaimed(RuntimeError):
    """Another live or recently crashed generation still holds the job lock."""


class ThumbnailParentHeld(RuntimeError):
    """The parent job was parked; discard this event without retrying it."""


async def _thumbnail_job(redis: aioredis.Redis, job_id: str) -> dict[str, str]:
    job = _decode_map(await redis.hgetall(job_key(job_id)))
    if job.get("recovery_terminal") == "true":
        raise ThumbnailParentHeld(job_id)
    return job


async def _renew_thumbnail_lock(redis: aioredis.Redis, key: str, token: str) -> None:
    while True:
        await asyncio.sleep(60)
        renewed = await redis.eval("""
            if redis.call('get', KEYS[1]) == ARGV[1] then
                return redis.call('expire', KEYS[1], 300)
            end
            return 0
        """, 1, key, token)
        if not renewed:
            raise RuntimeError("thumbnail generation lock ownership lost")


async def _release_thumbnail_lock(redis: aioredis.Redis, key: str, token: str) -> None:
    await redis.eval("""
        if redis.call('get', KEYS[1]) == ARGV[1] then
            return redis.call('del', KEYS[1])
        end
        return 0
    """, 1, key, token)


async def generate_ai_thumbnail_for_job(redis: aioredis.Redis, job_id: str) -> str | None:
    """Summarize transcript + original cover via AI and produce `{output_dir}/ai_thumbnail.jpg`."""
    job = await _thumbnail_job(redis, job_id)
    if not job:
        return None

    target_langs = normalize_target_languages(job) or ["vi"]
    output_dir = job.get("output_dir", "")

    # Chỉ trả sớm khi tất cả ngôn ngữ đích đều đã có file thumbnail tương ứng trên disk.
    existing_paths: dict[str, str] = {}
    all_exist = True
    for lang in target_langs:
        field_name = lang_field("ai_thumbnail_path", lang)
        existing_val = str(job.get(field_name) or "").strip()
        if existing_val and Path(existing_val).exists():
            existing_paths[lang] = existing_val
            continue
        if output_dir:
            candidate = Path(output_dir) / _thumbnail_filename(lang)
            if candidate.exists():
                existing_paths[lang] = str(candidate)
                continue
        all_exist = False
        break
    if all_exist and existing_paths:
        updates_sync = {
            lang_field("ai_thumbnail_path", lang): path_str
            for lang, path_str in existing_paths.items()
            if not str(job.get(lang_field("ai_thumbnail_path", lang)) or "").strip()
        }
        if updates_sync:
            await _thumbnail_job(redis, job_id)
            await redis.hset(job_key(job_id), mapping=updates_sync)
        return existing_paths.get("vi") or existing_paths[target_langs[0]]

    lock_key = f"lock:thumbnail:{job_id}"
    lock_token = uuid.uuid4().hex
    acquired = await redis.set(lock_key, lock_token, nx=True, ex=300)
    if not acquired:
        raise ThumbnailAlreadyClaimed(job_id)

    lock_renewal = asyncio.create_task(_renew_thumbnail_lock(redis, lock_key, lock_token))
    owner = asyncio.current_task()
    def lock_finished(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None and owner is not None:
            owner.cancel()  # Only this generation task loses permission to proceed.
    lock_renewal.add_done_callback(lock_finished)
    try:
        job = await _thumbnail_job(redis, job_id)
        cover_path = job.get("thumbnail_path") or job.get("cover_path") or ""
        if not cover_path and output_dir:
            cover_candidate = Path(output_dir) / "cover.jpg"
            if cover_candidate.exists():
                cover_path = str(cover_candidate)

        lines = await _collect_transcript_lines(redis, job_id, job)
        if not lines and (not cover_path or not Path(cover_path).exists()):
            return None

        title = job.get("translated_title") or job.get("title") or ""
        orig_title = job.get("title") or ""
        transcript_sample = _sample_transcript(lines)

        try:
            tiers = await asyncio.to_thread(SettingsDB.hydrated_shared_tier_configs)
        except Exception:
            tiers = []
        url_18080, key_18080, vision_model, opencode_candidates = _resolve_endpoints_from_tiers(tiers)
        await _thumbnail_job(redis, job_id)

        # 1. Vision inspect original cover (scene + any printed foreign text to translate)
        vis_desc = ""
        if cover_path and Path(cover_path).exists():
            try:
                def _vision_call() -> str:
                    with Image.open(cover_path) as im:
                        rgb = im.convert("RGB")
                        rgb.thumbnail((768, 768))
                        buf = io.BytesIO()
                        rgb.save(buf, format="JPEG", quality=85)
                        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                    raw = _post_json_sync(
                        f"{url_18080}/chat/completions",
                        {
                            "model": vision_model,
                            "messages": [{
                                "role": "user",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": (
                                            "Describe the people, their outfits, props, expressions, lighting, and setting "
                                            "of this image in 3 concise English sentences as if describing real live-action actors. "
                                            "Also quote and translate into Vietnamese any visible text printed on the cover, if any."
                                        ),
                                    },
                                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                                ],
                            }],
                            "max_tokens": 320,
                        },
                        api_key=key_18080,
                        timeout=60,
                    )
                    return str(json.loads(raw)["choices"][0]["message"]["content"]).strip()

                vis_desc = await asyncio.to_thread(_vision_call)
            except Exception as exc:
                logger.warning("thumbnail_worker: vision step skipped for %s: %s", job_id, exc)

        # 2. LLM tóm tắt + viết hook theo từng ngôn ngữ đích + image_prompt bám đúng thể loại video
        hooks_by_lang: dict[str, dict[str, str]] = {}
        for lang in target_langs:
            lang_title = job.get(lang_field("translated_title", lang)) or title
            hooks_by_lang[lang] = _default_hook_from_title(lang_title, language=lang)
        image_prompt = ""
        summary = ""
        extra_langs = [lang for lang in target_langs if lang != "vi"]
        lang_labels = {"vi": "tiếng Việt", "th": "tiếng Thái (Thai script)", "km": "tiếng Khmer (Khmer script)", "en": "English"}
        extra_copies_spec = ""
        if extra_langs:
            lang_desc = ", ".join(f'"{lg}" ({lang_labels.get(lg, lg)})' for lg in extra_langs)
            extra_copies_spec = (
                f'- "copies": object chứa bản viết lại cực cuốn, tự nhiên cho các ngôn ngữ {lang_desc}; '
                'mỗi ngôn ngữ là object gồm {"line1", "line2", "line3"} ngắn gọn 2-4 từ/dòng, đúng chữ viết bản địa, giữ nguyên độ gắt/tò mò như bản tiếng Việt.\n'
            )

        oc_prompt = (
            "Bạn là biên kịch & chuyên gia viết tiêu đề thumbnail YouTube triệu view (CTR cực cao).\n"
            f"Tên video tiếng Việt: {title}\n"
            f"Tên gốc: {orig_title}\n"
            f"Mô tả & text trên ảnh bìa gốc: {vis_desc or '(không có)'}\n"
            f"Trích đoạn thoại thực tế trong video:\n{transcript_sample[:2600]}\n\n"
            "LUẬT VIẾT TEXT THUMBNAIL (BẮT BUỘC):\n"
            "1. Tìm ĐÚNG 1 cú twist, bí mật, nghịch lý hoặc chi tiết đắt giá nhất có thật trong tên video / thoại / ảnh gốc.\n"
            "2. Viết 3 dòng tạo thành 1 câu/ý liền mạch có TƯƠNG PHẢN MẠNH (Bối cảnh/Số liệu -> Biến cố/Đảo ngược -> Hậu quả/Câu hỏi treo).\n"
            "3. Mỗi dòng chỉ 2-4 từ, ngắn gọn, sắc lẹm, dùng CHỮ SỐ khi có số (vd: '3 Năm', '100 Tỷ', '1 Đêm').\n"
            "4. CẤM TUYỆT ĐỐI các câu sáo rỗng kiểu AI như: 'Sự Thật Chấn Động', 'Phút Cuối Đổi Thay', 'Không Thể Ngờ Tới', 'Cái Kết Bất Ngờ', 'Câu Chuyện Cảm Động', 'Hành Trình Đầy Thử Thách', 'Bí Ẩn Chưa Có Lời Giải', 'Đừng Bỏ Lỡ', 'Xem Ngay'.\n"
            "5. CẤM nhãn kỹ thuật như 'FULL BỘ', 'VIETSUB', 'THUYẾT MINH', 'TẬP CUỐI', 'HD'.\n\n"
            "VÍ DỤ MẪU ĐẠT CHUẨN:\n"
            '- Phim/Drama: line1="Tưởng Chồng Nghèo", line2="Ai Ngờ Chủ Tịch", line3="Quay Xe Cực Gắt"\n'
            '- Tiên hiệp/Hoạt hình 3D: line1="Phế Vật 3 Năm", line2="Một Kiếm Chém Bay", line3="Cả Tông Môn"\n'
            '- Review/Khám phá: line1="Bỏ Phố Về Rừng", line2="Xây Nhà Đá 0 Đồng", line3="Sống Sót Qua Đông"\n'
            '- Kinh dị/Trinh thám: line1="Cửa Khóa Trong", line2="Nhưng Hung Thủ Vẫn", line3="Thoát Ra Ngoài"\n\n'
            "Trả về ĐÚNG 1 JSON object hợp lệ (không markdown) gồm:\n"
            '- "summary": 1-2 câu tóm tắt ngắn gọn nội dung.\n'
            '- "conflict": 1 câu ngắn nêu đúng mâu thuẫn/twist đắt giá nhất.\n'
            '- "line1": 2-4 từ mở bối cảnh.\n'
            '- "line2": 2-4 từ đẩy cao trào/lật kèo.\n'
            '- "line3": 2-4 từ chốt hạ gây tò mò.\n'
            f"{extra_copies_spec}"
            '- "image_prompt": 80-110 từ tiếng Anh mô tả cảnh cao trào bám sát phong cách hình ảnh gốc (nếu gốc là hoạt hình/3D donghua/anime thì giữ phong cách 3D/anime điện ảnh; nếu gốc là người thật thì tả live-action cinematic), '
            "16:9 widescreen landscape composition, đặt chủ thể chính trong vùng giữa-phải (tránh sát mép phải 10% để không bị cắt), để trống nền tối sạch sẽ bên trái 40% (tuyệt đối không chữ/logo/portrait dọc)."
        )

        llm_candidates: list[tuple[str, str, str]] = [(u, m, "") for u, m in opencode_candidates]
        if url_18080 and vision_model:
            llm_candidates.append((url_18080, vision_model, key_18080))

        for oc_url, oc_model, oc_key in llm_candidates:
            await _thumbnail_job(redis, job_id)
            try:
                def _opencode_call(u: str = oc_url, m: str = oc_model, k: str = oc_key) -> dict[str, Any]:
                    raw = _post_json_sync(
                        f"{u.rstrip('/')}/chat/completions",
                        {
                            "model": m,
                            "messages": [{"role": "user", "content": oc_prompt}],
                            "max_tokens": 4096,
                            "temperature": 0.75,
                        },
                        api_key=k,
                        timeout=90,
                    ).decode("utf-8", "replace")
                    return _parse_chat_json_response(raw)

                parsed = await asyncio.to_thread(_opencode_call)
                summary = str(parsed.get("summary") or "").strip()
                vi_default = hooks_by_lang.get("vi") or _default_hook_from_title(title, language="vi")
                hooks_by_lang["vi"] = {
                    "badge": str(parsed.get("badge") or vi_default["badge"]).strip(),
                    "line1": str(parsed.get("line1") or vi_default["line1"]).strip(),
                    "line2": str(parsed.get("line2") or vi_default["line2"]).strip(),
                    "line3": str(parsed.get("line3") or vi_default["line3"]).strip(),
                }
                copies = parsed.get("copies") if isinstance(parsed.get("copies"), dict) else {}
                for lang in extra_langs:
                    lang_copy = copies.get(lang) if isinstance(copies.get(lang), dict) else None
                    if lang_copy:
                        lg_def = hooks_by_lang[lang]
                        hooks_by_lang[lang] = {
                            "badge": str(lang_copy.get("badge") or lg_def["badge"]).strip(),
                            "line1": str(lang_copy.get("line1") or lg_def["line1"]).strip(),
                            "line2": str(lang_copy.get("line2") or lg_def["line2"]).strip(),
                            "line3": str(lang_copy.get("line3") or lg_def["line3"]).strip(),
                        }
                image_prompt = str(parsed.get("image_prompt") or "").strip()
                break
            except Exception as exc:
                logger.warning("thumbnail_worker: opencode %s failed for %s: %s", oc_model, job_id, exc)

        # 3. Generate photorealistic actor background via gemini-image (fallback to cover.jpg)
        source_bytes: bytes | None = None
        from_gemini = False
        if image_prompt:
            for attempt in range(2):
                await _thumbnail_job(redis, job_id)
                try:
                    def _gen_image() -> bytes:
                        raw = _post_json_sync(
                            f"{url_18080}/images/generations",
                            {"model": "gemini-image", "prompt": image_prompt, "response_format": "b64_json"},
                            api_key=key_18080,
                            timeout=90,
                        )
                        b64_out = json.loads(raw)["data"][0]["b64_json"]
                        return base64.b64decode(b64_out)

                    source_bytes = await asyncio.to_thread(_gen_image)
                    from_gemini = True
                    break
                except urllib.error.HTTPError as exc:
                    logger.warning("thumbnail_worker: gemini-image HTTP %d for %s", exc.code, job_id)
                    if exc.code in (502, 504) and attempt == 0:
                        await asyncio.sleep(3)
                        continue
                    break
                except Exception as exc:
                    logger.warning("thumbnail_worker: gemini-image failed for %s: %s", job_id, exc)
                    break

        if source_bytes is None:
            if cover_path and Path(cover_path).exists():
                source_bytes = Path(cover_path).read_bytes()
                from_gemini = False
            else:
                return None

        await _thumbnail_job(redis, job_id)
        dest_dir = Path(output_dir) if output_dir else Path(cover_path).parent
        updates: dict[str, str] = {}
        generated_paths: dict[str, str] = {}

        for lang in target_langs:
            dest_path = dest_dir / _thumbnail_filename(lang)
            temp_path = dest_dir / f".ai_thumbnail.{lang}.{lock_token}.tmp.jpg"
            lang_hook = hooks_by_lang.get(lang) or _default_hook_from_title(title, language=lang)
            compose_task = asyncio.create_task(asyncio.to_thread(
                compose_drama_thumbnail,
                source_bytes,
                temp_path,
                badge=lang_hook["badge"],
                line1=lang_hook["line1"],
                line2=lang_hook["line2"],
                line3=lang_hook["line3"],
                crop_gemini_watermark=from_gemini,
                language=lang,
            ))
            def discard_temporary(task: asyncio.Task, tmp_file: Path = temp_path) -> None:
                if not task.cancelled():
                    task.exception()
                with suppress(OSError):
                    tmp_file.unlink(missing_ok=True)

            try:
                await asyncio.shield(compose_task)
                current_token = await redis.get(lock_key)
                if isinstance(current_token, bytes):
                    current_token = current_token.decode()
                if current_token != lock_token:
                    raise RuntimeError("thumbnail generation lock ownership lost before publish")
                await _thumbnail_job(redis, job_id)
                os.replace(temp_path, dest_path)
            finally:
                if compose_task.done():
                    discard_temporary(compose_task)
                else:
                    compose_task.add_done_callback(discard_temporary)

            updates[lang_field("ai_thumbnail_path", lang)] = str(dest_path)
            generated_paths[lang] = str(dest_path)

        if summary:
            updates["thumbnail_summary"] = summary
        await _thumbnail_job(redis, job_id)
        await redis.hset(job_key(job_id), mapping=updates)
        primary_path = generated_paths.get("vi") or generated_paths[target_langs[0]]
        logger.info("thumbnail_worker: generated %s (langs=%s, gemini=%s) for job %s", primary_path, target_langs, from_gemini, job_id)
        return primary_path
    finally:
        lock_renewal.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await lock_renewal
        await _release_thumbnail_lock(redis, lock_key, lock_token)


class ThumbnailWorker(WorkerRuntimeBase):
    """Background worker consuming `queue:thumbnail` after STT completes."""

    def __init__(self, redis: aioredis.Redis) -> None:
        super().__init__()
        self._redis = redis

    _LEASE_SECONDS = 120
    _MAX_ATTEMPTS = 3
    _RECOVER_INTERVAL_SECONDS = _RECOVER_INTERVAL_SECONDS

    async def _renew_lease(self, lease: str) -> None:
        while True:
            if not await self._redis.expire(lease, self._LEASE_SECONDS):
                raise RuntimeError("thumbnail processing lease expired")
            await asyncio.sleep(self._LEASE_SECONDS / 3)

    async def _recover_expired(self) -> None:
        # Đọc từ registry set nhỏ O(k) thay vì quét toàn bộ keyspace Redis mỗi giây.
        members = await self._redis.smembers(THUMBNAIL_PROCESSING_REGISTRY_KEY)
        for key in members or ():
            name = key.decode("utf-8", errors="ignore") if isinstance(key, bytes) else str(key)
            if not name or name.endswith(":lease"):
                continue
            await self._redis.eval("""
                if redis.call('EXISTS', KEYS[2]) == 1 then return 0 end
                local n = redis.call('LLEN', KEYS[1])
                for i = 1, n do
                    redis.call('RPUSH', KEYS[3], redis.call('LPOP', KEYS[1]))
                end
                return n
            """, 3, name, name + ":lease", THUMBNAIL_QUEUE_KEY)
            if not await self._redis.exists(name + ":lease") and await self._redis.llen(name) == 0:
                await self._redis.srem(THUMBNAIL_PROCESSING_REGISTRY_KEY, name)

    async def _ack(self, processing: str, raw: Any, retry: str | None = None) -> None:
        await self._redis.eval("""
            local removed = redis.call('LREM', KEYS[1], 1, ARGV[1])
            if removed > 0 and ARGV[2] ~= '' then
                redis.call('RPUSH', KEYS[2], ARGV[2])
            end
            return removed
        """, 2, processing, THUMBNAIL_QUEUE_KEY, raw, retry or "")

    async def run(self) -> None:
        processing = "thumbnail:processing:" + uuid.uuid4().hex
        lease = processing + ":lease"
        await self._redis.set(lease, "1", ex=self._LEASE_SECONDS)
        await self._redis.sadd(THUMBNAIL_PROCESSING_REGISTRY_KEY, processing)
        renew = asyncio.create_task(self._renew_lease(lease))
        owner = asyncio.current_task()
        def lease_finished(task: asyncio.Task) -> None:
            if not task.cancelled() and task.exception() is not None and owner is not None:
                owner.cancel()  # Never keep generating after losing the claim lease.
        renew.add_done_callback(lease_finished)
        last_recover_at: float | None = None
        try:
            while self._running:
                raw = None
                try:
                    now = time.monotonic()
                    if last_recover_at is None or (now - last_recover_at) >= self._RECOVER_INTERVAL_SECONDS:
                        await self._recover_expired()
                        last_recover_at = now
                    # Atomic dequeue + durable claim. No pop/claim crash window.
                    raw = await self._redis.lmove(THUMBNAIL_QUEUE_KEY, processing, "LEFT", "RIGHT")
                    if raw is None:
                        await asyncio.sleep(1)
                        continue
                    text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                    try:
                        payload = json.loads(text) if text.strip().startswith("{") else {"job_id": text.strip()}
                        job_id = str(payload.get("job_id") or "").strip()
                        attempt = max(0, int(payload.get("attempt", 0)))
                    except (ValueError, TypeError, AttributeError):
                        logger.warning("ThumbnailWorker discarded malformed payload")
                        await self._ack(processing, raw)
                        continue
                    # A parked event is acknowledged without consuming a provider attempt.
                    job = await _thumbnail_job(self._redis, job_id)
                    # Store the attempt before provider work so repeated process
                    # deaths are bounded just like ordinary generation failures.
                    claimed = json.dumps({"job_id": job_id, "attempt": attempt + 1})
                    await self._redis.lset(processing, 0, claimed)
                    raw = claimed
                    if not job_id or attempt >= self._MAX_ATTEMPTS:
                        logger.warning("ThumbnailWorker discarded exhausted/empty request job=%s attempts=%s", job_id, attempt)
                        await self._ack(processing, raw)
                        continue
                    job = await _thumbnail_job(self._redis, job_id)
                    if job.get("status") in {"cancelled", "failed", "uploaded", "completed", "upload_failed"}:
                        await self._ack(processing, raw)
                        continue
                    result = await generate_ai_thumbnail_for_job(self._redis, job_id)
                    if not result:
                        raise RuntimeError("thumbnail generation unavailable or already claimed")
                    await self._ack(processing, raw)
                except ThumbnailParentHeld:
                    await self._ack(processing, raw)
                except ThumbnailAlreadyClaimed:
                    # A crashed process's job lock can outlive its processing
                    # lease. Contention is not a failed provider attempt.
                    retry = json.dumps({"job_id": job_id, "attempt": attempt})
                    await self._ack(processing, raw, retry)
                    await asyncio.sleep(5)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("ThumbnailWorker generation/queue error")
                    if raw is not None:
                        # The durable payload carries its incremented attempt.
                        # If ack fails it remains claimed for lease recovery.
                        await self._ack(processing, raw, str(raw.decode() if isinstance(raw, bytes) else raw))
                    await asyncio.sleep(1)
        finally:
            renew.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await renew
            await self._redis.delete(lease)
            with suppress(Exception):
                if await self._redis.llen(processing) == 0:
                    await self._redis.srem(THUMBNAIL_PROCESSING_REGISTRY_KEY, processing)
