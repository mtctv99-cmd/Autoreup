"""Lua scripts for atomic Redis operations used by BlackboardClient.

Each script is a raw Lua string passed to ``redis.register_script()``.
Redis runs each EVAL call atomically against the keyspace, so checking a
field's current value and writing the new value inside one script gives us
a true CAS without WATCH/MULTI/EXEC retries.
"""

# Compare-and-swap on a single hash field.
#   KEYS[1]   = redis hash key
#   ARGV[1]   = hash field name
#   ARGV[2]   = expected current value (empty string => "absent")
#   ARGV[3]   = next value to write
#   ARGV[4]   = optional auxiliary field name to set in the same atomic step
#   ARGV[5]   = auxiliary field value (only written when ARGV[4] is non-empty)
# Returns 1 on successful swap, 0 when current value did not match.
LUA_CAS_HASH_FIELD = """
-- A queued final is not permission to start after an operator/recovery hold.
-- Check in the same atomic operation as entry to RUNNING; completion by an
-- already acquired owner remains valid when a hold arrives later.
if (ARGV[1] == 'final_concat_state' or string.sub(ARGV[1], 1, 19) == 'final_concat_state:')
    and ARGV[3] == 'running'
    and redis.call('HGET', KEYS[1], 'recovery_terminal') == 'true' then
    return 0
end
local current = redis.call('HGET', KEYS[1], ARGV[1])
local expected = ARGV[2]
if expected == '' then
    if current ~= false and current ~= '' then
        return 0
    end
elseif current == false or current ~= expected then
    return 0
end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
if ARGV[4] ~= nil and ARGV[4] ~= '' then
    redis.call('HSET', KEYS[1], ARGV[4], ARGV[5])
end
return 1
"""

# Remove-then-push for deduplicated enqueue.
#   KEYS[1]   = redis list key (the stage queue)
#   ARGV[1]   = canonical serialised JSON payload to enqueue
#   ARGV[2..] = optional legacy serialised variants to also remove
#   KEYS[2]   = optional final-concat owning job hash (hold guard)
#   ARGV[2]   = RPUSH or LPUSH when KEYS[2] is present; variants then start at 3
# Returns the new queue length, or -1 when a held final is rejected unchanged.
LUA_ENQUEUE_DEDUP = """
local key = KEYS[1]
local val = ARGV[1]
local first_variant = 2
local push = 'RPUSH'
if KEYS[2] then
    -- Hold admission and list mutation share the Redis atomic boundary.
    -- Rejection must not remove an existing payload or change any job state.
    if redis.call('HGET', KEYS[2], 'recovery_terminal') == 'true' then
        return -1
    end
    push = ARGV[2]
    if push ~= 'RPUSH' and push ~= 'LPUSH' then
        return redis.error_reply('invalid enqueue direction')
    end
    first_variant = 3
end
for i = first_variant, #ARGV do
    redis.call('LREM', key, 0, ARGV[i])
end
redis.call('LREM', key, 0, val)
return redis.call(push, key, val)
"""

# Atomic job-record creation.
#   KEYS[1]   = job hash key
#   KEYS[2]   = jobs:all set key
#   KEYS[3]   = jobs:active set key
#   KEYS[4]   = series episodes ZSET key (empty string when not applicable)
#   ARGV[1]   = JSON-encoded fields dict
#   ARGV[2]   = job_id
#   ARGV[3]   = episode number (integer)
# Returns 1.
LUA_CREATE_JOB = """
local fields = cjson.decode(ARGV[1])
for k, v in pairs(fields) do
    redis.call('HSET', KEYS[1], k, v)
end
redis.call('SADD', KEYS[2], ARGV[2])
redis.call('SADD', KEYS[3], ARGV[2])
if KEYS[4] and KEYS[4] ~= '' then
    redis.call('ZADD', KEYS[4], ARGV[3], ARGV[2])
end
return 1
"""

# quota:reserve v1 — check both ceilings and charge in one atomic step, so
# concurrent uploads cannot spend the last slice twice.
#   KEYS[1]   = quota hash key
#   ARGV[1]   = channel/profile id
#   ARGV[2]   = project-wide per-day upload limit
#   ARGV[3]   = per-channel cap
#   ARGV[4]   = read units to charge
#   ARGV[5]   = key TTL seconds
# Returns 1 when charged, 0 when denied.
LUA_QUOTA_RESERVE = """
-- quota:reserve v1
local exhausted = redis.call('HGET', KEYS[1], 'exhausted')
if exhausted and exhausted ~= '0' and exhausted ~= '' then return 0 end
local total = tonumber(redis.call('HGET', KEYS[1], 'uploads') or '0')
if total >= tonumber(ARGV[2]) then return 0 end
local channel_field = 'ch:' .. ARGV[1]
local used = tonumber(redis.call('HGET', KEYS[1], channel_field) or '0')
if used >= tonumber(ARGV[3]) then return 0 end
redis.call('HINCRBY', KEYS[1], 'uploads', 1)
redis.call('HINCRBY', KEYS[1], channel_field, 1)
redis.call('HINCRBY', KEYS[1], 'units', tonumber(ARGV[4]))
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[5]))
return 1
"""

# quota:release v1 — refund a failed upload, never below zero.
#   KEYS[1]   = quota hash key
#   ARGV[1]   = channel/profile id
#   ARGV[2]   = read units to refund
LUA_QUOTA_RELEASE = """
-- quota:release v1
local function refund(field, amount)
    local current = tonumber(redis.call('HGET', KEYS[1], field) or '0')
    redis.call('HSET', KEYS[1], field, math.max(0, current - amount))
end
refund('uploads', 1)
refund('ch:' .. ARGV[1], 1)
refund('units', tonumber(ARGV[2]))
return 1
"""

# Lease exclusion, state CAS, metadata cleanup and optional enqueue form one
# atomic recovery commit. A claimant arriving after the snapshot wins.
LUA_RECOVERY_SCHEDULE = """
for i = 3, #KEYS do
    if redis.call('EXISTS', KEYS[i]) == 1 then return 0 end
end
for field, expected in pairs(cjson.decode(ARGV[6])) do
    if (redis.call('HGET', KEYS[1], field) or '') ~= expected then return 0 end
end
local current = redis.call('HGET', KEYS[1], ARGV[1]) or ''
if current ~= ARGV[2] then return 0 end
local remove_ids = cjson.decode(ARGV[7])
local clear_fields = cjson.decode(ARGV[8])
-- Manual retry explicitly clears the terminal marker in this same commit.
-- Automatic routing cannot reset a held final or mutate its existing queue.
local clears_terminal = false
for _, field in ipairs(clear_fields) do
    if field == 'recovery_terminal' then clears_terminal = true end
end
if (ARGV[1] == 'final_concat_state' or string.sub(ARGV[1], 1, 19) == 'final_concat_state:')
    and redis.call('HGET', KEYS[1], 'recovery_terminal') == 'true'
    and not clears_terminal
    and (ARGV[4] ~= '' or ARGV[3] == 'pending' or ARGV[3] == 'retry_scheduled') then
    return 0
end
if ARGV[4] ~= '' or #remove_ids > 0 then
    local queue_type = redis.call('TYPE', KEYS[2]).ok
    if queue_type ~= 'none' and queue_type ~= 'list' then
        return redis.error_reply('Recovery queue is not a list')
    end
end
local updates = cjson.decode(ARGV[5])
redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
if ARGV[4] ~= '' then
    -- Runtime/error fields belong to the whole job. Another language may
    -- still own them even while this language's final is safe to requeue.
    if redis.call('HGET', KEYS[1], 'runtime_state') ~= 'processing' then
        redis.call('HSET', KEYS[1], 'queue_state', 'queued', 'runtime_state', 'idle')
        redis.call('HDEL', KEYS[1], 'error_code', 'error_message',
            'recovery_deferred', 'recovery_deferred_stage', 'recovery_deferred_reason')
    end
    redis.call('LREM', KEYS[2], 0, ARGV[4])
    redis.call('RPUSH', KEYS[2], ARGV[4])
end
for field, value in pairs(updates) do
    redis.call('HSET', KEYS[1], field, value)
end
for _, field in ipairs(clear_fields) do
    redis.call('HDEL', KEYS[1], field)
end
if #remove_ids > 0 then
    local aliases = {}
    for _, item_id in ipairs(remove_ids) do aliases[item_id] = true end
    for _, raw in ipairs(redis.call('LRANGE', KEYS[2], 0, -1)) do
        local ok, item = pcall(cjson.decode, raw)
        local identity = raw
        if ok and type(item) == 'table' then
            identity = item.item_id or ''
            local language = item.language or 'vi'
            local suffix = ':' .. language
            if string.sub(identity, -string.len(suffix)) ~= suffix then
                identity = identity .. suffix
            end
        end
        if aliases[identity] then redis.call('LREM', KEYS[2], 0, raw) end
    end
end
return 1
"""
