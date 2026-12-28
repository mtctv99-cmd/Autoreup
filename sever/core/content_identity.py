"""Versioned deterministic stage identities based on actual content.

Callers must include every effective model/configuration setting in config.
Missing files fail closed; filesystem timestamps never establish identity.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable

IDENTITY_VERSION = 1


def file_digest(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def content_fingerprint(stage: str, *, inputs: Any, config: Any = None,
                        files: Iterable[str | Path] = ()) -> str:
    payload = {"version": IDENTITY_VERSION, "stage": stage,
               "inputs": inputs, "config": config,
               "files": [file_digest(path) for path in files]}
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return f"v{IDENTITY_VERSION}:" + hashlib.sha256(encoded).hexdigest()


def identity_matches(stored: str | None, expected: str) -> bool:
    """Legacy/unversioned metadata never authorizes reuse."""
    return bool(stored and stored.startswith(f"v{IDENTITY_VERSION}:") and stored == expected)
