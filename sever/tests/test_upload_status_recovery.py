"""Regression: a retried upload that succeeds must be recorded as uploaded.

On 2026-10-25 job 4bfab95e (FB page MTC) first failed at the page switcher
while the profile was logged out, then succeeded on retry and scheduled the
reel. The job status stayed ``upload_failed`` because the transition matrix
only allowed UPLOAD_FAILED -> UPLOADING and rejected UPLOAD_FAILED -> UPLOADED.
"""
from sever.core.enums import JobStatus
from sever.core.transitions import validate_job_transition


def test_upload_failed_can_be_recorded_as_uploaded_after_a_successful_retry() -> None:
    validate_job_transition(JobStatus.UPLOAD_FAILED, JobStatus.UPLOADED)


def test_upload_failed_can_still_restart_to_uploading() -> None:
    validate_job_transition(JobStatus.UPLOAD_FAILED, JobStatus.UPLOADING)
