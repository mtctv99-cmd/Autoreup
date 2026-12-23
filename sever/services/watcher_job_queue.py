"""Atomic watcher lane reservation and job-init enqueue helpers."""

from __future__ import annotations

import json
from typing import Sequence

from sever.core.keys import job_key, queue_key


_RESERVE_POLICY_LANES = """
-- WATCHER_POLICY_LANE_RESERVATION_V1
local result = {'ok'}
local lane_count = #KEYS / 3
local ttl = ARGV[lane_count * 2 + 1]
local reservation_ttl = tonumber(ARGV[lane_count * 2 + 2] or '0')
for i = 1, lane_count do
    local current = redis.call('GET', KEYS[i])
    local current_targets = redis.call('GET', KEYS[lane_count + i])
    local active_alias = redis.call('GET', KEYS[lane_count * 2 + i])
    local requested_targets = ARGV[lane_count + i]
    if current and current_targets and current_targets ~= requested_targets then
        return {'conflict', tostring(i)}
    end
    if current and active_alias and current ~= active_alias then
        return {'conflict', tostring(i)}
    end
end
for i = 1, lane_count do
    local current = redis.call('GET', KEYS[i])
    local active_alias = redis.call('GET', KEYS[lane_count * 2 + i])
    local requested_targets = ARGV[lane_count + i]
    if not current then
        current = active_alias or ARGV[i]
        if reservation_ttl and reservation_ttl > 0 then
            redis.call('SET', KEYS[i], current, 'EX', reservation_ttl)
        else
            redis.call('SET', KEYS[i], current)
        end
    end
    if redis.call('EXISTS', KEYS[lane_count + i]) == 0 then
        if reservation_ttl and reservation_ttl > 0 then
            redis.call('SET', KEYS[lane_count + i], requested_targets, 'EX', reservation_ttl)
        else
            redis.call('SET', KEYS[lane_count + i], requested_targets)
        end
    elseif reservation_ttl and reservation_ttl > 0 then
        redis.call('EXPIRE', KEYS[lane_count + i], reservation_ttl)
    end
    if reservation_ttl and reservation_ttl > 0 then
        redis.call('EXPIRE', KEYS[i], reservation_ttl)
    end
    redis.call('SET', KEYS[lane_count * 2 + i], current, 'EX', ttl)
    result[i + 1] = current
end
return result
"""

_ENQUEUE_JOB_INIT_ONCE = """
-- WATCHER_JOB_INIT_ENQUEUE_ONCE_V1
if redis.call('EXISTS', KEYS[1]) == 0 then
    return redis.error_reply('watcher job hash must exist before enqueue')
end
if redis.call('HGET', KEYS[1], 'watcher_job_init_enqueued') == 'true' then
    return 0
end
redis.call('HSET', KEYS[1], 'watcher_job_init_enqueued', 'true')
local pushed = redis.pcall('RPUSH', KEYS[2], ARGV[1])
if type(pushed) == 'table' and pushed.err then
    redis.call('HDEL', KEYS[1], 'watcher_job_init_enqueued')
    return redis.error_reply(pushed.err)
end
return pushed
"""


async def reserve_policy_lane_ids(
    redis,
    reservation_keys: Sequence[str],
    active_alias_keys: Sequence[str],
    candidate_ids: Sequence[str],
    canonical_targets: Sequence[str],
    *,
    ttl_seconds: int = 86400,
    reservation_ttl_seconds: int | None = None,
) -> list[str]:
    """Atomically retain one stable ID per policy lane for retry recovery."""
    if not (len(reservation_keys) == len(active_alias_keys) == len(candidate_ids) == len(canonical_targets)):
        raise ValueError("Each policy lane requires an ID and canonical destination set")
    if not reservation_keys:
        return []
    lane_count = len(reservation_keys)
    raw = await redis.eval(
        _RESERVE_POLICY_LANES,
        lane_count * 3,
        *reservation_keys,
        *(f"{key}:targets" for key in reservation_keys),
        *active_alias_keys,
        *candidate_ids,
        *canonical_targets,
        str(ttl_seconds),
        str(reservation_ttl_seconds or 0),
    )
    values = [value.decode() if isinstance(value, bytes) else str(value) for value in raw]
    if not values or values[0] != "ok":
        raise ValueError("Existing watcher policy reservation has different destinations")
    return values[1:]


async def enqueue_job_init_once(redis, job_id: str) -> int:
    """Atomically set a durable marker and RPUSH this job-init item once."""
    payload = json.dumps({"job_id": job_id, "item_id": job_id}, sort_keys=True)
    return int(await redis.eval(
        _ENQUEUE_JOB_INIT_ONCE,
        2,
        job_key(job_id),
        queue_key("job_init"),
        payload,
    ))

