from __future__ import annotations

import asyncio
import logging
import shutil
import sys
from pathlib import Path

from sever.core.ffmpeg import FFmpegRunner

logger = logging.getLogger(__name__)


class VocalRemovalService:
    USE_DEMUCS = True

    def __init__(
        self,
        ffmpeg: FFmpegRunner | None = None,
        demucs_model: str = "htdemucs",
    ) -> None:
        self._ffmpeg = ffmpeg or FFmpegRunner()
        self._demucs_model = demucs_model

    async def remove_vocals(self, input_path: str, output_path: str) -> bool:
        try:
            Path(output_path).parent.mkdir(parents=True, exist_ok=True)

            if self.USE_DEMUCS:
                logger.info("vocal_removal: using demucs (%s) for %s", self._demucs_model, input_path)
                demucs_result = await self._remove_vocals_demucs(input_path, output_path)
                if demucs_result:
                    return True
                logger.warning("vocal_removal: demucs failed for %s, falling back to ffmpeg pan filter", input_path)
                return await self._remove_vocals_ffmpeg(input_path, output_path)
            else:
                logger.info("vocal_removal: using ffmpeg pan filter for %s", input_path)
                return await self._remove_vocals_ffmpeg(input_path, output_path)
        except Exception as exc:
            logger.error("vocal_removal: failed for %s: %s", input_path, exc)
            return False

    async def _remove_vocals_ffmpeg(self, input_path: str, output_path: str) -> bool:
        cmd = [
            self._ffmpeg.ffmpeg_path,
            "-hide_banner",
            "-y",
            "-i",
            input_path,
            "-map",
            "0:v:0",
            "-map",
            "[bg]",
            "-filter_complex",
            "[0:a]pan=stereo|c0=0.5*c0-0.5*c1|c1=0.5*c1-0.5*c0,volume=1.6[bg]",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            output_path,
        ]
        await self._ffmpeg._run_command(cmd, timeout=600)
        return True

    async def _remove_vocals_demucs(self, input_path: str, output_path: str) -> bool:
        input_path_obj = Path(input_path)
        demucs_out_dir = Path(output_path).parent / f".demucs_{input_path_obj.stem}"

        # Use a wrapper script that monkey-patches torchaudio.save to use soundfile
        # because torchaudio >= 2.9 requires torchcodec which needs system FFmpeg libs
        import os
        import tempfile

        wrapper_script = f'''
import sys
import os

# Monkey-patch torchaudio.save to use soundfile before importing demucs
import torch
import soundfile as sf
import torchaudio

def _save_soundfile(uri, src, sample_rate, channels_first=True, **kwargs):
    if channels_first and src.dim() == 2:
        src = src.T
    elif src.dim() == 1:
        src = src.unsqueeze(1) if not channels_first else src.unsqueeze(0).T
    sf.write(str(uri), src.numpy(), sample_rate)

torchaudio.save = _save_soundfile

# Now run demucs
from demucs.separate import main
sys.argv = ["demucs", "--two-stems", "vocals", "-o", {repr(str(demucs_out_dir))}, {repr(input_path)}]
main()
'''
        demucs_out_dir.parent.mkdir(parents=True, exist_ok=True)
        wrapper_file = tempfile.NamedTemporaryFile(mode='w', suffix='.py', delete=False, dir=str(demucs_out_dir.parent))
        wrapper_path = wrapper_file.name
        wrapper_file.write(wrapper_script)
        wrapper_file.close()

        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, wrapper_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                err_msg = stderr.decode(errors="replace").strip()
                logger.error("vocal_removal: demucs failed: %s", err_msg[-500:])
                return False
        finally:
            try:
                os.unlink(wrapper_path)
            except OSError:
                pass

        no_vocals_path = demucs_out_dir / self._demucs_model / input_path_obj.stem / "no_vocals.wav"
        if not no_vocals_path.exists():
            logger.error("vocal_removal: no_vocals.wav not found at %s", no_vocals_path)
            return False

        cmd = [
            self._ffmpeg.ffmpeg_path,
            "-hide_banner",
            "-y",
            "-i",
            input_path,
            "-i",
            str(no_vocals_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            "-shortest",
            output_path,
        ]
        try:
            await self._ffmpeg._run_command(cmd, timeout=600)
        except Exception:
            raise
        finally:
            if demucs_out_dir.exists():
                shutil.rmtree(demucs_out_dir)

        return True
