# Xóa phụ đề gốc và logo trong Rust 0.1.43

**Giữ một tác vụ chịu trách nhiệm cho mỗi đoạn [đầu, cuối) và mỗi cấu hình làm sạch.** Kiểm tra từng khung trong các vùng cần xóa. Dùng mốc lời nói (STT) để tìm phụ đề, vẫn tìm chữ khi im lặng và theo dõi logo xuyên suốt. Ưu tiên thử gộp mặt nạ tương thích. Giữ G6 tắt khi vận hành.

## Chọn thời điểm xử lý

Ở bản Python, [WatermarkWorker](../../sever/workers/watermark_worker.py) lưu vùng sau khi tải. [OverlayRenderService](../../sever/services/overlay_render_service.py) mới xử lý khi dựng, có nhánh Telea riêng cho từng vùng. Phát hiện sớm chưa tạo ra video sạch.

Trong [đồ thị Rust](../crates/control_plane/src/store/local_graph.rs) có đầu ra theo kênh, CleanChunk chờ Watermark và Stt của đoạn, có thể chạy song song với dịch. OverlayChunk đọc đoạn sạch. Ngay cả khi chỉ có một ngôn ngữ, nhiều kênh cùng giá trị `remove_sub`, `remove_watermark`, `inpaint_engine` và `inpaint_regions` dùng chung một lượt làm sạch trong cùng công việc. Đổi giọng hoặc zoom vẫn dùng lại đoạn sạch. Khi [cho phép chia sẻ bản dựng](../crates/control_plane/src/store/postgres/graph.rs), còn phải trùng ngôn ngữ, cấu hình kênh, nhánh làm sạch, trạng thái bỏ qua và tách giọng, cùng nhánh TTS nếu lồng tiếng. Mỗi đích vẫn được lưu riêng.

[Bộ xử lý video](../crates/ai_engines_linux/inpaint_lama_bin/src/video.rs) lấy mẫu theo lời thoại để ước lượng dải chữ, vị trí lệch và logo. Khi có điểm mẫu, FFmpeg giải mã qua bộ lọc fps rồi mới chọn khung. Chỉ khung được chọn đi qua ống RGB, nhưng vẫn tốn công giải mã các khung trung gian. Một tiến trình khác giải mã toàn đoạn để tô và chuyển sang bộ mã hóa. Khai báo vùng cố định ngăn tự thay hộp, vẫn có thể phát sinh lượt khảo sát nếu truyền mốc thoại. Các phép đo dưới đây chưa tách riêng chi phí giải mã.

Với hộp cố định độc lập lời thoại, có thể thử quét sớm sau tải và đọc thông số video nếu còn CPU. Chỉ tô sớm khi đã chốt vùng và cách xử lý mốc thoại. Với phương án lai, mở rộng rồi hợp nhất các cửa sổ thời gian giao nhau, giao mỗi khung cho một tác vụ và quét bù khoảng trống. Đây là đề xuất lập lịch. Gộp mặt nạ trong cùng khung là tính năng riêng.

## Số đo CPU trên video tổng hợp

[vision](../experiments/vision/README.md) dùng bộ dò Rust và Python chạy ONNX trên 10 khung 512 × 512 trong bộ nhớ. Mốc STT giả lập khiến cách xử lý theo từng câu lặp khung 2 và bỏ sót chữ ở 4, 5, 6, 8 dù vẫn xóa logo. Số lần gọi lần lượt là 17 khi tô riêng, 14 theo câu, 10 khi gộp ngay sau tải và 10 khi hợp cửa sổ có quét bù. Mọi vùng đều dùng được cùng ảnh ngữ cảnh trong mẫu này.

[segment_runtime](../experiments/segment_runtime/README.md) chạy Rust thật trên 16 khung ở 2 fps với giọng tiếng Anh tổng hợp. faster-whisper base int8 thực sự nhận dạng hai câu trong 2,537 giây, cho khoảng [0, 2.3) và [4, 6.3) giây. Bảng dùng dấu chấm thập phân. MAE là sai số tuyệt đối trung bình RGB trên nét gốc so với nền sạch, thang 0–255, càng thấp càng tốt.

| Lịch chạy | Lần gọi | Tổng giây | Giây suy luận | MAE chữ có thoại | MAE chữ khi im lặng | MAE logo |
|---|---:|---:|---:|---:|---:|---:|
| Hai đoạn 4 giây có khảo sát | 27 | 95.34 | 89.68 | 1.161 | 0.972 | 0.917 |
| Một lượt sau tải | 27 | 97.49 | 94.54 | 1.161 | 0.972 | 0.917 |
| Cửa sổ STT có đệm | 27 | 112.81 | 107.08 | 1.161 | 23.487 | 10.346 |
| Hai đoạn với G6 | 12 | 62.44 | 54.65 | 1.160 | 0.969 | 0.919 |

Làm tròn ra biên khung và đệm mỗi phía một giây tạo hai khoảng 0–3,5 và 3–7,5 giây. Khung 6 bị tô hai lần, khung 15 mất cả lượt xóa logo lẫn 1.074 điểm ảnh chữ cần xử lý. G6 dùng lại 15 vùng trên nền cục bộ tĩnh và giới hạn thời gian hộp chữ nên cũng tắt cơ chế giữ nét mờ. Mọi lượt đều tắt gộp mặt nạ. Lịch điều phối được mô phỏng, thời gian đo nối tiếp gồm khởi động, nạp mô hình và đọc ghi video, chưa tính nhận dạng chung. Chưa đo lợi ích chạy đồng thời trên hàng đợi.

Trong [bốn lượt đo ban đầu](../experiments/segment_runtime/metrics.json), xử lý theo cửa sổ STT có đệm mất 112,81 giây so với 97,49 giây khi quét toàn video sau tải. Cả hai đều gọi LaMa 27 lần. Chỉ xử lý theo lời thoại còn làm tăng sai số ở chữ khi im lặng và logo.

### Đo riêng tác động của việc gộp mặt nạ

[Phép đo ngày 29/12](../experiments/segment_runtime/merge_metrics.json) dùng lại mốc STT trên mẫu 16 khung được tạo lại. Hai lượt dùng cùng video và cấu hình từng đoạn, tắt G6, chỉ đổi `PGRUST_LAMA_MERGE_MASKS`. Thời gian gồm cả khởi động tiến trình giám sát. Dùng mốc 128,72 giây của cặp này để tính mức giảm, tránh so với 95,34 giây ở bảng trên.

| Gộp | Lần gọi | Tổng giây | Giây suy luận | MAE chữ có thoại | MAE chữ khi im lặng | MAE logo | MAE nền |
|---|---:|---:|---:|---:|---:|---:|---:|
| Tắt | 27 | 128.72 | 117.20 | 1.161 | 0.972 | 0.917 | 0.0055 |
| Bật | 16 | 74.58 | 66.86 | 1.167 | 0.988 | 0.916 | 0.0055 |

Gộp giúp giảm 11 lần gọi và 42,1% tổng thời gian. MAE chữ tăng 0,006 khi có thoại và 0,016 khi im lặng. MAE logo giảm 0,001, MAE nền không đổi ở độ chính xác hiển thị. Cả hai lượt đều xử lý mỗi khung đúng một lần. Một cặp đo CPU theo thứ tự cố định trên nền trơn chưa đủ để kết luận về độ ổn định, chất lượng trên video thật hay tốc độ GPU.

## Gộp vùng, chuyển động và chữ mờ

- [Ảnh so sánh hộp gần, xa và chồng lấn](../experiments/lama_runtime/comparison.png) từ [lama_runtime](../experiments/lama_runtime/README.md). Rust chỉ gộp các vùng hoạt động kế tiếp khi hai khung cắt ngữ cảnh và khung cắt của hợp vùng trùng nhau. Ở 1080p, hộp gần hoặc chồng lấn giảm từ 2 lần gọi xuống 1, hộp xa và cặp giữa ảnh vẫn 2. Khung trống vẫn 0. Ở 512 × 512, MAE cặp gần tăng từ 0,769 lên 0,792. Cần kiểm tra viền vì giãn mặt nạ có thể vượt hộp hẹp.
- [Ảnh chuyển động và cắt cảnh](../experiments/lama_motion/comparison.png) từ [lama_motion](../experiments/lama_motion/README.md). Trên 12 khung, tô riêng, G6 và gộp lần lượt gọi 18, 15 và 10 lần, MAE đạt 4,844, 5,066 và 4,643. Khi lia máy, số điểm ảnh đứng yên dù nền đổi là 475, 5.725 và 431 trên 12.492 mẫu. G6 khớp cách tô riêng ngay tại khung cắt 6 nhưng sai số chuyển tiếp vẫn chịu ảnh hưởng từ khung trước.
- [Ảnh khung 9 khi chữ còn 32% độ đục](../experiments/lama_fade/comparison.png) từ [lama_fade](../experiments/lama_fade/README.md). Nền màu xuyên qua chữ làm bộ dò bỏ nét trắng. Rust giữ nét yếu tối đa theo số khung làm tròn lên từ nửa giây cho phụ đề không giới hạn thời gian. Thử nghiệm Python kiểm tra độ khớp nét cũ và tương phản hiện tại, rồi chạy lại CLI ảnh Rust riêng khung 9. Điểm chữ lọt mặt nạ giảm từ 927 xuống 4, MAE trên toàn bộ nét giảm từ 13,207 xuống 4,605 nhưng MAE vành ngoài tăng từ 1,496 lên 2,985. Chưa có cờ bật thuật toán này. Cần thử đổi từng phần dòng chữ, nén, mờ kéo dài và chuyển cảnh cục bộ.

### LaMa và Telea trên cùng mẫu chuyển động 12 khung

Trong [lama_motion](../experiments/lama_motion/README.md), MAE toàn bộ nét của Telea là 6,700 so với 4,643 khi LaMa gộp mặt nạ. Riêng lúc chữ mờ dần, Telea có MAE thấp hơn (8,268 so với 9,409), xóa được nhiều chữ hơn nhưng làm biến dạng cạnh và vân nền. Cả ba chế độ LaMa đều để nguyên 929 điểm ảnh nét trong pha này.

Telea dùng mặt nạ tạo từ nét gốc đã giãn, bán kính tô 3 điểm ảnh. Số đo 0,037 giây chỉ tính xử lý trong bộ nhớ, bỏ qua dò vùng và đọc ghi video. LaMa gộp mất 51,48 giây gồm cả khởi động, nạp mô hình, giải mã, mã hóa và giám sát. Không dùng hai thời gian này để tính tỷ lệ tăng tốc hoặc suy ra tốc độ của quy trình Python cũ.

## Triển khai và kiểm chứng

Theo [hướng dẫn triển khai](../deploy/README.md), bố trí worker nhận `clean_chunk`, FFmpeg và FFprobe trong PATH hoặc đặt `FFMPEG_BIN` và `FFPROBE_BIN`. Nhánh [OCR tìm vùng](../crates/media/src/worker/ai_cli.rs) cần `PGRUST_OCR_BIN`, `PGRUST_OCR_CACHE_DIR` và bộ trọng số theo `PGRUST_OCR_MODEL_SET` (mặc định `ppocrv6-tiny`). Bỏ trường `inpaint_regions` để tìm tự động. Khảo sát theo thoại có thể bỏ qua chữ chỉ hiện lúc im lặng nếu vùng chưa bao phủ chữ đó.

Đặt đường dẫn tuyệt đối trong môi trường worker cho `PGRUST_LAMA_BIN` (inpaint_lama_bin), `PGRUST_LAMA_MODEL` (lama_fp32.onnx) và `ORT_DYLIB_PATH` (bản CPU Linux x86-64 dùng libonnxruntime.so.1.32.0). Đối chiếu [SHA-256](../deploy/lama-cpu.sha256). Đặt `PGRUST_LAMA_GPU=0` cho CPU. [auto](../crates/media/src/watermark.rs) chọn LaMa khi có cấu hình cả chương trình và mô hình, nếu thiếu có thể dùng boxblur. [Cấu hình lama](../deploy/lama-profile.json) yêu cầu đúng bộ máy và báo lỗi khi thiếu phụ thuộc.

[Bộ xử lý Rust](../crates/ai_engines_linux/inpaint_lama_bin/src/video.rs) mặc định tắt cả hai khi không đặt biến môi trường. `PGRUST_LAMA_REUSE=g6` bật dùng lại vùng và vô hiệu hóa gộp. Chỉ thử gộp khi có ít nhất hai vùng, G6 tắt và `PGRUST_LAMA_MERGE_MASKS=1`. Kiểm tra `survey`, `merge_masks`, `inferences`, `reused_regions` và xem từng khung trên video thật trước khi đổi mặc định.

[Kết quả GPU lưu từ 0.1.41](../../review/releases/0.1.41/LAMA_COMPARISON.md) trên RTX 3080, 1.800 khung, ghi nhận 191,46 giây cho fused và 152,28 giây khi thêm G6. Sai lệch cực đại so với ORT 0.1.38 tăng từ 33 lên 104 mức màu. Mẫu này thiếu nền sạch đối chứng và chưa đo gộp ở 0.1.43. [Fused](../crates/ai_engines_linux/inpaint_lama_bin/fused/README.md) cần CUDA, ORT GPU dự phòng, thư mục fused đầy đủ, Python riêng với PyTorch và Triton, `PGRUST_LAMA_GPU=1`, `PGRUST_LAMA_DEVICE=0` cho GPU đầu tiên và hai đường dẫn `PGRUST_LAMA_PYTHON`, `PGRUST_LAMA_FUSED_RUNNER`. Kiểm tra `fused_inferences` và `fused_fallback` để biết bộ máy thực chạy.
