from __future__ import annotations

import os
from pathlib import Path
from typing import List, Dict, Any, Optional

from sever.config.static import get_output_dir

class ArtifactService:
    """Service for browsing and managing job artifacts (output files)."""

    def __init__(self, output_root: Optional[Path] = None):
        self.output_root = output_root or get_output_dir()

    def list_job_artifacts(self, job_id: str) -> List[Dict[str, Any]]:
        """List all files in the output directory for a specific job."""
        job_dir = self.output_root / job_id
        if not job_dir.exists() or not job_dir.is_dir():
            # Fallback: check if job_id is used as a prefix in the output root
            # some workers might not use subfolders
            return self._scan_dir(self.output_root, prefix=job_id)

        return self._scan_dir(job_dir)

    def _scan_dir(self, directory: Path, prefix: Optional[str] = None) -> List[Dict[str, Any]]:
        artifacts = []
        try:
            for root, dirs, files in os.walk(directory, followlinks=True):
                for file in files:
                    if prefix and not file.startswith(prefix):
                        continue
                        
                    file_path = Path(root) / file
                    rel_path = file_path.relative_to(self.output_root)
                    
                    stat = file_path.stat()
                    artifacts.append({
                        "name": file,
                        "path": str(rel_path),
                        "size": stat.st_size,
                        "mtime": stat.st_mtime,
                        "type": self._guess_type(file)
                    })
        except Exception:
            pass
        return sorted(artifacts, key=lambda x: x["mtime"], reverse=True)

    def _guess_type(self, filename: str) -> str:
        ext = filename.split(".")[-1].lower() if "." in filename else ""
        if ext in ("mp4", "mkv", "avi", "mov"):
            return "video"
        if ext in ("mp3", "wav", "m4a"):
            return "audio"
        if ext in ("json", "txt", "log"):
            return "text"
        if ext in ("jpg", "png", "webp"):
            return "image"
        return "file"

    def get_artifact_path(self, relative_path: str) -> Path:
        """Resolve a relative path to a safe absolute path within output_root or spillover_root."""
        # Prevent directory traversal
        safe_path = os.path.normpath(relative_path).lstrip(os.sep)
        abs_path = (self.output_root / safe_path).resolve()
        
        from sever.config.static import get_spillover_dir
        allowed_roots = [
            self.output_root.resolve(),
            Path(get_spillover_dir()).resolve(),
            Path("/media/reup/output1").resolve(),
            Path("/media/reup/output2").resolve(),
        ]
        is_safe = any(abs_path.is_relative_to(root) for root in allowed_roots)
        if not is_safe:
            raise ValueError("Insecure artifact path")

        return abs_path
