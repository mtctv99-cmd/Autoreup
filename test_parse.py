import asyncio
from sever.services.translation_service import TranslationService, TranslationBatch, TranslationSegment

async def main():
    service = TranslationService([{
        'provider': 'proxyapi', 
        'base_url': 'http://localhost:20128/v1', 
        'api_key': 'sk-d4b7b2f769dd55f8-s5a1gm-0c02c4ff', 
        'model': 'G/gemini-3.5-flash',
        'batch_size': 10
    }])
    
    # We will override _parse_tier_response to print what is actually received
    original_parse = service._parse_tier_response
    def custom_parse(raw, original, tier_name):
        print("RAW RESPONSE:")
        print(repr(raw))
        return original_parse(raw, original, tier_name)
        
    service._parse_tier_response = custom_parse
    
    await service.translate_batch(TranslationBatch([
        TranslationSegment(0, 'hello'),
        TranslationSegment(1, 'world')
    ]))

asyncio.run(main())
