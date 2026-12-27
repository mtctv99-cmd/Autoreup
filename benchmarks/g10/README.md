# G10 LaMa benchmark

This standalone experiment measures removal of a fixed top-right logo and a single line of white subtitles on a 1920×1080, 30 fps clip. It writes silent video. It does not run the app, transcribe audio, translate, synthesize speech or add overlays. Code and timings here apply only to this stage.

## Inputs and environment

Run the examples from this directory. Supply your own local inputs. Media, model weights and logo templates are excluded from Git.

- Use a constant-frame-rate source MP4 with a known frame count. The measured excerpt was 60 seconds, starting at second 10 of the original. All CLI frame numbers are zero-based within the excerpt. Add 300 to compare them with the original frame numbers.
- For the logo mask, crop the source at x=1408..1919 and y=0..143. In a grayscale PNG of exactly that size (512×144), paint all logo strokes white (255) and the background black (0). Preserve the original coordinates. The runner expands the strokes with an 11×11 elliptical kernel. A taller mask is also accepted, using only the first 144 rows. The original template was 512×150. A newly traced mask will change the output.
- Supply the matching LaMa FP32 ONNX export identified below. The native implementation reads its named convolution and batch normalization weights and reconstructs the 18 residual blocks with fixed shapes for a 512×512 input. Other exports may fail or produce invalid predictions even if their input shapes match.
- The measured setup used Python 3.12.3, NumPy 2.0.2, OpenCV 4.13 with FFmpeg, PyTorch 2.8.0+cu128, ONNX 1.24.0, and an RTX 3060 Ti. Install CUDA-compatible PyTorch and FFmpeg with h264_nvenc. The optional ORT baseline used onnxruntime-gpu 1.28.0 with CUDA. Use the same GPU index for CUDA and NVENC. CPU checks require only NumPy and OpenCV.

## Run

Use a new output path per run. A failed encoder or model run can leave a partial file. Only treat a zero exit and final JSON as success.

~~~sh
python -m unittest -v
python run.py source.mp4 logo.png --backend dry
python run.py source.mp4 logo.png --model lama_fp32.onnx --gpu 0 --output native.mp4
python run.py source.mp4 logo.png --model lama_fp32.onnx --gpu 0 --backend ort --output ort.mp4
python run.py source.mp4 logo.png --model lama_fp32.onnx --gpu 0 --fresh --output fresh.mp4
python compare.py source.mp4 logo.png ort.mp4 native.mp4
~~~

The dry run reports planned calls without inference or encoding. For another clip, adjust the subtitle search with --centers 878 976 and --bounds 366 1534. Centers are candidate vertical midpoints in pixels. Bounds are horizontal, right-exclusive. The defaults reproduce the measured plan. No transcript or manually supplied fade timestamps are needed. The --fresh control processes every frame on the selected backend.

The runner packs the logo and three subtitle strips into a single square. G10 checks the logo and subtitle separately for movement, with a mean channel change limit of 10 and a separate high-contrast pixel limit. It reuses nearly stationary predictions and interpolates between compatible keys using up to three upcoming frames. The fade detector compares weak strokes with nearby strong templates in both directions and forces inference around confirmed fades. Inference uses FP16 convolutions, FP32 Fourier transforms and a captured CUDA graph. Residual branch scaling and matching batch normalization adjustments prevent the overflow seen in the unscaled experiment.

## Measurements

The original benchmark recorded these warm times in seconds, including video decoding, masking, inference and NVENC output. The timer excludes model loading, graph capture and six warm-up calls. Cold measurements time an entire Python subprocess from outside the runner.

| Method | Calls per 1,800 frames | Warm seconds | Cold seconds |
| --- | ---: | --- | --- |
| G10 scaled native | 900 | 39.42, 39.56, 39.89 | 42.60, 43.13 |
| G10 CUDA ORT | 900 | 139.45 | Unmeasured |
| Native every frame | 1,800 | 75.68 | Unmeasured |

All three scaled native runs produced identical MP4 hashes. The standalone CLI reproduced the same hash in a separate GPU validation run of 39.83 seconds with 900 calls and 32 forced frames. The original and standalone dry runs on a different CPU environment both planned 899 calls and 32 forced frames. The GPU harness logged 900 calls including those 32. Decoder builds and rounding near guard thresholds can affect decisions. Runtime and file hashes are specific to the inputs and environment.

The comparison CLI measures absolute differences in 8-bit Y between the two encoded outputs. For this fixture it checks white strokes in x=360..1559, centered at y=878 then y=976 from clip frame 1545 (--switch). It uses independent square dilations of 15×15 for subtitle strokes and 11×11 for the logo, starting at x=1440. The switch and evaluation thresholds are specific to the QA fixture and do not control rendering. Inspect fades visually because the evaluation mask can miss faint text.

| Native vs ORT | P95 of per-frame mean | Maximum per-frame mean | Masked pixels differing by more than 24 |
| --- | ---: | ---: | ---: |
| Subtitle | 0.7446 | 0.8540 | 0 |
| Logo | 0.7380 | 0.9172 | 0 |

These figures measure agreement with another implementation. There is no clean ground truth. Fine background grids remained soft in places. Results on one clip cannot establish performance on other scenes.

### SHA-256 fingerprints

~~~text
a91b697417d395308a391d8608ac6eb0787a1ad9b418d737d02699fc8da189ab  source.mp4
4faab6be43d7552f6e2a045208cbb812abfc9bc3f02c4fe49ff7357bbb59b73e  logo.png
1faef5301d78db7dda502fe59966957ec4b79dd64e16f03ed96913c7a4eb68d6  lama_fp32.onnx
e82c92de2bd5ae908699114fec1bf7b5b16850882996fed59c0a58e08d240335  native.mp4
~~~
