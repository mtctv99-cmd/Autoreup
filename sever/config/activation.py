"""Config activation storage, rollback/version persistence, and audit emission.

Implements the declared config policy contract for activation storage,
rollback expectations, and audit records for system, runtime_control,
and business_profile config classes.

Usage::

    from sever.config.activation import (
        activate_config,
        rollback_config,
        get_active_config,
        get_config_history,
        emit_config_audit,
    )
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from sever.config.runtime_settings import (
    ConfigClass,
    get_config_policy,
)

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DATA_DIR = _PROJECT_ROOT / "data"
_CONFIG_DIR = _DATA_DIR / "config"
_CONFIG_DIR_INITIALIZED = False

_CONFIG_HISTORY_PATH = _CONFIG_DIR / "config_history.json"
_CONFIG_ACTIVE_PATH = _CONFIG_DIR / "config_active.json"


def _ensure_config_dir() -> None:
    """Lazy-init config directory on first use instead of at import time."""
    global _CONFIG_DIR_INITIALIZED
    if not _CONFIG_DIR_INITIALIZED:
        try:
            _CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            logger.warning("cannot create config dir %s (permission denied)", _CONFIG_DIR)
        _CONFIG_DIR_INITIALIZED = True
_MAX_HISTORY_ENTRIES = 10


class ConfigChangeType(str, Enum):
    SYSTEM = "system"
    RUNTIME_CONTROL = "runtime_control"
    BUSINESS_PROFILE = "business_profile"
    FULL_RELOAD = "full_reload"


@dataclass(frozen=True)
class ConfigActivationRecord:
    version_id: str
    activated_at: float
    config_class: str
    source: str
    snapshot: dict[str, Any]
    schema_version: int = 1
    checksum: str = ""
    actor: str = "unknown"
    reason: str = "not specified"


@dataclass
class ConfigVersionHistory:
    entries: list[ConfigActivationRecord] = field(default_factory=list)
    max_entries: int = _MAX_HISTORY_ENTRIES


def get_config_history_path() -> Path:
    raw_path = os.getenv("SEVER_CONFIG_HISTORY")
    return Path(raw_path) if raw_path else _CONFIG_HISTORY_PATH


def get_config_active_path() -> Path:
    raw_path = os.getenv("SEVER_CONFIG_ACTIVE")
    return Path(raw_path) if raw_path else _CONFIG_ACTIVE_PATH


def _snapshot_checksum(snapshot: dict[str, Any]) -> str:
    payload = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(payload.encode()).hexdigest()}"


def _load_history() -> ConfigVersionHistory:
    _ensure_config_dir()
    path = get_config_history_path()
    if not path.exists():
        return ConfigVersionHistory()
    try:
        data = json.loads(path.read_text())
        entries = []
        for e in data.get("entries", []):
            snapshot = e["snapshot"]
            entries.append(
                ConfigActivationRecord(
                    version_id=e["version_id"],
                    activated_at=e["activated_at"],
                    config_class=e["config_class"],
                    source=e["source"],
                    snapshot=snapshot,
                    schema_version=e.get("schema_version", 1),
                    checksum=e.get("checksum") or _snapshot_checksum(snapshot),
                    actor=e.get("actor", "unknown"),
                    reason=e.get("reason", "not specified"),
                )
            )
        return ConfigVersionHistory(entries=entries, max_entries=data.get("max_entries", _MAX_HISTORY_ENTRIES))
    except Exception as exc:
        logger.warning("config history unreadable: %s — starting fresh", exc)
        return ConfigVersionHistory()


def _save_history(history: ConfigVersionHistory) -> None:
    data = {
        "entries": [
            {
                "version_id": e.version_id,
                "activated_at": e.activated_at,
                "config_class": e.config_class,
                "source": e.source,
                "snapshot": e.snapshot,
                "schema_version": e.schema_version,
                "checksum": e.checksum or _snapshot_checksum(e.snapshot),
                "actor": e.actor,
                "reason": e.reason,
            }
            for e in history.entries
        ],
        "max_entries": history.max_entries,
    }
    try:
        path = get_config_history_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2))
    except Exception as exc:
        logger.error("failed to write config history: %s", exc)


def _load_active() -> dict[str, Any] | None:
    _ensure_config_dir()
    path = get_config_active_path()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except Exception as exc:
        logger.warning("config active state unreadable: %s", exc)
        return None


def _save_active(active: dict[str, Any]) -> None:
    try:
        path = get_config_active_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(active, indent=2))
    except Exception as exc:
        logger.error("failed to write config active state: %s", exc)


def activate_config(
    config_class: ConfigClass | str,
    snapshot: dict[str, Any],
    source: str = "unknown",
    *,
    schema_version: int = 1,
    actor: str = "unknown",
    reason: str = "not specified",
) -> ConfigActivationRecord:
    """Record a config activation and persist to history.

    Args:
        config_class: Which config class is being activated.
        snapshot: The activated config snapshot.
        source: Where the config came from (e.g. "file", "env", "api").

    Returns:
        The activation record that was created.
    """
    now = time.time()
    class_name = config_class.value if isinstance(config_class, ConfigClass) else str(config_class)
    version_id = f"{class_name}-{time.time_ns()}"
    record = ConfigActivationRecord(
        version_id=version_id,
        activated_at=now,
        config_class=class_name,
        source=source,
        snapshot=snapshot,
        schema_version=schema_version,
        checksum=_snapshot_checksum(snapshot),
        actor=actor,
        reason=reason,
    )

    history = _load_history()
    history.entries.insert(0, record)
    if len(history.entries) > history.max_entries:
        history.entries = history.entries[: history.max_entries]
    _save_history(history)

    active = _load_active() or {}
    active[record.config_class] = {
        "version_id": record.version_id,
        "activated_at": record.activated_at,
        "source": record.source,
        "schema_version": record.schema_version,
        "checksum": record.checksum,
        "actor": record.actor,
        "reason": record.reason,
    }
    _save_active(active)

    logger.info(
        "config activated: class=%s version=%s source=%s",
        record.config_class,
        record.version_id,
        record.source,
    )
    emit_config_audit("activated", config_class, record.version_id, source)
    return record


def rollback_config(
    config_class: ConfigClass | str,
    target_version_id: str | None = None,
) -> ConfigActivationRecord | None:
    """Rollback to a previous config version or the most recent before current.

    Args:
        config_class: Which config class to rollback.
        target_version_id: Specific version to rollback to. If None, rolls back
            to the previous entry in history.

    Returns:
        The activation record for the rollback target, or None if no history.
    """
    history = _load_history()
    class_name = config_class.value if isinstance(config_class, ConfigClass) else str(config_class)

    class_entries = [e for e in history.entries if e.config_class == class_name]
    if not class_entries:
        logger.warning("config rollback: no history for class=%s", class_name)
        return None

    if target_version_id:
        target = next((e for e in class_entries if e.version_id == target_version_id), None)
    else:
        current_active = _load_active() or {}
        current = current_active.get(class_name, {}).get("version_id")
        current_idx = next((i for i, e in enumerate(class_entries) if e.version_id == current), None)
        if current_idx is None or current_idx + 1 >= len(class_entries):
            return None
        target = class_entries[current_idx + 1]

    if target is None:
        return None

    activate_config(
        config_class,
        target.snapshot,
        f"rollback:{target.version_id}",
        schema_version=target.schema_version,
        actor="rollback",
        reason="config_rollback",
    )
    emit_config_audit("rollback", config_class, target.version_id, target.source)
    return target


def get_active_config(config_class: ConfigClass | str) -> dict[str, Any] | None:
    """Get the currently active config for a class.

    Returns:
        The snapshot from the most recent activation, or None.
    """
    history = _load_history()
    class_name = config_class.value if isinstance(config_class, ConfigClass) else str(config_class)
    for entry in history.entries:
        if entry.config_class == class_name:
            return entry.snapshot
    return None


def get_config_history(
    config_class: ConfigClass | str | None = None,
    limit: int = 10,
) -> list[ConfigActivationRecord]:
    """Get config activation history.

    Args:
        config_class: Filter by specific class, or None for all classes.
        limit: Maximum entries to return.

    Returns:
        List of activation records, newest first.
    """
    history = _load_history()
    entries = history.entries
    if config_class is not None:
        class_name = config_class.value if isinstance(config_class, ConfigClass) else str(config_class)
        entries = [e for e in entries if e.config_class == class_name]
    return entries[:limit]


def emit_config_audit(
    action: str,
    config_class: ConfigClass | str,
    version_id: str,
    source: str,
) -> None:
    """Emit a config audit record.

    Args:
        action: The action performed (e.g. "activated", "rollback").
        config_class: Which config class was affected.
        version_id: The version identifier.
        source: Where the config came from.
    """
    class_name = config_class.value if isinstance(config_class, ConfigClass) else str(config_class)
    policy = get_config_policy(config_class)
    logger.info(
        "config audit: action=%s class=%s version=%s source=%s policy=%s",
        action,
        class_name,
        version_id,
        source,
        policy.rollback_expectation,
    )