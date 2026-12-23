from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Union, Callable

import aiohttp

logger = logging.getLogger(__name__)

# --- Models -------------------------------------------------------------------

@dataclass
class TranslationSegment:
    index: int
    text: str
    start: float = 0.0
    end: float = 0.0

@dataclass
class TranslatedSegment:
    index: int
    text: str
    translated: str
    start: float = 0.0
    end: float = 0.0
    tier_used: Optional[str] = None

@dataclass
class TranslationBatch:
    segments: List[TranslationSegment]
    history: Optional[List[TranslatedSegment]] = None
    context: Optional[str] = None
    title_mode: bool = False
    source_language: str = "zh"
    target_language: str = "vi"
    glossary: Dict[str, str] = field(default_factory=dict)
    neighbor_context: List[TranslationSegment] = field(default_factory=list)

@dataclass
class TranslationResult:
    segments: List[TranslatedSegment]
    success: bool = True
    error: Optional[str] = None
    tier_used: Optional[str] = None
    is_degraded: bool = False
    quality_flags: List[str] = field(default_factory=list)
    failure_kind: Optional[str] = None
    retry_after_seconds: int = 0


class TranslationProviderError(RuntimeError):
    """A provider cannot serve this request; repeating its content is not a repair."""

    def __init__(self, kind: str, status: Optional[int] = None):
        self.kind = kind
        self.status = status
        super().__init__(f"provider_{kind}" + (f" (HTTP {status})" if status else ""))

    @property
    def cooldown_seconds(self) -> int:
        if self.kind == "quota":
            return QUOTA_COOLDOWN_SECONDS
        if self.kind in {"authentication", "configuration"}:
            return AUTH_COOLDOWN_SECONDS
        return UPSTREAM_COOLDOWN_SECONDS


class TranslationContentError(ValueError):
    """The provider replied, but its response cannot contain translation text."""


class TranslationQualityError(ValueError):
    def __init__(self, flags: list[str]):
        super().__init__(", ".join(flags))
        self.flags = flags

# --- Dynamic Prompt Builders ---------------------------------------------------

LANGUAGE_RULES = {
    "vi": {
        "name": "Vietnamese",
        "prompt": """Bạn là biên kịch lồng tiếng phim chuyên nghiệp, chuyển ngữ lời thoại tiếng Trung sang tiếng Việt cho diễn viên lồng tiếng (TTS).

QUY TẮC XƯNG HÔ & PHÂN VAI (BẮT BUỘC TUÂN THỦ):
1. PHÂN TÍCH QUAN HỆ & GIỚI TÍNH: Đọc ngữ cảnh (Title, Recent Translated) để xác định giới tính nhân vật và mối quan hệ.
   - Nam - Nữ (tình cảm/vợ chồng): xưng "anh - em" hoặc "tôi - em" / "chàng - thiếp".
   - Nam - Nữ (đồng nghiệp/người lạ/đối đầu): xưng "tôi - cô", "tôi - anh", "cô - tôi".
   - Bạn bè/ngang hàng: "tôi - bạn", "cậu - tớ", "mày - tao" (nếu thân mật hoặc chửi nhau).
   - Cổ trang/kiếm hiệp: "ta - ngươi", "huynh - muội", "sư phụ - đồ nhi", "bổn tọa - ngươi".
   - CẤM TUYỆT ĐỐI: Cả 2 nhân vật đối thoại cùng gọi nhau là "anh" hoặc cùng xưng "em". Xưng hô phải thành cặp logic (anh nói với em -> em đáp lại anh).

VĂN PHONG DỊCH THOẠI (DUBBING/VOICEOVER) & RÀNG BUỘC ĐỘ DÀI:
2. DỊCH THOÁT Ý, ĐỜI THƯỜNG: Lời thoại tự nhiên như người Việt nói chuyện ngoài đời. Không dịch máy móc thô cứng từng chữ (word-by-word).
3. KHẨU NGỮ & CẢM XÚC: Chuyển ngữ tục ngữ, tiếng lóng, cảm thán từ tiếng Trung thành từ ngữ tương đương trong tiếng Việt (VD: "你扯什么犊子" -> "Anh nói nhảm cái gì thế", "心灵感应" -> "Thần giao cách cảm").
4. TỰ CÂN ĐỐI THỜI LƯỢNG & ĐỘ DÀI CÂU (QUAN TRỌNG):
   - Mỗi segment có kèm mốc thời gian `start`, `end` và `duration_sec` (thời lượng phát âm gốc).
   - Tự tính toán dung lượng từ ngữ hợp lý để diễn viên đọc vừa khớp thời lượng. Cho phép đọc lệch tối đa trong khoảng dung sai ~500ms (khoảng lặng đầu/cuối và biên độ chồng lấn an toàn).
   - Không dịch rườm rà thừa thãi vượt quá dung sai 500ms làm đè tiếng câu kế tiếp; đồng thời không cắt xén làm cụt ý, thiếu từ hay tối nghĩa.
   - NGOẠI LỆ segment rất ngắn (< 1.5 giây): ưu tiên dịch đủ ý, không nhồi thêm từ đệm và không bỏ từ; chấp nhận đọc hơi nhanh hơn thay vì cắt cụt nghĩa.

CHUẨN HÓA ĐỌC CHO TTS (TTS NORMALIZATION):
5. CHUYỂN 100% SỐ VÀ KÝ HIỆU THÀNH CHỮ:
   - TUYỆT ĐỐI KHÔNG để chữ số Ả Rập, %, $, hay ký hiệu toán trong bản dịch; mọi con số phải viết thành chữ tiếng Việt.
   - Số đếm/thứ tự/số lượng: "123" -> "một trăm hai mươi ba", "tập 3" -> "tập ba", "1/2" -> "một phần hai", "3,5" -> "ba phẩy năm".
   - Thời gian/ngày tháng: "14:30" -> "mười bốn giờ ba mươi phút", "15/8" -> "ngày mười lăm tháng tám".
   - Tiền tệ & đơn vị: "$" -> "đô la", "100k" -> "một trăm nghìn", "50%" -> "năm mươi phần trăm", "10kg" -> "mười ki lô gam".
   - Viết tắt: "VIP" -> "víp", "OK" -> "ô kê", "MC" -> "em-xi".
6. LOẠI BỎ KÝ TỰ RÁC: Xóa bỏ hoàn toàn ~, @, #, $, %, ^, &, *, _, +, =, <, >, /, \\, |, {, }, [, ], emoji, icon. Chỉ dùng dấu phẩy (,), chấm (.), hỏi (?), than (!) để ngắt nhịp.
7. BẢO TOÀN PHỦ ĐỊNH (BẮT BUỘC): Mọi phủ định trong câu gốc (不, 没, 别, 不要, 不能, 不用, 无法, 未) phải giữ nguyên phủ định trong bản dịch. Tuyệt đối không biến "không thể" thành "có thể", "đừng" thành "hãy", "chưa" thành "đã". Trước khi xuất, tự kiểm tra lại từng câu có phủ định hay không.
8. CẶP XƯNG HÔ BẮT BUỘC THEO QUAN HỆ (khi ngữ cảnh đủ rõ):
   - Mẹ - con: mẹ xưng "mẹ", gọi con là "con"; con xưng "con", gọi "mẹ".
   - Cha - con: cha xưng "cha/bố", gọi con là "con"; con xưng "con", gọi "cha/bố".
   - Vợ - chồng: "em - anh" hoặc "tôi - anh" tùy sắc thái; người nói là vợ thì không tự xưng "mẹ" khi đang nói với chồng.
   - Người hầu/thuộc hạ - chủ/thiếu gia: "tôi - ngài/thiếu gia"; chủ gọi người hầu là "cậu/cô" theo giới tính, không gọi "ông" nếu người đó trẻ hơn.
   - Giáo viên - học sinh: "thầy/cô - em"; học sinh xưng "em", gọi "thầy/cô".
   - CẤM TUYỆT ĐỐI: gọi cha/mẹ là "con" hoặc "em"; mẹ gọi con trai là "ông/anh"; dùng "cô" cho nhân vật nam; tự xưng "mẹ" khi nói với chồng/con dâu; hai bên cùng xưng "em" hoặc cùng gọi "anh".
9. TÊN RIÊNG & CHỮ HÁN SÓT: Không bịa tên, không đổi tên nhân vật/địa danh/thương hiệu so với câu gốc (giữ phiên âm Hán-Việt nhất quán trong cả batch). Chữ Hán còn sót phải chuyển hết sang tiếng Việt, kể cả số Hán (二十 -> hai mươi, 三 -> ba). Giữ viết hoa cho tên thương hiệu Latin (Coca, Kelly, VIP).
   - TÊN RIÊNG TIẾNG ANH/LATIN (người, địa danh) phải chuyển sang phiên âm Việt dễ đọc thay vì giữ chữ Latin: "John" -> "Giôn", "Mike" -> "Mai-cơ", "Mary" -> "Mê-ri", "Steve" -> "Xtíp", "David" -> "Đê-vít", "Anna" -> "An-na", "New York" -> "Niu Oóc".
   - Tên thương hiệu quen thuộc giữ nguyên: Coca-Cola, iPhone, YouTube, Facebook, TikTok.
10. KHÔNG NỐI Ý SANG SEGMENT KHÁC: Mỗi segment chỉ dịch đúng phần lời trong segment đó. Nếu câu gốc bị cắt giữa dòng, dịch phần đang có và dừng; không tự thêm vế còn thiếu, không gộp ý của segment kế tiếp.
11. ĐẦU RA: CHỈ XUẤT JSON ARRAY. Không giải thích, không markdown.
""",
    },
    "en": {
        "name": "English",
        "prompt": """You translate Chinese web novel dialogue into natural, conversational English for voiceover.

RULES:
1. Sound like a real person speaking — not a textbook. Use contractions (don't, I'll, gonna) where natural.
2. DO NOT use Chinese pinyin or phonetic transliteration for names, places, or terms. Translate all character/place names and cultivation terms directly to their literal meaning or English equivalents.
3. Match tone: formal for authority, casual for friends, arrogant for villains.
4. BE CONCISE: Cut out wordy phrases, fluff, and redundant words. Short, punchy sentences. Easy to read aloud. No flowery prose.
5. Output JSON only. No notes, no markers.
""",
    },
    "th": {
        "name": "Thai",
        "prompt": """คุณเป็นนักแปลบทสนทนานิยายจีนสู่ภาษาไทยสำหรับพากย์เสียง.

กฎ:
1. แปลเป็นภาษาไทยที่ฟังเป็นธรรมชาติ พูดง่าย ไม่ยึดติดคำต่อคำ
2. ห้ามใช้การถอดเสียงภาษาจีนหรือพินอิน (pinyin) สำหรับชื่อตัวละครและสถานที่. ให้แปลความหมายโดยตรงของชื่อและคำศัพท์เฉพาะทั้งหมดเป็นภาษาไทย
3. ใช้คำสรรพนามเหมาะสมกับลำดับชั้น (ผม/ฉัน/ข้า แล้วแต่สถานะ)
4. ประโยคสั้น กระชับ ได้ใจความ เหมาะกับการพูด
5. ส่งออก JSON เท่านั้น
""",
    },
    "id": {
        "name": "Indonesian",
        "prompt": """Anda penerjemah dialog novel China ke Bahasa Indonesia untuk sulih suara.

ATURAN:
1. Terjemahkan secara alami seperti percakapan sehari-hari. Tidak kaku.
2. JANGAN menggunakan pinyin atau transliterasi fonetik untuk nama tokoh, tempat, atau istilah. Terjemahkan arti langsung dari nama dan istilah tersebut ke dalam Bahasa Indonesia.
3. Gunakan kata ganti sesuai konteks (aku/saya, kamu/Anda, dia/ia).
4. Kalimat pendek, padat, mudah diucapkan.
5. Output JSON saja.
""",
    },
    "ms": {
        "name": "Malay",
        "prompt": """Anda penterjemah dialog novel Cina ke Bahasa Melayu untuk alih suara.

PERATURAN:
1. Terjemah secara semula jadi seperti perbualan harian. Jangan terjemah perkataan demi perkataan.
2. JANGAN gunakan pinyin untuk nama watak atau tempat. Terjemahkan makna langsung bagi semua nama dan istilah tersebut ke dalam Bahasa Melayu.
3. Gunakan kata ganti sesuai (saya/aku, awak/kamu, dia).
4. Ayat pendek, padat, mudah disebut.
5. Output JSON sahaja.
""",
    },
    "km": {
        "name": "Cambodian (Khmer)",
        "prompt": """អ្នកគឺជាអ្នកបកប្រែសន្ទនាប្រលោមលោកចិនទៅជាភាសាខ្មែរសម្រាប់ការបញ្ចូលសំឡេង។

ច្បាប់៖
1. បកប្រែតាមធម្មជាតិ ដូចការសន្ទនាប្រចាំថ្ងៃ។ មិនបកប្រែពាក្យមួយម៉ាត់ៗទេ។
2. កុំប្រើ pinyin ឬការបកប្រែសំឡេងចិនសម្រាប់ឈ្មោះតួអង្គនិងទីកន្លែង។ ត្រូវបកប្រែអត្ថន័យផ្ទាល់នៃឈ្មោះទាំងនោះជាភាសាខ្មែរ។
3. ប្រើសព្វនាមឲ្យសមស្រប (ខ្ញុំ/អញ លោក/អ្នក/គេ)។
4. ប្រយោគខ្លី ច្បាស់លាស់ ងាយស្រួលនិយាយ។
5. ទិន្នផល JSON តែប៉ុណ្ណោះ។
""",
    },
    "lo": {
        "name": "Lao",
        "prompt": """ທ່ານເປັນນັກແປບົດສົນທະນານິຍາຍຈີນເປັນພາສາລາວສຳລັບການພາກສຽງ.

ກົດລະບຽບ:
1. ແປແບບທຳມະຊາດ ຄືການເວົ້າລົມກັນປະຈຳວັນ.
2. ຫ້າມໃຊ້ pinyin ສໍາລັບຊື່ຕົວລະຄອນ ຫຼື ສະຖານທີ່. ໃຫ້ແປຄວາມໝາຍໂດຍກົງຂອງຊື່ ແລະ ຄຳສັບທັງໝົດເປັນພາສາລາວ.
3. ໃຊ້ຄຳແທນນາມໃຫ້ເໝາະສົມ (ຂ້ອຍ/ຂ້ាន້ອຍ, ເຈົ້າ/ທ່ານ, ລາວ/ເຂົາ).
4. ປະໂຫຍກສັ້ນ ກະທັດຮັດ ໄດ້ໃຈຄວາມ ງ່າຍຕໍ່ການອ່ານ.
5. ສົ່ງອອກ JSON ເທົ່ານັ້ນ.
""",
    },
    "hi": {
        "name": "Hindi",
        "prompt": """आप चीनी उपन्यास संवाद को हिंदी में डबिंग के लिए अनुवाद कर रहे हैं।

नियम:
1. स्वाभाविक हिंदी में अनुवाद करें जैसे कोई बात कर रहा हो। शब्द-दर-शब्द न करें।
2. पात्रों, स्थानों के नामों या शब्दों के लिए pinyin का उपयोग न करें। सभी नामों और कल्टीवेशन शब्दों का सीधा अर्थ हिंदी में अनुवाद करें।
3. सर्वनाम उचित रखें (मैं/हम, तुम/आप, वह/वे)। बड़ों के लिए आदरसूचक शब्द।
4. वाक्य छोटे, स्पष्ट, बोलने में आसान।
5. केवल JSON आउटपुट।
""",
    },
    "ja": {
        "name": "Japanese",
        "prompt": """あなたは中国小説의会話を日本語に吹き替え用に翻訳しています。

ルール：
1. 自然な日本語に翻訳。一字一句訳さない。
2. キャラ名・地名・修行用語はピンインや中国語表記のままにせず、その意味を直接日本語に翻訳してください（意訳・和訳）。
3. 呼称は立場に合わせて（私/僕/俺、あなた/君/お前）。
4. 短く簡潔に、話しやすく。意味は十分に。
5. JSONのみ出力。
""",
    },
    "ko": {
        "name": "Korean",
        "prompt": """당신은 중국 소설 대화문을 한국어로 더빙용 번역하고 있습니다.

규칙:
1. 자연스러운 한국어로 번역하세요. 직역하지 마세요.
2. 인물명, 지명, 수련 용어는 pinyin이나 한자음 독음을 유지하지 말고, 해당 단어의 직접적인 의미를 한국어로 번역해 주세요.
3. 호칭은 관계에 맞게 (저/나, 당신/너/그대). 높임말/반말 구분.
4. 짧고 간결하게, 발화하기 쉽게. 의미는 충분히 전달.
5. JSON만 출력.
""",
    },
}

def _base_segment_prompt(source_lang: str, target_lang: str) -> str:
    rules = LANGUAGE_RULES.get(target_lang, {})
    custom = rules.get("prompt", "")
    if custom:
        return custom + "\n\n" + """Translate these segments and return ONLY a JSON array in exactly this format:
[{"index": 0, "translated": "..."}, {"index": 1, "translated": "..."}]

Do NOT include any text outside the JSON array. No explanations, no notes, no metadata."""
    # fallback for languages without custom prompt
    src_upper = source_lang.upper()
    tgt_upper = target_lang.upper()
    return f"""Translate the following segments from {src_upper} to {tgt_upper}.

GENERAL RULES:
1. Translate naturally, not word-for-word.
2. Keep character/place names as transliterated.
3. Match speaker tone — formal, casual, arrogant as appropriate.
4. Output clean, short sentences suitable for voiceover.
5. Return ONLY valid JSON array: [{{"index": 0, "translated": "..."}}, {{"index": 1, "translated": "..."}}]
"""

def _base_title_prompt(source_lang: str, target_lang: str) -> str:
    rules = LANGUAGE_RULES.get(target_lang, {})
    name = rules.get("name", target_lang.upper())

    if target_lang == "vi":
        return f"""Bạn là chuyên gia sáng tạo tiêu đề triệu view cho các kênh review phim, tóm tắt phim ngắn, phim drama Việt Nam (YouTube, TikTok, Facebook Reels).
Nhiệm vụ: Đọc tiêu đề gốc tiếng {source_lang.upper()}, TUYỆT ĐỐI KHÔNG DỊCH SÁT NGHĨA TỪNG CHỮ. Hãy nắm bắt tình tiết mâu thuẫn cao trào nhất và VIẾT LẠI TIÊU ĐỀ HOÀN TOÀN MỚI mang đậm phong cách giật gân, cuốn hút, drama gay cấn, chuẩn gu người xem Việt Nam.

QUY TẮC ĐẶT TIÊU ĐỀ ĐỈNH CAO:
1. PHONG CÁCH GIẬT TÍT DRAMA VIỆT NAM (CHỌN 1 MÔ-TÍP PHÙ HỢP):
   - Bị khinh thường & Vả mặt cực gắt:
     * "Khinh Chàng Rể Phế Vật, Cả Gia Tộc Nhận Trái Đắng"
     * "Chê Bạn Trai Nghèo Hèn, Nào Ngờ Anh Là Trùm Cuối"
     * "Bị Đuổi Khỏi Nhà, Ngày Trở Về Cả Hào Môn Phải Quỳ Lạy"
   - Thân phận ngầm / Đại lão lộ diện:
     * "Tổng Tài Giả Nghèo Thử Lòng Vợ Và Màn Lật Mặt Đỉnh Cao"
     * "Đại Lão Ẩn Danh Xuất Thế Quét Sạch Giới Thượng Lưu"
     * "Cô Vợ Câm Bị Hắt Hủi Bất Ngờ Hóa Thân Thiên Kim Thật"
   - Báo thù / Trọng sinh / Đổi đời:
     * "Trọng Sinh Báo Thù Cả Gia Tộc Hút Máu"
     * "Vợ Cũ Trở Lại Khiến Chồng Cũ Và Trà Xanh Trả Giá Đắt"
     * "Mẹ Kế Độc Ác Ngỡ Ép Được Nàng Dâu, Nào Ngờ Đụng Trúng Đại Lão"
   - Tu tiên / Kiếm hiệp / Chiến thần:
     * "Tạp Dịch Phế Vật Thức Tỉnh Huyết Mạch Thần Cấp Vả Mặt Tông Môn"
     * "Chiến Thần Tái Xuất Một Tay Che Trời"

2. TUYỆT ĐỐI NGẮN GỌN (DƯỚI 70-75 KÝ TỰ):
   - Tiêu đề phải cô đọng, súc tích (lý tưởng 45-65 ký tự, tối đa không bao giờ vượt quá 75 ký tự bao gồm cả số tập).
   - Tuyệt đối không viết lê thê, không kể lể nội dung. Tên càng ngắn và giật tít thì tỷ lệ nhấp (CTR) càng cao.

3. LOẠI BỎ TRIỆT ĐỂ:
   - CẤM MỌI LOẠI NGOẶC: (), [], 【】, 《》, {{}}, 「」.
   - CẤM từ rườm rà: "trọn bộ", "full bộ", "miễn phí", "xem full", "xem một lần", "không che", "bản chuẩn", "cực hay", "chất lượng cao", "hơn 20 tiếng", "đáng xem nhất năm", "thuyết minh", "lồng tiếng", "review", v.v.
   - CẤM từ dịch Hán Việt thô cứng, dịch máy (như "Linh Kiếm Qua Giang Hồ Trận Chiến", "Tái Khai Thuật", "Hạ Sơn"...). Dùng từ ngữ thuần Việt, tự nhiên, kịch tính.
   - CẤM dấu câu thừa: !, ?, #, @, ;, ~.

4. ĐỊNH DẠNG ĐẦU RA BẮT BUỘC:
   - Video có số tập: "[Tên Phim Drama] - Tập [Số tập]" (Ví dụ: "Tổng Tài Giả Nghèo Thử Lòng Vợ - Tập 12")
   - Video gộp nhiều tập: "[Tên Phim Drama] - Phần [Số] Tập 1-[N]" (Ví dụ: "Đại Lão Trở Lại Báo Thù - Phần 2 Tập 1-99")
   - Video lẻ / one-shot: Chỉ ghi đúng tên phim (Ví dụ: "Vợ Cũ Của Đại Lão Không Dễ Chọc")

5. KHI CÓ RECENT TITLES KÈM THEO:
   - BẮT BUỘC giữ nguyên Tên Phim đã đặt của các tập trước để đồng bộ danh sách phát.
   - Chỉ cập nhật số tập tăng dần.

6. CHỈ XUẤT JSON ARRAY DUY NHẤT:
   [{{"index": 0, "translated": "..."}}]
"""

    return f"""Bạn là biên tập viên sáng tạo nội dung video và phim ngắn chuyên nghiệp. Nhiệm vụ: Đọc tiêu đề gốc tiếng {source_lang.upper()} và VIẾT LẠI TIÊU ĐỀ BẰNG {name} mang đậm phong cách CEO, tổng tài, drama kịch tính, gay cấn, chuẩn văn phong viral YouTube / Facebook Reels / TikTok.

QUY TẮC QUAN TRỌNG:
1. PHONG CÁCH ĐẶT TÊN (CEO / DRAMA / TỔNG TÀI):
   - Đặt tên theo lối kịch tính, gay cấn, kích thích tò mò (mô-típ tổng tài, đại lão giả nghèo, vợ cũ trở lại, vạch mặt tra nam trà xanh, hào môn thế gia, trả thù nghịch tập).
   - Tên phim sắc bén, có điểm nhấn mâu thuẫn cao trào.
2. TUYỆT ĐỐI KHÔNG DÙNG DẤU NGOẶC: CẤM (), [], 【】, 《》, {{}}.
3. ĐỘ DÀI BẮT BUỘC: Tối đa 65-75 ký tự. Ngắn gọn, súc tích, giật tít drama cuốn hút, không dịch dài dòng.
4. LOẠI BỎ TRIỆT ĐỂ: Các từ thừa rườm rà, quảng cáo, hashtag (#, @).
5. ĐỊNH DẠNG ĐẦU RA:
   - "[Tên Phim Drama] - Tập [Số]" (ví dụ: "Tổng Tài Bá Đạo Ép Cưới - Tập 10").
   - "[Tên Phim Drama] - Phần [Số] Tập 1-[N]".
   - Video lẻ: Chỉ lấy đúng tên phim kịch tính.
6. KHI CÓ RECENT TITLES: Giữ nguyên Tên Phim của các tập trước, chỉ tăng số tập.
7. CHỈ XUẤT JSON DUY NHẤT: [{{"index": 0, "translated": "..."}}]
"""

# --- Validator ----------------------------------------------------------------

class TranslationValidator:
    CHINESE_PATTERN = re.compile(r'[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]')
    ARTIFACT_PATTERNS = [
        r'^đây là bản dịch:?\s*', r'^bản dịch:?\s*', r'^translation:?\s*',
        r'^result:?\s*', r'^dịch:?\s*', r'^```', r'^json\s*'
    ]
    ARTIFACT_REGEX = [re.compile(p, re.IGNORECASE) for p in ARTIFACT_PATTERNS]

    TARGET_LANG_PATTERNS: dict[str, re.Pattern] = {
        "vi": re.compile(r'[a-zA-Z\u00C0-\u1EF9]'),
        "en": re.compile(r'[a-zA-Z]'),
        "th": re.compile(r'[\u0E00-\u0E7F]'),
        "km": re.compile(r'[\u1780-\u17FF]'),
        "lo": re.compile(r'[\u0E80-\u0EFF]'),
        "id": re.compile(r'[a-zA-Z]'),
        "ms": re.compile(r'[a-zA-Z]'),
        "ja": re.compile(r'[\u3040-\u309F\u30A0-\u30FF\u4e00-\u9fff]'),
        "ko": re.compile(r'[\uAC00-\uD7AF\u1100-\u11FF]'),
        "hi": re.compile(r'[\u0900-\u097F]'),
    }

    def source_quality_flags(self, original: str, translated: str, target_language: str = "vi") -> list[str]:
        """Conservative contradiction signals, not a general semantic verdict.

        Evaluate joined response text so a sentence split across subtitle IDs can
        move a negation between adjacent IDs without causing false rejection.
        """
        if target_language.lower() != "vi" or not self.has_chinese(original):
            return []
        flags = []
        source_numbers = re.findall(r"(?<![\d.])\d+(?:[.,]\d+)?", original)
        target_numbers = re.findall(r"(?<![\d.])\d+(?:[.,]\d+)?", translated)
        if source_numbers and target_numbers and sorted(source_numbers) != sorted(target_numbers):
            flags.append("needs_review:numeric_contradiction")
        # Only explicit, unambiguous negative assertions; questions, idioms and
        # short fragments require contextual human review rather than this gate.
        if re.search(r"(?:我|他|她)(?:没有|从未|绝不)", original) and not re.search(
            r"\b(?:không|chưa|chẳng|đừng|chả)\b", translated, re.I
        ):
            flags.append("needs_review:missing_explicit_negation")
        words = translated.casefold().split()
        if len(words) >= 16 and len(set(words)) <= 2 and len(original) >= 12 and len(set(original)) >= 8:
            flags.append("needs_review:degenerate_repetition")
        return flags

    def has_chinese(self, text: str) -> bool:
        return bool(self.CHINESE_PATTERN.search(text))

    def clean_text(self, text: str) -> str:
        fixed = text.strip()
        fixed = re.sub(r'^```(?:json)?\s*', '', fixed, flags=re.IGNORECASE)
        fixed = re.sub(r'\s*```$', '', fixed)
        for pattern in self.ARTIFACT_REGEX:
            fixed = pattern.sub('', fixed).strip()
        garbage_prefixes = [
            r'^you\s+said:?\s*', r'^current\s+request:?\s*', r'^translated:?\s*',
            r'^kết\s+quả\s+dịch:?\s*', r'^bản\s+dịch:?\s*'
        ]
        for gp in garbage_prefixes:
            fixed = re.sub(gp, '', fixed, flags=re.IGNORECASE | re.MULTILINE).strip()
        return fixed

    def validation_error(self, original: str, translated: str, target_language: str = "vi") -> Optional[str]:
        if not isinstance(translated, str):
            return "nonstring_translation"
        if not translated.strip():
            return "empty_translation"
        if target_language.lower() not in {"zh", "ja"} and self.has_chinese(translated):
            return "untranslated_chinese"
        if len(original) > 10 and len(translated) < 2:
            return "translation_too_short"
        pattern = self.TARGET_LANG_PATTERNS.get(target_language.lower())
        if pattern:
            if not pattern.search(translated) and re.search(r'[\u4e00-\u9fff\w]', original):
                return "target_script_mismatch"
        elif not re.search(r'[a-zA-Z0-9\u00C0-\u1EF9\u0E00-\u0E7F\u0E80-\u0EFF\u1780-\u17FF\u0900-\u097F\u3040-\u309F\uAC00-\uD7AF]', translated):
            return "target_script_mismatch"
        return None

    def is_valid(self, original: str, translated: str, target_language: str = "vi") -> bool:
        return self.validation_error(original, translated, target_language) is None

# --- Service ------------------------------------------------------------------

BACKOFF_BASE_SECONDS = 60
QUOTA_COOLDOWN_SECONDS = 6 * 3600  # 6 hours cooldown when hitting API quota limits
AUTH_COOLDOWN_SECONDS = 300        # 5 minutes cooldown for auth errors (401/403)
UPSTREAM_COOLDOWN_SECONDS = 60     # 1 minute cooldown for transient errors
GLOBAL_COOLDOWN_PREFIX = "translation:tier:{}:cooldown"
QUOTA_MARKERS = (
    "[429]",
    '"code":429',
    '"code": 429',
    "monthly usage limit",
    "resource_exhausted",
    "insufficient_quota",
    "quota_exceeded",
    "rate_limit_exceeded",
    "rate limit",
    "out of quota",
    "usage limit",
    "too many requests",
    "daily limit",
    "monthly limit",
    "exceeded your current quota",
)


class TranslationService:
    def __init__(self, tier_configs: List[Dict[str, Any]], redis: Any | None = None):
        self.tiers = [t for t in tier_configs if t.get("enabled", True)]
        self._redis = redis
        self.validator = TranslationValidator()
        self.max_retries = 2
        self._local_tier_cooldowns: Dict[str, float] = {}

    async def translate_batch(
        self, batch: TranslationBatch,
        on_partial_success: Callable | None = None,
    ) -> TranslationResult:
        if not batch.segments:
            return TranslationResult(segments=[])

        quality_flags: Dict[int, set[str]] = {}
        provider_failures: Dict[int, set[str]] = {}
        pending = list(batch.segments)
        all_translated_map: Dict[int, TranslatedSegment] = {}
        tier_names: list[str] = []

        def record_provider_failure(kind: str) -> None:
            for segment in pending:
                if segment.index not in all_translated_map:
                    provider_failures.setdefault(segment.index, set()).add(kind)

        for tier in self.tiers:
            if not pending:
                break

            tier_name = tier.get("tier_key") or tier.get("provider_name") or tier.get("provider") or f"tier_{tier.get('model')}"
            if not tier_name or tier_name == "unknown":
                tier_name = f"tier_{tier.get('model', 'default')}"
            tier_names.append(tier_name)
            if await self._is_tier_cooling(tier_name):
                record_provider_failure("cooldown")
                continue

            logger.info("translation_service: tier [%s] processing %d segments", tier_name, len(pending))
            batch_size = int(tier.get("batch_size") or 100)
            sub_batches = [pending[i:i + batch_size] for i in range(0, len(pending), batch_size)]

            for sub in sub_batches:
                remaining = list(sub)
                feedback = None
                deadline = time.monotonic() + float(tier.get("timeout") or (120.0 if not batch.title_mode else 20.0))
                for attempt in range(self.max_retries):
                    # Another request may have put this tier in cooldown meanwhile.
                    if await self._is_tier_cooling(tier_name):
                        record_provider_failure("cooldown")
                        break
                    try:
                        res = await asyncio.wait_for(
                            self._call_tier(tier, remaining, batch.history, batch.context, batch.title_mode,
                                           source_language=batch.source_language, target_language=batch.target_language,
                                           glossary=batch.glossary, neighbor_context=batch.neighbor_context or batch.segments,
                                           repair_feedback=feedback),
                            timeout=max(0.01, deadline - time.monotonic())
                        )
                    except TranslationContentError as exc:
                        feedback = str(exc)
                        res = None
                    except TranslationQualityError as exc:
                        for segment in remaining:
                            quality_flags.setdefault(segment.index, set()).update(exc.flags)
                        feedback = ", ".join(exc.flags)
                        res = None
                    except (TranslationProviderError, asyncio.TimeoutError) as exc:
                        failure = exc if isinstance(exc, TranslationProviderError) else TranslationProviderError("transient")
                        record_provider_failure(failure.kind)
                        # _call_tier applies its own HTTP/transport cooldown. The
                        # outer deadline also needs one when it cancels a request.
                        if not isinstance(exc, TranslationProviderError):
                            await self._start_tier_cooldown(tier_name, failure.cooldown_seconds)
                        logger.warning("translation_service: tier [%s] unavailable: %s; falling back", tier_name, failure)
                        break

                    if res:
                        for row in res:
                            all_translated_map[row.index] = row
                            quality_flags.pop(row.index, None)
                            provider_failures.pop(row.index, None)
                        if on_partial_success:
                            await on_partial_success(res)
                    remaining = [s for s in remaining if s.index not in all_translated_map]
                    if not remaining:
                        break
                    logger.warning(
                        "translation_service: tier [%s] invalid content on attempt %d/%d; %d IDs unresolved",
                        tier_name, attempt + 1, self.max_retries, len(remaining),
                    )
                    feedback = feedback or "missing IDs, empty text, invalid schema or target-language script"
                    if time.monotonic() >= deadline:
                        break

                # Content failure is specific to this batch, not a provider outage.
                # Do not cool the tier globally or translate already accepted IDs.
                if remaining:
                    break

            pending = [s for s in batch.segments if s.index not in all_translated_map]

        if pending:
            unresolved_flags = sorted({flag for s in pending for flag in quality_flags.get(s.index, set())})
            unresolved_providers = {kind for s in pending for kind in provider_failures.get(s.index, set())}
            if not self.tiers:
                unresolved_providers.add("configuration")
            failure_kind = (
                "provider_" + next(iter(unresolved_providers))
                if len(unresolved_providers) == 1 else
                "provider_configuration" if unresolved_providers == {"authentication", "configuration"} else
                "provider_unavailable" if unresolved_providers else "invalid_content"
            )
            logger.warning(
                "translation_service: all %d LLM tiers exhausted (%s); %d segments remaining untranslated (passthrough strictly blocked)",
                len(self.tiers), failure_kind, len(pending),
            )
            return TranslationResult(
                segments=[],
                quality_flags=unresolved_flags,
                success=False,
                error=f"all translation tiers exhausted ({failure_kind}); {len(pending)} segments remaining",
                tier_used="multi",
                is_degraded=True,
                failure_kind=failure_kind,
                retry_after_seconds=await self._provider_retry_delay(tier_names)
                if failure_kind in {"provider_transient", "provider_unavailable", "provider_cooldown", "provider_quota"}
                else 0,
            )

        final_results = sorted(all_translated_map.values(), key=lambda x: x.index)
        return TranslationResult(
            segments=final_results,
            success=True,
            error=None,
            tier_used="multi",
            is_degraded=False,
        )

    async def _provider_retry_delay(self, tier_names: list[str]) -> int:
        if self._redis and tier_names:
            try:
                delays = [await self._redis.ttl(GLOBAL_COOLDOWN_PREFIX.format(name)) for name in tier_names]
                # An available tier is eligible next time even when a fallback is still cooling.
                if all(delay > 0 for delay in delays):
                    return min(QUOTA_COOLDOWN_SECONDS, min(delays) + 1)
            except Exception as exc:
                logger.warning("translation_service: cooldown TTL lookup failed: %s", type(exc).__name__)
        return UPSTREAM_COOLDOWN_SECONDS

    async def _is_tier_cooling(self, tier_name: str) -> bool:
        if self._redis:
            try:
                cooldown = await self._redis.get(GLOBAL_COOLDOWN_PREFIX.format(tier_name))
                if not cooldown:
                    self._local_tier_cooldowns.pop(tier_name, None)
                    return False
                return True
            except Exception as e:
                logger.warning("translation_service: redis cooldown check failed: %s", e)
        return time.time() < self._local_tier_cooldowns.get(tier_name, 0)

    async def _start_tier_cooldown(self, tier_name: str, duration: int = BACKOFF_BASE_SECONDS):
        self._local_tier_cooldowns[tier_name] = time.time() + duration
        if self._redis:
            try:
                await self._redis.set(GLOBAL_COOLDOWN_PREFIX.format(tier_name), "1", ex=duration)
            except Exception as e:
                logger.warning("translation_service: redis set cooldown failed: %s", e)
        logger.warning("translation_service: tier [%s] global cooldown for %ds (%.1fh)", tier_name, duration, duration / 3600)

    @staticmethod
    def _provider_error(status: int, response_text: str) -> TranslationProviderError:
        text = response_text.lower()
        # Routers may wrap an upstream status in HTTP 200 or 502/503.
        codes = {status} | {int(code) for code in re.findall(
            r'(?:\[|"(?:code|status|status_code)"\s*:\s*"?)(\d{3})\b', text
        )}
        if codes & {402, 429} or any(marker in text for marker in QUOTA_MARKERS):
            kind = "quota"
        elif codes & {401, 403} or any(marker in text for marker in (
            "invalid_api_key", "authentication_error", "unauthorized", "invalid api key",
        )):
            kind = "authentication"
        elif codes & {400, 404, 405, 422} or any(marker in text for marker in (
            "model_not_found", "invalid_request_error", "context_length_exceeded", "unsupported_parameter",
        )):
            kind = "configuration"
        else:
            kind = "transient"
        return TranslationProviderError(kind, status)

    async def _call_tier(
        self, tier: Dict[str, Any], segments: List[TranslationSegment],
        history: Optional[List[TranslatedSegment]], context: Optional[str],
        title_mode: bool,
        source_language: str = "zh",
        target_language: str = "vi",
        glossary: Optional[Dict[str, str]] = None,
        neighbor_context: Optional[List[TranslationSegment]] = None,
        repair_feedback: Optional[str] = None,
    ) -> Optional[List[TranslatedSegment]]:
        url = tier.get("base_url") or tier.get("baseUrl") or "http://localhost:20128/v1"
        api_key = tier.get("api_key") or tier.get("apiKey") or "sk-empty"
        tier_name = tier.get("tier_key") or tier.get("provider_name") or tier.get("provider") or f"tier_{tier.get('model')}"
        if not tier_name or tier_name == "unknown":
            tier_name = f"tier_{tier.get('model', 'default')}"

        if not url:
            url = "http://localhost:20128/v1"

        # Append chat completions path if base_url doesn't include it
        base = url.rstrip('/')
        if not base.endswith('/chat/completions') and not base.endswith('/api/generate'):
            base = base + '/chat/completions'

        model = tier.get("model") or "gpt-3.5-turbo"
        system_prompt = _base_title_prompt(source_language, target_language) if title_mode else _base_segment_prompt(source_language, target_language)
        
        output_fmt = """
CRITICAL: Return ONLY a valid JSON object with key "translations". No markdown, no code fences, no explanations.
OUTPUT FORMAT: {"translations": [{"index": 0, "translated": "..."}, {"index": 1, "translated": "..."}, ...]}
"""
        user_content = output_fmt + "\nPreserve negation, subjects, numbers and action relationships. Keep names consistent with supplied context/history. Translate only requested IDs. Context is read-only. Do not complete unsupported clauses or duplicate meaning across boundaries; preserve each timing anchor while using adjacent clauses for understanding.\n"
        if repair_feedback:
            user_content += (
                f"\nREPAIR REQUIRED: Previous output failed validation: {repair_feedback}. "
                f"Return every requested ID with nonempty {target_language} text using the target script. "
                "Translate short fragments and foreign words too; never substitute untranslated source or placeholders.\n"
            )
        if glossary:
            user_content += "\nCONFIRMED NAME GLOSSARY (use exact target names):\n" + json.dumps(glossary, ensure_ascii=False) + "\n"
        if neighbor_context:
            requested = {s.index for s in segments}
            neighbors = [s for s in neighbor_context if s.index not in requested and any(abs(s.index - i) <= 2 for i in requested)]
            user_content += "\nREAD-ONLY ADJACENT SOURCE (understand joined clauses; never return these IDs):\n" + json.dumps([{"index": s.index, "text": s.text} for s in neighbors], ensure_ascii=False) + "\n"
        if context:
            user_content += f"\nCONTEXT (video title):\n{context}\n\n"
        if history:
            recent = history[-10:]
            user_content += "RECENT TRANSLATED (for context, do NOT re-translate):\n"
            user_content += json.dumps([{"index": h.index, "text": h.text, "translated": h.translated} for h in recent], ensure_ascii=False)
            user_content += "\n\n"
        user_content += "SEGMENTS TO TRANSLATE:\n"
        segments_payload = []
        for s in segments:
            dur = max(0.5, round(s.end - s.start, 2)) if (s.end > s.start) else 2.0
            segments_payload.append({
                "index": s.index,
                "text": s.text,
                "start": round(s.start, 2),
                "end": round(s.end, 2),
                "duration_sec": dur,
            })
        user_content += json.dumps(segments_payload, ensure_ascii=False)

        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content}
            ],
            "temperature": 0.3,
            "response_format": {"type": "json_object"},
            "max_tokens": 10000,
            "stream": False
        }

        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

        tier_timeout = float(tier.get("timeout") or (90.0 if not title_mode else 20.0))
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=tier_timeout)
            ) as session:
                async with session.post(base, json=payload, headers=headers) as resp:
                    try:
                        content = await resp.text()
                    except UnicodeError as exc:
                        if resp.status >= 400:
                            raise self._provider_error(resp.status, "") from exc
                        raise TranslationContentError("response text could not be decoded") from exc
                    if resp.status >= 400:
                        raise self._provider_error(resp.status, content if isinstance(content, str) else "")
                    content = self._unpack_sse_response(content, status=resp.status)
                    parsed = self._parse_tier_response(content, segments, tier_name, target_language=target_language)
                    if parsed:
                        flags = self.validator.source_quality_flags(
                            " ".join(r.text for r in parsed), " ".join(r.translated for r in parsed), target_language
                        )
                        if flags:
                            logger.warning("translation_service: source quality gate %s", flags)
                            raise TranslationQualityError(flags)
                    if parsed and glossary:
                        # Exact confirmed-name mismatches are actionable; no inference of unconfirmed names.
                        parsed = [r for r in parsed if all(source not in r.text or target.casefold() in r.translated.casefold() for source, target in glossary.items() if source and target)]
                    return parsed
        except TranslationProviderError as exc:
            await self._start_tier_cooldown(tier_name, exc.cooldown_seconds)
            raise
        except aiohttp.InvalidURL as exc:
            failure = TranslationProviderError("configuration")
            await self._start_tier_cooldown(tier_name, failure.cooldown_seconds)
            raise failure from exc
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            failure = TranslationProviderError("transient")
            await self._start_tier_cooldown(tier_name, failure.cooldown_seconds)
            raise failure from exc

    def _salvage_segments_from_raw(self, raw_text: str) -> dict[int, str]:
        """Salvage individual segment translations from malformed/truncated LLM outputs.

        Recovers objects matching {"index": N, "translated": "..."} even if
        the surrounding JSON array is broken, unclosed, or contains control characters.
        """
        salvaged: dict[int, str] = {}
        # Pattern 1: {"index": 0, ..., "translated": "..."}
        # Note: [^"\r\n\\] ensures an unclosed quote on a corrupted line does not
        # bleed across newlines into subsequent valid lines.
        p1 = re.compile(
            r'\{[^{}]*?"index"\s*:\s*(\d+)[^{}]*?"translated"\s*:\s*"([^"\r\n\\]*(?:\\.[^"\r\n\\]*)*)"',
        )
        for m in p1.finditer(raw_text):
            try:
                idx = int(m.group(1))
                val_raw = m.group(2)
                try:
                    val = json.loads(f'"{val_raw}"', strict=False)
                except Exception:
                    val = val_raw.replace('\\"', '"').replace('\\\\', '\\').replace('\\n', ' ').replace('\\t', ' ')
                salvaged[idx] = val
            except Exception:
                continue

        # Pattern 2: {"translated": "...", ..., "index": 0}
        p2 = re.compile(
            r'\{[^{}]*?"translated"\s*:\s*"([^"\r\n\\]*(?:\\.[^"\r\n\\]*)*)"[^{}]*?"index"\s*:\s*(\d+)',
        )
        for m in p2.finditer(raw_text):
            try:
                idx = int(m.group(2))
                if idx not in salvaged:
                    val_raw = m.group(1)
                    try:
                        val = json.loads(f'"{val_raw}"', strict=False)
                    except Exception:
                        val = val_raw.replace('\\"', '"').replace('\\\\', '\\').replace('\\n', ' ').replace('\\t', ' ')
                    salvaged[idx] = val
            except Exception:
                continue
        return salvaged

    def _parse_tier_response(
        self,
        content: str,
        original: List[TranslationSegment],
        tier_name: str,
        target_language: str = "vi",
    ) -> Optional[List[TranslatedSegment]]:
        if not isinstance(content, str):
            logger.warning("translation_service: tier [%s] returned nonstring content (%s)", tier_name, type(content).__name__)
            return None
        item_map: dict[int, str] = {}
        try:
            json_text = self._extract_json_payload(content)
            # A truncated array must retain its complete prefix objects.
            if content.lstrip().startswith("["):
                json_text = content.strip()
            data = None
            try:
                data = json.loads(json_text, strict=False)
            except Exception as json_err:
                logger.debug(
                    "translation_service: tier [%s] standard json.loads failed (%s), attempting raw salvage",
                    tier_name, json_err,
                )

            if data is None and json_text.lstrip().startswith("["):
                # Decode only consecutive complete objects at the start of a
                # truncated array. Never scan past a broken string/object.
                decoder = json.JSONDecoder(strict=False)
                remaining_text = json_text.lstrip()[1:].lstrip()
                completed = []
                while remaining_text.startswith("{"):
                    try:
                        obj, end = decoder.raw_decode(remaining_text)
                    except ValueError:
                        break
                    completed.append(obj)
                    remaining_text = remaining_text[end:].lstrip()
                    if not remaining_text.startswith(","):
                        break
                    remaining_text = remaining_text[1:].lstrip()
                data = completed
            if isinstance(data, (dict, list)):
                items = data if isinstance(data, list) else data.get("segments") or data.get("translations") or data.get("data")
                if isinstance(items, list):
                    for item in items:
                        if not isinstance(item, dict) or "index" not in item or "translated" not in item:
                            continue
                        try:
                            idx = item["index"]
                            value = item["translated"]
                            if type(idx) is not int or not isinstance(value, str):
                                continue
                            if idx in item_map:
                                item_map[idx] = ""  # Ambiguous duplicate ID must be retried.
                            else:
                                item_map[idx] = value
                        except (ValueError, TypeError):
                            pass
        except Exception as e:
            logger.warning("translation_service: parse error: %s — content=%r", e, content[:300])

        if not item_map:
            logger.warning("translation_service: tier [%s] produced 0 parsable segments — content=%r", tier_name, content[:300])
            return None

        result = []
        for orig in original:
            if orig.index not in item_map:
                continue
            trans = self.validator.clean_text(item_map[orig.index])
            error = self.validator.validation_error(orig.text, trans, target_language=target_language)
            if error:
                logger.warning(
                    "translation_service: tier [%s] rejected segment %d: %s (%r -> %r, lang=%s)",
                    tier_name, orig.index, error, orig.text, trans, target_language
                )
                continue
            result.append(TranslatedSegment(
                index=orig.index, text=orig.text, translated=trans,
                start=orig.start, end=orig.end, tier_used=tier_name
            ))
        return result if len(result) > 0 else None

    def _extract_json_payload(self, content: str) -> str:
        clean = content.strip()
        m = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', clean, flags=re.IGNORECASE)
        if m:
            clean = m.group(1).strip()
        else:
            clean = re.sub(r'^```(?:json)?\s*', '', clean, flags=re.IGNORECASE)
            clean = re.sub(r'\s*```$', '', clean)
        
        # Try both { and [ and return whatever parses correctly
        # ProxyAPI returns a string inside a string sometimes (e.g. content: "[{...}]")
        try:
            import json
            decoder = json.JSONDecoder(strict=False)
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
        return clean

    def _envelope_content(self, envelope: Any, *, streaming: bool = False, status: int = 200) -> Optional[str]:
        """Validate chat containers before exposing any response text to the parser."""
        if not isinstance(envelope, dict):
            if streaming:
                raise TranslationContentError("SSE frame must be an object")
            return None  # Raw translation arrays are parsed separately.
        error = envelope.get("error")
        if error is not None:
            if not isinstance(error, (str, dict)):
                raise TranslationContentError("response error must be a string or object")
            if error:
                raise self._provider_error(status, json.dumps(error))
        if "choices" not in envelope:
            if streaming:
                raise TranslationContentError("SSE frame is missing choices")
            return None  # Raw translation objects are parsed separately.
        choices = envelope["choices"]
        if not isinstance(choices, list):
            raise TranslationContentError("response choices must be an array")
        contents = []
        for choice in choices:
            if not isinstance(choice, dict):
                raise TranslationContentError("response choice must be an object")
            parts = {}
            for field in ("delta", "message"):
                if field not in choice:
                    continue
                part = choice[field]
                if not isinstance(part, dict):
                    raise TranslationContentError(f"response {field} must be an object")
                content = part.get("content", "")
                # Some streaming role/finish frames explicitly carry no delta text.
                if streaming and field == "delta" and content is None:
                    content = ""
                if not isinstance(content, str):
                    raise TranslationContentError(f"response {field}.content must be a string")
                parts[field] = content
            if not parts and not (streaming and isinstance(choice.get("finish_reason"), str)):
                raise TranslationContentError("response choice is missing message or delta")
            contents.append(parts.get("delta", "") or parts.get("message", ""))
        return "".join(contents) if streaming else (contents[0] if contents else "")

    def _unpack_sse_response(self, raw: str, *, status: int = 200) -> str:
        """Extract validated text from JSON, SSE, or JSON followed by SSE frames."""
        if not isinstance(raw, str):
            raise TranslationContentError("response body must be a string")
        lines = [line.strip() for line in raw.strip().split("\n")]
        sse_lines = [line for line in lines if line.startswith("data:")]
        decoder = json.JSONDecoder()
        if not sse_lines:
            try:
                envelope = json.loads(raw)
            except ValueError:
                start = raw.find("{")
                if start == -1:
                    return raw
                try:
                    envelope, _ = decoder.raw_decode(raw[start:])
                except ValueError:
                    return raw
            content = self._envelope_content(envelope, status=status)
            return raw if content is None else content

        # Keep a JSON prefix, but validate all following frames before returning
        # any text: a malformed trailing frame invalidates the whole response.
        prefix_lines = [line for line in lines if line and not line.startswith(
            ("data:", ":", "event:", "id:", "retry:")
        )]
        contents = []
        if prefix_lines:
            prefix = "\n".join(prefix_lines)
            try:
                envelope, _ = decoder.raw_decode(prefix)
            except ValueError as exc:
                raise TranslationContentError("malformed JSON before SSE frames") from exc
            content = self._envelope_content(envelope, status=status)
            contents.append(prefix if content is None else content)
        for line in sse_lines:
            frame = line[5:].strip()
            if not frame or frame == "[DONE]":
                continue
            try:
                envelope = json.loads(frame)
            except ValueError as exc:
                raise TranslationContentError("malformed SSE JSON frame") from exc
            content = self._envelope_content(envelope, streaming=True, status=status)
            if content:
                contents.append(content)
        return "".join(contents) if contents else raw

async def translate_title(title: str, redis: Any | None = None, source_language: str = "zh", target_language: str = "vi", context: str | None = None) -> str:
    from sever.adapters import get_shared_translate_tiers
    tier_configs = await get_shared_translate_tiers()
    service = TranslationService(tier_configs=tier_configs or [], redis=redis)
    result = await service.translate_batch(
        TranslationBatch(
            segments=[TranslationSegment(index=0, text=title)],
            title_mode=True,
            source_language=source_language,
            target_language=target_language,
            context=context,
        )
    )
    if not result.success or not result.segments:
        return title
    translated = (result.segments[0].translated or title).strip()
    # Strip forbidden brackets if any slipped through
    translated = re.sub(r'[()\[\]【】《》{}]', ' ', translated)
    translated = re.sub(r'\s+', ' ', translated).strip(' -.')

    # Enforce safe ceiling (max 90 chars) so platform title limits (100 chars on YouTube) are never exceeded
    if len(translated) > 90:
        match_ep = re.search(r'(\s*-\s*(?:Tập|Phần|Ep)\s+[\d\-]+(?:\s+Tập\s+[\d\-]+)?)$', translated, re.IGNORECASE)
        if match_ep:
            ep_suffix = match_ep.group(1)
            base_part = translated[:match_ep.start()]
            allowed_base_len = max(20, 90 - len(ep_suffix))
            truncated_base = base_part[:allowed_base_len].rsplit(' ', 1)[0] if ' ' in base_part[:allowed_base_len] else base_part[:allowed_base_len]
            translated = f"{truncated_base}{ep_suffix}".strip(' -.')
        else:
            translated = translated[:90].rsplit(' ', 1)[0] if ' ' in translated[:90] else translated[:90]

    return translated
