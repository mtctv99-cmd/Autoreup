with open("sever/services/translation_service.py", "r") as f:
    lines = f.readlines()

new_extract = """    def _extract_json_payload(self, content: str) -> str:
        clean = content.strip()
        import re
        clean = re.sub(r'^```(?:json)?\s*', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'\s*```$', '', clean)
        idx_brace = clean.find('{')
        idx_bracket = clean.find('[')
        start_chars = []
        if idx_brace != -1 and idx_bracket != -1:
            start_chars = ['{', '['] if idx_brace < idx_bracket else ['[', '{']
        elif idx_brace != -1:
            start_chars = ['{']
        elif idx_bracket != -1:
            start_chars = ['[']
        for start_char in start_chars:
            start = clean.find(start_char)
            if start != -1:
                try:
                    import json
                    decoder = json.JSONDecoder()
                    _obj, end = decoder.raw_decode(clean[start:])
                    return clean[start:start+end]
                except Exception:
                    continue
        return clean
"""

new_parse = """    def _parse_tier_response(self, raw: str, original: List[TranslationSegment], tier_name: str) -> Optional[List[TranslatedSegment]]:
        \"\"\"Parse OpenAI-compatible response, handling SSE data: lines and [DONE].\"\"\"
        try:
            import json
            raw_stripped = raw.strip()
            extracted = self._extract_json_payload(raw_stripped)
            try:
                if extracted.startswith('[') or extracted.startswith('{'):
                    data = json.loads(extracted)
                else:
                    data = None
            except Exception:
                data = None

            if data is None:
                events = []
                for line in raw.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("data:"):
                        line = line.removeprefix("data:").strip()
                    if line == "[DONE]":
                        continue
                    try:
                        decoder = json.JSONDecoder()
                        obj, _ = decoder.raw_decode(line)
                        events.append(obj)
                    except Exception:
                        continue

                if not events:
                    raise ValueError("no events in response")
                
                if len(events) == 1:
                    data = events[0]
                else:
                    content = "".join(
                        str(choice.get("delta", {}).get("content", ""))
                        for event in events
                        for choice in event.get("choices", [])
                    )
                    data = {"choices": [{"message": {"content": content}}]}

            if isinstance(data, list) and data and isinstance(data[0], dict) and "choices" in data[0]:
                data = data[0]

            if isinstance(data, dict) and "choices" in data:
                choices = data["choices"]
                if choices and isinstance(choices, list):
                    msg = choices[0] if isinstance(choices[0], dict) else {}
                    msg_content = (msg.get("message") or {}).get("content") if isinstance(msg.get("message"), dict) else msg.get("content") or ""
                    if msg_content:
                        data = json.loads(self._extract_json_payload(msg_content))

            items = data if isinstance(data, list) else data.get("segments") or data.get("translations") or data.get("data")
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                return None

            item_map = {}
            for item in items:
                if not isinstance(item, dict) or "index" not in item:
                    continue
                translated_text = item.get("translated") or item.get("text") or ""
                if not translated_text:
                    continue
                item_map[item["index"]] = translated_text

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
"""

out = []
in_extract = False
in_parse = False

for line in lines:
    if line.startswith("    def _extract_json_payload"):
        in_extract = True
        out.append(new_extract)
        continue
    
    if in_extract and line.startswith("async def translate_title"):
        in_extract = False
        
    if line.startswith("    def _parse_tier_response"):
        in_parse = True
        out.append(new_parse)
        continue
        
    if in_parse and line.startswith("    def _extract_json_payload"):
        in_parse = False
        in_extract = True
        out.append(new_extract)
        continue

    if not in_extract and not in_parse:
        out.append(line)

with open("sever/services/translation_service.py", "w") as f:
    f.writelines(out)
