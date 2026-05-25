from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
from typing import Any

import aiohttp

from sever.config.dynamic import get_shared_tier_configs
from sever.services.thumbnail_service import TextBox, ThumbnailLayout

logger = logging.getLogger(__name__)

_PROMPT = """
You are designing the replacement title layout for a video thumbnail.
Locate only the text that is already printed in the image. Then suggest how the new Vietnamese title should fit in that same area.
Return only valid JSON in this exact shape: {"x":0,"y":0,"width":0,"height":0,"font_size":64,"lines":["LINE 1","LINE 2"]}.
Rules:
- x, y, width, height must cover the entire old text row/group from the first visible character to the last visible character, plus a small margin. For one horizontal row, do not crop only the left half or the clearest words; include the full row width.
- font_size is the recommended pixel font size for the replacement text inside that box.
- lines is where the replacement Vietnamese title should break lines. Preserve the same row structure as the old visible text: if the old text is one horizontal row, return one line; if it is two rows, return two lines.
- Use smaller font_size when needed to keep a one-row original text area as one replacement line.
- If the bottom/lower-third area has no old letters, do not return the bottom/lower-third area.
- Do not include faces, bodies, scenery, empty background, or the whole banner.
""".strip()


async def detect_thumbnail_text_box(path: str, width: int, height: int) -> dict[str, Any] | None:
    service = ThumbnailVisionService(await get_shared_tier_configs())
    layout = await service.detect_layout(path, width, height)
    if layout is None:
        return None
    result: dict[str, Any] = {"x": layout.box.x, "y": layout.box.y, "width": layout.box.width, "height": layout.box.height}
    if layout.font_size:
        result["font_size"] = layout.font_size
    if layout.lines:
        result["lines"] = list(layout.lines)
    return result


class ThumbnailVisionService:
    def __init__(self, tier_configs: list[dict[str, Any]]) -> None:
        self._tiers = [tier for tier in tier_configs if tier.get("enabled", True)]

    async def detect_text_box(self, path: str, width: int, height: int) -> TextBox | None:
        layout = await self.detect_layout(path, width, height)
        return layout.box if layout else None

    async def detect_layout(self, path: str, width: int, height: int) -> ThumbnailLayout | None:
        for tier in self._tiers:
            layout = await self._request_layout(tier, path)
            if layout and layout.box.valid_for(width, height):
                return layout
        return None

    async def _request_layout(self, tier: dict[str, Any], path: str) -> ThumbnailLayout | None:
        provider = str(tier.get("provider") or "").strip().lower()
        if provider == "ollama":
            return await self._request_ollama(tier, path)
        return await self._request_chat_completions(tier, path)

    async def _request_chat_completions(self, tier: dict[str, Any], path: str) -> ThumbnailLayout | None:
        provider = str(tier.get("provider") or "").strip().lower()
        base_url = tier.get("base_url") or tier.get("baseUrl")
        if provider == "copilot":
            base_url = base_url or "http://localhost:8002/v1"
            model = tier.get("model") or "copilot"
        else:
            model = tier.get("model", "gpt-4o-mini")
        if not base_url:
            return None
        api_key = tier.get("api_key") or tier.get("apiKey", "")
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _PROMPT},
                        {"type": "image_url", "image_url": {"url": self._data_url(path)}},
                    ],
                }
            ],
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(self._chat_completions_url(str(base_url)), json=payload, headers=headers, timeout=60) as response:
                    if response.status != 200:
                        logger.debug("thumbnail vision tier %s failed with status %d", tier.get("provider"), response.status)
                        return None
                    text = await response.text()
        except Exception as exc:
            logger.debug("thumbnail vision request skipped: %s", exc)
            return None
        content = self._chat_content(text)
        return self._parse_layout(content)

    async def _request_ollama(self, tier: dict[str, Any], path: str) -> ThumbnailLayout | None:
        base_url = str(tier.get("base_url") or tier.get("baseUrl") or "http://localhost:11434").rstrip("/")
        payload = {
            "model": tier.get("model", "llava"),
            "prompt": _PROMPT,
            "images": [self._image_base64(path)],
            "stream": False,
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(f"{base_url}/api/generate", json=payload, timeout=60) as response:
                    if response.status != 200:
                        return None
                    data = await response.json()
        except Exception as exc:
            logger.debug("thumbnail ollama vision request skipped: %s", exc)
            return None
        return self._parse_layout(data.get("response"))

    def _chat_content(self, text: str) -> Any:
        try:
            data = json.loads(text)
            return data["choices"][0]["message"]["content"]
        except (json.JSONDecodeError, KeyError, IndexError, TypeError):
            pass

        chunks: list[str] = []
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line.removeprefix("data:").strip()
            if payload == "[DONE]":
                continue
            try:
                data = json.loads(payload)
                chunks.append(str(data["choices"][0].get("delta", {}).get("content", "")))
            except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                continue
        return "".join(chunks) if chunks else text

    def _parse_layout(self, value: Any) -> ThumbnailLayout | None:
        if isinstance(value, str):
            value = value.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                return None
        if not isinstance(value, dict):
            return None
        try:
            box = TextBox(int(value["x"]), int(value["y"]), int(value["width"]), int(value["height"]))
        except (KeyError, TypeError, ValueError):
            return None
        try:
            font_size = int(value["font_size"] if "font_size" in value else value["fontSize"])
        except (KeyError, TypeError, ValueError):
            font_size = None
        raw_lines = value.get("lines")
        lines = tuple(str(line).strip() for line in raw_lines if str(line).strip()) if isinstance(raw_lines, list) else ()
        return ThumbnailLayout(box, font_size, lines)

    def _parse_box(self, value: Any) -> TextBox | None:
        layout = self._parse_layout(value)
        return layout.box if layout else None

    def _data_url(self, path: str) -> str:
        suffix = Path(path).suffix.lower()
        media_type = "image/png" if suffix == ".png" else "image/jpeg"
        return f"data:{media_type};base64,{self._image_base64(path)}"

    def _image_base64(self, path: str) -> str:
        return base64.b64encode(Path(path).read_bytes()).decode("ascii")

    def _chat_completions_url(self, base_url: str) -> str:
        stripped = base_url.rstrip("/")
        if stripped.endswith("/chat/completions"):
            return stripped
        if stripped.endswith("/v1"):
            return f"{stripped}/chat/completions"
        return f"{stripped}/v1/chat/completions"
