from pathlib import Path
from unittest.mock import AsyncMock
import pytest
from sever.workers.overlay_chunk_worker import OverlayChunkWorker
from sever.workers.job_init_worker import ensure_once_subtitle_erase

@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["keep", "boxblur"])
async def test_policy_preserves_original_without_erase(tmp_path, policy):
    source = tmp_path / "original.mp4"
    source.write_bytes(b"original")
    board = AsyncMock()
    result = await ensure_once_subtitle_erase(board, "job", {"subtitle_policy": policy}, str(source))
    assert result == str(source)
    fields = board.set_job_fields.call_args.args[1]
    assert fields["subtitle_source_path"] == str(source)
    assert fields["subtitle_erase_done"] == "false"

def test_keep_strips_subtitle_regions_only():
    cfg = {"zoom": 1.3, "crop_w": 960, "crop_h": 540, "blur_regions": [{"label": "subtitle"}, {"x": 1}, {"label": "logo"}]}
    kept = OverlayChunkWorker._apply_subtitle_policy(cfg, "keep")
    assert kept["blur_regions"] == [{"label": "logo"}]
    assert kept["zoom"] == 1.0
    assert "crop_w" not in kept and "crop_h" not in kept
    assert len(cfg["blur_regions"]) == 3

def test_boxblur_forces_subtitle_mode_and_keeps_logo():
    cfg = {"blur_regions": [{"label": "subtitle", "mode": "telea", "inpaint_mode": "telea"}, {"label": "logo", "mode": "delogo"}]}
    result = OverlayChunkWorker._apply_subtitle_policy(cfg, "boxblur")
    assert result["blur_regions"][0]["mode"] == "boxblur"
    assert result["blur_regions"][0]["inpaint_mode"] == "boxblur"
    assert result["blur_regions"][1]["mode"] == "delogo"

def test_legacy_config_unchanged():
    cfg = {"remove_sub": True}
    assert OverlayChunkWorker._apply_subtitle_policy(cfg, None) is cfg
