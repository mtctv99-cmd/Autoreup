"""STT Service — xử lý các thao tác liên quan đến STT results."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import List, Dict, Any

logger = logging.getLogger(__name__)


class STTService:
    """Service xử lý lưu trữ và truy xuất STT results."""

    async def save_segments_to_file(
        self,
        segments: List[Dict[str, Any]],
        output_dir: str,
        chunk_index: int,
    ) -> Path:
        """Lưu segments vào file JSONL.

        Args:
            segments: Danh sách các segment dict
            output_dir: Thư mục output của job
            chunk_index: Chỉ số chunk

        Returns:
            Path đến file đã lưu
        """
        stt_dir = Path(output_dir) / "stt"
        stt_dir.mkdir(parents=True, exist_ok=True)

        stt_file = stt_dir / f"chunk_{chunk_index}_segments.jsonl"
        with stt_file.open("w", encoding="utf-8") as f:
            for seg in segments:
                f.write(json.dumps(seg, ensure_ascii=False) + "\n")

        logger.debug("STTService: saved %d segments to %s", len(segments), stt_file)
        return stt_file

    async def read_segments_from_file(
        self,
        output_dir: str,
        chunk_index: int,
    ) -> List[Dict[str, Any]]:
        """Đọc segments từ file JSONL.

        Args:
            output_dir: Thư mục output của job
            chunk_index: Chỉ số chunk

        Returns:
            Danh sách các segment dict
        """
        stt_file = Path(output_dir) / "stt" / f"chunk_{chunk_index}_segments.jsonl"
        if not stt_file.exists():
            logger.warning("STTService: file not found %s", stt_file)
            return []

        segments = []
        with stt_file.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    segments.append(json.loads(line))

        return segments
