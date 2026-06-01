from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Union

import aiohttp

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

SEGMENT_RULES_ZH_VI = """
NGUYÊN TẮC DỊCH (áp dụng đồng thời):
1. **Phong cách Văn nói (Spoken Style)**: Bản dịch phải tự nhiên như người Việt đang nói chuyện. Ưu tiên ý nghĩa và cảm xúc của lời thoại, không dịch word-by-word. Có thể gộp/nới câu để tiếng Việt trôi chảy, phù hợp cho việc thuyết minh (dubbing/TTS).
2. **Ngữ cảnh & nhất quán**: Nếu có NGỮ CẢNH bên dưới, bám theo cách gọi nhân vật, môn phái, phe phái và đại từ xưng hô đã dùng; không đổi tên cùng một người giữa các đoạn liền kề.
3. **Âm Hán Việt cho tên riêng**: Người, địa danh, môn phái, công pháp trong bối cảnh cổ trang/manhua → dùng cách đọc **Hán Việt** thông dụng (ví dụ: 叶凡 → Diệp Phàm).
4. **Tương thích TTS (Cực kỳ quan trọng)**:
    - Loại bỏ hoàn toàn các ký tự đặc biệt như: *, #, @, ^, ~, [], {}, <>.
    - Không để dấu ngoặc kép bọc cả câu.
    - Tránh các chuỗi chỉ có dấu chấm, dấu phẩy hoặc ký hiệu. Nếu câu gốc không có nghĩa hoặc chỉ là tiếng động, hãy dịch thành một từ mô tả ngắn (ví dụ: [Tiếng động], [Im lặng]) hoặc bỏ trống.
    - Đảm bảo câu có dấu kết thúc rõ ràng (. ! ?) để TTS ngắt nghỉ đúng.
5. **Xưng hô**: Cổ trang — Huynh/Đệ/Ta/Ngươi/Mỗ…; hiện đại — Anh/Em/Tôi/Cậu… theo bối cảnh.
6. **Đầu ra sạch**: Không để sót chữ Hán, không chèn giải thích, không thêm ghi chú của người dịch.
"""

SEGMENT_JSON_OUTPUT_INSTRUCTIONS = """
QUY TẮC KỸ THUẬT:
- Giữ nguyên SỐ LƯỢNG và THỨ TỰ segment (theo index).
- Output CHỈ là JSON hợp lệ (không markdown, không bọc ```).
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
        for pattern in self.ARTIFACT_REGEX:
            fixed = pattern.sub('', fixed).strip()
        fixed = re.sub(r'^```\w*\n?', '', fixed)
        fixed = re.sub(r'\n?```$', '', fixed)
        return fixed

    def is_valid(self, original: str, translated: str) -> bool:
        if not translated or not translated.strip(): return False
        if self.has_chinese(translated): return False
        # Filter out punctuation-only outputs (TikTok TTS fails on these)
        if not re.search(r'[a-zA-Z0-9\u00C0-\u1EF9]', translated):
            return False
        # Ratio check: translated shouldn't be suspiciously short compared to original
        if len(original) > 10 and len(translated) < 2: return False
        return True

# --- Service ------------------------------------------------------------------

class TranslationService:
    def __init__(self, tier_configs: List[Dict[str, Any]]):
        self.tiers = [t for t in tier_configs if t.get("enabled", True)]
        self.validator = TranslationValidator()
        self.max_retries = 2

    async def translate_batch(
        self,
        batch: TranslationBatch,
        on_partial_success: Optional[Callable[[List[TranslatedSegment]], Coroutine[Any, Any, None]]] = None
    ) -> TranslationResult:
        pending = list(batch.segments)
        successful: Dict[int, TranslatedSegment] = {}
        
        logger.info("translation_service: funneling %d segments through %d tiers", len(pending), len(self.tiers))

        for tier in self.tiers:
            if not pending: break
            
            tier_name = tier.get("provider", "unknown")
            batch_size = tier.get("batch_size", 50)
            
            logger.info("translation_service: tier [%s] processing %d pending segments", tier_name, len(pending))
            
            # Split into sub-batches
            sub_batches = [pending[i:i + batch_size] for i in range(0, len(pending), batch_size)]
            failed_this_tier = []
            
            for sub in sub_batches:
                result = await self._translate_sub_batch(tier, sub, batch.history, batch.context, batch.title_mode)
                if result:
                    translated_list = []
                    for orig, trans in zip(sub, result):
                        successful[orig.index] = trans
                        translated_list.append(trans)
                    
                    if on_partial_success:
                        try:
                            await on_partial_success(translated_list)
                        except Exception:
                            logger.exception("translation_service: partial success callback failed")
                else:
                    failed_this_tier.extend(sub)
            
            pending = failed_this_tier

        if len(successful) != len(batch.segments):
            return TranslationResult(
                segments=[],
                success=False,
                error="translation_failed",
            )

        final_segments = [successful[orig.index] for orig in batch.segments]
        return TranslationResult(
            segments=final_segments,
            success=True,
            tier_used=final_segments[0].tier_used if final_segments else None,
        )

    async def _translate_sub_batch(self, tier: Dict[str, Any], segments: List[TranslationSegment],
                                  history: Optional[List[TranslatedSegment]], context: Optional[str], title_mode: bool = False) -> Optional[List[TranslatedSegment]]:
        for attempt in range(self.max_retries):
            content = await self._request_translation(tier, segments, history, context, title_mode)
            if content is not None:
                parsed = self._parse_json(content, segments, tier.get("provider"))
                if parsed is not None:
                    valid = self._validate_translated_segments(segments, parsed)
                    if valid is not None:
                        return valid
                logger.warning(
                    "translation_service: tier [%s] attempt %d returned invalid translation output",
                    tier.get("provider"),
                    attempt + 1,
                )
            if attempt < self.max_retries - 1:
                await asyncio.sleep(1)
        return None

    async def _request_translation(
        self,
        tier: Dict[str, Any],
        segments: List[TranslationSegment],
        history: Optional[List[TranslatedSegment]],
        context: Optional[str],
        title_mode: bool = False,
    ) -> str | None:
        provider = str(tier.get("provider", "")).strip().lower()
        base_url = tier.get("base_url") or tier.get("baseUrl")
        api_key = tier.get("api_key") or tier.get("apiKey", "")
        if provider == "copilot":
            base_url = base_url or "http://localhost:8002/v1"
            model = tier.get("model") or "copilot"
        else:
            model = tier.get("model", "gpt-3.5-turbo")
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

        if provider == "google":
            return await self._request_google_translation(segments)

        # Cap output to avoid mid-JSON truncation on long batches. A typical
        # Vietnamese segment expands to ~80 tokens after Hán-Việt rendering;
        # 4096 covers ~50 segments comfortably.
        max_output_tokens = 4096

        system_text, user_text = self._build_messages(
            segments, history, context, title_mode
        )

        if provider == "ollama":
            url = f"{(base_url or 'http://localhost:11434').rstrip('/')}/api/generate"
            payload = {
                "model": model,
                "prompt": f"{system_text}\n\n{user_text}",
                "stream": False,
                "options": {"temperature": 0.3, "num_predict": max_output_tokens},
            }
        else:
            if not base_url:
                logger.warning("translation_service: tier [%s] missing base_url", tier.get("provider"))
                return None
            url = self._chat_completions_url(str(base_url))
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_text},
                    {"role": "user", "content": user_text},
                ],
                "temperature": 0.3,
                "max_tokens": max_output_tokens,
                "stream": False,
            }
            if "gpt-4" in model or "gpt-5" in model:
                payload["response_format"] = {"type": "json_object"}

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers, timeout=120) as resp:
                    if resp.status == 200:
                        data = await self._read_response_json(resp)
                        if provider == "ollama":
                            return data.get("response")
                        return data["choices"][0]["message"]["content"]
                    logger.warning("translation_service: tier [%s] failed with status %d", tier.get("provider"), resp.status)
        except Exception as e:
            logger.error("translation_service: tier [%s] error: %s", tier.get("provider"), e)
        return None

    async def _read_response_json(self, resp: aiohttp.ClientResponse) -> dict[str, Any]:
        try:
            return await resp.json()
        except Exception:
            text = await resp.text()
            return self._parse_response_text(text)

    def _parse_response_text(self, text: str) -> dict[str, Any]:
        events = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("data:"):
                line = line.removeprefix("data:").strip()
            if line == "[DONE]":
                continue
            events.append(json.loads(line))

        if not events:
            raise ValueError("empty translation response")
        if len(events) == 1:
            return events[0]

        content = "".join(
            str(choice.get("delta", {}).get("content", ""))
            for event in events
            for choice in event.get("choices", [])
        )
        return {"choices": [{"message": {"content": content}}]}

    def _chat_completions_url(self, base_url: str) -> str:
        url = base_url.rstrip("/")
        if url.endswith("/chat/completions"):
            return url
        return f"{url}/chat/completions"

    async def _request_google_translation(self, segments: List[TranslationSegment]) -> str | None:
        try:
            from deep_translator import GoogleTranslator

            translator = GoogleTranslator(source="auto", target="vi")
            items = []
            for segment in segments:
                translated = await asyncio.to_thread(translator.translate, segment.text)
                items.append({"index": segment.index, "translated": translated})
            return json.dumps(items, ensure_ascii=False)
        except Exception as e:
            logger.error("translation_service: tier [google] error: %s", e)
            return None

    def _build_prompt(self, segments: List[TranslationSegment], history: Optional[List[TranslatedSegment]], context: Optional[str], title_mode: bool = False) -> str:
        if title_mode:
            prompt = f"Bạn là dịch giả Trung-Việt chuyên dịch tiêu đề phim.\n{TITLE_RULES_ZH_VI}\n{TITLE_OUTPUT_INSTRUCTIONS}\n"
        else:
            prompt = f"Bạn là dịch giả Trung-Việt chuyên nghiệp.\n{SEGMENT_RULES_ZH_VI}\n{SEGMENT_JSON_OUTPUT_INSTRUCTIONS}\n"
        if context:
            prompt += f"BỐI CẢNH: {context}\n\n"
        if history:
            prompt += "LỊCH SỬ (câu trước):\n"
            for h in history[-5:]:
                prompt += f"  {h.text} -> {h.translated}\n"
            prompt += "\n"

        input_data = [{"index": s.index, "text": s.text} for s in segments]
        prompt += f"INPUT: {json.dumps(input_data, ensure_ascii=False)}\n\nOUTPUT:"
        return prompt

    def _build_messages(
        self,
        segments: List[TranslationSegment],
        history: Optional[List[TranslatedSegment]],
        context: Optional[str],
        title_mode: bool = False,
    ) -> tuple[str, str]:
        """Return ``(system_text, user_text)`` for chat-style providers.

        Splitting persona/output rules into a system message keeps the model
        bound to the JSON contract on long batches; the user message carries
        the actual segments and any narrative context. Ollama callers
        concatenate the two halves with a blank line.
        """
        if title_mode:
            system_text = (
                "Bạn là dịch giả Trung→Việt chuyên dịch tiêu đề phim.\n"
                f"{TITLE_RULES_ZH_VI}\n{TITLE_OUTPUT_INSTRUCTIONS}"
            )
        else:
            system_text = (
                "Bạn là dịch giả Trung→Việt cho thuyết minh phim (TTS dubbing).\n"
                f"{SEGMENT_RULES_ZH_VI}\n{SEGMENT_JSON_OUTPUT_INSTRUCTIONS}"
            )

        user_parts: list[str] = []
        if context:
            user_parts.append(f"BỐI CẢNH: {context}")
        if history:
            recent = history[-5:]
            history_lines = "\n".join(f"  {h.text} -> {h.translated}" for h in recent)
            user_parts.append("LỊCH SỬ (câu trước):\n" + history_lines)
        input_data = [{"index": s.index, "text": s.text} for s in segments]
        user_parts.append(
            f"INPUT: {json.dumps(input_data, ensure_ascii=False)}\n\nOUTPUT:"
        )
        return system_text, "\n\n".join(user_parts)

    def _validate_translated_segments(
        self,
        original: List[TranslationSegment],
        translated: List[TranslatedSegment],
    ) -> Optional[List[TranslatedSegment]]:
        for orig, trans in zip(original, translated):
            trans.translated = self.validator.clean_text(trans.translated)
            if not self.validator.is_valid(orig.text, trans.translated):
                return None
        return translated

    def _parse_json(self, content: str, original: List[TranslationSegment], tier_name: str) -> Optional[List[TranslatedSegment]]:
        try:
            clean_content = self._extract_json_payload(content)
            data = json.loads(clean_content)

            # Handle wrapped format {"translations": [...]}
            items = data.get("translations", data) if isinstance(data, dict) else data

            if not isinstance(items, list): return None

            if len(items) != len(original):
                return None

            item_map = {}
            for item in items:
                if not isinstance(item, dict) or "index" not in item or "translated" not in item:
                    return None
                item_map[item["index"]] = item["translated"]

            result = []
            for orig in original:
                if orig.index not in item_map:
                    return None
                result.append(TranslatedSegment(
                    index=orig.index, text=orig.text, translated=str(item_map[orig.index]),
                    start=orig.start, end=orig.end, tier_used=tier_name
                ))
            return result
        except Exception as e:
            preview = content.strip().replace("\n", " ")[:240]
            logger.warning("translation_service: failed to parse JSON: %s; content_preview=%r", e, preview)
            # Single-segment fallback: only kick in when the response carries a
            # full ``"translated": "..."`` value (the closing quote is
            # present). A truncated provider response — e.g. some local copilot
            # proxies that cut Vietnamese strings mid-byte — should fail this
            # tier so the next one (proxyapi / ollama) gets a chance to finish
            # the work cleanly.
            if len(original) == 1:
                recovered = self._recover_complete_translation(content)
                if recovered:
                    orig = original[0]
                    return [
                        TranslatedSegment(
                            index=orig.index,
                            text=orig.text,
                            translated=recovered,
                            start=orig.start,
                            end=orig.end,
                            tier_used=tier_name,
                        )
                    ]
            return None

    def _extract_json_payload(self, content: str) -> str:
        clean_content = content.strip()
        clean_content = re.sub(r'^```(?:json)?\s*', '', clean_content, flags=re.IGNORECASE)
        clean_content = re.sub(r'\s*```$', '', clean_content)
        if clean_content.startswith(("[", "{")):
            try:
                json.JSONDecoder().raw_decode(clean_content)
                return clean_content
            except json.JSONDecodeError:
                pass

        decoder = json.JSONDecoder()
        for start in (idx for idx, char in enumerate(clean_content) if char in "[{"):
            try:
                _value, end = decoder.raw_decode(clean_content[start:])
            except json.JSONDecodeError:
                continue
            return clean_content[start : start + end]
        return clean_content

    @staticmethod
    def _recover_complete_translation(content: str) -> Optional[str]:
        """Extract a fully-quoted translated value from a partially-broken JSON.

        Returns the cleaned value only if the ``"translated"`` string is closed
        by a matching quote — truncated mid-string responses are rejected so
        the caller can fall back to the next tier.
        """
        text = content.strip()
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
        match = re.search(
            r'"translated"\s*:\s*"((?:[^"\\]|\\.)*)"',
            text,
        )
        if not match:
            return None
        try:
            candidate = json.loads(f'"{match.group(1)}"')
        except json.JSONDecodeError:
            candidate = match.group(1).replace('\\"', '"')
        candidate = str(candidate).strip()
        if len(candidate) < 8:
            return None
        return candidate


TITLE_RULES_ZH_VI = """
NGUYÊN TẮC DỊCH TIÊU ĐỀ (áp dụng đồng thời):
1. **Dịch tiêu đề phim/truyện** từ Trung sang Việt, giữ nguyên nội dung chính và cảm xúc kịch tính.
2. **Âm Hán Việt cho tên riêng**: Người, địa danh, môn phái → dùng Hán Việt thông dụng.
3. **TỐI ĐA 100 KÝ TỰ**. Cô đọng, súc tích, giữ được drama và hấp dẫn. Tuyệt đối không quá 100 ký tự.
4. **Đầu ra sạch**: Giá trị trong trường translated là tiêu đề thuần, không thêm ghi chú, không bọc dấu nháy kép trong nội dung.
""".strip()

TITLE_OUTPUT_INSTRUCTIONS = """
OUTPUT FORMAT (CHỈ là JSON): [{"index": 0, "translated": "..."}]
Chỉ JSON wrapper được dùng dấu nháy kép; nội dung translated không tự bọc thêm dấu nháy.
""".strip()


async def translate_title(title: str) -> str:
    from sever.adapters import get_shared_translate_tiers

    tier_configs = await get_shared_translate_tiers()
    if not tier_configs:
        return title

    service = TranslationService(tier_configs=tier_configs)
    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text=title)], title_mode=True)
    )
    if not result.success or not result.segments:
        return title
    translated = result.segments[0].translated or title
    # Safety truncation: if still > 100 chars, cut at last space before 100
    if len(translated) > 100:
        translated = translated[:100].rsplit(" ", 1)[0].rstrip(",. ;") + "..."
    return translated
