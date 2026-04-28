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

@dataclass
class TranslationResult:
    segments: List[TranslatedSegment]
    success: bool = True
    error: Optional[str] = None
    tier_used: Optional[str] = None

# --- Prompts ------------------------------------------------------------------

SEGMENT_RULES_ZH_VI = """
NGUYÊN TẮC DỊCH (áp dụng đồng thời):
1. **Thoát ý & giọng điệu**: Ưu tiên ý nghĩa và cảm xúc của lời thoại, không dịch word-by-word. Có thể gộp/nới câu để tiếng Việt tự nhiên.
2. **Ngữ cảnh & nhất quán**: Nếu có NGỮ CẢNH bên dưới, bám theo cách gọi nhân vật, môn phái, phe phái và đại từ xưng hô đã dùng; không đổi tên cùng một người giữa các đoạn liền kề.
3. **Âm Hán Việt cho tên riêng**: Người, địa danh, môn phái, công pháp trong bối cảnh cổ trang/manhua → dùng cách đọc **Hán Việt** thông dụng (ví dụ: 叶凡 → Diệp Phàm).
4. **Tránh phiên âm sai**: KHÔNG dùng chuỗi Latin kiểu phiên âm từng âm tiết (Pinyin) làm tên hiển thị.
5. **Xưng hô**: Cổ trang — Huynh/Đệ/Ta/Ngươi/Mỗ…; hiện đại — Anh/Em/Tôi/Cậu… theo bối cảnh.
6. **Đầu ra sạch**: Không để sót chữ Hán, không chèn giải thích.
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
        # Ratio check: translated shouldn't be suspiciously short compared to original
        if len(original) > 10 and len(translated) < 2: return False
        return True

# --- Service ------------------------------------------------------------------

class TranslationService:
    def __init__(self, tier_configs: List[Dict[str, Any]]):
        self.tiers = [t for t in tier_configs if t.get("enabled", True)]
        self.validator = TranslationValidator()
        self.max_retries = 2

    async def translate_batch(self, batch: TranslationBatch) -> TranslationResult:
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
                result = await self._translate_sub_batch(tier, sub, batch.history, batch.context)
                if result:
                    for orig, trans in zip(sub, result):
                        successful[orig.index] = trans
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
                                  history: Optional[List[TranslatedSegment]], context: Optional[str]) -> Optional[List[TranslatedSegment]]:
        for attempt in range(self.max_retries):
            content = await self._request_translation(tier, segments, history, context)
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
    ) -> str | None:
        provider = str(tier.get("provider", "")).strip().lower()
        base_url = tier.get("base_url") or tier.get("baseUrl")
        api_key = tier.get("api_key") or tier.get("apiKey", "")
        model = tier.get("model", "gpt-3.5-turbo")
        prompt = self._build_prompt(segments, history, context)
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

        if provider == "ollama":
            url = f"{(base_url or 'http://localhost:11434').rstrip('/')}/api/generate"
            payload = {"model": model, "prompt": prompt, "stream": False}
        else:
            url = base_url or "http://localhost:8317/v1/chat/completions"
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
                "response_format": {"type": "json_object"} if "gpt-4" in model or "gpt-5" in model else None,
            }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers, timeout=120) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if provider == "ollama":
                            return data.get("response")
                        return data["choices"][0]["message"]["content"]
                    logger.warning("translation_service: tier [%s] failed with status %d", tier.get("provider"), resp.status)
        except Exception as e:
            logger.error("translation_service: tier [%s] error: %s", tier.get("provider"), e)
        return None

    def _build_prompt(self, segments: List[TranslationSegment], history: Optional[List[TranslatedSegment]], context: Optional[str]) -> str:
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
            # Clean markdown if present
            clean_content = re.sub(r'^```json\s*|\s*```$', '', content.strip(), flags=re.MULTILINE)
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
            logger.warning("translation_service: failed to parse JSON: %s", e)
            return None