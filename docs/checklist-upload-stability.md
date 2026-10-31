# Checklist ổn định upload — không mất đăng nhập, không kẹt profile

- Ngày lập: 2026-10-30 (cập nhật sau khi có kết quả code + deploy + theo dõi)
- Baseline trước thay đổi: `c3c885d` / `c3c885de898b36dafb1f73306b5230c892caa4a1` (nhánh `master`)
- Phạm vi: code repo local `Autoreup/sever`; không sửa prod, không restart/kill trong lần lập tài liệu này.
- Tài liệu này chỉ ghi checklist và kết quả; **không sửa code**.

## 1. Trạng thái triển khai

**Chưa có commit nào được deploy.**

| Hạng mục | Kết quả thật |
|---|---|
| Commit deploy | Không có. `deploy.ok=false`, `head=""`, lỗi `push thất bại` |
| HEAD local | `c3c885d` (baseline cũ); các thay đổi đang nằm ở working tree, **chưa commit** |
| File code đã sửa | `sever/upload_queue/worker.py`, `sever/upload_queue/base_agent.py`, `sever/api/services/upload_queue.py` |
| File test đã sửa/thêm | Sửa `test_upload_queue_worker.py`, `test_upload_queue_worker_audit.py`; thêm `test_upload_login_expiry_and_profile_busy_backoff.py`, `test_browser_profile_reap_and_start_timeout.py` |
| Prod | Vẫn chạy code cũ. Worker `upload_queue` pid 1057134 và `browser_controller` pid 1057139 có etime 1-07:33:39 → 1-07:42:59 (~31,7 giờ) qua 2 mẫu, tức **không restart** trong cửa sổ theo dõi |

Vì chưa deploy, mọi mục A1–B3 dưới đây là "xong ở local", chưa có hiệu lực trên prod.

## 2. Mục tiêu (đo được)

| # | Mục tiêu | Cách đo | Trạng thái hiện tại |
|---|---|---|---|
| M1 | 7 ngày liên tiếp không phải đăng nhập tay | Log `Login required` + xác nhận operator | **Chưa đo** (chưa deploy; prod còn kênh mất phiên `a24cb036`) |
| M2 | 0 dòng "profile busy" mỗi ngày | Đếm log khớp `[Bb]rowser profile .*busy` theo ngày | **Chưa đo**. Mẫu 10 phút: 69 dòng trong 2000 dòng cuối, nhưng log không tăng trong cửa sổ nên **không có dòng mới** |
| M3 | Orphan sống < 15 phút | `ps -eo pid,lstart,args` lọc Chrome có `--user-data-dir`; so thời điểm start với lúc bị reap | **Chưa đo** (bàn giao không có số orphan) |

## 3. Checklist hành động

Trạng thái: `✅ xong (local)` / `🟡 một phần` / `❌ chưa` / `⛔ huỷ`.

| ID | Việc | Trạng thái | Bằng chứng thật | Người làm |
|---|---|---|---|---|
| A1 | Cờ `login_required` có TTL; hết hạn thì entry failed được thử lại | ✅ xong (local) | `LOGIN_REQUIRED_TTL_SECONDS = 6 * 60 * 60` (`worker.py:66`). Ghi `login_required_at` khi set cờ auth lỗi: `worker.py:813-819`, `worker.py:1505-1511`. `_channel_login_ready` cho qua khi cờ cũ ≥ 6 giờ (`worker.py:865-898`); cờ cũ **không có timestamp** được đóng dấu "bây giờ" và vẫn giữ 6 giờ, không mở khoá hàng loạt (`worker.py:882-890`). Test: `test_upload_login_expiry_and_profile_busy_backoff.py` **17 passed** (các case dòng 51, 65, 79, 99, 114, 127, 143, 178) | Chưa gán |
| A2 | Entry bị "profile busy" có backoff trước khi thử lại | ✅ xong (local) | `_next_attempt_due` + `_mark_profile_busy_backoff` (`worker.py:601-638`): 5 phút × 2^n, trần 60 phút, jitter 0,9–1,1 (`worker.py:69-70`). Áp dụng khi không reserve được profile (`worker.py:1339-1355`) và khi lỗi upload chứa `profile busy` hoặc `did not start on port` (`worker.py:1482-1489`). Phase failed bỏ qua entry chưa tới hạn (`worker.py:409-411`); Phase pending bỏ qua entry chưa tới hạn nhưng **không chặn cả kênh** (`worker.py:464-477`), thứ tự series do `_has_unready_earlier_manifest` giữ (`worker.py:477`, `worker.py:1082`). Xoá `next_attempt_at`/`profile_busy_count` khi reserve được (`worker.py:1358-1359`) và khi operator Retry (`sever/api/services/upload_queue.py`). Test: cùng file **17 passed** (dòng 195, 224, 248, 291, 330, 353, 375, 405, 432) | Chưa gán |
| B1 | Reap owner cũ trước khi mở browser | ✅ xong (local, có giới hạn) | Owner được quyết định bằng `browser_broker.profile_liveness` trên realpath; `--user-data-dir` tương đối giải theo `/proc/<pid>/cwd` của chính tiến trình (`base_agent.py:110-170`). `reap_profile_owner` gọi `browser_broker.stop_process` (`base_agent.py:217-235`); `prepare_browser_profile_dir` reap trước khi xoá `Singleton*` (`base_agent.py:318-334`). Chỉ reap khi: có reservation của mình, browser headless, không có lease còn sống; ngược lại vẫn raise busy. Test: `test_browser_profile_reap_and_start_timeout.py` **10 passed** (dòng 59, 96, 127, 154, 179, 199, 224, 246, 255, 298) | Chưa gán |
| B2 | Mọi kill browser đi qua `browser_broker.stop_process` | 🟡 một phần | Trong `base_agent.py`: không còn `.kill()`/`.terminate()` trực tiếp; test `test_base_agent_has_no_direct_process_kill` (dòng 246) pass. **Nhưng** `sever/browser_controller/worker.py:143` vẫn `process.terminate()` và `:151` vẫn `process.kill()`; `stop_process` chỉ dùng ở `:634`. Phạm vi lần này chỉ dọn `base_agent`, chưa dọn controller | Chưa gán |
| B3 | Timeout mở browser phải raise và dọn dẹp | ✅ xong (local) | Hết 45 s không có port: log error, reap owner, xoá lock, `_close_browser_profile(..., keep_alive=False)`, rồi `raise BrowserStartTimeout` (`worker.py:1921-1950`, class tại `worker.py:82`). Message **cố ý không** chứa `profile busy` (`worker.py:1945-1949`), nhưng A2 vẫn bắt `did not start on port` để backoff (`worker.py:1482`). Test: `test_browser_profile_reap_and_start_timeout.py` dòng 255 (timeout raise + close + đúng 1 lệnh open) và dòng 298 (uploader không chạy, có `next_attempt_at`), **10 passed** | Chưa gán |

### Tiêu chí "xong" đã đạt ở local

- **A1:** cờ quá 6 giờ → cho retry; cờ mới → vẫn chặn; cờ legacy không timestamp → đóng dấu và giữ 6 giờ; không `EXPIRE` cả hash `sv2:profiles:browser:{id}` (hash còn field khác).
- **A2:** backoff 5→60 phút; không tăng `upload_retry_count`; `upload_immediately` bỏ qua backoff; operator Retry xoá backoff; entry cùng series phía sau vẫn bị `_has_unready_earlier_manifest` giữ.
- **B1:** cmdline tương đối + profile tuyệt đối nhận đúng owner; không reap browser headed, browser có lease, hoặc reservation lạ.
- **B2:** chỉ đạt trong `base_agent`; controller còn kill trực tiếp.
- **B3:** timeout → raise, đóng browser, release reservation, entry `failed` + backoff, uploader không chạy.

## 4. Kiểm chứng đã chạy

Chạy từ workspace `C:\Users\MaiThanhChu\Desktop\reup`:

```bash
python -m pytest Autoreup/sever/tests/test_upload_login_expiry_and_profile_busy_backoff.py -q
python -m pytest Autoreup/sever/tests/test_browser_profile_reap_and_start_timeout.py -q
python -m pytest Autoreup/sever/tests/test_upload_queue_worker.py Autoreup/sever/tests/test_upload_queue_worker_audit.py -q
```

Kết quả thật:

- File A1/A2: **17 passed**.
- File B1/B2/B3: **10 passed**.
- Hai file upload queue cũ: **133 passed** (collect-only: 109 + 24).

Gate của workflow báo: `baselineFailures=0`, `afterFailures=0`, `passed=true`, command `python -m pytest Autoreup/sever/tests -q --timeout=300`, nhưng **output không được đính kèm**. Tôi **chưa tự chạy lại toàn bộ suite**; chỉ chạy 3 lệnh trên.

## 5. Theo dõi 10 phút trên prod (30/10)

Chỉ đọc, không sửa, không restart.

| Hạng mục | Kết quả |
|---|---|
| Cửa sổ | 22:29:23 → 22:38:52 giờ prod |
| Worker | `upload_queue` pid 1057134, `browser_controller` pid 1057139; etime 1-07:33:39 → 1-07:42:59 → chạy liên tục, **không restart** |
| Health | `GET localhost:18001/api/v2/health` → `{"status":"ok"}` cả 2 mẫu |
| Busy | 69 dòng trong 2000 dòng cuối; file log `logs/worker_upload_queue_0.log` không tăng (size 479317, 4547 dòng, mtime 20:00:03) → **không phát sinh dòng mới** trong 10 phút |
| Start timeout | 0 dòng `did not start on port` trong 2000 dòng cuối |
| Queue | pending 32 → 32; failed 22 → 22 (0 thay đổi) |
| Upload | **0 upload** trong cửa sổ; dòng cuối 20:00:03. Lần upload thật cuối 18:00:53–18:04:12 dừng ở `open_studio`/`navigate_composer`, không có tiến độ |
| Phiên `a554fc34` (Facebook) | **Còn phiên**: có `c_user` + `xs`, hạn 2027-10-30T14:38:57Z, cookie v10 đọc được; `Cookies` mtime 22:39:29 |
| Phiên `a24cb036` (YouTube) | **Mất phiên**: không có SID/SAPISID/LOGIN_INFO/`__Secure-*PSID`; cookie DB không đổi từ 2026-10-27 21:09:22 → cần đăng nhập tay |
| Orphan | **Chưa đo** (không có số trong bàn giao) |
| Upload thành công trong 6 giờ | **Chưa đo** (cửa sổ chỉ 10 phút, không có upload) |

Ghi chú: 22 manifest pending có `scheduled_time ≥ 2026-10-31T10:00+07` nên chưa đến hạn; 22 entry failed (13 tiktok, 9 youtube) nằm nguyên, không có dòng retry sau 20:00. Lý do worker im lặng 2h40 **chưa xác minh**.

## 6. Việc tiếp theo trong 2 ngày

Mỗi 6 giờ lấy **4 số**:

1. **Số dòng busy** phát sinh trong 6 giờ: `grep -cE '[Bb]rowser profile .*busy'` trên log upload_queue, chỉ đếm dòng mới trong khoảng.
2. **Số orphan**: `ps -eo pid,lstart,args | grep -E 'chrome|chromium' | grep -- '--user-data-dir'`; process còn sống mà không có `reserved_by` và không có `owner_lease` → orphan. Ghi thời điểm start để tính tuổi.
3. **Kênh còn phiên**: kiểm cookie DB từng kênh theo `_is_cookie_db_valid` (`sever/services/browser_profile_sessions.py:27-95`); liệt kê kênh mất SID/`c_user`+`xs`.
4. **Upload thành công trong 6 giờ**: đếm `upload.succeeded` hoặc entry vào `done/` trong khoảng; ghi số job và kênh.

Điều kiện dừng khẩn — rollback ngay:

- Số dòng busy **tăng lại** (>0 ở checkpoint trước đó 0, hoặc tăng 2 checkpoint liên tiếp), **hoặc**
- **0 upload thành công trong 12 giờ** (2 checkpoint liên tiếp).

Rollback: `git reset --hard c3c885d` trong repo code trên prod, rồi restart **2 nhóm worker** `upload_queue` và `browser_controller` qua supervisor hiện hành. Orphan sống > 15 phút là cảnh báo đỏ; nếu lặp lại 2 checkpoint thì rollback dù 2 điều kiện trên chưa chạm.

## 7. Bảng theo dõi 2 ngày (mỗi 6 giờ một dòng)

D0 = ngày deploy. "Số dòng busy" là số dòng mới trong 6 giờ trước checkpoint. "Upload thành công?" ghi số job.

| Thời điểm | Kênh | Phiên còn sống? | Upload thành công? | Số dòng busy | Orphan | Ghi chú |
|---|---|---|---|---|---|---|
| D0 00:00 | | | | | | Chưa deploy; mốc 0 là quan sát 30/10 22:29–22:38: **chưa đo** đủ 6 giờ |
| D0 06:00 | | | | | | |
| D0 12:00 | | | | | | |
| D0 18:00 | | | | | | |
| D1 00:00 | | | | | | |
| D1 06:00 | | | | | | |
| D1 12:00 | | | | | | |
| D1 18:00 | | | | | | |

## 8. Rollback

Điều kiện kích hoạt: busy tăng lại hoặc 0 upload thành công trong 12 giờ (mục 6).

| Bước | Việc cần làm | Xác nhận |
|---|---|---|
| 1 | Trong repo code trên prod: `git reset --hard c3c885d` (commit trước thay đổi, cũng là HEAD local hiện tại) | `git rev-parse --short HEAD` = `c3c885d` |
| 2 | Restart **2 nhóm worker** `upload_queue` và `browser_controller` qua supervisor hiện hành; không restart nhóm khác | pid mới, etime reset, health `{"status":"ok"}` |
| 3 | Kiểm tra 2 vòng quét (20 s): không có Chrome thứ hai trên cùng `--user-data-dir`, không có entry kẹt `uploading` | Log không traceback; queue pending/failed đọc được |
| 4 | Ghi lại thời điểm rollback + lý do vào bảng mục 7 | Checkpoint kế tiếp có ghi chú rollback |

Lưu ý: các thay đổi hiện **chưa commit**, nên rollback local sẽ xoá toàn bộ working tree change. Không có rollback từng phần A1/A2/B1–B3 vì chưa tách commit.

## 9. Sai lệch giữa bản bàn giao và code thật

Các điểm dưới đây lấy từ code hiện tại, không lấy từ tóm tắt bàn giao:

| Điểm | Bản bàn giao nói | Code thật |
|---|---|---|
| A1 cờ legacy | Cờ cũ không timestamp "coi là hết hạn ngay", mỗi kênh thử thêm 1 lần | Code đóng dấu `login_required_at = now` rồi **vẫn giữ 6 giờ** (`worker.py:882-890`); test `...legacy_flag_is_grandfathered_not_unlocked` (`test_upload_login_expiry_and_profile_busy_backoff.py:99`) xác nhận |
| A2 pending | Entry backoff dùng `break`, chặn cả kênh kể cả episode sau | Code dùng `continue` (`worker.py:464-473`); chỉ cùng series bị `_has_unready_earlier_manifest` giữ (`worker.py:477`); test `test_backing_off_entry_does_not_block_later_episode_of_same_channel` (dòng 248) |
| B3 message | Message chứa `profile busy` | Message **cố ý không** chứa (`worker.py:1945-1949`); backoff vẫn chạy nhờ điều kiện `did not start on port` (`worker.py:1482`) |
| B2 phạm vi | Đã bỏ kill trực tiếp | Chỉ `base_agent.py` sạch; `browser_controller/worker.py:143,151` vẫn terminate/kill trực tiếp |
| Số test mới | 11 case A1/A2 + 7 case B1–B3 | Thực tế **17 + 10**; đã chạy pass |

Rủi ro còn lại:

- **A1:** kênh có cờ legacy bị giữ tối đa 6 giờ sau deploy (không phải mở ngay). Nếu ghi `login_required_at` vào Redis thất bại mỗi vòng, kênh vẫn bị chặn vô hạn.
- **A2:** entry đang backoff không chặn entry **khác series** cùng kênh; nếu cần giữ thứ tự tuyệt đối giữa các episode không cùng `series_key`, hành vi này phải siết lại.
- **B1:** chỉ reap owner headless, có reservation của mình, không có lease. Orphan còn lease Redis (controller crash, TTL tới 4 giờ) vẫn bị coi là "busy", nên M3 (<15 phút) **chưa được bảo đảm**.
- **B2:** kill trong `browser_controller` nằm ngoài phạm vi lần này.
- **B3:** timeout giờ là lỗi upload thật (entry failed + backoff) thay vì đi tiếp mơ hồ.
- **Môi trường:** đường đọc `/proc/<pid>/cwd` chỉ có trên Linux; test chạy trên Windows dùng helper được patch. Chưa test trên Linux thật.

## Sửa sau vòng rà soát (2026-10-30, sau khi deploy bị chặn)

Reviewer bác 5 điểm; đã sửa trước khi commit:

1. **Reap owner không còn dựa vào `--headless`.** Uploader chạy headed, nên guard cũ không bao giờ reap đúng con orphan cần dọn. Nay nhận diện bằng chữ ký của chính mình: `--remote-debugging-port=<browser_profile_devtools_port(profile)>` (hoặc `--headless`). Browser của người đang đăng nhập tay không mang cổng đó → không bị kill.
2. **Khôi phục đường quét process.** Nếu `SingletonLock` thiếu/không parse được, quét psutil theo realpath `--user-data-dir`; có browser lạ → raise busy, có browser của uploader → reap qua broker.
3. **`upload_immediately` không còn bypass backoff.** Nó chỉ rút ngắn mức chờ xuống 60 s cố định; bypass mỗi chu kỳ 10 s chính là hot loop mà A2 sinh ra để diệt.
4. **Không còn nhảy cóc tập.** Entry đang backoff khoá cả "series bucket" `(channel, series_key)`; entry khác series trên cùng kênh vẫn chạy.
5. **Envelope backoff** = 60 s × 2ⁿ, trần 15 phút, jitter ±10% (khớp spec trong tài liệu); TTL cờ login đọc từ `SEVER_UPLOAD_LOGIN_TTL_SECONDS` (mặc định 6 h).

Bằng chứng: `python -m pytest Autoreup/sever/tests -q` — 4 lỗi còn lại đều có sẵn từ trước trên `c3c885d` (3 test inpaint cần NVENC/GPU, `test_state_authority_architecture` báo vi phạm ở `browser_broker.py:285`, file không bị đụng trong commit này). Không có lỗi mới.

Lưu ý cho lần sau: workflow trước chạy `pytest ... --timeout=300` trong khi máy không cài `pytest-timeout`, nên bộ test đầy đủ **không hề chạy** và cổng test cho ra "0 lỗi" giả. Luôn kiểm tra dòng summary (`N passed`) chứ không chỉ đếm `N failed`.

## Sửa lỗi Facebook (2026-10-31)

Không phải lỗi đăng nhập. Log cho thấy chuỗi: asset page báo `không khả dụng` → rơi về `business.facebook.com/latest/reels_composer/` → `HARD GUARD PASSED` (đúng page) → upload file → `Facebook upload failed: FileChooser.set_files: Timeout 30000ms exceeded`.

Nguyên nhân: composer reels phát sự kiện `fileChooser` rồi thay node input, nên `FileChooser.set_files` của Playwright chờ hết 30 s trên một node đã bị gỡ.

Sửa trong `sever/upload_queue/facebook_uploader.py::_upload_file`: khi có devtools port, chọn file qua CDP (`DOM.setFileInputFiles`) cho **mọi** kích thước, không chỉ video > 50 MB; nếu không bắt được chooser thì tìm mục menu `Tải lên từ máy tính` và thử CDP lần nữa; chỉ dùng `expect_file_chooser` làm phương án cuối. Test: `test_facebook_upload_file_uses_cdp_chooser_for_small_video_when_input_absent`.
