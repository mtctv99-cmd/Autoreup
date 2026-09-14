"""AI Vision Inspector & Self-Healing Sentinel for Upload Queue.

Implements browser-use inspired AI verification and healing gates:
- Gate 1: verify_channel (determines if browser opened the right channel/profile)
- Gate 2: inspect_step_or_heal (checks step state, identifies popups/dialogs to dismiss)
- Gate 3: verify_upload_done (validates final published/scheduled confirmation)

Uses Qwen2.5-7B-Instruct-Q4_K_M for text/DOM reasoning with AGY / Gemini fallback.
"""
from __future__ import annotations

import base64
import json
import logging
import re
from pathlib import Path
from typing import Any

import aiohttp

from sever.config.dynamic import get_shared_tier_configs

logger = logging.getLogger(__name__)


def _image_data_url(image_path: Path | str) -> str | None:
    path = Path(image_path)
    if not path.is_file() or path.stat().st_size == 0:
        return None
    try:
        raw = path.read_bytes()
        b64 = base64.b64encode(raw).decode("ascii")
        ext = path.suffix.lower().lstrip(".") or "png"
        mime = "jpeg" if ext in ("jpg", "jpeg") else ext
        return f"data:image/{mime};base64,{b64}"
    except OSError:
        return None


def _clean_json_text(text: str) -> str:
    cleaned = text.strip()
    if "```json" in cleaned:
        cleaned = cleaned.split("```json", 1)[1].split("```", 1)[0].strip()
    elif "```" in cleaned:
        cleaned = cleaned.split("```", 1)[1].split("```", 1)[0].strip()
    return cleaned


def _parse_sse_or_json(raw_text: str) -> str:
    """Parse text from SSE stream or standard JSON response."""
    try:
        data = json.loads(raw_text)
        return str(data["choices"][0]["message"]["content"])
    except (json.JSONDecodeError, KeyError, IndexError, TypeError):
        pass

    chunks: list[str] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            continue
        try:
            d = json.loads(payload)
            content = d["choices"][0].get("delta", {}).get("content", "")
            if content:
                chunks.append(str(content))
        except (json.JSONDecodeError, KeyError, IndexError):
            continue
    return "".join(chunks) if chunks else raw_text


class AISentinel:
    """AI Sentinel orchestrating verification and self-healing across models."""

    def __init__(self, custom_tiers: list[dict[str, Any]] | None = None) -> None:
        self._custom_tiers = custom_tiers

    async def _get_tiers(self) -> list[dict[str, Any]]:
        if self._custom_tiers is not None:
            return self._custom_tiers
        tiers = await get_shared_tier_configs()
        # Ensure default Qwen and AGY entries exist in priority order
        default_tiers = [
            {
                "model": "Qwen2.5-7B-Instruct-Q4_K_M",
                "base_url": "https://llm.maika.sbs/v1",
                "supports_vision": False,
            },
            {
                "model": "AGY",
                "base_url": "http://localhost:20128/v1",
                "supports_vision": True,
            },
            {
                "model": "gemini-3.8-flash",
                "base_url": "http://localhost:8081/v1",
                "supports_vision": True,
            },
        ]
        tier_models = {t.get("model") for t in tiers}
        combined = list(tiers)
        for dt in default_tiers:
            if dt["model"] not in tier_models:
                combined.append(dt)
        return combined

    async def _call_model(
        self,
        prompt: str,
        image_path: Path | str | None = None,
        *,
        force_vision: bool = False,
    ) -> dict[str, Any] | None:
        tiers = await self._get_tiers()
        data_url = _image_data_url(image_path) if image_path else None

        for tier in tiers:
            base_url = str(tier.get("base_url") or tier.get("baseUrl") or "").rstrip("/")
            model = str(tier.get("model") or "")
            if not base_url or not model:
                continue

            api_key = tier.get("api_key") or tier.get("apiKey", "")
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

            # Qwen2.5-7B on llm.maika.sbs is text-only (rejects image_url array)
            is_text_only = "qwen" in model.lower()
            if force_vision and is_text_only:
                continue

            if data_url and not is_text_only:
                messages = [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ]
            else:
                messages = [{"role": "user", "content": prompt}]

            payload = {
                "model": model,
                "messages": messages,
                "temperature": 0.1,
                "max_tokens": 512,
            }

            try:
                timeout = aiohttp.ClientTimeout(total=20)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(f"{base_url}/chat/completions", json=payload, headers=headers) as resp:
                        if resp.status != 200:
                            logger.debug("AI sentinel tier %s returned status %d", model, resp.status)
                            continue
                        text = await resp.text()
                        content = _parse_sse_or_json(text)
                        clean = _clean_json_text(content)
                        parsed = json.loads(clean)
                        if isinstance(parsed, dict):
                            return parsed
            except Exception as exc:
                logger.debug("AI sentinel tier %s request failed: %s", model, exc)
                continue

        return None

    # ── Gate 1: Check Channel / Account Verification ─────────────────────────

    async def verify_channel(
        self,
        expected_channel: str,
        page_text: str = "",
        screenshot_path: Path | str | None = None,
        platform: str = "youtube",
    ) -> dict[str, Any]:
        """Verify whether browser is on the correct channel/page before uploading."""
        if not expected_channel.strip():
            return {"matched": True, "detected_channel": "", "confidence": 1.0, "reason": "No channel filter specified"}

        prompt = f"""You are a strict browser QA inspector.
Platform: {platform}
Expected target channel/page: "{expected_channel}"

Analyze the visible page text and screenshot to determine if the browser is currently logged into or viewing the expected channel:
1. Is the current channel or account name a match to "{expected_channel}"? (Ignore minor punctuation/case/suffix differences).
2. What channel/account name is detected?

Return ONLY a JSON object:
{{
  "matched": true | false,
  "detected_channel": "name found",
  "confidence": 0.0 to 1.0,
  "reason": "short explanation"
}}

Page text excerpt:
{page_text[:1500]}
"""
        res = await self._call_model(prompt, screenshot_path)
        if res and isinstance(res.get("matched"), bool):
            return res

        # Deterministic fallback if AI is unreachable
        norm_exp = expected_channel.lower().strip()
        norm_page = page_text.lower()
        matched = norm_exp in norm_page
        return {
            "matched": matched,
            "detected_channel": expected_channel if matched else "unknown",
            "confidence": 0.85 if matched else 0.5,
            "reason": "Deterministic fallback match" if matched else "Expected channel not found in page text",
        }

    # ── Gate 2: Step Inspector & Self-Healing Sentinel ───────────────────────

    async def inspect_step_or_heal(
        self,
        step_name: str,
        expected_goal: str,
        page_text: str = "",
        screenshot_path: Path | str | None = None,
        platform: str = "youtube",
    ) -> dict[str, Any]:
        """Inspect step progress; if stuck, identify blocking popups and dismissal action."""
        prompt = f"""You are an automated browser healing sentinel inspired by browser-use.
Platform: {platform}
Current step: "{step_name}"
Goal: "{expected_goal}"

Examine the screenshot and page text:
1. Did the goal succeed, or is an obstacle (popup, survey, cookie modal, policy warning, draft dialog) blocking?
2. If blocked, identify the exact action to clear the obstacle:
   - "DISMISS" (click close/got it/skip/tiếp tục/bỏ qua/hủy)
   - "WAIT" (upload or processing bar is still actively moving)
   - "ERROR" (fatal account suspension, copyright block, quota limit)
   - "PROCEED" (screen is clean, proceed with original action)

Return ONLY a JSON object:
{{
  "status": "PASS" | "BLOCKED" | "PROCESSING" | "FATAL",
  "action": "PROCEED" | "DISMISS" | "WAIT" | "ERROR",
  "target_button_text": "text on button to click if BLOCKED, else null",
  "reason": "short explanation"
}}

Page text excerpt:
{page_text[:1500]}
"""
        res = await self._call_model(prompt, screenshot_path, force_vision=bool(screenshot_path))
        if res and "status" in res and "action" in res:
            return res

        # Deterministic fallback
        return {
            "status": "PASS",
            "action": "PROCEED",
            "target_button_text": None,
            "reason": "Deterministic pass-through fallback",
        }

    # ── Gate 3: Final Publish / Schedule Confirmation ────────────────────────

    async def verify_upload_done(
        self,
        platform: str,
        page_text: str = "",
        current_url: str = "",
        screenshot_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Confirm video has truly been published or scheduled before marking job DONE."""
        prompt = f"""You are a video upload verification gatekeeper.
Platform: {platform}
Current URL: {current_url}

Verify from the page text and screenshot whether the video upload has succeeded:
- Status "PUBLISHED" (video is live or link provided)
- Status "SCHEDULED" (video is scheduled for future publish date/time)
- Status "PROCESSING" (still uploading or checking copyright, not done yet)
- Status "FAILED" (error dialog, upload failed, copyright block)

Return ONLY a JSON object:
{{
  "is_done": true | false,
  "status": "PUBLISHED" | "SCHEDULED" | "PROCESSING" | "FAILED",
  "published_url": "video url or link if visible, else null",
  "confidence": 0.0 to 1.0,
  "reason": "short explanation"
}}

Page text excerpt:
{page_text[:1500]}
"""
        res = await self._call_model(prompt, screenshot_path, force_vision=bool(screenshot_path))
        if res and isinstance(res.get("is_done"), bool):
            return res

        # Deterministic regex fallback
        url_match = re.search(r"https?://(?:youtu\.be/|www\.youtube\.com/watch\?v=)[\w-]+", page_text)
        is_done = bool(url_match) or "đã lên lịch" in page_text.lower() or "scheduled" in page_text.lower()
        return {
            "is_done": is_done,
            "status": "SCHEDULED" if "lên lịch" in page_text.lower() else ("PUBLISHED" if is_done else "PROCESSING"),
            "published_url": url_match.group(0) if url_match else None,
            "confidence": 0.85 if is_done else 0.5,
            "reason": "Deterministic regex pattern match" if is_done else "Fallback check found no published URL or scheduled marker",
        }
