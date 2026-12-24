"""Verify files against a v_current_artifacts JSONL export. Read-only; never deletes files."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from python_worker_sdk.media_paths import _ATTEMPT, _checked_path, _configured_root
from python_worker_sdk.models import PermanentTaskError

_KEY = re.compile(_ATTEMPT.pattern.replace(r"\.mp4", r"\.(?:mp4|wav|jpg)"))


def verify(root, records):
    root = _configured_root(root)
    seen = set()
    issues = []
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("invalid artifact record")
        path, size, digest = (record.get(k) for k in ("path", "size_bytes", "sha256"))
        if (not isinstance(path, str) or not _KEY.fullmatch(path) or path in seen
                or type(size) is not int or not 1 <= size <= 8 * 1024**3
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("invalid or duplicate artifact record")
        seen.add(path)
        issue = None
        try:
            file = _checked_path(root, path.split("/"))
            if file.stat().st_size != size:
                issue = "size"
            else:
                with file.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        issue = "checksum"
        except PermanentTaskError as exc:
            issue = "missing" if str(exc) == "required local file or directory missing" else "unsafe"
        except OSError:
            issue = "unreadable"
        if issue:
            issues.append({"path": path, "issue": issue})
    return issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--expect-count", type=int, required=True)
    args = parser.parse_args()
    try:
        if args.expect_count < 1:
            raise ValueError("expected count must be positive")
        with args.manifest.open(encoding="utf-8") as lines:
            records = []
            for line in lines:
                if len(records) >= args.expect_count or len(line) > 1024:
                    raise ValueError("manifest record limit exceeded")
                records.append(json.loads(line))
        if len(records) != args.expect_count:
            raise ValueError("manifest count does not match DB snapshot")
        issues = verify(args.root, records)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps({"checked": len(records), "issues": issues}))
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
