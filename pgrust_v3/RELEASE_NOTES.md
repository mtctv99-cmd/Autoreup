# AutoReup V2 0.1.42

- Clean video chunks in parallel with audio and translation. The supervisor dedicates one worker per configured LaMa device. Update existing worker pools before resuming jobs.
- Optional channel vocal separation uses a cached instrumental track. Use TIGER ONNX for GPU separation. HTDemucs is for isolated research only. Keep upload_worker off. See crates/delivery/SEVER_UPLOAD.md for the optional bridge. See deploy/README.md for setup.
- Keep schema 20. Drain workers before replacing binaries and updating stage lists.

# AutoReup V2 0.1.41

- Added an optional fused CUDA runner for video LaMa with ONNX Runtime fallback. Experimental G6 reuse stays off by default due to localized differences in testing. See deploy/README.md for activation and dependencies.
- Upgrade the database to schema 20 for per-worker GPU inventory. Drain all workers before migrating.

# AutoReup V2 0.1.40

- Fixed watermark OCR on short or low-frame-rate videos when a successful FFmpeg seek produces no PNG near the end. OCR and voting now use only nonempty samples. If all regular seeks miss, the worker tries time zero once and reports a sampling failure if it still cannot obtain a frame.
- The checkout adds schema 20 to track GPU visibility per worker. Drain the existing services before migrating from schema 19 or switching binaries. Previous benchmark results still describe schema 19.

# AutoReup V2 0.1.39

- New jobs without an explicit chunk count use post-trim duration and silence-aware boundaries. Existing jobs and explicit counts retain their prior behavior. Cuts use a 300-second grid with a 30-second search radius, at least 500 ms of silence and 200 ms of quiet on either side where available. Tails under 30 seconds merge, and long inputs use at most 128 chunks. Grid fallback may split continuous speech.
- Eligible jobs run in queue order with stage priority within each job. Queue limits, resource admission, node identity, lease fencing and verified artifact recovery protect the workflow. Settings displays scheduler status and desired worker counts.
- The Linux package adds controller and worker service templates, a Python process manager and optional autoscaling. Upload remains a separate controller-side dry-run service. Review the installation and migration notes before upgrading.
# AutoReup V2 0.1.37

## Backend 0.1.37

- API `/api/v2/jobs` trả thêm `current_stage` để Pixel Office biết công việc đang ở công đoạn nào. Nếu không xác định được một công đoạn duy nhất từ các tác vụ còn hiệu lực, giá trị trả về là `null`.
- API `/api/v2/workers` cho biết công việc và công đoạn mà mỗi worker đang xử lý. Tác vụ hết hạn không được dùng để xác định vị trí camera.

## Frontend 0.1.37

- Giao diện quản trị AutoReup giữ nguyên chức năng. Tính năng camera theo công việc nằm trong gói Pixel Office 0.1.3 phát hành riêng.
