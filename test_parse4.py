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

print("extracted:", repr(_extract_json_payload(raw_stripped)))

