"""Regression: do not delete output_dir while another language is unpublished.

The upload worker cleaned the job's output directory after the first channel's
upload succeeded. In multi-language jobs the other language's final_concat then
failed with "Missing overlay chunk" because its chunks had just been deleted
(logs_worker_final_concat_0.log, 145 occurrences in two days).
"""
from sever.upload_queue.worker import UploadQueueWorker


def test_unpublished_language_blocks_artifact_cleanup() -> None:
    fields = {
        "target_languages": '["th", "vi"]',
        "publish_state:th": "done",
    }
    assert UploadQueueWorker._unpublished_languages(fields) == ["vi"]


def test_all_languages_published_allows_cleanup() -> None:
    fields = {
        "target_languages": '["th", "vi"]',
        "publish_state:th": "done",
        "publish_state": "done",
    }
    assert UploadQueueWorker._unpublished_languages(fields) == []


def test_single_language_job_uses_unprefixed_state() -> None:
    assert UploadQueueWorker._unpublished_languages({"target_languages": '["vi"]'}) == ["vi"]
    assert UploadQueueWorker._unpublished_languages(
        {"target_languages": '["vi"]', "publish_state": "done"}
    ) == []
