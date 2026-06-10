# FAILURE ROOT CAUSE ANALYSIS

Group these 39 failures by root cause for batch fixing.

1. **test_api_architecture.py** — 6 tests reference deleted `sever/api/services/runtime.py`
   Files: test_api_architecture.py
   Fix: update to not reference deleted file

2. **test_api_routes.py** — 5 tests fail on `_FakeRuntimeManager` mock
   Files: test_api_routes.py
   Fix: ensure FakeRuntimeManager has count_alive method

3. **test_job_init_worker.py** — 2 tests fail: `job_init_state` not written
   Files: test_job_init_worker.py, workers/job_init_worker.py
   Fix: worker writes job state on init

4. **test_metadata_download_bilibili.py** — 1 test: 39.9s threshold
   Files: test_metadata_download_bilibili.py
   Fix: update threshold or test value

5. **test_stage_worker_base.py** — 1 test: _clear_queue_state not called
   Files: test_stage_worker_base.py, core/stage_worker_base.py
   Fix: add _clear_queue_state call before early return

6. **test_translate_worker.py** — 17 tests: _parse_json removed
   Files: test_translate_worker.py, services/translation_service.py
   Fix: restore _parse_json or update tests

7. **test_tts_service.py** — 1 test: omnivoice ffmpeg
   Files: test_tts_service.py
   Fix: update test for current ffmpeg behavior

8. **test_tts_worker.py** — 3 tests: f5 engine removed
   Files: test_tts_worker.py
   Fix: update engine references

9. **test_upload_queue_worker.py** — 1 test: youtube videos page url
   Files: test_upload_queue_worker.py
   Fix: pre-existing, needs browser

10. **test_worker_grouping.py** — 1 test: summary counts
    Files: test_worker_grouping.py
    Fix: test helper mock issue

## PLAN: Fix in batches

Batch 1: architecture tests (6) + job_init (2) + stage_worker (1) = 9 easy fixes
Batch 2: api_routes (5) + worker_grouping (1) = 6 mock fixes  
Batch 3: translate (17) + tts (4) = 21 service tests
Batch 4: bilibili (1) + youtube (1) = 2 pre-existing threshold/browser
