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
    source_language: str = "zh"
    target_language: str = "vi"

@dataclass
class TranslationResult:
    segments: List[TranslatedSegment]
    success: bool = True
    error: Optional[str] = None
    tier_used: Optional[str] = None

# --- Dynamic Prompt Builders ---------------------------------------------------

LANGUAGE_RULES = {
    "vi": {
        "name": "Vietnamese",
        "segment_extra": """
- NGUYEN TAC HAN VIET: Danh tu lien quan den tu luyen, vo thuat, tieu thuyet BAT BUOC dung am Han Viet (VD: dan duoc, cong phap, linh thach). KHONG viet thuan Viet.
- XUNG HO: dung xung ho co trang phu hop (Ta-Ngươi, Su Ton-Do Nhi, Truâm-Khanh). KHONG dung xung ho hien dai.
- VAN PHONG: giu chat kiem hiep, tran tuc, tu nhien. Cai bo ngoac kep, ky tu rac.
""",
    },
    "en": {
        "name": "English",
        "segment_extra": """
- PRONOUNS: Use natural English pronouns relevant to the context (I/you, he/she, they). For ancient settings, use "thou/thee" sparingly only if it fits.
- CULTURAL TERMS: Keep Chinese cultivation terms as transliterated loanwords: "dantian", "qi", "jindan", "yuanying" — do NOT translate literally. Explain through context.
- TONE: Match speaker register — formal for superiors, casual for friends, arrogant for villains. Use contractions for natural dialogue.
- FIGHT SCENES: Keep punchy and fast-paced. Use active voice. Short sentences for action, longer for exposition.
""",
    },
    "th": {
        "name": "Thai",
        "segment_extra": """
- PRONOUNS: Use appropriate Thai pronouns based on social hierarchy (ผม/ฉัน for self, คุณ/เธอ/ท่าน for others). Royal/noble contexts require higher register.
- CULTURAL TERMS: Keep Chinese cultivation terms as Thai-transliterated loanwords (丹 -> ยาเม็ด, 功法 -> วิชาพลัง). Use familiar Thai fantasy-novel terms.
- TONE: Respectful for superiors, casual for peers. Use polite particles (ครับ/ค่ะ) for formal speech, drop for intimate.
- FIGHT SCENES: Dynamic and vivid. Use onomatopoeia where natural in Thai.
""",
    },
    "id": {
        "name": "Indonesian",
        "segment_extra": """
- PRONOUNS: Use natural Indonesian pronouns (saya/aku for self, Anda/kamu/ia for others). "Kau" for casual/angry tone.
- CULTURAL TERMS: Keep Chinese terms as loanwords where recognized (kungfu, chi), otherwise translate naturally. Martial arts terms use standard Indonesian fantasy translations.
- TONE: Formal with superiors (use "Bapak/Ibu"), casual with peers. "Dia" for third person narration.
- FIGHT SCENES: Use active, energetic language. "Siaaap!" for battle cries — keep dramatic.
""",
    },
    "ms": {
        "name": "Malay",
        "segment_extra": """
- PRONOUNS: Use Malay pronouns (saya/aku, awak/kamu, dia). "Beta" for royalty. "Kau" for casual.
- CULTURAL TERMS: Adopt Chinese cultivation terms into Malay naturalized forms. Use familiar Malay fantasy vocabulary.
- TONE: Formal register uses "Encik/Cik". Casual uses "kau". Royalty uses "Tuanku".
- FIGHT SCENES: Energetic and fluid. Malay pantun-style rhythm where appropriate.
""",
    },
    "km": {
        "name": "Cambodian (Khmer)",
        "segment_extra": """
- PRONOUNS: Use Khmer pronouns with proper social hierarchy (ខ្ញុំ/អញ for self, លោក/អ្នក/គេ for others). Royal context requires ព្រះករុណា.
- CULTURAL TERMS: Khmer-transliterate Chinese cultivation terms. Use familiar Khmer fantasy-novel vocabulary from translated Chinese webnovels.
- TONE: Very polite with superiors. Casual with close friends. Drop formality in anger.
- FIGHT SCENES: Vivid action language. Use Khmer descriptive styles common in translated martial arts content.
""",
    },
    "lo": {
        "name": "Lao",
        "segment_extra": """
- PRONOUNS: Use Lao pronouns (ຂ້ອຍ/ຂ້ານ້ອຍ, ເຈົ້າ/ທ່ານ, ລາວ/ເຂົາ). Monks/royalty require specific honorifics.
- CULTURAL TERMS: Lao-transliterate Chinese cultivation terms. Use familiar Lao fantasy vocabulary from translated works.
- TONE: Soft and polite generally. Can be direct in conflict scenes.
- FIGHT SCENES: Descriptive but fluid. Use Lao idioms where natural.
""",
    },
    "hi": {
        "name": "Hindi",
        "segment_extra": """
- PRONOUNS: Use Hindi pronouns (मैं/हम, तुम/आप, वह/वे). "तू" for intimate/angry. "आप" for formal respect.
- CULTURAL TERMS: Sanskritize Chinese cultivation terms where possible — Hindi audience is familiar with ध्यान, मंत्र, आध्यात्मिक शक्ति. Keep proper names as transliterated.
- TONE: Formal with elders (use जी suffix). Intimate with close ones. Dramatic for action.
- FIGHT SCENES: Use action-heavy Hindi vocabulary. Bollywood-style drama is acceptable.
""",
    },
    "ja": {
        "name": "Japanese",
        "segment_extra": """
- PRONOUNS: Use Japanese pronouns matching status (私/僕/俺 for self, あなた/君/お前 for others). 殿/様 for high-status.
- CULTURAL TERMS: Chinese cultivation terms use standard Japanese readings (丹药 → 丹薬, 功法 → 功夫/技法). Keep proper names in on'yomi.
- TONE: Polite with superiors (です/ます). Casual with equals. Rough/commanding for villains (だ/である).
- FIGHT SCENES: Sharp and rhythmic. Use Japanese battle manga style vocabulary.
""",
    },
    "ko": {
        "name": "Korean",
        "segment_extra": """
- PRONOUNS: Use Korean pronouns (저/나 for self, 당신/너/그대 for others). Honorifics critical: 님/씨 suffixes.
- CULTURAL TERMS: Chinese cultivation terms use standard Korean readings (단약, 공법, 영석). Korean webtoon/munpia style.
- TONE: Respectful to elders (존댓말). Casual to close friends (반말). Drop honorifics in anger.
- FIGHT SCENES: Dynamic, webtoon-style dramatic language. Short punchy exclamations.
""",
    },
}

def _base_segment_prompt(source_lang: str, target_lang: str) -> str:
    src_upper = source_lang.upper()
    tgt_upper = target_lang.upper()
    rules = LANGUAGE_RULES.get(target_lang, {})
    extra = rules.get("segment_extra", "").strip()
    lang_notes = f"\n## {tgt_upper} GUIDELINES\n{extra}\n" if extra else ""
    return f"""You are a professional translator converting Chinese web novel dialogue into natural {tgt_upper}.

## CONTEXT
- Source: Chinese web novel (修仙/玄幻/web novel)
- Target: {tgt_upper} — conversational, natural, suitable for voiceover
- Format: JSON array of segments
- Each segment is a short utterance (1-3 sentences){lang_notes}

## REQUIREMENTS
1. **Natural speech**: Translate as if a voice actor is speaking. No literal/word-for-word translation.
2. **Names**: Keep character names and place names as transliterated (pinyin). Don't translate them by meaning.
3. **Register**: Match speaker's tone — formal for authority figures, casual for friends, arrogant for villains.
4. **Clean**: Output must be clean speech. No quotes around dialogue. No markdown. No notes or metadata.
5. **Output format**: Return ONLY a valid JSON array: [{{"index": 0, "translated": "..."}}, {{"index": 1, "translated": "..."}}]
"""

def _base_title_prompt(source_lang: str, target_lang: str) -> str:
    rules = LANGUAGE_RULES.get(target_lang, {})
    name = rules.get("name", target_lang.upper())
    return f"""Translate or summarize the following title from {source_lang.upper()} to {name}.

RULES:
1. Translate the core content accurately. Can trim unnecessary details for brevity.
2. MAXIMUM 100 CHARACTERS. Concise and impactful.
3. Proper names → use appropriate transliteration for {name}.
4. Clean output: the "translated" field is the title text only, no notes.
5. Output JSON only: [{{"index": 0, "translated": "..."}}]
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
        fixed = re.sub(r'^```(?:json)?\s*', '', fixed, flags=re.IGNORECASE)
        fixed = re.sub(r'\s*```$', '', fixed)
        for pattern in self.ARTIFACT_REGEX:
            fixed = pattern.sub('', fixed).strip()
        garbage_prefixes = [
            r'^you\s+said:?\s*', r'^current\s+request:?\s*', r'^translated:?\s*',
            r'^kết\s+quả\s+dịch:?\s*', r'^bản\s+dịch:?\s*'
        ]
        for gp in garbage_prefixes:
            fixed = re.sub(gp, '', fixed, flags=re.IGNORECASE | re.MULTILINE).strip()
        return fixed

    def is_valid(self, original: str, translated: str) -> bool:
        if not translated or not translated.strip(): return False
        if self.has_chinese(translated): return False
        if not re.search(r'[a-zA-Z0-9\u00C0-\u1EF9\u0E00-\u0E7F\u0E80-\u0EFF\u1780-\u17FF\u0900-\u097F\u3040-\u309F\uAC00-\uD7AF]', translated):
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
                for attempt in range(self.max_retries):
                    try:
                        res = await asyncio.wait_for(
                            self._call_tier(tier, sub, batch.history, batch.context, batch.title_mode,
                                           source_language=batch.source_language, target_language=batch.target_language),
                            timeout=25.0 if not batch.title_mode else 10.0
                        )
                        if res:
                            for r in res:
                                all_translated_map[r.index] = r
                            if on_partial_success:
                                await on_partial_success(res)
                        else:
                            logger.warning(
                                "translation_service: tier [%s] returned empty result on attempt %d/%d",
                                tier_name, attempt + 1, self.max_retries,
                            )
                            tier_successful = False
                        break
                    except Exception as exc:
                        if attempt < self.max_retries - 1:
                            logger.warning(
                                "translation_service: tier [%s] attempt %d/%d failed: %s — retrying",
                                tier_name, attempt + 1, self.max_retries, exc,
                            )
                            await asyncio.sleep(2 ** attempt)
                            continue
                        logger.warning("translation_service: tier [%s] failed after %d attempts: %s", tier_name, self.max_retries, exc)
                        tier_successful = False

            if not tier_successful:
                await self._start_tier_cooldown(tier_name)
            
            pending = [s for s in batch.segments if s.index not in all_translated_map]

        # --- Final Fallback: Google Translate ---
        if pending:
            target = batch.target_language or "vi"
            logger.info("translation_service: using google fallback for %d segments to %s", len(pending), target)
            try:
                translator = GoogleTranslator(source='auto', target=target)
                for seg in pending:
                    translated = await asyncio.to_thread(translator.translate, seg.text)
                    all_translated_map[seg.index] = TranslatedSegment(
                        index=seg.index, text=seg.text, translated=translated or seg.text,
                        start=seg.start, end=seg.end, tier_used="google_fallback"
                    )
                pending = []
                if on_partial_success:
                    await on_partial_success(list(all_translated_map.values()))
            except Exception as e:
                logger.error("translation_service: google fallback failed: %s", e)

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
        title_mode: bool,
        source_language: str = "zh",
        target_language: str = "vi",
    ) -> Optional[List[TranslatedSegment]]:
        url = tier.get("base_url") or tier.get("baseUrl")
        api_key = tier.get("api_key") or tier.get("apiKey")
        tier_name = tier.get("provider", "unknown")

        if not url or not api_key:
            return None

        # Append chat completions path if base_url doesn't include it
        base = url.rstrip('/')
        if not base.endswith('/chat/completions'):
            base = base + '/chat/completions'

        model = tier.get("model") or "gpt-3.5-turbo"
        system_prompt = _base_title_prompt(source_language, target_language) if title_mode else _base_segment_prompt(source_language, target_language)
        
        output_fmt = """
CRITICAL: Return ONLY valid JSON. No markdown, no code fences, no explanations.
OUTPUT FORMAT: [{"index": 0, "translated": "..."}, {"index": 1, "translated": "..."}, ...]
"""
        user_content = output_fmt
        if context:
            user_content += f"\nCONTEXT:\n{context}\n\n"
        user_content += "\nSEGMENTS TO TRANSLATE:\n"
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
                async with session.post(base, json=payload, headers=headers) as resp:
                    if resp.status in RATE_LIMIT_STATUSES:
                        await self._start_tier_cooldown(tier_name, duration=120)
                        return None
                    if resp.status >= 400:
                        response_text = await resp.text()
                        logger.warning("translation_service: tier [%s] error HTTP %d: %s", tier_name, resp.status, response_text[:200])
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
                except json.JSONDecodeError:
                    logger.debug("translation_service: JSON not starting with %s, trying next", start_char)
                    continue
        return clean


async def translate_title(title: str, redis: Any | None = None, source_language: str = "zh", target_language: str = "vi") -> str:
    from sever.adapters import get_shared_translate_tiers
    tier_configs = await get_shared_translate_tiers()
    service = TranslationService(tier_configs=tier_configs or [], redis=redis)
    result = await service.translate_batch(
        TranslationBatch(
            segments=[TranslationSegment(index=0, text=title)],
            title_mode=True,
            source_language=source_language,
            target_language=target_language,
        )
    )
    if not result.success or not result.segments:
        return title
    translated = result.segments[0].translated or title
    if len(translated) > 100:
        translated = translated[:100].rsplit(" ", 1)[0].rstrip(",. ;") + "..."
    return translated
