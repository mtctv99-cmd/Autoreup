# TÀI LIỆU KIẾN TRÚC: HỆ THỐNG UPLOAD LÊN LỊCH & AGENT AI GIÁM SÁT TOÀN TRÌNH
*(Hybrid Two-Gate: Deterministic Automation + AI Vision Sentinel)*

---

## I. TỔNG QUAN VÀ MỤC TIÊU

Hệ thống upload video tự động đa nền tảng (**YouTube, Facebook Reels, TikTok**) được thiết kế theo kiến trúc lai (**Hybrid Two-Gate**):
1. **Trục xương sống (Deterministic Core):** Sử dụng Playwright và DrissionPage (CDP) trực tiếp thao tác DOM, nạp file nhị phân qua giao thức nội bộ (không mở OS Dialog), đảm bảo tốc độ và sự chính xác cơ học tuyệt đối.
2. **Mắt thần giám sát (AI Vision Sentinel):** Sử dụng mô hình ngôn ngữ thị giác (**Qwen2.5-7B-Instruct** cho xử lý logic văn bản/DOM kết hợp **AGY / Gemini Vision** cho nhận diện hình ảnh/screenshot) đóng vai trò trọng tài giám sát thụ động và tự chữa lành (self-healing), nâng độ tin cậy toàn trình lên $\ge 98\%$.
3. **Chiến lược đẩy lên mây (Native Cloud Schedule):** Render xong đến đâu đẩy video lên mây hẹn giờ đến đó, giải phóng hoàn toàn dung lượng ổ cứng máy chủ ngay lập tức.

---

## II. 4 CHỐT CHẶN BẢO VỆ CỦA AI AGENT (4 GATES)

```
[Khởi động Browser Profile]
             │
             ▼
[CỔNG 1: AI Channel Identity Gate] ──(Sai kênh)──► DỪNG NGAY / Alert Operator
             │ (Đúng kênh)
             ▼
[CỔNG 2: AI Deduplication Gate] ────(Đã có trên kênh)──► Bóc link, báo DONE, xóa file tạm
             │ (Chưa có)
             ▼
[CỔNG 3: AI Step & Self-Healing] ───(Bị popup che)──► Đọc màn hình ──► Bấm gỡ kẹt ──► Chạy tiếp
             │ (Màn hình sạch)
             ▼
[Nạp lịch Native Platform: Ngày + Giờ]
             │
             ▼
[CỔNG 4: AI Final Confirmation] ───(Chưa lưu / Lỗi)──► GIỮ VIDEO, không xóa, retry
             │ (Thấy thông báo "Đã lên lịch" + Link)
             ▼
    [Chuyển job sang DONE & Xóa video gốc trên Server]
```

### 1. Cổng 1: Quét nhận diện kênh (Channel Identity Gate)
- **Rủi ro:** Trình duyệt lưu nhiều tài khoản hoặc Google/Meta tự động chuyển sang tài khoản cá nhân thay vì Kênh/Fanpage chỉ định.
- **AI xử lý:** 
  - Đọc text và chụp ảnh góc quản lý kênh trên YouTube Studio, Meta Business Suite, TikTok Creator Center.
  - So sánh đối chiếu với `channel_name` / `page_name` trong metadata.
  - Nếu độ khớp `< 85%`: Dừng khẩn cấp, không nạp video, ghi log cảnh báo để tránh đăng nhầm nội dung sang kênh khác.

### 2. Cổng 2: Quét chống trùng lặp (Anti-Duplication & Ghost Upload Gate)
- **Rủi ro:** Một lượt upload trước đó đã thành công nhưng gặp sự cố mạng ở giây cuối khiến worker báo timeout; worker retry đẩy lại cùng một video $\rightarrow$ Kênh bị trùng lặp nội dung, giảm tương tác.
- **AI xử lý:**
  - Trước khi mở hộp thoại tải file, truy cập tab `Danh sách nội dung` (Videos / Content list).
  - Quét danh sách tiêu đề video gần nhất. Nếu tiêu đề đã tồn tại:
    - Bóc tách URL video có sẵn.
    - Đánh dấu trạng thái `already-uploaded` (hoàn tất).
    - Chuyển thư mục sang `done/` và xóa video tạm trên đĩa mà không cần upload lại.

### 3. Cổng 3: Giám sát thao tác & Tự chữa lành (Step Sentinel & Self-Healing)
- **Rủi ro:** Nền tảng hiển thị các cửa sổ bật lên bất ngờ (khảo sát người dùng, thông báo cập nhật điều khoản, cảnh báo bản nháp cũ, pop-up tính năng mới) che khuất nút bấm "Tiếp", "Tải lên" hoặc "Lên lịch" làm treo script.
- **AI xử lý:**
  - Khi code gặp timeout quá 5 giây: Tự động chụp screenshot màn hình hiện tại gửi cho AI Sentinel.
  - AI phân tích giao diện, định vị nút thoát hoặc đóng hộp thoại (ví dụ: *"Tôi đã hiểu"*, *"Bỏ qua"*, *"Đóng"*, icon `X`).
  - Gửi lệnh cho browser click chính xác vào nút giải phóng $\rightarrow$ Màn hình trở lại trạng thái sạch $\rightarrow$ Tự động thử lại bước trước đó mà không làm crash tiến trình.

### 4. Cổng 4: Xác thực DONE trước khi xóa file (Final Confirmation Gate)
- **Rủi ro:** Script bấm nút hoàn tất nhưng web chưa kịp lưu, hoặc video bị chặn do lỗi mã hóa/vi phạm bản quyền nhưng code tưởng đã xong và xóa file gốc trên server.
- **AI xử lý:**
  - Sau khi bấm xác nhận, chụp ảnh và đọc văn bản toàn màn hình.
  - Bắt buộc kiểm tra thấy dấu hiệu thành công rõ ràng:
    - YouTube: Hộp thoại *"Đã lên lịch"* / *"Video đã xuất bản"* kèm link `https://youtu.be/...`.
    - TikTok: Thông báo *"Video của bạn đã được tải lên/lên lịch"*.
    - Facebook: Thông báo hoàn tất trong Reels Composer.
  - Chỉ khi có xác nhận hợp lệ từ AI: Mới chuyển trạng thái Blackboard sang `JobStatus.UPLOADED`, chuyển thư mục sang `done/`, và kích hoạt lệnh xóa video gốc trên máy chủ.

---

## III. CHIẾN LƯỢC LÊN LỊCH TỰ ĐỘNG (SCHEDULING ENGINE)

### 1. Thuật toán phân bổ lịch (`PublishService` & `upload_schedule.py`)
- **Tự tính toán hạn mức ngày (`calculate_daily_quota`):**
  - Tự động đếm số lượng slot giờ cấu hình trong `times` (ví dụ: `["10:00", "18:00"]` = 2 video/ngày).
  - Áp dụng trần bảo vệ chống spam theo từng nền tảng:
    - **TikTok:** Tối đa 5 video/ngày.
    - **YouTube:** Tối đa 10 video/ngày.
    - **Facebook:** Tối đa 10 video/ngày.
- **Lịch theo Series (Phim bộ / Nhiều tập):**
  - Đảm bảo tính tăng dần đơn điệu: Tập $N$ luôn có `scheduled_time` $\ge$ `scheduled_time` của Tập $N-1$.
  - Tập trước chưa hoàn tất trên mây thì tập sau không được phát hành trước.
- **Hạn mức hẹn giờ tối đa của các nền tảng:**
  - **YouTube:** Cho phép hẹn trước tối đa **6 tháng (180 ngày)**.
  - **Facebook:** Cho phép hẹn trước tối đa **75 ngày**.
  - **TikTok:** Giới hạn cứng tối đa **10 ngày**.

### 2. Mô hình Đẩy mây (Native Platform Scheduling)
- Video ngay sau khi hoàn thành render (`final_concat_worker`) sẽ được đưa thẳng vào hàng đợi để upload lên nền tảng ngay lập tức.
- Thay vì chọn `Công khai ngay` (Public), Agent chọn radio `Lên lịch` (Schedule):
  - Nhập ngày đăng: `YYYY-MM-DD`.
  - Chọn khung giờ đăng: `HH:MM`.
- **Lợi ích vận hành:**
  1. Máy chủ không cần lưu trữ video dung lượng lớn hàng tuần/hàng tháng.
  2. Nền tảng có đủ thời gian xử lý độ phân giải cao (HD/4K) và kiểm tra bản quyền trước giờ phát sóng.
  3. Độc lập với hạ tầng: Máy chủ tắt hoặc mất mạng, video vẫn tự động phát đúng giờ.

---

## IV. CẤU TRÚC FILE VÀ MODULE TRONG HỆ THỐNG

| Đường dẫn file | Vai trò trong hệ thống |
| :--- | :--- |
| `sever/upload_queue/ai_sentinel.py` | Module lõi AI Sentinel: Định tuyến Qwen2.5 / AGY / Gemini, cung cấp 3 hàm cổng kiểm định (`verify_channel`, `inspect_step_or_heal`, `verify_upload_done`). |
| `sever/upload_queue/base_agent.py` | Lớp cha `BaseAgentUploader`: Điều phối `execute_step`, chụp ảnh timeline, tích hợp cơ chế tự chữa lành và lưu failure report. |
| `sever/upload_queue/youtube_uploader.py` | Uploader YouTube Studio (DrissionPage): Xử lý upload file, điền metadata, chọn lịch phát hành, tích hợp AI Gates. |
| `sever/upload_queue/youtube_upload_helpers.py` | Mixin phụ trợ: DOM selectors, JS execution, bóc tách text body, click nút popup theo text của AI. |
| `sever/upload_queue/facebook_uploader.py` | Uploader Facebook Reels (Playwright + CDP): Điều khiển Reels Composer, switch Profile/Page, tích hợp AI Gates. |
| `sever/upload_queue/tiktok_uploader.py` | Uploader TikTok Studio (DrissionPage): Upload video, xử lý caption, kiểm tra session, tích hợp AI Gates. |
| `sever/services/upload_schedule.py` | Logic tính slot lịch, múi giờ `Asia/Ho_Chi_Minh`, tính quota ngày tự động `calculate_daily_quota`. |
| `sever/services/publish_service.py` | Service tạo thư mục drop folder (`pending/`) và ghi `manifest.json` sau khi video render xong. |
| `sever/tests/test_ai_upload_sentinel.py` | Bộ test cô lập kiểm chứng toàn bộ các Gate AI và luồng self-healing (không ảnh hưởng dữ liệu thật). |
| `sever/tests/test_upload_schedule_debug.py` | Bộ test cô lập kiểm chứng logic tính lịch, series order và quota ngày. |

---

## V. HƯỚNG DẪN KIỂM THỬ VÀ DEBUG AN TOÀN

Toàn bộ quá trình kiểm thử được thiết kế độc lập, không tác động đến cơ sở dữ liệu thật hay các kênh đang vận hành:

### 1. Chạy bộ kiểm thử tự động (Unit / Integration Tests)
```bash
# Kiểm tra logic tính lịch và quota ngày
pytest sever/tests/test_upload_schedule.py sever/tests/test_upload_schedule_debug.py

# Kiểm tra hoạt động của AI Sentinel & Self-Healing
pytest sever/tests/test_ai_upload_sentinel.py

# Kiểm tra toàn bộ worker upload
pytest sever/tests/test_upload_queue_worker.py -k "test_tiktok_uploader or test_youtube or test_facebook"
```

### 2. Chạy thử nghiệm đơn lẻ thủ công (Manual Test Harness)
Khi cần kiểm tra tương tác thực tế với một profile trình duyệt cụ thể mà không đẩy qua hàng đợi tự động:
```bash
python -m sever.upload_queue.manual_test_uploader \
  --platform youtube \
  --profile data/browser_profiles/<profile_id> \
  --video /path/to/sample_video.mp4 \
  --title "Test AI Sentinel Upload" \
  --privacy unlisted
```
*(Video test nên đặt ở chế độ `unlisted` hoặc `private` để kiểm tra toàn bộ luồng mà không phát tán công khai).*

---

## VI. NÂNG CẤP SENTINEL ĐỘC QUYỀN VỚI TỰ DO TOKEN (UNLIMITED TOKEN ARSENAL)

Nhờ sử dụng mô hình **Qwen2.5-7B-Instruct** tự host trên Google Colab kết hợp model dự phòng (AGY / Gemini Vision), hệ thống gỡ bỏ hoàn toàn rào cản chi phí token và được nâng cấp 5 năng lực phòng thủ cấp cao:

```
                  ┌────────────────────────────────────────┐
                  │ BẢO VỆ TOÀN DIỆN & TỰ CHỮA LÀNH (AI)   │
                  └──────────────────┬─────────────────────┘
                                     │
       ┌─────────────────────────────┼─────────────────────────────┐
       ▼                             ▼                             ▼
[1. FULL DOM CONTEXT]     [2. CỔNG 2.5: CONTENT ID]     [3. HỘP ĐEN SỰ CỐ (BLACKBOX)]
- Nạp 12,000 ký tự DOM    - Quét Checks YouTube/FB      - Tự chụp ảnh lỗi PNG
- Quét sạch mọi popup     - Phân loại Claim vs Strike   - Dump toàn bộ DOM HTML/Text
- Không lo rớt nút bấm    - Hủy an toàn nếu bị cấm      - failure_report.json chi tiết
       │                             │                             │
       └─────────────────────────────┼─────────────────────────────┘
                                     │
                     ┌───────────────┴───────────────┐
                     ▼                               ▼
          [4. DỜI LỊCH THÔNG MINH]        [5. DỰ PHÒNG CHUYỂN MẠCH NÓNG]
          - Nhận diện Quota Exceeded      - Ưu tiên QWEN_COLAB_URL
          - Tự dời sang 10:00 ngày mai    - Colab ngắt tự chuyển Gemini/AGY
          - Không bao giờ fail oan job    - Không gián đoạn tiến trình upload
```

### 1. Mở rộng trần Context DOM (Từ 1,500 lên 12,000 ký tự)
- **Trước:** Cắt ngắn ở 1,500 ký tự khiến AI chỉ đọc được phần đầu trang web, dễ bỏ sót các modal lồng nhau, bảng thông báo lỗi ở chân trang hoặc thẻ chọn lịch phát hành.
- **Sau nâng cấp:** Nạp tối đa **12,000 ký tự** DOM / Accessibility Tree sạch kèm trần sinh **1024 tokens**. Qwen2.5-7B đọc trọn vẹn toàn bộ giao diện phức tạp của YouTube Studio / Meta Creator Studio mà không bị "mù" thông tin.

### 2. Cổng 2.5: Giám sát Bản quyền & Content ID (`diagnose_copyright_or_policy`)
- **Nguy cơ:** Video sau khi tải lên bước vào khâu xử lý "Checks" (Kiểm tra bản quyền tự động). Nếu video dính bản quyền cấm lưu hành mà hệ thống vẫn bấm "Lên lịch", kênh có nguy cơ dính Copyright Strike.
- **Cơ chế phân loại của Sentinel:**
  - `SAFE`: Kiểm tra hoàn tất, 0 vi phạm $\rightarrow$ Tiếp tục lên lịch.
  - `CLAIM_ALLOWED`: Video có xác nhận quyền sở hữu qua Content ID (chia sẻ doanh thu), không ảnh hưởng đến trạng thái kênh $\rightarrow$ Cho phép lên lịch bình thường.
  - `STRIKE_OR_BLOCK`: Video bị chặn trên toàn cầu hoặc phát hiện cảnh báo vi phạm tiêu chuẩn cộng đồng $\rightarrow$ Sentinel kích hoạt lệnh hủy upload khẩn cấp (`ABORT_RETRY`), cảnh báo operator để thay nhạc/chỉnh sửa nội dung mà không gây tổn hại kênh.

### 3. Hộp đen Sự cố (Blackbox Failure Artifacts) — Debug & Retry tức thì
Khi bất kỳ bước upload nào gặp sự cố sau khi đã thử tự chữa lành thất bại, `BaseAgentUploader` tự động đóng gói toàn bộ hiện trường vào thư mục `data/upload_logs/<job_id>/`:
1. **Ảnh chụp hiện trường chính xác:** `step_{step_num}_{step_name}_ERROR.png` lưu lại khung hình ngay lúc xảy ra lỗi.
2. **Bản sao DOM toàn diện:** `dom_dump.txt` chứa toàn bộ văn bản và cấu trúc nút bấm trên màn hình tại thời điểm kẹt.
3. **Báo cáo chẩn đoán cấu trúc:** `failure_report.json` ghi lại:
   - Tên bước bị lỗi (`failed_step`)
   - Mã định danh lỗi (`error_code`, ví dụ: `BUTTON_NOT_CLICKABLE`, `CHANNEL_MISMATCH`, `QUOTA_EXCEEDED`)
   - Chẩn đoán của AI về lý do bị kẹt (`ai_diagnosis`)
   - Hướng dẫn khắc phục gợi ý (`suggested_fix`)
   - Toàn bộ dòng thời gian các bước đã qua (`timeline`)
4. **Cơ chế Retry tức thì:** Dữ liệu video gốc và manifest vẫn được giữ nguyên vẹn 100% trên server (chưa bị xóa). Operator chỉ cần xem ảnh/log và ấn 1 nút **Retry** trên Web UI là worker tự khởi động lại phiên browser mới mà không cần render lại video từ đầu.

### 4. Tự động Dời lịch khi Chạm trần Hạn ngạch (Quota Auto-Rescheduling)
- Khi kênh mới hoặc tài khoản bị giới hạn tải lên (ví dụ: YouTube báo *"Daily upload limit reached"*):
- Thay vì để worker báo lỗi đỏ (`FAILED`) và tốn số lần retry vô ích, Sentinel nhận diện cờ `action: "QUOTA_EXCEEDED"`.
- Hệ thống tự động đẩy lịch hẹn của video này sang khung giờ vàng kế tiếp (ví dụ: `10:00` sáng hôm sau), đưa job về trạng thái chờ hợp lệ.

### 5. Cấu hình Colab linh hoạt (`QWEN_COLAB_URL`) & Chuyển mạch nóng (Hot-Failover)
- Khai báo link Colab trong file `.env`:
  ```bash
  QWEN_COLAB_URL=https://your-ngrok-or-tunnel-url.ngrok-free.app/v1
  QWEN_COLAB_MODEL=Qwen2.5-7B-Instruct
  ```
- Sentinel ưu tiên gọi model Colab số 1. Nếu Colab bị hết hạn phiên hoặc mất kết nối, hệ thống tự động trượt xuống Tier 2 (AGY Vision) và Tier 3 (Gemini 3.8 Flash), đảm bảo tiến trình upload không bao giờ bị đình trệ.

