import re
with open("sever/services/translation_service.py", "r") as f:
    content = f.read()

def replace_extract(match):
    return """    def _extract_json_payload(self, content: str) -> str:
        clean = content.strip()
        import re
        clean = re.sub(r'^```(?:json)?\\\\s*', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'\\\\s*```$', '', clean)
        
        # Try both { and [ and return whatever parses correctly
        # ProxyAPI returns a string inside a string sometimes (e.g. content: "[{...}]")
        try:
            import json
            decoder = json.JSONDecoder()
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
                        _obj, end = decoder.raw_decode(clean[start:])
                        return clean[start:start+end]
                    except Exception:
                        continue
        except Exception:
            pass
        return clean"""

content = re.sub(r'    def _extract_json_payload\(self, content: str\) -> str:.*?(?=\n\nasync def translate_title)', replace_extract(None), content, flags=re.DOTALL)

with open("sever/services/translation_service.py", "w") as f:
    f.write(content)
