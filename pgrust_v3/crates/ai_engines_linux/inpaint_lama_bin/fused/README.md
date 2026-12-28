# Optional LaMa GPU worker

This Linux companion implements the speed3 mixed-precision 512x512 LaMa graph with Triton kernels and CUDA graph replay. Rust owns the ROI, masking, cue boundaries and blending. Each worker uses one CUDA device and handles one frame at a time. Use an isolated Python installation with a writable local Triton cache. No packages or weights are downloaded by this worker.

The validated environment used Python 3.12, torch 2.8.0+cu128, triton 3.4.0, numpy 2.0.2 and onnx 1.24.0 on an RTX 3080. Use the existing lama_fp32.onnx with SHA-256 1faef5301d78db7dda502fe59966957ec4b79dd64e16f03ed96913c7a4eb68d6. Other weights require an architecture and numerical review.

For GPU video jobs set both PGRUST_LAMA_PYTHON and PGRUST_LAMA_FUSED_RUNNER to absolute paths to the interpreter and runner.py. Keep the full fused directory together. PGRUST_LAMA_DEVICE selects the CUDA-visible index (default 0). Frame reuse is a separate Rust option. Leave both paths unset to disable the companion.

The parent launches Python with runner.py --model ABS_MODEL --gpu INDEX. After warmup stdout starts with the eight bytes LAMA512 followed by LF. Each request is 786432 bytes of interleaved BGR uint8 then 262144 bytes of mask (0 or 255), both row-major without padding. Each response is 786432 bytes of BGR. EOF between requests is normal. Any failure ends the process and sends diagnostics to stderr.

Run CPU checks here with python -B -m unittest -v. For GPU validation, use a saved benchmark sample. Write canvas bytes then the binary mask scaled from 0/1 to 0/255. Compare the response against ref inside the mask and canvas outside it. Alternate with empty masks and repeat the first input to detect stale buffers. Measure startup separately from steady-state latency.
