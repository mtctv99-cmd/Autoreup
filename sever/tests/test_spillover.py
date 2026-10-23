import os
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from sever.config.static import (
    allocate_job_output_dir,
    get_default_fallback_output_dir,
    get_disk_spillover_threshold,
    get_output_dir,
    get_project_root,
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
    monkeypatch.setattr("sever.config.static.is_disk_healthy", lambda p: Path(p) in (Path("/media/reup/output2"), Path("/media/reup/Data_sv4/SVRV/sever_v2/output")))
    assert get_output_dir() == Path("/media/reup/output2")
    assert get_spillover_dir() == Path("/media/reup/Data_sv4/SVRV/sever_v2/output")
    assert get_disk_spillover_threshold() == 0.75


def test_output_dir_fallback_when_output1_unplugged(monkeypatch):
    """When /media/reup/output1 is unplugged/unhealthy but output2 is healthy, use output2."""
    monkeypatch.delenv("SEVER_OUTPUT_DIR", raising=False)
    monkeypatch.delenv("SEVER_SPILLOVER_DIR", raising=False)
    monkeypatch.setattr("sever.config.static.is_disk_healthy", lambda p: Path(p) == Path("/media/reup/output2"))
    assert get_output_dir() == Path("/media/reup/output2")
    assert get_spillover_dir() == get_default_fallback_output_dir()


def test_output_dir_fallback_when_both_unplugged(monkeypatch):
    """When both /media/reup/output1 and output2 are unplugged/unhealthy, fall back to repo output."""
    monkeypatch.delenv("SEVER_OUTPUT_DIR", raising=False)
    monkeypatch.delenv("SEVER_SPILLOVER_DIR", raising=False)
    monkeypatch.setattr("sever.config.static.is_disk_healthy", lambda p: False)
    fallback = get_output_dir()
    assert fallback == Path(get_project_root() / "output")


def test_allocate_job_output_dir_falls_back_to_repo_when_both_disks_fail(monkeypatch, tmp_path):
    primary_root = tmp_path / "primary_output"
    spillover_root = tmp_path / "spillover_output"
    fallback_root = tmp_path / "repo_output"

    monkeypatch.setattr("sever.config.static.get_output_dir", lambda: primary_root)
    monkeypatch.setattr("sever.config.static.get_spillover_dir", lambda: spillover_root)
    monkeypatch.setattr("sever.config.static.get_default_fallback_output_dir", lambda: fallback_root)

    # Both primary and spillover are unhealthy/unplugged
    def fake_healthy(path):
        return Path(path) == fallback_root

    monkeypatch.setattr("sever.config.static.is_disk_healthy", fake_healthy)

    allocated = allocate_job_output_dir("job_both_disks_dead")
    assert allocated == fallback_root / "job_both_disks_dead"
    assert allocated.exists()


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

        # 1. When primary disk is full (>= 95%)
        with patch("sever.config.static.is_disk_full", side_effect=lambda p=None, threshold=None: p == primary_root or p is None):
            allocated = allocate_job_output_dir("job_spillover_1")
            if os.name != "nt":
                assert allocated == primary_root / "job_spillover_1"
                assert allocated.is_symlink()
                assert allocated.resolve() == (spillover_root / "job_spillover_1").resolve()
                assert (spillover_root / "job_spillover_1").is_dir()
            else:
                assert allocated.exists()

        # 2. Writing file into allocated path writes to spillover
        test_file = allocated / "video.mp4"
        test_file.write_text("dummy content")
        assert test_file.read_text() == "dummy content"

        # 3. ArtifactService lists artifact through symlink (on Linux)
        if os.name != "nt":
            assert (spillover_root / "job_spillover_1" / "video.mp4").read_text() == "dummy content"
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
