import json, re

raw = '{"choices":[{"finish_reason":"stop","index":0,"message":{"content":"[{\\"index\\": 0, \\"translated\\": \\"xin chào\\"}, {\\"index\\": 1, \\"translated\\": \\"thế giới\\"}]","role":"assistant"}}],"created":1783847704,"id":"chatcmpl-1783847704646489612","model":"gemini-3.5-flash","object":"chat.completion","usage":{"completion_tokens":21,"prompt_tokens":1216,"total_tokens":1238}}\ndata: [DONE]\n\n'

def _extract_json_payload(content: str) -> str:
    clean = content.strip()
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
                decoder = json.JSONDecoder()
                _obj, end = decoder.raw_decode(clean[start:])
                return clean[start:start+end]
            except Exception:
                continue
    return clean

raw_stripped = raw.strip()
extracted = _extract_json_payload(raw_stripped)
try:
    if extracted.startswith('[') or extracted.startswith('{'):
        data = json.loads(extracted)
    else:
        data = None
except Exception as e:
    print("exception", e)
    data = None

print("data:", data)

if data is None:
    print("data is none")

if isinstance(data, list) and data and isinstance(data[0], dict) and "choices" in data[0]:
    data = data[0]

if isinstance(data, dict) and "choices" in data:
    choices = data["choices"]
    if choices and isinstance(choices, list):
        msg = choices[0] if isinstance(choices[0], dict) else {}
        msg_content = (msg.get("message") or {}).get("content") if isinstance(msg.get("message"), dict) else msg.get("content") or ""
        print("msg content:", msg_content)
        if msg_content:
            extracted_msg = _extract_json_payload(msg_content)
            print("extracted msg:", repr(extracted_msg))
            data = json.loads(extracted_msg)

print("final data:", data)
