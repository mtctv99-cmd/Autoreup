import re
with open("sever/services/translation_service.py", "r") as f:
    content = f.read()

def replace_parse(match):
    return """    def _parse_tier_response(self, raw: str, original: List[TranslationSegment], tier_name: str) -> Optional[List[TranslatedSegment]]:
        \"\"\"Parse OpenAI-compatible response, handling SSE data: lines and [DONE].\"\"\"
        try:
            import json
            raw_stripped = raw.strip()
            
            clean_raw = raw_stripped
            if clean_raw.endswith("data: [DONE]"):
                clean_raw = clean_raw[:-len("data: [DONE]")].strip()
                
            try:
                extracted = self._extract_json_payload(clean_raw)
                if extracted.startswith('[') or extracted.startswith('{'):
                    data = json.loads(extracted)
                else:
                    data = None
            except Exception:
                data = None

            if data is None:
                # Normalise SSE lines into JSON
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
                else:
                    # Single event → direct response
                    if len(events) == 1:
                        data = events[0]
                    else:
                        # Multi-event SSE → aggregate delta content
                        content_str = "".join(
                            str(choice.get("delta", {}).get("content", ""))
                            for event in events
                            for choice in event.get("choices", [])
                        )
                        data = {"choices": [{"message": {"content": content_str}}]}

            # Handle proxy 9ru returning wrapper array [{"choices":[...]}]
            if isinstance(data, list) and data and isinstance(data[0], dict) and "choices" in data[0]:
                data = data[0]

            # Extract choices[0].message.content
            if isinstance(data, dict) and "choices" in data:
                choices = data["choices"]
                if choices and isinstance(choices, list):
                    msg = choices[0] if isinstance(choices[0], dict) else {}
                    msg_content = (msg.get("message") or {}).get("content") if isinstance(msg.get("message"), dict) else msg.get("content") or ""
                    if msg_content:
                        try:
                            # It's an escaped JSON string, we just want to extract it
                            extracted_content = self._extract_json_payload(msg_content)
                            if extracted_content:
                                parsed = json.loads(extracted_content)
                                if isinstance(parsed, list):
                                    data = parsed
                                elif isinstance(parsed, dict) and "segments" in parsed:
                                    data = parsed["segments"]
                                elif isinstance(parsed, dict) and "translations" in parsed:
                                    data = parsed["translations"]
                                elif isinstance(parsed, dict) and "data" in parsed:
                                    data = parsed["data"]
                                else:
                                    data = parsed
                        except Exception as e:
                            logger.error("inner parse error: %s", e)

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
            return None"""

content = re.sub(r'    def _parse_tier_response\(self, raw: str, original: List\[TranslationSegment\], tier_name: str\) -> Optional\[List\[TranslatedSegment\]\]:.*?    def _extract_json_payload', replace_parse(None) + '\n\n    def _extract_json_payload', content, flags=re.DOTALL)

with open("sever/services/translation_service.py", "w") as f:
    f.write(content)
