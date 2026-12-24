"""Local workspace and attempt path validation shared by media tools."""
from __future__ import annotations

import re
import stat
from pathlib import Path

from .models import ClaimedTask, PermanentTaskError

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_UINT = r"(?:0|[1-9][0-9]{0,19})"
_ATTEMPT = re.compile(rf"attempts/{_UINT}/{_UINT}/{_UUID}/output\.mp4")


def _checked_path(root: Path, parts: list[str], *, create: bool = False) -> Path:
    """Reject links/reparse points and non-regular files before FFmpeg sees a path."""
    path = root
    for index, part in enumerate(parts):
        path /= part
        leaf = index == len(parts) - 1
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not create:
                raise PermanentTaskError("required local file or directory missing") from None
            if leaf:
                break
            try:
                path.mkdir()
            except FileExistsError:
                pass
            info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermanentTaskError("links and reparse points are not allowed")
        if leaf and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise PermanentTaskError("expected a regular single-link file")
        if not leaf and not stat.S_ISDIR(info.st_mode):
            raise PermanentTaskError("expected a regular directory")
    return path


def _configured_root(value: str | Path, *, create: bool = False) -> Path:
    path = Path(value)
    if str(path).startswith(("//", "\\\\")):
        raise ValueError("use a local directory, not a UNC/device path")
    path = path.resolve()
    if str(path).startswith(("//", "\\\\")):
        raise ValueError("resolved directory must be local")
    if create:
        path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise ValueError("local directory does not exist")
    return path


def _source_parts(path: str) -> list[str]:
    parts = path.split("/")
    if (len(path) > 512 or not path.lower().endswith(".mp4")
            or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", part) or part.endswith(".")
                   or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", part.split(".")[0], re.I)
                   for part in parts)):
        raise ValueError("source path must be a safe relative MP4 path")
    return parts


def _attempt_path(task: ClaimedTask) -> str:
    if (any(type(n) is not int or not 0 <= n < 2**64 for n in (task.task_id, task.task_revision))
            or not isinstance(task.lease_id, str) or not re.fullmatch(_UUID, task.lease_id)):
        raise PermanentTaskError("invalid task attempt identity")
    return f"attempts/{task.task_id}/{task.task_revision}/{task.lease_id}/output.mp4"
