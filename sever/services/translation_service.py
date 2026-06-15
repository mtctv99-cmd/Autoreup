from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Union, Callable

import aiohttp
from deep_translator import GoogleTranslator

logger = logging.getLogger(__name__)

# --- Models -------------------------------------------------------------------

@dataclass
class TranslationSegment:
    index: int
    text: str
    start: float = 0.0
    end: float = 0.0

@dataclass
class TranslatedSegment:
    index: int
    text: str
    translated: str
    start: float = 0.0
    end: float = 0.0
    tier_used: Optional[str] = None

@dataclass
class TranslationBatch:
    segments: List[TranslationSegment]
    history: Optional[List[TranslatedSegment]] = None
    context: Optional[str] = None
    title_mode: bool = False

@dataclass
class TranslationResult:
    segments: List[TranslatedSegment]
    success: bool = True
    error: Optional[str] = None
    tier_used: Optional[str] = None

# --- Prompts ------------------------------------------------------------------

SEGMENT_RULES_ZH_VI = r"""
BẮT BUỘC DỊCH SÁT NGHĨA HÁN VIỆT & ĐÚNG VĂN PHONG TIÊN HIỆP, CỔ TRANG, KIẾM HIỆP (LUẬT CỨNG):

1. **DANH TỪ HÁN VIỆT (BẮT BUỘC 100%)**:
    - Tất cả các danh từ liên quan đến tu luyện, thuật ngữ, tông môn, cấp bậc, bảo vật, chiêu thức BẮT BUỘC phải chuyển sang âm Hán Việt chuẩn, tuyệt đối không thuần Việt hóa thô sơ.
    - Ví dụ cụ thể:
        + 丹药 -> Đan dược (CẤM dịch: viên thuốc).
        + 功法 -> Công pháp (CẤM dịch: phương pháp, cách luyện tập).
        + 灵 thạch/药 -> Linh thạch/Linh dược (CẤM dịch: đá tâm linh, thuốc).
        + 师尊/徒儿 -> Sư tôn/Sư phụ/Đồ nhi (CẤM dịch: thầy/trò, thầy giáo).
        + 宗门 -> Tông môn (CẤM dịch: trường học, giáo phái).
        + 筑基 / 金丹 -> Trúc Cơ / Kim Đan (CẤM dịch: xây dựng nền móng / viên thuốc vàng).
        + 洞府 -> Động phủ (CẤM dịch: hang động).
    - Tên người, tên đất, tên chiêu thức phải giữ đúng Hán Việt (vd: 林凡 -> Lâm Phàm, 玄 thiên tông -> Huyền Thiên Tông). Tuyệt đối không dịch nghĩa tên riêng (vd: Black Wind -> Hắc Phong, cấm dịch: Gió Đen).

2. **XƯNG HÔ CỔ TRANG NGHIÊM NGẶT**:
    - Phải dựa vào bối cảnh tiên hiệp/cổ trang để chọn đại từ xưng hô phù hợp:
        + Đối địch/ngang hàng: Ta - Ngươi (CẤM dùng: Tôi - Bạn, Tao - Mày).
        + Sư đồ: Sư tôn/Sư phụ - Đồ nhi/Đệ tử.
        + Huynh đệ/Môn phái: Huynh - Đệ, Tỷ - Muội, Sư huynh - Sư đệ, Sư tỷ - Sư muội.
        + Bậc bề trên/Kẻ mạnh: Bản tôn, Bản tọa, Lão phu, Bản hoàng.
        + Vua tôi: Trẫm - Khanh/Ái khanh/Thần.
        + Khách sáo: Tiền bối - Vãn bối, Các hạ - Tại hạ.

3. **VĂN PHONG THUYẾT MINH (HỖ TRỢ TTS)**:
    - Câu thoại dịch ra phải tự nhiên, hào hùng hoặc uy nghiêm đúng chất kiếm hiệp, dễ đọc cho AI (TTS).
    - Loại bỏ hoàn toàn dấu ngoặc kép bọc ngoài câu thoại (vd: "Ta muốn giết ngươi!" -> Ta muốn giết ngươi!).
    - Loại bỏ hoàn toàn ký tự rác: *, #, @, ^, ~, [], {}, <>.
    - Kết thúc câu phải có dấu câu rõ ràng (. ? !) để AI ngắt nghỉ đúng nhịp.

4. **ĐẦU RA SẠCH TUYỆT ĐỐI**:
    - Không giải thích, không chú thích thêm, không chèn chữ Hán thừa. Chỉ trả về bản dịch chuẩn nhất.
"""

SEGMENT_JSON_OUTPUT_INSTRUCTIONS = r"""
QUY TẮC KỸ THUẬT:
- Giữ nguyên SỐ LƯỢNG và THỨ TỰ segment (theo index).
- Output CHỈ là JSON hợp lệ (không markdown, không bọc ```).
BẮT BUỘC Trả về đúng format list JSON, không được thêm bất kỳ text nào khác ngoài JSON.
OUTPUT FORMAT: [{"index": 0, "translated": "..."}, {"index": 1, "translated": "..."}, ...]
"""

# --- Validator ----------------------------------------------------------------

class TranslationValidator:
    CHINESE_PATTERN = re.compile(r'[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]')
    ARTIFACT_PATTERNS = [
        r'^đây là bản dịch:?\s*', r'^bản dịch:?\s*', r'^translation:?\s*',
        r'^result:?\s*', r'^dịch:?\s*', r'^```', r'^json\s*'
    ]
    ARTIFACT_REGEX = [re.compile(p, re.IGNORECASE) for p in ARTIFACT_PATTERNS]

    def has_chinese(self, text: str) -> bool:
        return bool(self.CHINESE_PATTERN.search(text))

    def clean_text(self, text: str) -> str:
        fixed = text.strip()
        # Remove markdown blocks
        fixed = re.sub(r'^```(?:json)?\s*', '', fixed, flags=re.IGNORECASE)
        fixed = re.sub(r'\s*```$', '', fixed)

        # Remove common LLM artifacts
        for pattern in self.ARTIFACT_REGEX:
            fixed = pattern.sub('', fixed).strip()

        # Remove "You said:", "Current request:", "Translated:", etc.
        garbage_prefixes = [
            r'^you\s+said:?\s*',
            r'^current\s+request:?\s*',
            r'^translated:?\s*',
            r'^kết\s+quả\s+dịch:?\s*',
            r'^bản\s+dịch:?\s*'
        ]
        for gp in garbage_prefixes:
            fixed = re.sub(gp, '', fixed, flags=re.IGNORECASE | re.MULTILINE).strip()

        return fixed

    def is_valid(self, original: str, translated: str) -> bool:
        if not translated or not translated.strip(): return False
        if self.has_chinese(translated): return False
        if not re.search(r'[a-zA-Z0-9\u00C0-\u1EF9]', translated):
            return False
        if len(original) > 10 and len(translated) < 2: return False
        return True

# --- Service ------------------------------------------------------------------

RATE_LIMIT_STATUSES = frozenset({429, 402, 403})
BACKOFF_BASE_SECONDS = 60
GLOBAL_COOLDOWN_PREFIX = "translation:tier:{}:cooldown"


class TranslationService:
    def __init__(self, tier_configs: List[Dict[str, Any]], redis: Any | None = None):
        self.tiers = [t for t in tier_configs if t.get("enabled", True)]
        self._redis = redis
        self.validator = TranslationValidator()
        self.max_retries = 2
        self._local_tier_cooldowns: Dict[str, float] = {}

    async def translate_batch(
        self, batch: TranslationBatch,
        on_partial_success: Callable | None = None,
    ) -> TranslationResult:
        if not batch.segments:
            return TranslationResult(segments=[])

        pending = list(batch.segments)
        all_translated_map: Dict[int, TranslatedSegment] = {}

        for tier in self.tiers:
            if not pending:
                break

            tier_name = tier.get("provider", "unknown")
            if await self._is_tier_cooling(tier_name):
                continue

            logger.info("translation_service: tier [%s] processing %d segments", tier_name, len(pending))
            
            batch_size = int(tier.get("batch_size") or 100)
            sub_batches = [pending[i:i + batch_size] for i in range(0, len(pending), batch_size)]
            
            tier_successful = True
            for sub in sub_batches:
                try:
                    res = await asyncio.wait_for(
                        self._call_tier(tier, sub, batch.history, batch.context, batch.title_mode),
                        timeout=25.0 if not batch.title_mode else 10.0
                    )
                    if res:
                        for r in res:
                            all_translated_map[r.index] = r
                        if on_partial_success:
                            await on_partial_success(res)
                    else:
                        tier_successful = False
                except Exception as exc:
                    logger.warning("translation_service: tier [%s] failed: %s", tier_name, exc)
                    tier_successful = False

            if not tier_successful:
                await self._start_tier_cooldown(tier_name)
            
            pending = [s for s in batch.segments if s.index not in all_translated_map]

        # --- Final Fallback: Google Translate ---
        if pending:
            logger.info("translation_service: using google fallback for %d segments", len(pending))
            try:
                translator = GoogleTranslator(source='auto', target='vi')
                for seg in pending:
                    # Wrap synchronous GoogleTranslator.translate() in to_thread
                    # to avoid blocking the async event loop.
                    translated = await asyncio.to_thread(translator.translate, seg.text)
                    all_translated_map[seg.index] = TranslatedSegment(
                        index=seg.index, text=seg.text, translated=translated or seg.text,
                        start=seg.start, end=seg.end, tier_used="google_fallback"
                    )
                pending = []
            except Exception as e:
                logger.error("translation_service: google fallback failed: %s", e)
                # Don't re-raise — google is best-effort fallback

        final_results = sorted(all_translated_map.values(), key=lambda x: x.index)
        
        return TranslationResult(
            segments=final_results,
            success=len(final_results) == len(batch.segments),
            tier_used="multi"
        )

    async def _is_tier_cooling(self, tier_name: str) -> bool:
        if time.time() < self._local_tier_cooldowns.get(tier_name, 0):
            return True
        if self._redis:
            try:
                res = self._redis.get(GLOBAL_COOLDOWN_PREFIX.format(tier_name))
                if asyncio.iscoroutine(res):
                    cooldown = await res
                else:
                    cooldown = res
                if cooldown:
                    return True
            except Exception as e:
                logger.warning("translation_service: redis cooldown check failed: %s", e)
        return False

    async def _start_tier_cooldown(self, tier_name: str, duration: int = BACKOFF_BASE_SECONDS):
        self._local_tier_cooldowns[tier_name] = time.time() + duration
        if self._redis:
            try:
                res = self._redis.set(GLOBAL_COOLDOWN_PREFIX.format(tier_name), "1", ex=duration)
                if asyncio.iscoroutine(res):
                    await res
            except Exception as e:
                logger.warning("translation_service: redis set cooldown failed: %s", e)
        logger.warning("translation_service: tier [%s] global cooldown for %ds", tier_name, duration)

    async def _call_tier(
        self, tier: Dict[str, Any], segments: List[TranslationSegment],
        history: Optional[List[TranslatedSegment]], context: Optional[str],
        title_mode: bool
    ) -> Optional[List[TranslatedSegment]]:
        url = tier.get("base_url") or tier.get("baseUrl")
        api_key = tier.get("api_key") or tier.get("apiKey")
        tier_name = tier.get("provider", "unknown")
        
        if not url or not api_key:
            return None

        model = tier.get("model") or "gpt-3.5-turbo"
        system_prompt = TITLE_RULES_ZH_VI if title_mode else SEGMENT_RULES_ZH_VI
        output_instr = TITLE_OUTPUT_INSTRUCTIONS if title_mode else SEGMENT_JSON_OUTPUT_INSTRUCTIONS
        
        user_content = f"{output_instr}\n\n"
        if context:
            user_content += f"CONTEXT:\n{context}\n\n"
        user_content += "SEGMENTS TO TRANSLATE:\n"
        user_content += json.dumps([{"index": s.index, "text": s.text} for s in segments], ensure_ascii=False)

        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content}
            ],
            "temperature": 0.3,
            "response_format": {"type": "json_object"} if "gpt-4" in model or "gpt-3.5" in model else None
        }

        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers) as resp:
                    if resp.status in RATE_LIMIT_STATUSES:
                        await self._start_tier_cooldown(tier_name, duration=120)
                        return None
                    if resp.status >= 400:
                        logger.warning("translation_service: tier [%s] error %d", tier_name, resp.status)
                        await self._start_tier_cooldown(tier_name, duration=300 if resp.status in (401, 403) else 60)
                        return None
                    content = await resp.text()
                    return self._parse_tier_response(content, segments, tier_name)
        except Exception as e:
            logger.warning("translation_service: tier [%s] request failed: %s", tier_name, e)
            return None

    def _parse_tier_response(self, content: str, original: List[TranslationSegment], tier_name: str) -> Optional[List[TranslatedSegment]]:
        try:
            json_text = self._extract_json_payload(content)
            data = json.loads(json_text)
            items = data if isinstance(data, list) else data.get("segments") or data.get("translations") or data.get("data")
            if not isinstance(items, list):
                return None

            item_map = {}
            for item in items:
                if not isinstance(item, dict) or "index" not in item or "translated" not in item:
                    continue
                item_map[item["index"]] = item["translated"]

            result = []
            for orig in original:
                if orig.index not in item_map:
                    continue
                trans = self.validator.clean_text(str(item_map[orig.index]))
                result.append(TranslatedSegment(
                    index=orig.index, text=orig.text, translated=trans,
                    start=orig.start, end=orig.end, tier_used=tier_name
                ))
            return result if len(result) > 0 else None
        except Exception as e:
            logger.warning("translation_service: parse error: %s", e)
            return None

    def _extract_json_payload(self, content: str) -> str:
        clean = content.strip()
        clean = re.sub(r'^```(?:json)?\s*', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'\s*```$', '', clean)
        for start_char in ('[', '{'):
            start = clean.find(start_char)
            if start != -1:
                try:
                    decoder = json.JSONDecoder()
                    _obj, end = decoder.raw_decode(clean[start:])
                    return clean[start:start+end]
                except: continue
        return clean

TITLE_RULES_ZH_VI = r"""
NGUYÊN TẮC DỊCH TIÊU ĐỀ (áp dụng đồng thời):
1. **Dịch tiêu đề phim/truyện** từ Trung sang Việt, giữ nguyên nội dung chính và cảm xúc kịch tính.
2. **Âm Hán Việt cho tên riêng**: Người, địa danh, môn phái → dùng Hán Việt thông dụng.
3. **TỐI ĐA 100 KÝ TỰ**. Cô đọng, súc tích, giữ được drama và hấp dẫn. Tuyệt đối không quá 100 ký tự.
4. **Đầu ra sạch**: Giá trị trong trường translated là tiêu đề thuần, không thêm ghi chú.
""".strip()

TITLE_OUTPUT_INSTRUCTIONS = r"""
OUTPUT FORMAT (CHỈ là JSON): [{"index": 0, "translated": "..."}]
""".strip()

async def translate_title(title: str, redis: Any | None = None) -> str:
    from sever.adapters import get_shared_translate_tiers
    tier_configs = await get_shared_translate_tiers()
    service = TranslationService(tier_configs=tier_configs or [], redis=redis)
    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text=title)], title_mode=True)
    )
    if not result.success or not result.segments:
        return title
    translated = result.segments[0].translated or title
    if len(translated) > 100:
        translated = translated[:100].rsplit(" ", 1)[0].rstrip(",. ;") + "..."
    return translated
