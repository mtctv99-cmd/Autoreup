import os
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from sever.config.static import (
    allocate_job_output_dir,
    get_disk_spillover_threshold,
    get_output_dir,
    get_spillover_dir,
    is_disk_full,
    remove_job_output_dir,
)
from sever.observer.observer_worker import _is_safe_job_output_dir
from sever.api.services.artifacts import ArtifactService


def test_spillover_config_defaults(monkeypatch):
    monkeypatch.delenv("SEVER_OUTPUT_DIR", raising=False)
    monkeypatch.delenv("SEVER_SPILLOVER_DIR", raising=False)
    monkeypatch.delenv("SEVER_DISK_SPILLOVER_THRESHOLD", raising=False)
    assert get_output_dir() == Path("/media/reup/output1")
    assert get_spillover_dir() == Path("/media/reup/output2")
    assert get_disk_spillover_threshold() == 0.75


def test_is_disk_full():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        # Mock disk_usage: total 100, used 96 (free 4)
        with patch("shutil.disk_usage", return_value=SimpleNamespace(total=100, used=96, free=4)):
            assert is_disk_full(p, threshold=0.95) is True
            assert is_disk_full(p, threshold=0.97) is False


def test_allocate_job_output_dir_spillover(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        primary_root = Path(td) / "primary_output"
        spillover_root = Path(td) / "spillover_output"

        monkeypatch.setattr("sever.config.static.get_output_dir", lambda: primary_root)
        monkeypatch.setattr("sever.config.static.get_spillover_dir", lambda: spillover_root)

        # 1. When disk is full (>= 95%)
        with patch("sever.config.static.is_disk_full", return_value=True):
            allocated = allocate_job_output_dir("job_spillover_1")
            assert allocated == primary_root / "job_spillover_1"
            assert allocated.is_symlink()
            assert allocated.resolve() == (spillover_root / "job_spillover_1").resolve()
            assert (spillover_root / "job_spillover_1").is_dir()

        # 2. Writing file into allocated path writes to spillover
        test_file = allocated / "video.mp4"
        test_file.write_text("dummy content")
        assert (spillover_root / "job_spillover_1" / "video.mp4").read_text() == "dummy content"

        # 3. ArtifactService lists artifact through symlink
        service = ArtifactService(output_root=primary_root)
        artifacts = service.list_job_artifacts("job_spillover_1")
        assert len(artifacts) == 1
        assert artifacts[0]["name"] == "video.mp4"

        # 4. ArtifactService validates path
        resolved = service.get_artifact_path("job_spillover_1/video.mp4")
        assert resolved.exists()

        # 5. Observer safety check allows spillover
        assert _is_safe_job_output_dir(allocated) is True
        assert _is_safe_job_output_dir(spillover_root / "job_spillover_1") is True

        # 6. Safe removal clears symlink and real dir
        remove_job_output_dir(allocated)
        assert not allocated.exists()
        assert not allocated.is_symlink()
        assert not (spillover_root / "job_spillover_1").exists()
