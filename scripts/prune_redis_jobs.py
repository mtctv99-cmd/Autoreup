#!/usr/bin/env python3
"""Bảo trì Redis an toàn: quét và UNLINK theo batch các job đã kết thúc cũ.

Mặc định chạy ở chế độ ``--dry-run`` (chỉ thống kê, không xóa). Truyền ``--apply``
để thực hiện ``UNLINK`` không chặn Redis và dọn chỉ mục ``jobs:all`` / ``series:*``.
"""

from __future__ import annotations

import argparse
import os
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

PROTECTED_JOB_STATUSES = frozenset({
    "running",
    "pending",
    "waiting_retry",
    "interrupted",
    "ready_for_upload",
    "uploading",
})
DEFAULT_PRUNE_STATUSES = ("uploaded", "completed", "cancelled", "failed")


def _decode(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _parse_iso_dt(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _latest_job_timestamp(fields: dict[str, str]) -> datetime | None:
    timestamps: list[datetime] = []
    for name in ("updated_at", "completed_at", "created_at"):
        dt = _parse_iso_dt(fields.get(name, ""))
        if dt is not None:
            timestamps.append(dt)
    return max(timestamps) if timestamps else None


@dataclass
class PruneReport:
    scanned_keys: int = 0
    root_jobs: int = 0
    prunable_jobs: int = 0
    pruned_keys: int = 0
    skipped_active: int = 0
    skipped_protected: int = 0
    skipped_recent: int = 0
    skipped_undated: int = 0
    apply: bool = False
    status_counts: dict[str, int] = field(default_factory=dict)


def prune_redis_jobs(
    client: Any,
    *,
    statuses: tuple[str, ...] = DEFAULT_PRUNE_STATUSES,
    min_age_days: float = 7.0,
    batch_size: int = 500,
    apply: bool = False,
    include_undated: bool = False,
    sleep_seconds: float = 0.01,
    now: datetime | None = None,
) -> PruneReport:
    """Quét key ``job:*`` một lượt và xóa an toàn các job kết thúc đủ cũ."""
    allowed_statuses = {s.strip().lower() for s in statuses if s.strip()} - PROTECTED_JOB_STATUSES
    current_now = now or datetime.now(tz=timezone.utc)
    cutoff = current_now - timedelta(days=max(0.0, float(min_age_days)))

    active_ids: set[str] = set()
    for active_key in ("jobs:active", "pipeline:active_jobs"):
        for member in client.smembers(active_key) or ():
            decoded = _decode(member).strip()
            if decoded:
                active_ids.add(decoded)

    root_job_ids: list[str] = []
    children_by_job: dict[str, list[str]] = defaultdict(list)
    scanned_keys = 0

    cursor: int | str = 0
    while True:
        cursor, batch = client.scan(cursor=cursor, match="job:*", count=1000)
        for raw_key in batch:
            key = _decode(raw_key)
            scanned_keys += 1
            parts = key.split(":", 2)
            if len(parts) < 2 or not parts[1]:
                continue
            job_id = parts[1]
            if len(parts) == 2:
                root_job_ids.append(job_id)
            else:
                children_by_job[job_id].append(key)
        if cursor in (0, "0"):
            break

    status_counter: Counter[str] = Counter()
    prunable_jobs: list[tuple[str, str]] = []
    keys_to_unlink: list[str] = []
    skipped_active = 0
    skipped_protected = 0
    skipped_recent = 0
    skipped_undated = 0

    meta_batch = 200
    for idx in range(0, len(root_job_ids), meta_batch):
        chunk = root_job_ids[idx : idx + meta_batch]
        pipe = client.pipeline(transaction=False)
        for jid in chunk:
            pipe.hmget(f"job:{jid}", "status", "updated_at", "completed_at", "created_at", "series_key")
        results = pipe.execute()

        for jid, row in zip(chunk, results):
            vals = [_decode(v) for v in (row or [])]
            while len(vals) < 5:
                vals.append("")
            status, updated_at, completed_at, created_at, series_key = vals
            norm_status = status.strip().lower() or "<empty>"
            status_counter[norm_status] += 1

            if jid in active_ids:
                skipped_active += 1
                continue
            if norm_status in PROTECTED_JOB_STATUSES or norm_status not in allowed_statuses:
                skipped_protected += 1
                continue

            if min_age_days > 0:
                latest_dt = _latest_job_timestamp(
                    {
                        "updated_at": updated_at,
                        "completed_at": completed_at,
                        "created_at": created_at,
                    }
                )
                if latest_dt is None:
                    if not include_undated:
                        skipped_undated += 1
                        continue
                elif latest_dt > cutoff:
                    skipped_recent += 1
                    continue

            prunable_jobs.append((jid, series_key.strip()))
            keys_to_unlink.append(f"job:{jid}")
            keys_to_unlink.extend(children_by_job.get(jid, ()))

    pruned_keys = len(keys_to_unlink)
    if apply and keys_to_unlink:
        step = max(1, int(batch_size))
        for idx in range(0, len(keys_to_unlink), step):
            batch_keys = keys_to_unlink[idx : idx + step]
            unlink_fn = getattr(client, "unlink", None)
            if unlink_fn is not None:
                unlink_fn(*batch_keys)
            else:
                client.delete(*batch_keys)
            if sleep_seconds > 0:
                time.sleep(sleep_seconds)

        job_id_list = [jid for jid, _ in prunable_jobs]
        for idx in range(0, len(job_id_list), step):
            client.srem("jobs:all", *job_id_list[idx : idx + step])

        series_pairs = [(jid, skey) for jid, skey in prunable_jobs if skey]
        for idx in range(0, len(series_pairs), step):
            pipe = client.pipeline(transaction=False)
            for jid, skey in series_pairs[idx : idx + step]:
                pipe.zrem(f"series:{skey}:episodes", jid)
            pipe.execute()

    return PruneReport(
        scanned_keys=scanned_keys,
        root_jobs=len(root_job_ids),
        prunable_jobs=len(prunable_jobs),
        pruned_keys=pruned_keys,
        skipped_active=skipped_active,
        skipped_protected=skipped_protected,
        skipped_recent=skipped_recent,
        skipped_undated=skipped_undated,
        apply=apply,
        status_counts=dict(status_counter),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dọn dẹp an toàn các key job:* kết thúc cũ trong Redis.")
    parser.add_argument(
        "--redis-url",
        default=os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0"),
        help="URL kết nối Redis (mặc định lấy REDIS_URL hoặc redis://127.0.0.1:6379/0)",
    )
    parser.add_argument(
        "--statuses",
        default=",".join(DEFAULT_PRUNE_STATUSES),
        help="Danh sách trạng thái kết thúc được phép xóa, cách nhau bằng dấu phẩy",
    )
    parser.add_argument("--min-age-days", type=float, default=7.0, help="Tuổi tối thiểu (ngày) của job được phép xóa")
    parser.add_argument("--batch-size", type=int, default=500, help="Số key mỗi đợt UNLINK")
    parser.add_argument("--include-undated", action="store_true", help="Cho phép xóa job kết thúc không có timestamp")
    parser.add_argument("--dry-run", action="store_true", help="Chỉ mô phỏng và thống kê (mặc định)")
    parser.add_argument("--apply", action="store_true", help="Thực sự UNLINK các key đủ điều kiện")
    args = parser.parse_args(argv)

    import redis

    client = redis.from_url(args.redis_url, decode_responses=False)
    statuses = tuple(s.strip() for s in args.statuses.split(",") if s.strip())
    report = prune_redis_jobs(
        client,
        statuses=statuses,
        min_age_days=args.min_age_days,
        batch_size=args.batch_size,
        apply=bool(args.apply and not args.dry_run),
        include_undated=args.include_undated,
    )
    mode = "APPLY" if report.apply else "DRY-RUN"
    print(f"[{mode}] scanned_keys={report.scanned_keys} root_jobs={report.root_jobs}")
    print(f"[{mode}] status_counts={report.status_counts}")
    print(
        f"[{mode}] prunable_jobs={report.prunable_jobs} pruned_keys={report.pruned_keys} "
        f"skipped_active={report.skipped_active} skipped_protected={report.skipped_protected} "
        f"skipped_recent={report.skipped_recent} skipped_undated={report.skipped_undated}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
