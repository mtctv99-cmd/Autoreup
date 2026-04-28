import logging
import uuid
from abc import ABC, abstractmethod
from typing import Optional


class BaseDownloadStrategy(ABC):
    def __init__(self, project_root: str, share_dir: str, logger: logging.Logger = None):
        self.project_root = project_root
        self.share_dir = share_dir
        self.logger = logger or logging.getLogger(self.__class__.__name__)
        self.worker_id = f"{self.__class__.__name__}_{str(uuid.uuid4().hex)[:8]}"

    @abstractmethod
    async def download(self, video_url: str, output_dir: str, **kwargs) -> Optional[str]:
        """
        Download video from URL to output_dir.

        Args:
            video_url: URL of the video to download
            output_dir: Directory to save the downloaded video
            **kwargs: Additional arguments specific to the strategy (e.g. estimated_duration)

        Returns:
            Path to the downloaded video file, or None if failed.
        """
        pass

    def get_ffmpeg_path(self) -> str:
        """Resolve ffmpeg executable path compatible with Linux/Windows"""
        import os
        import platform
        import shutil

        is_windows = platform.system() == "Windows"
        exe_ext = ".exe" if is_windows else ""

        # 1. Check bin/ffmpeg relative to project root
        bin_path = os.path.join(self.project_root, "bin", f"ffmpeg{exe_ext}")
        if os.path.exists(bin_path):
            return bin_path

        # 2. Check system PATH
        system_path = shutil.which("ffmpeg")
        if system_path:
            return system_path

        return f"ffmpeg{exe_ext}"
