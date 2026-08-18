from __future__ import annotations

import subprocess
from unittest.mock import patch

import pytest

from sever.core.hwaccel import (
    HWAccelConfig,
    build_encode_flags,
    detect_hwaccel,
    normalize_preset,
)


@pytest.fixture(autouse=True)
def clear_hwaccel_cache():
    detect_hwaccel.cache_clear()


def _probe_result(encoder: str) -> bool:
    return encoder == "h264_nvenc"


def test_detect_hwaccel_off_returns_cpu() -> None:
    config = detect_hwaccel("ffmpeg", mode="off")
    assert config == HWAccelConfig.cpu()


def test_detect_hwaccel_auto_prefers_nvenc() -> None:
    # NVENC takes priority in auto mode when available.
    with patch.object(subprocess, "run", side_effect=lambda *a, **k: type("R", (), {"returncode": 0})()):
        config = detect_hwaccel("ffmpeg", mode="auto")
    assert config.encoder == "h264_nvenc"
    assert config.use_gpu is True
    assert config.pre_flags == ()


def test_detect_hwaccel_auto_falls_back_to_qsv_then_vaapi() -> None:
    def fake_run_qsv(cmd, capture_output=False, timeout=None):
        encoder = cmd[cmd.index("-c:v") + 1]
        return type("R", (), {"returncode": int(encoder == "h264_nvenc")})()

    with patch.object(subprocess, "run", side_effect=fake_run_qsv):
        config = detect_hwaccel("ffmpeg", mode="auto")
    assert config.encoder == "h264_qsv"
    assert config.use_gpu is True
    assert config.pre_flags[:2] == ("-init_hw_device", "qsv=hw")

    detect_hwaccel.cache_clear()

    def fake_run_vaapi(cmd, capture_output=False, timeout=None):
        encoder = cmd[cmd.index("-c:v") + 1]
        return type("R", (), {"returncode": int(encoder in ("h264_nvenc", "h264_qsv"))})()

    with patch.object(subprocess, "run", side_effect=fake_run_vaapi):
        config = detect_hwaccel("ffmpeg", mode="auto")
    assert config.encoder == "h264_vaapi"
    assert config.use_gpu is True


def test_detect_hwaccel_nvenc_explicit_mode() -> None:
    probes: list[str] = []

    def fake_run(cmd, capture_output=False, timeout=None):
        probes.append(cmd[cmd.index("-c:v") + 1])
        return type("R", (), {"returncode": 1})()

    with patch.object(subprocess, "run", side_effect=fake_run):
        config = detect_hwaccel("ffmpeg", mode="nvenc")
    assert config == HWAccelConfig.cpu()
    assert probes == ["h264_nvenc"]


def test_detect_hwaccel_falls_back_to_cpu_when_no_hardware_encoder() -> None:
    with patch.object(subprocess, "run", side_effect=lambda *a, **k: type("R", (), {"returncode": 1})()):
        config = detect_hwaccel("ffmpeg", mode="auto")
    assert config == HWAccelConfig.cpu()


def test_detect_hwaccel_mode_qsv_restricts_probe_order() -> None:
    probes: list[str] = []

    def fake_run(cmd, capture_output=False, timeout=None):
        probes.append(cmd[cmd.index("-c:v") + 1])
        return type("R", (), {"returncode": 1})()

    with patch.object(subprocess, "run", side_effect=fake_run):
        config = detect_hwaccel("ffmpeg", mode="qsv")
    assert config == HWAccelConfig.cpu()
    assert probes == ["h264_qsv"]


def test_qsv_config_injects_device_flags_and_hwupload() -> None:
    config = HWAccelConfig.for_encoder("h264_qsv")
    assert config.pre_flags[:2] == ("-init_hw_device", "qsv=hw")
    assert config.filter_suffix == ",format=nv12,hwupload"


def test_vaapi_config_injects_device_flags_and_hwupload() -> None:
    config = HWAccelConfig.for_encoder("h264_vaapi")
    assert "-init_hw_device" in config.pre_flags
    assert config.filter_suffix == ",format=nv12,hwupload"


def test_build_encode_flags_per_encoder() -> None:
    assert build_encode_flags("h264_nvenc", "p4", "26") == (
        "-preset", "p4",
        "-rc:v", "vbr",
        "-cq", "26",
        "-b:v", "0",
        "-spatial-aq", "1",
        "-temporal-aq", "1",
    )
    assert build_encode_flags("h264_qsv", "veryfast", "26") == ("-preset", "veryfast", "-global_quality", "26")
    assert build_encode_flags("h264_vaapi", "veryfast", "26") == ("-preset", "veryfast", "-global_quality", "26")
    assert build_encode_flags("libx264", "veryfast", "26") == (
        "-preset", "veryfast",
        "-crf", "26",
        "-tune", "fastdecode",
        "-threads", "0",
    )


def test_normalize_preset_maps_nvenc_names_for_software_encoders() -> None:
    assert normalize_preset("h264_nvenc", "p4") == "p4"
    assert normalize_preset("h264_nvenc", "p1") == "p1"
    assert normalize_preset("h264_nvenc", "medium") == "p4"
    assert normalize_preset("libx264", "p4") == "veryfast"
    assert normalize_preset("libx264", "medium") == "medium"
    assert normalize_preset("libx264", "unknown") == "veryfast"
    assert normalize_preset("h264_qsv", "p7") == "slower"
    assert normalize_preset("h264_vaapi", "medium") == "medium"

