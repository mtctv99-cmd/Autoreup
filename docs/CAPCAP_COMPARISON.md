# BÁO CÁO ĐỐI SOÁNH KỸ THUẬT: SEVER_V2 VS CAPCAP

Tài liệu so sánh kiến trúc, tính năng, công nghệ, ưu nhược điểm giữa hai hệ thống xử lý video:
1. **sever_v2** (`/media/reup/Data_sv4/SVRV/sever_v2`): Hệ thống server phân tán xử lý pipeline video quy mô lớn theo lô (batch/queue processing).
2. **CapCap** (`/tmp/capcap`): Ứng dụng Desktop UI đa năng chỉnh sửa phụ đề, lồng tiếng, hiệu ứng timeline (Desktop Editor + Remote Engine).

---

## 1. TỔNG QUAN KIẾN TRÚC & MỤC TIÊU HỆ THỐNG

| Tiêu chí | sever_v2 (Server Pipeline) | CapCap (Desktop Application) |
| :--- | :--- | :--- |
| **Mục đích chính** | Tự động hóa hoàn toàn luồng tải, dịch, lồng tiếng, gắn phụ đề và đăng video hàng loạt lên mạng xã hội (Facebook, TikTok, YouTube). | Biên tập video/phụ đề tương tác trực quan cho người dùng cuối (GUI timeline, chỉnh sửa từng câu thoại, áp LUT/Filter, lồng tiếng tùy biến). |
| **Mô hình triển khai** | Hệ thống Micro-workers phân tán, backend FastAPI + Redis Blackboard / Queue, Frontend React 19 SPA. | Desktop App (PySide6 / Qt) độc lập trên máy trạm Windows, có tích hợp Remote HTTP API Server phụ trợ (`remote_api_server.py`). |
| **Cơ chế điều phối** | Event-driven + Task Queue (Redis Stream/Lists) + Supervisor process tự động scale worker theo cấu hình. | UI Event Loop (PySide6 Signal/Slot) + QThread worker pools + Workflow Runtime state machine. |
| **Trạng thái & Phục hồi** | Blackboard lưu toàn bộ state trên Redis (`job:`, `chunk:`, `segment:`), Recovery Worker tự động khôi phục sự cố từ checkpoint. | Lưu file JSON Project State (`projects/{project_id}/project.json`) cục bộ trên ổ đĩa. |
| **Đầu vào / Đầu ra** | Quét tự động từ nguồn (Bilibili/Douyin/URL) -> Đăng tải trực tiếp (Upload queue). | File video mở từ đĩa -> Xuất file MP4 ra thư mục `output/`. |

---

## 2. SO SÁNH CHI TIẾT TỪNG GIAI ĐOẠN PIPELINE (CORE STAGES)

```
+---------------------------------------------------------------------------------------------------+
| sever_v2: job_init -> metadata -> download -> audio_chunk -> stt -> translate -> tts -> overlay -> final_concat -> publish |
| CapCap:   prepare -> transcribe (Audio/OCR) -> translate -> voice/tts -> mix_audio -> export (Timeline & Layers)          |
+---------------------------------------------------------------------------------------------------+
```

### 2.1. Nguồn tải & Nhận diện Video (Downloader & Metadata)
- **sever_v2**:
  - Tích hợp `BBDown` chuyên dụng tải Bilibili tốc độ cao, hỗ trợ parse cookie trực tiếp, tự động ép IPv4 (`DOTNET_SYSTEM_NET_DISABLEIPV6=1`).
  - Crawler metadata lấy context tiêu đề series (lên tới 10 tập gần nhất) truyền cho worker dịch thuật.
  - Hỗ trợ Watcher tự động quét kênh định kỳ theo lịch trình.
- **CapCap**:
  - Không có module watcher hay crawler tải video tự động từ mạng.
  - Người dùng trực tiếp kéo thả/chọn file video cục bộ.
  - `prepare_workflow.py` trích xuất thông tin video (probe, extract audio 16k mono, tách vocal/instrumental bằng UVR-MDX-NET / Demucs).

### 2.2. Nhận dạng Giọng nói & Trích xuất Phụ đề (STT & OCR)
- **sever_v2**:
  - Engine: **FunASR** (`speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch`) kết hợp VAD `speech_fsmn_vad` và Punctuation model `punc_ct-transformer_cn-en`.
  - Tối ưu nhận diện tiếng Trung cực nhanh và chuẩn dấu câu.
  - Xử lý chia chunk audio song song trước khi chạy STT.
- **CapCap**:
  - Đa dạng engine nhận dạng âm thanh:
    - **Faster-Whisper** (CTranslate2, hỗ trợ mô hình từ tiny đến large-v3, turbo, distil-whisper).
    - **SenseVoice** (Sherpa-ONNX - tốc độ siêu nhanh cho tiếng Trung/Đa ngữ).
    - **Silero VAD** qua Sherpa-ONNX.
    - **Speaker Diarization** (Sherpa-ONNX + 3D-Speaker embedding) tự động phân biệt các nhân vật nói khác nhau để gán giọng đọc tương ứng.
  - **Video OCR Subtitle Extraction**:
    - Sử dụng **RapidOCR (PP-OCRv4)** trích xuất phụ đề cứng (hardsub) từ video khi audio gốc bị ồn/nhạc nền át tiếng.
    - Có cơ chế cache `_ReusableDetectorPreProcess` và frame hashing giảm tải GPU/CPU.
    - Cho phép khoanh vùng (bottom/top/custom crop rect).

### 2.3. Dịch thuật (Translation Engine)
- **sever_v2**:
  - Kiến trúc đa tầng (Tier-based): DeepSeek, Gemini, OpenAI, Claude, Deep-Translator (Google).
  - Tối ưu dịch tiểu thuyết Trung Quốc sang tiếng Việt theo ngữ cảnh dài, loại bỏ phiên âm Hán-Việt thô cứng, dịch nghĩa tự nhiên, giữ tính nhất quán tên nhân vật theo series.
  - Batching thông minh kèm retry và fallback tự động.
- **CapCap**:
  - Sử dụng cơ chế Polisher (AI refinement):
    - `GoogleWebTranslatorProvider` (Dịch thô nhanh).
    - `AIPolisherProvider` / `OpenAICompatiblePolisherProvider` / `GeminiPolisher` (Chuốt lại câu văn bằng LLM theo ngữ cảnh SRT có đánh số).
  - Cho phép tùy biến `style_instruction` và tối ưu độ dài câu phù hợp với thời lượng hiển thị phụ đề.

### 2.4. Tổng hợp Giọng nói (Text-to-Speech - TTS)
- **sever_v2**:
  - Hỗ trợ **TikTok TTS Engine** (với cơ chế xoay vòng Session Lease Pool chống rate-limit) và **Remote TTS Engine** (OmniVoice / F5-TTS / CosyVoice qua HTTP API).
  - Scale lên tới 8+ worker TTS đồng thời xử lý song song các chunk phụ đề.
- **CapCap**:
  - Tích hợp **Piper TTS** (Offline local neural TTS chất lượng cao cho Tiếng Việt và Tiếng Anh).
  - Tích hợp **Edge-TTS** (Microsoft Azure voices, miễn phí, đa ngôn ngữ).
  - Tích hợp thư viện chuẩn hóa văn bản `vietnormalizer` giúp đọc số, ngày tháng, từ viết tắt tiếng Việt chính xác.
  - Hỗ trợ gán từng giọng đọc (voice) riêng cho từng Speaker ID nhận diện từ bước Diarization.

### 2.5. Xử lý Video, Hiệu ứng & Render Phụ đề (Video & Audio Processing)
- **sever_v2**:
  - `OverlayRenderService`: Tạo video overlay phụ đề (ASS) + mute âm thanh gốc + đè voice mới theo chunk, sau đó ghép nối bằng `final_concat_worker`.
  - Tối ưu phần cứng GPU NVENC/VAAPI, cấu hình filter tối giản phục vụ tốc độ render hàng loạt.
  - Quản lý watermark bằng thị giác máy tính (`watermark_vision_service.py`).
- **CapCap**:
  - Hệ thống Layer và Timeline mạnh mẽ (`app/layers/`):
    - Hỗ trợ Timeline đa track: Subtitle, Dub Voice, Background Music, Text, Image, Sticker, Blur, Mask, Transform/Keyframe.
    - Bộ lọc màu chuyên nghiệp (`video_filter_chain.py`): Brightness, Contrast, Saturation, Gamma, Hue, Temperature, Highlights, Shadows.
    - Hỗ trợ áp file màu **3D LUT (.cube)** với thanh trượt điều chỉnh cường độ (LUT strength).
    - Hiệu ứng phụ đề nâng cao: Karaoke subtitle (highlight từng từ theo thời gian thực), Typewriter animation, Word timing mapping.
    - Audio Mixer thông minh: Tự động tách nhạc/lời (Vocal separation), Audio Ducking (tự động giảm âm lượng nhạc nền khi có giọng thuyết minh).

### 2.6. Giao diện Người dùng (Frontend / UI)
- **sever_v2**:
  - Web UI hiện đại (React 19 + TypeScript + Vite + Tailwind/Lucide).
  - Tập trung quản lý danh sách Job, Quản lý Worker (bật/tắt/scale), Giám sát tài nguyên hệ thống, Quản lý kênh/profile upload, Lịch trình tải và đăng video.
- **CapCap**:
  - Desktop GUI (PySide6 / Qt6).
  - Tích hợp trình phát video thời gian thực dùng **libmpv** (`mpv_video_view.py`) hỗ trợ GPU hardware decoding.
  - Timeline trực quan cho phép kéo thả, cắt tỉa (split), điều chỉnh độ trễ âm thanh, sửa từng từ phụ đề, nghe thử giọng đọc trực tiếp (Voice Preview).

---

## 3. BẢNG SO SÁNH TỔNG HỢP CÔNG NGHỆ (TECH STACK MATRIX)

| Thành phần | sever_v2 | CapCap |
| :--- | :--- | :--- |
| **Giao diện (UI)** | React 19, Vite, TailwindCSS (Web) | PySide6, Qt6, libmpv (Desktop) |
| **Ngôn ngữ Backend** | Python 3.11+, FastAPI, Pydantic | Python 3.11 (Native app + Embedded HTTP server) |
| **Message Broker / DB** | Redis, SQLite (`sever.db`) | Local JSON Files (`project.json`) |
| **STT Engine** | FunASR Paraformer (PyTorch) | Faster-Whisper (CTranslate2), SenseVoice (Sherpa-ONNX) |
| **OCR Trích Sub** | Chưa có | RapidOCR (PP-OCRv4 + ONNXRuntime-GPU) |
| **VAD / Phân tách thoại** | FunASR FSMN-VAD | Silero VAD, Sherpa-ONNX Diarization (3D-Speaker) |
| **Tách nhạc nền / Lời** | Không tích hợp sẵn | UVR-MDX-NET / Demucs (ONNX) |
| **Dịch thuật** | DeepSeek, OpenAI, Gemini, Claude, Google | Google Translate + LLM Polish (OpenAI/Gemini/Ollama) |
| **TTS Engine** | TikTok TTS (Session Pool), Remote OmniVoice/F5 | Piper TTS (Local ONNX), Edge-TTS, Remote TTS |
| **Chuẩn hóa chữ tiếng Việt** | Regex cơ bản trong worker | `vietnormalizer` chuyên sâu cho TTS |
| **Video Rendering** | FFmpeg (Overlay ASS chunking + Concat) | FFmpeg (Complex Filtergraph: Blur, Mask, 3D LUT, ASS) |
| **Audio Mixing** | FFmpeg amix / apad | Pydub, SciPy, Librosa, FFmpeg (Audio Ducking, Atempo) |
| **Đăng tải tự động** | Playwright (Facebook, TikTok, YouTube) | Không có (Chỉ xuất file MP4) |
| **Khả năng mở rộng** | Rất cao (Scale ngang nhiều worker/container) | Máy đơn lẻ (Single machine desktop app) |

---

## 4. ĐÁNH GIÁ ĐIỂM MẠNH & ĐIỂM YẾU

### 4.1. sever_v2
* **Điểm mạnh**:
  - **Tự động hóa hoàn toàn**: Quy trình khép kín từ lúc video xuất hiện trên Bilibili cho đến khi đăng lên mạng xã hội.
  - **Khả năng chịu lỗi và mở rộng (Resilience & Scalability)**: Xử lý theo cơ chế chunking + blackboard state + recovery worker đảm bảo job không bị mất khi crash giữa chừng.
  - **Dịch thuật chuyên sâu**: Bộ prompt và logic dịch ngữ cảnh dài tiếng Trung -> tiếng Việt cực kỳ tự nhiên cho video truyện/phim ngắn.
  - **Giám sát tập trung**: Web Dashboard trực quan, xem log realtime, metrics, trạng thái từng worker.
* **Điểm yếu**:
  - Không có công cụ chỉnh sửa thủ công trực quan từng câu phụ đề hay timeline trước khi xuất bản.
  - Thiếu tính năng OCR phụ đề khi video không có track âm thanh rõ ràng.
  - Thiếu khả năng tách nhạc nền/lời nói (vocal separation) và audio ducking chuyên sâu.

### 4.2. CapCap
* **Điểm mạnh**:
  - **Trải nghiệm biên tập vượt trội**: Timeline trực quan, tích hợp MPV mượt mà, hỗ trợ chỉnh sửa chi tiết mọi layer (Text, Image, Subtitle, Blur, Mask).
  - **Công nghệ Speech/Audio phong phú**: Hỗ trợ OCR trích xuất sub từ video, SenseVoice siêu nhanh, Speaker Diarization chia giọng tự động, tách vocal UVR.
  - **Local & Offline TTS**: Tích hợp Piper TTS và Edge-TTS chạy trực tiếp không phụ thuộc session mạng xã hội.
  - **Xử lý hình ảnh đẹp**: Hỗ trợ 3D LUT color grading, hiệu ứng Karaoke highlight chữ và Typewriter.
* **Điểm yếu**:
  - Thiết kế cho người dùng đơn lẻ trên máy cá nhân, không thể xử lý tự động hàng trăm video cùng lúc trên server.
  - Không có module auto-crawler (watcher) và auto-uploader.
  - Phụ thuộc nền tảng Windows (do đóng gói PyInstaller và binary `.exe`).

---

## 5. CÁC TÍNH NĂNG VÀ MÃ NGUỒN SEVER_V2 NÊN HỌC HỎI / MƯỢN TỪ CAPCAP

1. **Tích hợp module OCR Subtitle (`app/ocr_processor.py`)**:
   - Thêm `ocr_worker` vào sever_v2 để xử lý các video có nhạc nền quá lớn mà FunASR không bắt được tiếng, hoặc trích xuất phụ đề gốc tiếng Trung trực tiếp từ khung hình video.
2. **Thư viện chuẩn hóa văn bản Tiếng Việt cho TTS (`vietnormalizer`)**:
   - Áp dụng `vietnormalizer` vào `sever/services/tts_service.py` trước khi gửi sang TTS Engine để giọng đọc không bị vấp khi gặp số, ký hiệu toán học hoặc ngày tháng.
3. **Bộ lọc màu 3D LUT và Color Grading (`app/video_filter_chain.py`)**:
   - Mang công thức tính filter và ghép 3D LUT `.cube` vào `overlay_render_service.py` giúp tăng chất lượng hình ảnh video đầu ra và vượt qua kiểm duyệt trùng lặp nội dung (reup protection).
4. **Hiệu ứng Karaoke Subtitle (`app/video_processor.py:_build_karaoke_dialogue_events`)**:
   - Sử dụng thuật toán highlight từ khóa (`new_highlight_selector.py`) hoặc highlight theo nhịp đọc để video Shorts/Reels/TikTok sinh động và giữ chân người xem tốt hơn.
5. **Kỹ thuật Audio Ducking & Vocal Separation (`app/audio_mixer.py` & `app/vocal_processor.py`)**:
   - Tách lời gốc tiếng Trung ra khỏi nhạc nền bằng ONNX MDX-Net, giữ lại nhạc nền nguyên bản và ducking (giảm volume) khi giọng thuyết minh tiếng Việt cất lên.

---

## 6. KẾT LUẬN

- **sever_v2** và **CapCap** bổ trợ hoàn hảo cho nhau về mặt công nghệ: một bên là **Hệ thống Server Công nghiệp hóa (Automated Factory)**, một bên là **Xưởng Thủ công Tinh chỉnh (Artisan Studio)**.
- Việc chắt lọc các thuật toán xử lý video/audio tiên tiến của CapCap (OCR, 3D LUT, Audio Ducking, Karaoke Subtitle, vietnormalizer) đưa vào các worker của sever_v2 sẽ nâng chất lượng video tự động lên ngang tầm biên tập thủ công chuyên nghiệp.
