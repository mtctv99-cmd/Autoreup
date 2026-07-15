import json, re

raw = '{"choices":[{"finish_reason":"stop","index":0,"message":{"content":"[{\\"index\\": 0, \\"translated\\": \\"xin chào\\"}, {\\"index\\": 1, \\"translated\\": \\"thế giới\\"}]","role":"assistant"}}],"created":1783847379,"id":"chatcmpl-1783847379921295249","model":"gemini-3.5-flash","object":"chat.completion","usage":{"completion_tokens":21,"prompt_tokens":1216,"total_tokens":1238}}\ndata: [DONE]\n\n'

def _extract_json_payload(content: str) -> str:
    clean = content.strip()
    clean = re.sub(r'^```(?:json)?\s*', '', clean, flags=re.IGNORECASE)
    clean = re.sub(r'\s*```$', '', clean)
    for start_char in ('{', '['):
        start = clean.find(start_char)
        if start != -1:
            try:
                decoder = json.JSONDecoder()
                _obj, end = decoder.raw_decode(clean[start:])
                return clean[start:start+end]
            except json.JSONDecodeError:
                continue
    return clean

raw_stripped = raw.strip()
extracted = _extract_json_payload(raw_stripped)
if extracted.startswith('[') or extracted.startswith('{'):
    data = json.loads(extracted)
else:
    data = None

print("data at step 1:", type(data))

# Extract choices[0].message.content
if isinstance(data, dict) and "choices" in data:
    choices = data["choices"]
    if choices and isinstance(choices, list):
        msg = choices[0] if isinstance(choices[0], dict) else {}
        msg_content = (msg.get("message") or {}).get("content") if isinstance(msg.get("message"), dict) else msg.get("content") or ""
        print("msg content inside choices:", repr(msg_content))
        if msg_content:
            data = json.loads(_extract_json_payload(msg_content))

print("data at step 2:", data)

items = data if isinstance(data, list) else data.get("segments") or data.get("translations") or data.get("data")
if isinstance(items, dict):
    items = [items]

item_map = {}
for item in items:
    if not isinstance(item, dict) or "index" not in item:
        continue
    translated_text = item.get("translated") or item.get("text") or ""
    print("item", item)
    if not translated_text:
        continue
    item_map[item["index"]] = translated_text

print("item map:", item_map)

