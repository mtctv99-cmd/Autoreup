import json

raw = '{"choices":[{"finish_reason":"stop","index":0,"message":{"content":"[{\\"index\\": 0, \\"translated\\": \\"Chào\\"}, {\\"index\\": 1, \\"translated\\": \\"Thế giới\\"}]","role":"assistant"}}],"created":1783847329,"id":"chatcmpl-1783847329919871108","model":"gemini-3.5-flash","object":"chat.completion","usage":{"completion_tokens":20,"prompt_tokens":1216,"total_tokens":1237}}\ndata: [DONE]\n\n'

print("Raw:", repr(raw))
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
    except Exception as e:
        print("Error decoding line:", repr(line), e)

print("Events:", events)
data = None
if len(events) == 1:
    data = events[0]

if isinstance(data, dict) and "choices" in data:
    choices = data["choices"]
    if choices and isinstance(choices, list):
        msg = choices[0] if isinstance(choices[0], dict) else {}
        msg_content = (msg.get("message") or {}).get("content") if isinstance(msg.get("message"), dict) else msg.get("content") or ""
        print("msg_content:", repr(msg_content))
        if msg_content:
            data = json.loads(msg_content)

print("final data:", data)
