"""Lua scripts for atomic Redis operations used by BlackboardClient.

Each script is a raw Lua string passed to ``redis.register_script()``.
Redis runs each EVAL call atomically against the keyspace, so checking a
field's current value and writing the new value inside one script gives us
a true CAS without WATCH/MULTI/EXEC retries.
"""

from sever.core.revisions import _LUA_LEASE_GUARD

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
if ARGV[4] == 'true' and redis.call('EXISTS', KEYS[1]) == 1 then
    return 0
end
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

# Lease exclusion, state CAS, terminal updates and retry accounting share one
# recovery commit. KEYS[1..3]: target, queue, parent; existing lease positions
# KEYS[4..3+lease_count] stay fixed. Appended keys have one-based ARGV[9] indices.
# Returns 1 on admission, 0 on rejection, -2 for an obsolete revision.
LUA_RECOVERY_SCHEDULE = """
local options = cjson.decode(ARGV[9])
local updates = cjson.decode(ARGV[5])
local expected_fields = cjson.decode(ARGV[6])
local remove_ids = cjson.decode(ARGV[7])
local clear_fields = cjson.decode(ARGV[8])
local function key_type(key)
    return redis.call('TYPE', key).ok
end
for _, key in ipairs({KEYS[1], KEYS[3]}) do
    local kind = key_type(key)
    if kind ~= 'none' and kind ~= 'hash' then
        return redis.error_reply('Recovery target/parent is not a hash')
    end
end
-- Validate the originating task even when recovering a different stage.
if options.owner_revision_field and
    (redis.call('HGET', KEYS[3], options.owner_revision_field) or '0') ~= options.owner_revision then
    return -2
end
if options.cleanup_revision and (redis.call('HGET', KEYS[3], 'revision:' .. options.stage) or '0') ~= options.cleanup_revision then return 0 end
if options.cleanup_languages and (redis.call('HGET', KEYS[3], 'target_languages') or '') ~= options.cleanup_languages then return 0 end
local val = ARGV[4]
if val ~= '' then
    local payload = cjson.decode(val)
    if type(payload) ~= 'table' then return redis.error_reply('Invalid recovery payload') end
    local target_revision = redis.call('HGET', KEYS[3], 'revision:' .. options.stage)
    local current_revision = target_revision or '0'
    local has_revision = payload.revision ~= nil and payload.revision ~= cjson.null
    if has_revision and tostring(payload.revision) ~= current_revision then return -2 end
    local admission = options.stage == 'audio_chunk' and redis.call('HGET', KEYS[3], 'audio_replay_admission')
    if options.stage == 'audio_chunk' and (redis.call('HGET', KEYS[3], 'audio_replay_source_dir') or '') ~= '' then
        local status = redis.call('HGET', KEYS[3], 'status')
        if KEYS[1] ~= KEYS[3] or (status ~= 'running' and status ~= 'interrupted') then return 0 end
        if not admission or admission == '' then
            admission = options.new_audio_admission
            updates.audio_replay_admission = admission
        end
        updates.status = 'running'
    end
    if admission then
        if payload.audio_replay_admission and payload.audio_replay_admission ~= admission then return -2 end
        payload.audio_replay_admission = admission
    end
    if target_revision or options.owner_revision_field or has_revision or admission then
        payload.revision = current_revision
        val = cjson.encode(payload)
    end
    -- Legacy jobs keep their byte-identical Python JSON until revised.
end
if options.automatic_parent then
    if redis.call('EXISTS', KEYS[3]) == 0 then return 0 end
    if redis.call('HGET', KEYS[3], 'recovery_terminal') == 'true' then return 0 end
    local status = redis.call('HGET', KEYS[3], 'status') or ''
    if status == 'failed' or status == 'cancelled' or status == 'completed'
        or status == 'uploaded' or status == 'upload_failed' then return 0 end
    if (status == 'ready_for_upload' or status == 'uploading')
        and options.stage ~= 'final_concat' and options.stage ~= 'publish' then return 0 end
end
for i = 4, 3 + options.lease_count do
    if redis.call('EXISTS', KEYS[i]) == 1 then return 0 end
end
for field, expected in pairs(expected_fields) do
    if (redis.call('HGET', KEYS[1], field) or '') ~= expected then return 0 end
end
local current = redis.call('HGET', KEYS[1], ARGV[1]) or ''
-- Artifact-aware job resume may re-run a DONE job-scoped stage; admission
-- (parent hold, leases, retry budget) is still enforced before any write.
if options.allow_done_state and current == 'done' and ARGV[2] == 'pending' then
    current = 'pending'
end
if current ~= ARGV[2] then return 0 end
-- Manual retry explicitly clears the terminal marker in this same commit.
local clears_terminal = false
for _, field in ipairs(clear_fields) do
    if type(field) ~= 'string' then return redis.error_reply('Invalid recovery clear field') end
    if field == 'recovery_terminal' then clears_terminal = true end
end
if (ARGV[1] == 'final_concat_state' or string.sub(ARGV[1], 1, 19) == 'final_concat_state:')
    and redis.call('HGET', KEYS[1], 'recovery_terminal') == 'true'
    and not clears_terminal
    and (val ~= '' or ARGV[3] == 'pending' or ARGV[3] == 'retry_scheduled') then
    return 0
end
for field, value in pairs(updates) do
    if type(field) ~= 'string' or (type(value) ~= 'string' and type(value) ~= 'number') then
        return redis.error_reply('Invalid recovery update')
    end
end
local terminal = updates.status == 'failed' or updates.recovery_terminal == 'true' or options.fail_parent
local terminal_parent = terminal and (KEYS[1] == KEYS[3] or options.fail_parent)
if terminal and updates.status and updates.status ~= 'failed' then return 0 end
if terminal_parent then
    local status = redis.call('HGET', KEYS[3], 'status') or ''
    if status ~= 'pending' and status ~= 'running' and status ~= 'waiting_retry'
        and status ~= 'interrupted' then return 0 end
    for _, index in ipairs({options.active_key_index, options.pipeline_active_key_index}) do
        local kind = key_type(KEYS[index])
        if kind ~= 'none' and kind ~= 'set' then
            return redis.error_reply('Recovery active jobs key is not a set')
        end
    end
end
if val ~= '' or #remove_ids > 0 then
    local kind = key_type(KEYS[2])
    if kind ~= 'none' and kind ~= 'list' then
        return redis.error_reply('Recovery queue is not a list')
    end
end
-- Read/decode all queue candidates before writes: Lua runtime errors do not
-- roll back earlier Redis mutations. Malformed historical rows stay untouched.
local remove_rows = {}
local sibling_busy = false
if #remove_ids > 0 then
    local aliases = {}
    for _, item_id in ipairs(remove_ids) do aliases[item_id] = true end
    for _, index in ipairs(options.sibling_leases or {}) do
        if redis.call('EXISTS', KEYS[index]) == 1 then sibling_busy = true end
    end
    local function should_remove(raw)
        local ok, item = pcall(cjson.decode, raw)
        if not ok or type(item) ~= 'table' then return false end
        local identity = item.item_id
        if type(identity) ~= 'string' then return false end
        if tostring(item.revision or '0') ~= options.cleanup_revision then return false end
        if options.cleanup_language then
            local language = item.language
            if type(language) ~= 'string' or language == '' then
                language = string.match(identity, ':([%a][%w_%-]*)$') or 'vi'
                if identity == options.cleanup_root or identity == 'job:' .. options.cleanup_root then language = 'vi' end
            end
            local suffix = ':' .. language
            local root = identity
            if string.sub(identity, -string.len(suffix)) == suffix then
                root = string.sub(identity, 1, -string.len(suffix) - 1)
            end
            if language ~= options.cleanup_language then
                if root == options.cleanup_root or root == 'job:' .. options.cleanup_root then sibling_busy = true end
                return false
            end
            return aliases[root] == true or aliases[root .. suffix] == true
        end
        return aliases[identity] == true
    end
    for _, index in ipairs(options.cleanup_queues or {2}) do
        local queue = KEYS[index]
        local kind = key_type(queue)
        if kind ~= 'none' and kind ~= 'list' then return redis.error_reply('Recovery queue is not a list') end
        -- A repair is rare and must prove absence across all physical lanes.
        -- Normal cache lookups never run this pass; LRANGE pages bound reply size.
        local size = redis.call('LLEN', queue)
        for first = 0, size - 1, 512 do
            for _, raw in ipairs(redis.call('LRANGE', queue, first, first + 511)) do
                if should_remove(raw) then
                    if options.require_missing_delivery then return 0 end
                    table.insert(remove_rows, {queue, raw})
                end
            end
        end
    end
    if sibling_busy then
        updates.queue_state = nil
        updates.runtime_state = nil
        if terminal then return 0 end  -- shared terminal markers would also block the sibling
        clear_fields = {}  -- shared runtime fields may belong to the sibling
    end
end
local new_count = nil
local retry_count = nil
local retry_ttl = nil
local hold_ms = nil
local hold_expiry = nil
local persistent_hold = false
if options.retry_attempt_indices then
    local maximum = 0
    local whitespace = string.char(9, 10, 11, 12, 13, 32)
    local integer_pattern = '^[' .. whitespace .. ']*([+-]?[0-9]+)[' .. whitespace .. ']*$'
    for _, index in ipairs(options.retry_attempt_indices) do
        local key = KEYS[index]
        local kind = key_type(key)
        if kind ~= 'none' and kind ~= 'string' then
            return redis.error_reply('Recovery retry counter is not a string')
        end
        -- Corrupt history is zero; decimal integer strings may have signs/space.
        local raw = redis.call('GET', key) or ''
        local digits = string.match(raw, integer_pattern)
        local count = (digits and tonumber(digits)) or 0
        maximum = math.max(maximum, count)
    end
    if maximum >= options.retry_limit then return 0 end
    new_count = maximum + 1
    if new_count >= 9007199254740992 or options.retry_ttl <= 0
        or options.retry_ttl >= 9007199254740992
        or options.retry_ttl ~= math.floor(options.retry_ttl) then
        return redis.error_reply('Invalid recovery retry count/expiry')
    end
    hold_ms = math.min(10 * new_count * new_count, 3600) * 1000
    for _, index in ipairs(options.retry_hold_indices) do
        local kind = key_type(KEYS[index])
        if kind ~= 'none' and kind ~= 'string' then
            return redis.error_reply('Recovery retry hold is not a string')
        end
        local remaining = redis.call('PTTL', KEYS[index])
        if remaining == -1 then persistent_hold = true end
        if remaining >= 0 then hold_ms = math.max(hold_ms, remaining) end
    end
    -- Decimal arguments avoid Lua's scientific notation for large valid TTLs.
    retry_count = string.format('%.0f', new_count)
    retry_ttl = string.format('%.0f', options.retry_ttl)
    hold_expiry = string.format('%.0f', hold_ms)
end
local slot_key = KEYS[options.pipeline_active_key_index]
local restore_slot = options.pipeline_slot_limit and val ~= '' and not terminal_parent
    and (redis.call('HGET', KEYS[3], 'pipeline_slot_released') == 'true'
        or (options.stage == 'audio_chunk' and (redis.call('HGET', KEYS[3], 'audio_replay_source_dir') or '') ~= ''))
if restore_slot then
    if redis.call('SISMEMBER', slot_key, options.job_id) == 0
        and redis.call('SCARD', slot_key) >= options.pipeline_slot_limit then return 0 end
    redis.call('SADD', slot_key, options.job_id)
    redis.call('HDEL', KEYS[3], 'pipeline_slot_released')
end
local owns_runtime = redis.call('HGET', KEYS[1], 'runtime_state') ~= 'processing'
-- All admission, serialization and type checks are complete before this write.
redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
if val ~= '' then
    -- Shared runtime metadata can still belong to another final language.
    if owns_runtime then
        redis.call('HSET', KEYS[1], 'queue_state', 'queued', 'runtime_state', 'idle')
        redis.call('HDEL', KEYS[1], 'error_code', 'error_message',
            'recovery_deferred', 'recovery_deferred_stage', 'recovery_deferred_reason')
    end
    redis.call('LREM', KEYS[2], 0, val)
    redis.call('RPUSH', KEYS[2], val)
end
local function apply_updates(key)
    for field, value in pairs(updates) do redis.call('HSET', key, field, value) end
    for _, field in ipairs(clear_fields) do redis.call('HDEL', key, field) end
    if terminal then
        redis.call('HSET', key, 'status', 'failed', 'recovery_terminal', 'true',
            'recovery_terminal_stage', updates.recovery_terminal_stage or options.terminal_stage)
    end
end
apply_updates(KEYS[1])
if terminal_parent then
    if KEYS[1] ~= KEYS[3] then apply_updates(KEYS[3]) end
    redis.call('SREM', KEYS[options.active_key_index], options.job_id)
    redis.call('SREM', KEYS[options.pipeline_active_key_index], options.job_id)
end
for _, row in ipairs(remove_rows) do redis.call('LREM', row[1], 0, row[2]) end
if new_count then
    local counter = KEYS[options.retry_attempt_indices[1]]
    local hold = KEYS[options.retry_hold_indices[1]]
    redis.call('SETEX', counter, retry_ttl, retry_count)
    if persistent_hold then
        redis.call('SET', hold, '1')
    else
        redis.call('SET', hold, '1', 'PX', hold_expiry)
    end
    for i = 2, #options.retry_attempt_indices do
        redis.call('DEL', KEYS[options.retry_attempt_indices[i]])
    end
    for i = 2, #options.retry_hold_indices do
        redis.call('DEL', KEYS[options.retry_hold_indices[i]])
    end
end
return 1
"""


LUA_CLAIM_PIPELINE_SLOT = _LUA_LEASE_GUARD + """
-- CLAIM_PIPELINE_SLOT_V2
if not owns(KEYS[5], ARGV[5]) then return -1 end
local status = redis.call('HGET', KEYS[2], 'status')
if status ~= ARGV[3] or (status ~= 'pending' and status ~= 'running'
    and status ~= 'waiting_retry' and status ~= 'interrupted')
    or (redis.call('HGET', KEYS[2], 'revision:job_init') or '0') ~= ARGV[4] then return -1 end
local limit = tonumber(ARGV[2])
for i = 3, 4 do
    local value = redis.call('GET', KEYS[i]) or ''
    local integer = string.match(value, '^%s*([+-]?%d+)%s*$')
    if integer then limit = math.max(1, tonumber(integer)); break end
end
if redis.call('SISMEMBER', KEYS[1], ARGV[1]) == 0 then
    if redis.call('SCARD', KEYS[1]) >= limit then return 0 end
    redis.call('SADD', KEYS[1], ARGV[1])
end
redis.call('HDEL', KEYS[2], 'pipeline_slot_released')
return 1
"""

LUA_CLAIM_UNPARKED_INFLIGHT = """
-- CLAIM_UNPARKED_INFLIGHT_V1
if ARGV[3] == '1' and redis.call('HGET', KEYS[2], 'pipeline_slot_released') == 'true' then return 0 end
if ARGV[4] == 'audio_chunk' and (redis.call('HGET', KEYS[2], 'audio_replay_source_dir') or '') ~= '' then
    local state = redis.call('HGET', KEYS[2], 'audio_chunk_state')
    if ARGV[7] == '' or (redis.call('HGET', KEYS[2], 'revision:audio_chunk') or '0') ~= ARGV[5]
        or (redis.call('HGET', KEYS[2], 'audio_replay_admission') or '') ~= ARGV[7]
        or redis.call('SISMEMBER', KEYS[3], ARGV[6]) == 0
        or redis.call('HGET', KEYS[2], 'status') ~= 'running'
        or (state ~= 'pending' and state ~= 'retry_scheduled') then return 0 end
end
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
if redis.call('EXISTS', KEYS[2]) == 1 then redis.call('HINCRBY', KEYS[2], 'pipeline_lease_seq', 1) end
return redis.call('SET', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2])
"""

# Read a candidate without removing it. Only the current revision/admission can
# claim; a live lease or a retry cooldown leaves the original list row in place.
LUA_AUDIO_QUEUE_CLAIM = """
if redis.call('LINDEX', KEYS[1], ARGV[1]) ~= ARGV[2] then return -1 end
local function discard()
    redis.call('LREM', KEYS[1], 1, ARGV[2])
    return 0
end
if ARGV[3] == '' then
    redis.call('RPUSH', KEYS[1] .. ':dead_letter', ARGV[9])
    return discard()
end
local parent = KEYS[2]
local status = redis.call('HGET', parent, 'status')
local state = redis.call('HGET', parent, 'audio_chunk_state')
if (redis.call('HGET', parent, 'revision:audio_chunk') or '0') ~= ARGV[4]
    or not status or status == 'failed' or status == 'cancelled' or status == 'completed'
    or status == 'uploaded' or status == 'upload_failed' or status == 'uploading'
    or status == 'ready_for_upload' or state == 'done' or state == 'skipped'
    or redis.call('HGET', parent, 'recovery_terminal') == 'true' then return discard() end
local replay = (redis.call('HGET', parent, 'audio_replay_source_dir') or '') ~= ''
local parked = redis.call('HGET', parent, 'pipeline_slot_released') == 'true'
if replay then
    local admission = redis.call('HGET', parent, 'audio_replay_admission') or ''
    if parked or status ~= 'running' or redis.call('SISMEMBER', KEYS[4], ARGV[3]) == 0 then return 2 end
    if admission == '' or ARGV[5] == '' then return 3 end  -- reconcile legacy delivery in place
    if admission ~= ARGV[5] then return discard() end
end
if redis.call('EXISTS', KEYS[3]) == 1 then return 2 end
if state ~= 'pending' and state ~= 'retry_scheduled' then return discard() end
local retry = redis.call('HGET', parent, 'stage_retry_at:audio_chunk')
if not retry and state == 'retry_scheduled' then retry = redis.call('HGET', parent, 'stage_retry_at') end
if (tonumber(retry) or 0) > tonumber(ARGV[8]) then return 2 end
if parked then
    if status ~= 'pending' and status ~= 'running' and status ~= 'waiting_retry' and status ~= 'interrupted' then return discard() end
    local limit = tonumber(ARGV[10]) or 0
    if limit <= 0 then return 2 end
    if redis.call('SISMEMBER', KEYS[4], ARGV[3]) == 0 and redis.call('SCARD', KEYS[4]) >= limit then return 2 end
    redis.call('SADD', KEYS[4], ARGV[3])
    redis.call('HDEL', parent, 'pipeline_slot_released')
end
redis.call('HINCRBY', parent, 'pipeline_lease_seq', 1)
redis.call('SET', KEYS[3], ARGV[6], 'EX', ARGV[7])
return 1
"""

LUA_AUDIO_CHUNKS_COMMIT = _LUA_LEASE_GUARD + """
-- AUDIO_CHUNKS_COMMIT_V1
local parent = KEYS[1]
local rows = cjson.decode(ARGV[3])
local worker = ARGV[2] ~= ''
local stt_queue = ARGV[6] or ''
local has_stt_queue = worker and stt_queue ~= ''
local meta_count = #KEYS - 1 - (worker and 1 or 0) - (has_stt_queue and 1 or 0)
if redis.call('TYPE', parent).ok ~= 'hash' or redis.call('HGET', parent, 'audio_chunk_state') ~= 'running'
    or (redis.call('HGET', parent, 'revision:audio_chunk') or '0') ~= ARGV[1]
    or (redis.call('HGET', parent, 'target_languages') or '') ~= ARGV[5]
    or (redis.call('HGET', parent, 'num_chunks') or '0') ~= '0'
    or redis.call('HGET', parent, 'recovery_terminal') == 'true'
    or (worker and not owns(KEYS[#KEYS - (has_stt_queue and 1 or 0)], ARGV[2])) then return 0 end
if #rows ~= meta_count then return 0 end
-- Validate the entire write set: Redis Lua errors do not roll back an earlier HSET.
for i, row in ipairs(rows) do
    if redis.call('EXISTS', KEYS[i + 1]) == 1 then return 0 end
    for field, value in pairs(row) do
        if type(field) ~= 'string' or type(value) ~= 'string' then return 0 end
    end
end
local stt_rows = {}
if has_stt_queue then
    local stt_key = KEYS[#KEYS]
    local kind = redis.call('TYPE', stt_key).ok
    if kind ~= 'none' and kind ~= 'list' then return 0 end
    stt_rows = cjson.decode(stt_queue)
    if #stt_rows ~= #rows then return 0 end
    local stt_revision = redis.call('HGET', parent, 'revision:stt')
    for i, item in ipairs(stt_rows) do
        if type(item) ~= 'table' then return 0 end
        if stt_revision then item.revision = stt_revision end
        stt_rows[i] = cjson.encode(item)
    end
end
for i, row in ipairs(rows) do
    for field, value in pairs(row) do redis.call('HSET', KEYS[i + 1], field, value) end
end
redis.call('HSET', parent, 'num_chunks', tostring(#rows), 'updated_at', ARGV[4])
if worker then redis.call('HSET', parent, 'audio_chunk_state', 'done') end
if has_stt_queue then
    local stt_key = KEYS[#KEYS]
    for i, encoded in ipairs(stt_rows) do
        redis.call('LREM', stt_key, 0, encoded)
        redis.call('RPUSH', stt_key, encoded)
        redis.call('HSET', KEYS[i + 1], 'queue_state', 'queued')
    end
end
return 1
"""


LUA_AUDIO_QUEUE_START = _LUA_LEASE_GUARD + """
if not owns(KEYS[3], ARGV[1]) then return 0 end
local parent = KEYS[1]
local state = redis.call('HGET', parent, 'audio_chunk_state')
local status = redis.call('HGET', parent, 'status')
if (redis.call('HGET', parent, 'revision:audio_chunk') or '0') ~= ARGV[2]
    or redis.call('HGET', parent, 'pipeline_slot_released') == 'true'
    or redis.call('HGET', parent, 'recovery_terminal') == 'true'
    or (state ~= 'pending' and state ~= 'retry_scheduled')
    or (status ~= 'running' and status ~= 'pending' and status ~= 'waiting_retry' and status ~= 'interrupted') then return 0 end
if (redis.call('HGET', parent, 'audio_replay_source_dir') or '') ~= '' then
    if ARGV[5] == '' or redis.call('HGET', parent, 'audio_replay_admission') ~= ARGV[5]
        or status ~= 'running' or redis.call('SISMEMBER', KEYS[4], ARGV[6]) == 0 then return 0 end
end
local retry = redis.call('HGET', parent, 'stage_retry_at:audio_chunk')
if not retry and state == 'retry_scheduled' then retry = redis.call('HGET', parent, 'stage_retry_at') end
if (tonumber(retry) or 0) > tonumber(ARGV[7]) then return 0 end
if redis.call('LREM', KEYS[2], 0, ARGV[3]) == 0 then return 0 end
redis.call('HSET', parent, 'audio_chunk_state', 'running', 'queue_state', 'none', 'updated_at', ARGV[4])
return 1
"""


LUA_PARK_PIPELINE_SLOT = """
-- PARK_PIPELINE_SLOT_V1
local exists = redis.call('EXISTS', KEYS[1]) == 1
if not exists and ARGV[4] ~= '1' then return 0 end
local expected = cjson.decode(ARGV[2])
for field, value in pairs(expected) do
    if (redis.call('HGET', KEYS[1], field) or '') ~= value then return 0 end
end
-- A token-aware claim after SCAN began invalidates the snapshot.
if (redis.call('HGET', KEYS[1], 'pipeline_lease_seq') or '') ~= ARGV[3] then return 0 end
if exists and ARGV[4] ~= '1' then
    redis.call('HSET', KEYS[1], 'pipeline_slot_released', 'true')
    if (redis.call('HGET', KEYS[1], 'audio_replay_source_dir') or '') ~= '' then
        redis.call('HSET', KEYS[1], 'audio_replay_parked_at', ARGV[5])
    end
end
return redis.call('SREM', KEYS[2], ARGV[1])
"""
