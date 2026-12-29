# Tách lời để lồng tiếng · 0.1.43, ngày 29/12/2026

**Giữ nguyên cấu hình đang chạy.** Tách lời vẫn là tùy chọn do người dùng bật. Bản phát hành dùng các bộ xử lý hiện có, không kèm trọng số mới từ phòng thử nghiệm. Đã đo 12 phương án trên cùng một câu nói với hai loại nền. Khi lồng tiếng, hãy nghe riêng nền để phát hiện lời gốc còn sót và âm thanh bị mất.

Các con số dưới đây thuộc phép đo SI-SDR ban đầu với giọng David. Bốn ứng viên được thử thêm với giọng Zira ở phần sau.

- **Cần nhanh nhất trên CPU – Spleeter 2stems.** Xử lý 7,8 giây trong 0,455 / 0,348 giây (nhiễu / nhạc). UMX-HQ cũng dưới một giây và dùng ít RAM nhất, nhưng điểm nền chỉ đạt 1,034 / 1,177 dB.
- **Cân bằng tốc độ và độ sạch của nền – SCNet base.** So với Spleeter, điểm nền tăng 2,93 / 2,85 dB, đổi lại thời gian suy luận gấp khoảng 7 / 10 lần. Cả hai vẫn xử lý nhanh hơn thời lượng mẫu. Ưu tiên kiểm tra SCNet trước khi tích hợp vì có xác nhận quyền dùng trọng số từ tác giả.
- **Cân bằng khi có nhạc — Inst HQ 4.** Điểm nền cao hơn SCNet 6,31 dB trên mẫu nhạc, nhưng chỉ hơn 0,80 dB trên mẫu nhiễu. Thời gian suy luận tương ứng gấp 3,34 và 6,19 lần.
- **Ưu tiên chất lượng ngoại tuyến — ViperX ep317.** Đứng đầu cả bốn cột. Trên mẫu nhạc, nền hơn Inst HQ 4 tới 3,89 dB với thời gian gấp 8,57 lần. Chỉ thử trong phạm vi được phép dùng trọng số.

## Nghe so sánh ngoại tuyến

Trong thư mục `listening` của bộ nghe thử, mở `index.html` ngay trên máy. Giữ 11 WAV cùng thư mục. Bản dựng tại máy thử nằm ở `%TEMP%/autoreup-release-0143/listening`. Không cần máy chủ. Có thể mở trực tiếp từng WAV nếu trình duyệt chặn phát tại chỗ.

1. Nghe bản trộn (mix), lời chuẩn (speech) và nhạc chuẩn (music). Chọn một chỗ có lời đè lên nhạc, bật lặp và giữ nguyên âm lượng.
2. Chuyển giữa các bản nền của Spleeter, SCNet, UVR (Inst HQ 4) và RoFormer (ep317). Trình phát giữ vị trí, có thể ngắt một nhịp. So với nhạc chuẩn, còn nghe phụ âm nào, có mất nốt nhạc hay tiếng gõ nào không?
3. Nghe bốn bản lời tương ứng để tìm nhạc bị kéo sang lời. Chỉ có mẫu nhạc trong bộ nghe. [Cách tạo và kiểm tra](../experiments/listening/README.md) mô tả render.py và pack.py. metrics.json lưu SNR, SI-SDR, đỉnh và RMS. SHA256.txt bao phủ 13 tệp. Chưa có kết quả nghe mù.

## Chất lượng từng tín hiệu

SI-SDR tính bằng dB, càng cao càng tốt. Dấu chấm là dấu thập phân. Mỗi cặp cột chấm riêng lời và nền với tín hiệu gốc tương ứng. Không gộp hai loại nền thành một điểm.

| Phương án | Lời khi có nhiễu | Nền nhiễu | Lời khi có nhạc | Nền nhạc |
|---|---:|---:|---:|---:|
| HTDemucs ONNX | 12.283 | 5.326 | 15.697 | 9.2935 |
| MDX Inst HQ 4 | 13.109 | 6.277 | 21.978 | 15.913 |
| MDX Vocal FT (Voc_FT) | 11.014 | 4.334 | 13.025 | 7.103 |
| htdemucs_ft × 4 | 7.420 | -0.396 | 8.455 | 2.128 |
| TIGER-DnR INT8 | 13.597 | 6.906 | 16.211 | 9.879 |
| DBS-TIGER-DnR | 13.814 | 7.138 | 17.441 | 11.143 |
| SCNet base ONNX | 12.373 | 5.473 | 15.794 | 9.608 |
| ViperX BS RoFormer ep317 | 15.501 | 9.002 | 25.866 | 19.803 |
| TIGER-DnR gốc FP32 (chỉ hội thoại) | 13.486 | 6.757 | 16.400 | 10.065 |
| Mel-Band RoFormer ep3005 | 10.621 | 4.067 | 16.131 | 9.977 |
| Open-Unmix UMX-HQ | 8.871 | 1.034 | 8.906 | 1.177 |
| Spleeter 2stems ONNX | 9.909 | 2.541 | 13.416 | 6.761 |
| Giữ bản trộn | 6.130 | -5.911 | 5.923 | -6.423 |
| Trừ kênh giữa | 5.630 | -6.703 | 4.262 | -24.632 |
| Căn trễ rồi trừ | 7.920 | -2.797 | 6.061 | -13.545 |

Hai mẫu stereo 44,1 kHz đều dài 343.980 khung (7,8 giây). Cùng giọng Microsoft David Desktop, kênh phải trễ 5 mẫu và nhân 0,88. Mẫu thứ nhất dùng nhiễu Gaussian lọc với hạt giống 20261228. Mẫu thứ hai thay nhiễu bằng đoạn nhạc Sound riêng tư, chuyển từ 48 kHz, lấy 7,8 giây đầu, đặt RMS nhạc bằng nửa RMS lời và chuẩn hóa đỉnh bản trộn về 0,85. Không có hiệu ứng được gắn nhãn. Không thể suy ra khả năng giữ tiếng động phim, xử lý nhiều người nói hoặc chất lượng cảm nhận từ các số này.

[Hàm score](../experiments/audio/compare.py) nối hai kênh để tính tỷ số năng lượng giữa phần chiếu lên tín hiệu chuẩn và sai số trực giao, không dò trễ hay trừ trung bình. Trừ dòng đối chứng giữ bản trộn cho cả hai đích, **lời trong bảng = bản trộn − nền ước lượng**.

- HTDemucs, FT và SCNet cộng trống, bass và phần còn lại. Với FT, bốn mạng được chọn theo từng nguồn nên tổng có thể lệch bản trộn. Đầu ra vocals trực tiếp đạt **12,546 / 15,136 dB** (nhiễu / nhạc), khác hẳn lời suy ngược. Cần đối chiếu đầu ra chuẩn trước khi kết luận về FT. Với SCNet, nếu lấy bản trộn trừ vocals làm nền, điểm nền đổi thành 5,561 / 8,993 dB.
- Inst HQ 4 dự đoán nền trực tiếp. Spleeter dùng hai mạng để tính tỷ lệ đệm nhạc, giữ pha bản trộn và bỏ dải cao khỏi nền nên dải này đi vào lời. Voc_FT, hai RoFormer chạy PyTorch và UMX-HQ ước lượng giọng rồi lấy phần dư làm nền. UMX chỉ chạy mạng vocals, không lọc Wiener. Voc_FT là MDX, khác bộ bốn mạng Demucs FT.
- TIGER INT8 và DBS cộng nhạc với hiệu ứng. Trên nhiễu, nếu lấy bản trộn trừ hội thoại, điểm nền INT8 đổi từ 6,9057 thành 6,9061 dB. Với DBS hai cách trùng đến bốn số lẻ trên cả hai mẫu. TIGER gốc chỉ chạy nhánh hội thoại số 2, lấy phần dư làm nền. Không có đầu ra nhạc và hiệu ứng riêng trong lần thử này.

Đây là các lần chạy mạng tách âm thực sự. Phép trừ tạo kênh bổ sung nên việc cộng lại khớp bản trộn không chứng minh đã tách sạch. Ba dòng cuối là đối chứng không dùng mạng. Các mạng vocals thường nhắm đến giọng hát, còn DnR phân biệt hội thoại, nhạc và hiệu ứng. Chỉ thử một người đọc tổng hợp, chưa đo giọng hát, tách từng người nói hay giữ tiếng động phim. Phát hiện đoạn có tiếng nói hoặc khử nhiễu cũng không cho biết nhạc bên dưới còn nguyên hay không.

- Căn trễ tìm đúng 5 mẫu nhưng vẫn làm điểm nền nhạc giảm 7,12 dB so với giữ nguyên. Nhạc nằm giữa hai kênh dễ mất, hai kênh giống nhau có thể cho nền im lặng.

## Thử thêm với giọng Zira và khoảng nghỉ

[Biên bản ngày 28–29/12](../experiments/audio_holdout/README.md) và [mã đo](../experiments/audio_holdout/hold.py) dùng hai câu tiếng Anh tổng hợp, stereo 44,1 kHz, 7,8 giây, kênh phải trễ 6 mẫu và nhân 0,91. **Music** dùng lại đoạn nhạc Sound nhưng lời thấp hơn nền 3 dB theo RMS toàn đoạn. **FX** dùng tiếng rền, tiếng xì và năm tiếng va chạm, hai tiếng nằm trong khoảng nghỉ. Lời và nền FX có cùng RMS. Hai bản trộn mới có SHA-256 bắt đầu bằng 2d69b94d và 8a82f7b4. Bộ 11 WAV ở trên vẫn dùng mẫu nhạc ban đầu.

**Rò lời** càng âm càng tốt. Phép chiếu sai số nền lên lời sạch chỉ đo phần còn tương quan với lời, có thể bỏ sót lời méo. **SNR** càng cao càng tốt. Cột nghỉ chỉ đo nền từ giây 3 đến trước giây 4, khi không có lời. Hai cột còn lại đo toàn đoạn, giữ nguyên mức âm và không căn trễ. Lời bằng bản trộn trừ nền ước lượng nên hai sai số có cùng độ lớn. Không so trực tiếp các điểm này với SI-SDR ở trên.

| Mẫu | Mô hình | Rò lời (dB) | SNR nghỉ (dB) | SNR lời (dB) | SNR nền (dB) | CPU (s) |
|---|---|---:|---:|---:|---:|---:|
| Music | SCNet | -28.78 | 40.93 | 16.30 | 19.30 | 3.133 |
| FX | SCNet | -21.39 | 20.23 | 11.25 | 11.25 | 3.077 |
| Music | Spleeter | -18.38 | 66.85 | 9.70 | 12.70 | 0.359 |
| FX | Spleeter | -17.68 | 26.28 | 9.10 | 9.10 | 0.347 |
| Music | UVR HQ4 | -44.63 | 39.94 | 20.16 | 23.16 | 27.045 |
| FX | UVR HQ4 | -31.59 | 34.10 | 15.72 | 15.72 | 15.948 |
| Music | BS-RoFormer ep317 | -51.29 | 87.38 | 23.57 | 26.57 | 109.711 |
| FX | BS-RoFormer ep317 | -36.41 | 88.74 | 17.55 | 17.55 | 97.857 |

Mỗi dòng là một lần suy luận trên một CPU logic trong tiến trình mới, chưa cộng khởi tạo. Tải máy thay đổi. Đây chưa phải độ trễ từ lúc khởi động đến khi có kết quả hay tốc độ khi tái sử dụng phiên. HQ4 tắt hai tùy chọn cấp phát bộ nhớ của ONNX Runtime. Lượt chạy lại HQ4 và ep317 khớp mã cả hai bản trộn, đủ kích thước và toàn giá trị hữu hạn. Cả tám dòng có độ trễ đo được bằng 0 mẫu cho lời và nền trong khoảng nghỉ, vẫn có thể bị nhòe cục bộ.

- **ep317** ít rò lời nhất và có SNR cao nhất trên cả hai mẫu này. Ưu tiên nghe thử ngoại tuyến. **HQ4** chạy nhanh hơn khoảng 4–6 lần, giảm 3,41 dB SNR lời trên nhạc và 1,82 dB trên FX. Cả hai đều mất hơn 7,8 giây.
- **SCNet** đáng thử khi cần xử lý nhanh hơn thời lượng đoạn và giảm lời sót lúc có tiếng nói. **Spleeter** nhanh nhất và giữ nền tốt hơn SCNet trong giây nghỉ, nhưng rò lời nhiều hơn trên cả hai mẫu.

Giọng, mức trộn và thời điểm vào lời cùng thay đổi. Chỉ có một đoạn nhạc và hiệu ứng nhân tạo, chưa thử tiếng Việt, phòng thật, nghe mù hay GPU trên worker đang chạy. Chưa đủ căn cứ xếp lại 12 phương án.

## Ghép cửa sổ trên đoạn 24 giây

[Biên bản](../experiments/audio_boundaries/README.md) và [mã đo](../experiments/audio_boundaries/run.py) dùng giọng David lặp trên nhạc, nhấn mạnh cả lời và nhạc tại điểm cắt. Mỗi ô ghi **cắt thẳng → cộng chồng có chuẩn hóa**. Vùng chồng dài 65.536 mẫu, dùng trọng số sin² và chia cho tổng trọng số. SI-SDR đo toàn đoạn, SNR gộp vùng ±50 ms quanh cùng các điểm cắt thẳng. Độ nhảy là chênh lệch tuyệt đối lớn nhất giữa hai mẫu sai số nền liên tiếp tại điểm cắt, càng nhỏ càng tốt.

| Mô hình | SI-SDR lời (dB) | SI-SDR nền (dB) | SNR nền cục bộ (dB) | SNR lời cục bộ (dB) | Độ nhảy | CPU (s) |
|---|---:|---:|---:|---:|---:|---:|
| Spleeter | 6.289 → 6.505 | 6.545 → 6.709 | 2.496 → 2.997 | -1.797 → -1.297 | .096467 → .006532 | 1.288 → 1.311 |
| SCNet | 8.107 → 7.829 | 8.136 → 7.712 | 1.453 → 1.068 | -3.189 → -3.574 | .137697 → .008304 | 14.453 → 16.360 |
| HQ4 | 10.736 → 9.316 | 11.012 → 9.324 | 5.467 → 5.069 | 1.762 → 1.364 | .213034 → .004270 | 28.559 → 33.069 |

**Thử ghép chồng với Spleeter trước.** Cả ba đều giảm độ nhảy, chỉ Spleeter tăng cả bốn điểm. HQ4 cắt thẳng đạt điểm cao nhất. Trên mẫu chỉ có nhạc trước đó, SCNet tăng SNR cục bộ từ 22.123 lên 44.029 dB khi ghép chồng. Kết quả đổi chiều khi thêm lời. Cần nghe riêng các mối nối trước khi chọn.

Cả sáu lượt có lời đều trả đủ 1.058.400 khung stereo hữu hạn cho mỗi đầu ra ở 44,1 kHz. RAM khả dụng thấp nhất 6,457 GiB. Cắt thẳng chạy trước, ghép chồng dùng lại phiên. Mỗi cách đo một lần gồm biến đổi và ghép, chưa tính nạp. Bước trượt thay đổi cả ngữ cảnh, HQ4 tăng từ 5 lên 6 cửa sổ. Chưa nghe đánh giá.

## UMX-HQ ONNX có khớp với PyTorch không?

[Thử nghiệm CPU](../experiments/umx_onnx/README.md) và [mã đối chiếu](../experiments/umx_onnx/check.py) chỉ xuất mạng tạo mặt nạ giọng sang ONNX opset 17. PyTorch vẫn xử lý STFT, pha, biến đổi ngược và phép trừ. Cả hai độ dài nhiễu stereo 44,1 kHz đều đạt ngưỡng sai số. Bảng ghi sai số tuyệt đối lớn nhất.

| Mẫu mỗi kênh | Mặt nạ | Lời | Nền |
|---:|---:|---:|---:|
| 44100 | 9.238719940185547e-07 | 1.3475073501467705e-08 | 1.4901161193847656e-08 |
| 88217 | 1.0132789611816406e-06 | 1.1175870895385742e-08 | 1.4901161193847656e-08 |

Torch 2.11.0+cpu, ONNX 1.23.2 và ONNX Runtime 1.25.1. Có cảnh báo bộ xuất cũ và kích thước lô LSTM. Lô luôn bằng 1, chỉ số khung thay đổi. **Chỉ xác nhận độ khớp số học** trên hai đầu vào này. Điểm chất lượng và thời gian UMX-HQ ở các bảng khác thuộc bản PyTorch.

## Chi phí trên Windows với giọng David

Một CPU logic, một luồng toán học, Python 3.11, ONNX Runtime 1.25.1 CPU hoặc PyTorch 2.11.0 CPU. Phép thử TIGER ghi nhận Intel Core Ultra 7 265. Mỗi ô ghi **nhiễu / nhạc**. RTF = giây suy luận chia 7,8, chưa cộng khởi tạo. RAM là đỉnh bộ nhớ vật lý của tiến trình (MiB = 2²⁰ byte), gồm thư viện đã nạp. Không đo VRAM.

| Mô hình | Khởi tạo (s) | Suy luận (s) | RTF (lần) | RAM đỉnh (MiB) |
|---|---:|---:|---:|---:|
| HTDemucs ONNX | 6.636 / 6.656 | 6.494 / 5.227 | 0.833 / 0.670 | 4514.5 / 4515.0 |
| MDX Inst HQ 4 | 0.249 / 0.278 | 20.525 / 11.645 | 2.631 / 1.493 | 2202.0 / 2205.1 |
| MDX Vocal FT (Voc_FT) | 0.226 / 0.273 | 26.480 / 14.711 | 3.395 / 1.886 | 2712.7 / 2713.9 |
| htdemucs_ft × 4 | chung / chung | 29.316 / 26.636 | 3.759 / 3.415 | 1297.5 / 1297.5 |
| TIGER-DnR INT8 | 8.957 / 9.574 | 690.513 / 821.259 | 88.530 / 105.290 | 5256.8 / 5077.7 |
| DBS-TIGER-DnR | 1.815 / 2.148 | 114.999 / 108.925 | 14.740 / 13.960 | 2821.2 / 2823.7 |
| SCNet base ONNX | 0.576 / 0.628 | 3.318 / 3.483 | 0.425 / 0.447 | 599.1 / 601.3 |
| ViperX BS RoFormer ep317 | 1.544 / 1.532 | 80.612 / 99.806 | 10.335 / 12.796 | 1255.6 / 1257.9 |
| TIGER-DnR gốc FP32 | 1.414 / 1.372 | 43.620 / 44.228 | 5.592 / 5.670 | 520.1 / 524.5 |
| Mel-Band RoFormer ep3005 | 3.334 / 1.939 | 70.279 / 57.244 | 9.010 / 7.339 | 1450.9 / 1452.3 |
| Open-Unmix UMX-HQ | 1.330 / 1.310 | 0.771 / 0.885 | 0.099 / 0.113 | 366.0 / 369.8 |
| Spleeter 2stems ONNX | 0.455 / 0.240 | 0.455 / 0.348 | 0.058 / 0.045 | 596.1 / 613.6 |

Đối chứng trừ giữa mất 6,131 / 7,676 ms, căn trễ mất 6,543 / 7,210 ms (RTF khoảng 0,00079 / 0,00098 và 0,00084 / 0,00092). Giữ bản trộn dưới 1 µs. Cả nhóm dùng chung một tiến trình đạt đỉnh 149,2 MiB.

Đa số chỉ có một lần chạy mới, tải máy khác nhau. HTDemucs dùng lần đầu trên nhiễu, lần hai mất 5,509 s (RTF 0,706), cùng điểm. Trên nhạc, cộng khởi tạo thì HTDemucs mất 11,883 s và HQ 4 mất 11,923 s. Hai lượt HTDemucs trên nhiễu là [hai lần khởi động độc lập](../experiments/audio/README.md). Đo lần đầu (cold) từ lúc mở tiến trình tới khi có WAV. Khi đã nạp (hot), chạy lặp cùng phiên và báo trung vị riêng. Chưa có số đo tăng tốc khi giữ phiên. FT chia sẻ 6,776 s khởi tạo và 1,717 s nạp giữa hai mẫu, đỉnh chung tính cả chấm điểm, thời gian chỉ cộng bốn lượt mạng. SCNet đo cả phép trừ vocals, chưa tính cách cộng nền thay thế. TIGER INT8 chạy tám lượt, mẫu nhiễu dùng hai cách tái tạo PyTorch, mẫu nhạc dùng SciPy một cách. DBS chạy bốn lượt cửa sổ 6 s. Không dùng tỷ lệ thời gian này để dự báo CUDA.

TIGER gốc chạy 14 lượt, cửa sổ 2 giây thay vì 12 giây của INT8. Điểm lời thay đổi −0,111 / +0,188 dB. Khác cả số nhánh, cách ghép và thư viện nên không thể quy chênh lệch cho lượng tử hóa. Với DBS, lần dò 2 giây dừng vì thiếu RAM, bảng chỉ dùng lần hoàn tất 6 giây. Spleeter đo chung tiến trình, lần nhạc đã nạp thư viện và đỉnh RAM tính lũy kế. Mel-Band ep3005 bỏ thành phần DC, dùng một cửa sổ như ep317, kém ep317 khoảng 9,83 dB ở nền nhạc dù nhanh hơn 42,56 giây.

## Hai bản BS ONNX dừng để bảo vệ bộ nhớ

[Nhật ký và mã kiểm tra](../experiments/bs_onnx/README.md) ghi nhận cả bốn lượt đã nạp mạng và bắt đầu suy luận. Bộ giám sát dừng khi RAM trống dưới 3,5 GiB. Không có âm thanh, điểm hay thời gian suy luận hoàn tất. Không xếp hạng và không gán điểm PyTorch cho ONNX. Mỗi ô theo thứ tự nhiễu / nhạc.

| Bản xuất | Khởi tạo (s) | Đỉnh tiến trình (byte) | RAM máy còn trống lúc dừng (byte) |
|---|---:|---:|---:|
| [xycld ep317 uint8](https://huggingface.co/xycld/BS-RoFormer-ONNX/tree/f020228f4d25616c8ff4146c339c33687c0be43f) | 0.859 / 0.755 | 6418845696 / 6645886976 | 3716694016 / 3756457984 |
| [koidn SW6 FP32](https://huggingface.co/koidn/bs-roformer-sw-onnx-vocals/blob/5157424e3f58db7f1eb62f75c15f0f4ffc7f6c3c/config.json) | 1.092 / 1.128 | 6720872448 / 6544719872 | 3723182080 / 3736698880 |

Bản sửa tạm chia nhỏ phép tính attention cũng chạm giới hạn và đã bỏ. Mã chạy lại thêm ngưỡng 3 GiB cho tiến trình. Không hạ mức dự phòng trên máy dùng chung. MIT của bản chuyển đổi xycld không xác định quyền trọng số gốc. Quyền SW6 chưa rõ.

## Có thể chạy qua worker nào?

[Trình quản lý](../deploy/worker_manager.py) đặt mặc định `tiger-onnx` nếu chưa cấu hình. [Worker chạy trực tiếp](../crates/media/src/bin/pgrust_worker.rs) mặc định `tiger-dnr`. Đây là mặc định trong mã, chưa xác nhận cấu hình máy thật. [CLI](../crates/media/src/worker/ai_cli.rs) nhận ba lựa chọn khi có đúng tệp thực thi và mô hình.

- `tiger-onnx` dùng [sep_tiger.py](../deploy/sep_tiger.py) với TIGER-DnR ONNX INT8 để tách thoại khỏi nhạc và hiệu ứng, ghi nền vào `no_vocals.wav`. CUDA là mặc định. Điểm INT8 ở trên do mã thử nghiệm đo riêng. Chưa xác minh CLI của adapter với mô hình thật trên CPU hay GPU.
- `tiger-dnr` dùng [Charon](../crates/ai_engines_linux/sep_charon_bin/src/main.rs) với tiger_music. [Worker](../crates/media/src/worker/separation.rs) có thể đọc music.wav. Phải kiểm tra riêng phần hiệu ứng vì đích nhạc khác tổng nhạc và hiệu ứng.
- `htdemucs` dùng [Python](../deploy/htdemucs.py) với checkpoint riêng. [Dịch vụ cũ](../../sever/services/audio_separation_service.py) dùng get_model. Cả hai khác phép đo ONNX ở trên.

Trong [nhánh YouTube cũ](../../sever/workers/overlay_chunk_worker.py), nếu Demucs không trả về đường dẫn, worker tắt nền. Không giả định worker hiện tại tự đổi mô hình.

**Hạn mức worker.** Với cấu hình specialized-24, [bộ lập lịch](../crates/control_plane/src/http/scheduler.rs) ghi một worker ban đầu và tối đa một cho separate_audio. Trình quản lý dùng SPECIALIZED_ROLES với nhóm riêng có giới hạn [0, 1, 1] (tối thiểu, ban đầu, tối đa), tắt tự động tăng giảm. Ở cấu hình thông thường, separate_audio dùng chung worker với clean_chunk. Số worker cấu hình không cho biết hạn mức GPU thực tế. Các phép đo cục bộ không gọi dịch vụ TTS và không tiêu hao hạn mức TTS.

[Danh sách preset](../crates/ai_engines/src/separation.rs) có SCNet và Mel-Band RoFormer nhưng bộ đọc tham số chưa nhận chúng. UMX-HQ, Spleeter, MDX (gồm HQ4), DBS, FT và BS RoFormer ep317 cũng chưa có lựa chọn tương ứng. Cần tích hợp và kiểm tra đầu ra trước khi thử trên worker.

[Phép đo Linux ngày 23/12](../evidence/ai-engines-benchmark-20261223.md) dùng mẫu 12 s và SDR khác bảng này. Python HTDemucs / FT mất 66,49 / 256,43 s. [Charon 0.1.2](https://github.com/Valkyra-Labs/charon-audio) và [stem-splitter-core 1.3.0](https://github.com/gentij/stem-splitter-core) mất 4,80 / 6,39 s ở bài đo thư viện, 11,46 / 5,44 s ở lần kiểm tra CLI riêng. Các thư mục charon_bench, stem_bench, demucs_rust_bench trong %TEMP%/rust_ai_bench là mã thử. Charon dùng cùng đồ thị HTDemucs, stem dùng gói htdemucs_ort_v1 riêng. Hai binary tách biệt do ort rc.13 và rc.11. Chưa đo lại hai thư viện trên cặp mẫu này.

### Giữ nhạc và hiệu ứng khi thay lời thoại

Bật `separate_vocals=true` để thay lời. Khi tắt, bộ dựng dùng âm thanh gốc. Nếu thiếu cờ ở cả tác vụ và `render_config`, đường dẫn `accompaniment_artifact_path` dạng chuỗi sẽ bật việc dùng nền. Khi dùng nền, [worker](../crates/media/src/worker/separation.rs) ưu tiên tệp được chỉ định, kiểm tra đầu vào, luồng âm thanh và sai lệch thời lượng tối đa 150 ms. Kiểm tra thất bại thì tác vụ báo lỗi. Đổi preset không thay thế tệp này.

- Khi tách mới để giữ nhạc và hiệu ứng, dùng `tiger-onnx` với `sep_tiger.py` INT8. Adapter cộng phổ nhạc và hiệu ứng. Worker chỉ nhận tệp thường `no_vocals.wav` trong thư mục `stems-<UUID>` mới của lần chạy. Chỉ có `music.wav` sẽ báo `missing_background_stem` dù adapter trả mã 0.
- Với `tiger-dnr`, Charon dùng `tiger_music`. Worker chọn tệp thường đầu tiên theo thứ tự `no_vocals.wav`, `accompaniment.wav`, `instrumental.wav`, `music.wav`. Nếu chỉ có nhạc, tác vụ vẫn có thể thành công và thiếu hiệu ứng.
- Tác vụ `separate_audio` tạo nền trực tiếp. Khi bộ dựng tự tách vì thiếu đường dẫn nền, nó có thể dùng lại nền hợp lệ trong `.stems`. Chỉ `tiger-onnx` dùng khóa `stereo-44100-v2` để bỏ qua nền cũ có thể chỉ chứa nhạc. Các preset khác vẫn dùng `stereo-44100-v1`.

Nghe cùng một đoạn ở bản gốc, nền riêng và bản lồng tiếng. Kiểm tra tiếng bước chân hoặc va chạm cả lúc có lời và lúc nghỉ, nhạc liên tục, lời cũ không lọt vào nền và giọng mới khớp hình. Nếu thiếu hiệu ứng, tạo lại nền bằng `tiger-onnx` và kiểm tra đúng tệp nền được dùng khi dựng.

### Bật CPU cho TIGER

Đặt `PGRUST_SEP_PRESET=tiger-onnx` và `PGRUST_SEP_DEVICE=cpu`. Trỏ `PGRUST_SEP_BIN` tới đường dẫn tuyệt đối của `sep_tiger.py` và cấp quyền thực thi trên Linux. Trỏ `PGRUST_SEP_MODEL` tới `tiger.int8.onnx` của [audiojs](https://huggingface.co/audiojs/tiger-dnr/tree/65072a210374cac07ea2ac30a85a4a0b7c71a652). Adapter kiểm tra toàn bộ SHA-256 (bắt đầu bằng `2189859a`). Không thể thay bằng trọng số PyTorch của TIGER gốc hay DBS-TIGER. [Worker](../crates/media/src/bin/runtime/gpu_guard.rs) bỏ qua bước xin GPU cho cặp preset và script này khi chọn CPU. CLI truyền `--device cpu` và adapter chỉ dùng `CPUExecutionProvider`.

Các tiến trình phải dùng chung thư mục khóa (`PGRUST_GPU_LOCK_DIR`). Trước khi nạp mô hình, adapter giữ khóa `pgrust-tiger-cpu.lock` và yêu cầu ít nhất 10 GiB RAM khả dụng (6 GiB cho mô hình, 4 GiB dự phòng cho TTS). Nếu khóa đang bận hoặc RAM thiếu, adapter thoát với mã 75 và ghi `PGRUST_TIGER_CPU_BUSY` vào stderr. [CLI](../crates/media/src/worker/ai_cli.rs) cần cả hai dấu hiệu để báo `tiger_cpu_busy`. Theo mã [máy chủ](../crates/control_plane/src/store/postgres/completion.rs), tác vụ trở về hàng chờ và được [hoãn 30 giây](../crates/control_plane/src/store/mod.rs) mà không tăng số lần thử lại. Đây là cách xử lý dự kiến, chưa xác minh trên hệ thống đang chạy.

Nếu không đo được RAM hoặc gặp lỗi quyền truy cập khóa, adapter trả mã 78. Kiểm tra quyền, bộ đếm bộ nhớ và thư mục khóa trước khi chạy lại. Hai thử nghiệm mới chạy tuần tự với khóa riêng và một CPU logic. Thử ghép cần 5 GiB khả dụng và dừng dưới 4,25 GiB. UMX ONNX cần 5 GiB và dừng dưới 4 GiB. Giữ nguyên ngưỡng riêng của worker.

**Đo mono và stereo riêng.** Worker chuyển nguồn thành PCM16 stereo 44,1 kHz. TIGER xử lý cửa sổ mono 12 giây, bước 4 giây. Nếu hai kênh giống hệt nhau, adapter dùng lại kết quả kênh trái. Với stereo lệch kênh phải xử lý riêng. Không suy ra thời gian mono bằng cách chia đôi thời gian stereo.

## Nguồn và cách tái lập

Đọc README của từng phép thử để biết thư mục chạy PowerShell, môi trường và tệp đầu vào. Dùng môi trường và tệp ngoài kho đã được phép. Mỗi mã ngắn là 8 ký tự đầu SHA-256 của trọng số, mã đầy đủ nằm trong README hoặc mã thử liên kết. Mã băm nhận diện tệp, không xác nhận quyền sử dụng hay độ tương đương của bản chuyển đổi.

| Nguồn | Bản đo và giới hạn quyền theo hồ sơ thử | Kịch bản và số liệu |
|---|---|---|
| [Demucs](https://github.com/facebookresearch/demucs), [StemSplitio](https://huggingface.co/StemSplitio/htdemucs-onnx) | HTDemucs 68d0bf16. Dự án giới hạn [trọng số Meta](https://github.com/facebookresearch/demucs/issues/327) cho nghiên cứu dù mã MIT | [audio/compare.py](../experiments/audio/README.md) |
| [UVR](https://github.com/TRvlvr/model_repo/releases/tag/all_public_uvr_models) | Inst_HQ_4 3c4b5b9b, Voc_FT 534b2070. Chưa xác nhận quyền thương mại và phân phối trọng số | [audio_extra/bench.py](../experiments/audio_extra/README.md) |
| [Demucs FT](https://github.com/facebookresearch/demucs/blob/main/demucs/remote/htdemucs_ft.yaml) | 4.0.1, ba3fe64a / e57c48e6 / ef3bcb9c / f3cf25b2. Cùng giới hạn Meta | [audio_ft/run.py](../experiments/audio_ft/README.md), [JSON](../experiments/audio_ft/results.json) |
| [TIGER](https://github.com/JusperLee/TIGER), [audiojs](https://huggingface.co/audiojs/tiger-dnr/tree/65072a210374cac07ea2ac30a85a4a0b7c71a652) | INT8 2189859a. Mã MIT, bản xuất ghi Apache-2.0 | [tiger/check.py](../experiments/tiger/README.md) cho nhiễu, tránh giới hạn 240 s của compare.py |
| [DBS](https://github.com/JusperLee/Dynamic-Band-Splitting), [DnR](https://huggingface.co/JusperLee/DBS-TIGER-DnR) | ff526463, trọng số 3d820574. Apache-2.0, giữ thông báo MIT của TIGER | [dbs/check.py](../experiments/dbs/README.md), cửa sổ 6 s |
| [SCNet](https://github.com/starrytong/SCNet), [Rostrum](https://huggingface.co/rostrumstudios/scnet) | 926c27fe. [Tác giả xác nhận MIT](https://github.com/starrytong/SCNet/issues/35), giữ bản quyền và giấy phép, rà soát dữ liệu huấn luyện | [scnet/check.py](../experiments/scnet/README.md), chọn tổng ba nguồn |
| [MSS](https://github.com/ZFTurbo/Music-Source-Separation-Training), [BS RoFormer](https://github.com/lucidrains/BS-RoFormer) | ViperX ep317 SDR 12.9755, 5b84f37e. Mã MIT, quyền trọng số chưa rõ, bản thử giữ thành phần DC | [roformer/check.py](../experiments/roformer/README.md) |
| [TIGER gốc](https://github.com/JusperLee/TIGER/blob/9f18d4a10a7137e1ce8052cfb62215179f1287b6/inference_dnr.py), [trọng số](https://huggingface.co/JusperLee/TIGER-DnR/tree/b7a59560bbca10febbcd46fb01600f868e587f57) | dd1c696e, 768 tensor hội thoại. Mã MIT, thẻ mô hình ghi Apache-2.0 | [tiger_original/check.py](../experiments/tiger_original/README.md) |
| [MSS Mel-Band ep3005](https://github.com/ZFTurbo/Music-Source-Separation-Training/blob/e5e62daa94e753992a92b3388fd3a512de3eb863/configs/viperx/model_mel_band_roformer_ep_3005_sdr_11.4360.yaml) | UVR 21b9d095, mã MIT, chưa xác minh quyền thương mại hay phân phối trọng số | [melband/check.py](../experiments/melband/README.md) |
| [Open-Unmix](https://github.com/sigsep/open-unmix-pytorch), [UMX-HQ](https://zenodo.org/records/3370489) | b62c91ce, bản Zenodo ghi MIT. Dữ liệu MUSDB18-HQ có quyền riêng. UMX-L có hạn chế phi thương mại | [openunmix/check.py](../experiments/openunmix/README.md) |
| [Deezer](https://github.com/deezer/spleeter/releases/tag/v1.4.0), [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx/releases/tag/source-separation-models) | Gói e26401d9. Mã MIT và Apache-2.0 tương ứng. Cần xác minh quyền trọng số | [spleeter/probe.py](../experiments/spleeter/README.md) |

Với Apache-2.0, kèm giấy phép, thông báo áp dụng và ghi rõ tệp sửa đổi nếu phân phối. Kiểm tra lại điều khoản trước khi đóng gói. Báo cáo chỉ tổng hợp số đo đã lưu.

**Bước chung cho mẫu nhạc.** [music_fixture/trial.py](../experiments/music_fixture/README.md) chạy HTDemucs, HQ 4, Voc_FT và TIGER theo thứ tự đó. Dùng đúng WAV riêng tại `$env:TEMP/autoreup-lab-music43/music-10s-2904ccc27d29.wav` (a0f0f1bf), thay ký tự đại diện bằng đúng một đường dẫn mỗi mô hình. Tám mô hình còn lại dùng lệnh riêng trong bảng. [controls.py](../experiments/audio_candidates/README.md) ghi đủ SHA-256 cho WAV và hai bản trộn float32 xen kênh. Chỉ so khi khớp toàn bộ mã (nhiễu 9ff3701c, nhạc 1281e6d8). Thiếu WAV gốc hoặc giọng Windows khác thì phải lập bộ so sánh mới.

## Đối chiếu CPU bổ sung ngày 29/12/2026

**Spleeter 2stems.** Mỗi ô ghi SI-SDR **lời / nền** (dB), lời bằng bản trộn trừ nền. ORT là ONNX Runtime trực tiếp. Sherpa không đệm trả 343.040 khung stereo, thiếu 940 mẫu mỗi kênh (21,3 ms). Đỉnh tuyệt đối của nền tăng vọt lên 182,334–949,823. Ba cột đầu cùng chấm 343.040 khung đầu (COMMON). Hai cột cuối chấm đủ 343.980 khung (FULL).

| Mẫu | ORT chung | Sherpa không đệm | Sherpa đệm chung | ORT đủ | Sherpa đệm đủ |
|---|---:|---:|---:|---:|---:|
| david-noise | 9.910 / 2.523 | -13.793 / -21.624 | 9.853 / 2.539 | 9.909 / 2.541 | 9.853 / 2.556 |
| david-music | 13.416 / 6.753 | -14.026 / -21.458 | 13.430 / 6.768 | 13.416 / 6.761 | 13.430 / 6.776 |
| zira-fx | 8.528 / 8.770 | -15.607 / -14.566 | 8.468 / 8.776 | 8.527 / 8.778 | 8.467 / 8.784 |
| zira-music | 9.213 / 12.546 | -27.200 / -23.339 | 8.920 / 12.279 | 9.213 / 12.553 | 8.920 / 12.286 |

Đệm phản chiếu 16.384 khung mỗi đầu rồi lấy 343.980 khung từ chỉ số 16.384 khôi phục đủ độ dài, đỉnh nền còn 0,148–0,848. Trên Zira nhạc, điểm toàn đoạn vẫn thấp hơn ORT 0,293 / 0,267 dB. Mỗi mẫu chạy một lần cho mỗi cách. ORT mất 0,365–0,535 s, Sherpa không đệm 0,429–0,484 s, có đệm 0,442–0,504 s, tính cả đệm nhưng chưa tính cắt hay khởi tạo. Hai phạm vi chấm dùng chung lần chạy. Nguồn cục bộ dưới `%TEMP%/autoreup-release-0143` gồm `sherpapad23/results-20261229-083059.csv` và `bench.py` cùng thư mục.

**UVR qua Sherpa 2.0.4.** Theo số liệu nhóm thử nghiệm cung cấp, Inst HQ 4 trên David nhạc đạt 21.813 / 15.743 dB, so với 21.978 / 15.913 dB khi chạy trực tiếp trước đây. Voc_FT gặp lỗi bộ nhớ khi giới hạn tiến trình ở 3 GiB. Thư mục `sherpauvr23` có mã đo `lab.py` dùng bản sao bổ sung siêu dữ liệu, thiếu nhật ký kết quả để đối chiếu độc lập. Không suy ra thời gian chạy từ bảng cũ.

**Mel-Band ONNX trên David nhạc.** Với cùng giới hạn 3 GiB, bản `bd` lỗi cấp phát ở Einsum, bản `silver` lỗi ở MultiHeadAttention (`melonnx23/bd.log` và `silver.log`). Cả hai đều thiếu điểm và thời gian suy luận hoàn tất. Điểm ep3005 trước đây thuộc PyTorch. Các phép thử bổ sung chưa xác nhận triển khai trên worker.

## Thử tiếp theo

Spleeter TensorFlow vẫn cần thử riêng. [candle-roformer](https://github.com/AlexeyShirshov/candle-roformer), [UVR-rs](https://github.com/IronHpc/UVR-rs), [hexastem](https://github.com/apilot/hexastem), [RLX](https://github.com/MIT-RLX/rlx-models) và [MSS ONNX](https://github.com/zhanggaojian/MSS_ONNX_TensorRT) là các cách chạy cần kiểm chứng riêng. UVR-rs có lưu ý về giới hạn phi thương mại. Đo ep317 bằng PyTorch chưa kiểm chứng các thư viện này.

Để quyết định, dùng cùng đoạn được cấp quyền có lời, nhạc và hiệu ứng tách riêng, gồm mono, lời lệch tâm, nhiều người nói và đoạn dài qua biên cửa sổ. Nghe mù phần nền và bản lồng tiếng cùng mức âm, ghi riêng lời sót, mất hiệu ứng, méo nhạc và tiếng nối. Đo độ trễ lần đầu, tốc độ khi đã nạp, RAM và VRAM trên máy đích. Chỉ đề xuất đổi sau khi kiểm tra quyền và đối chiếu với cấu hình đang chạy.

## TIGER-DnR FP32 và SCNet trên cùng hai bản trộn Zira

[Biên bản đo ngày 29/12/2026](../experiments/tiger_holdout/README.md) dùng hai câu tiếng Anh tổng hợp, mỗi bản dài 7,8 giây. Tỷ lệ lời/nền là -3 dB với nhạc và 0 dB với nhiễu kèm tiếng va đập (FX). Mỗi cấu hình chạy một lần trên một luồng CPU. TIGER chỉ chạy nhánh hội thoại số 2. SCNet cộng ba nguồn ngoài giọng để tạo nền.

Các điểm tính bằng dB. SI-SDR và SNR càng cao càng tốt. SNR khoảng nghỉ đo độ trung thực của nền từ giây 3 đến trước giây 4. Độ lọt đo bằng phép chiếu sai số lên nguồn còn lại, càng âm càng tốt và có thể bỏ sót méo âm. Thời gian suy luận chưa gồm khởi tạo.

| Mẫu và mô hình | SI-SDR lời | SI-SDR nền | SNR khoảng nghỉ | Lời lọt vào nền | Nền lọt vào lời | Khởi tạo (s) | Suy luận (s) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Nhạc TIGER | 14.03 | 17.10 | 78.90 | -31.42 | -36.09 | 2.705 | 44.365 |
| Nhạc SCNet | 16.23 | 19.25 | 40.93 | -28.78 | -40.69 | 0.641 | 3.131 |
| FX TIGER | 15.41 | 15.41 | 57.58 | -30.28 | -32.84 | 1.547 | 43.707 |
| FX SCNet | 10.92 | 11.01 | 20.23 | -21.39 | -29.06 | 0.481 | 3.002 |

TIGER giữ nền tốt hơn trong cả hai khoảng nghỉ và để ít lời lọt vào nền hơn, nhưng mất thời gian suy luận gấp 14–15 lần SCNet. Với nhạc, SCNet cho SI-SDR cao hơn ở cả lời và nền, đồng thời ít để nhạc lọt vào lời hơn. Với FX, TIGER tốt hơn ở cả hai chiều lọt âm và cả hai điểm SI-SDR.

**Phạm vi đo.** Bảng David có 12 cấu hình hoàn tất. Lần đối chiếu này dùng lại hai cấu hình trong số đó. Điểm SI-SDR lời 16,400 dB của [TIGER trên mẫu nhạc David](../experiments/tiger_original/README.md) dùng giọng và tỷ lệ trộn khác. Mẫu nhiễu cũ cũng khác FX. Các số đo FP32 này không xác nhận hiệu năng của preset `tiger-onnx` INT8 hay `tiger-dnr` dùng nhánh nhạc Charon khi triển khai.

**Giới hạn RAM.** Phép thử Zira yêu cầu ít nhất 5 GiB RAM trống trước khi khởi tạo và trước suy luận, kiểm tra mỗi 50 ms và dừng nếu còn dưới 4,25 GiB. Mức thấp nhất ghi nhận là 6,73 GiB. Riêng [xycld ep317 uint8 và koidn SW6 FP32](../experiments/bs_onnx/README.md) đã dừng ở ngưỡng bảo vệ 3,5 GiB trong phép thử trước, nên không có điểm hay thời gian suy luận hoàn tất để xếp hạng.

[Khảo sát ngày 22/12](../../sever/docs/overhaul/06-RUST-ALTERNATIVES-AND-POC-20261222.md) còn các phương án chưa có số đo tương ứng trên cặp Zira này, gồm Mel-Band ONNX, Spleeter TensorFlow, UVR qua sherpa-onnx, stem-splitter-core, charon-audio, candle-roformer, UVR-rs, hexastem, RLX và MSS ONNX/TensorRT. Không dùng điểm của cùng họ mô hình để suy ra kết quả cho các thư viện này.
