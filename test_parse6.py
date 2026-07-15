import json, re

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

print(repr(_extract_json_payload('[{"index": 0, "translated": "xin chào"}, {"index": 1, "translated": "thế giới"}]')))
