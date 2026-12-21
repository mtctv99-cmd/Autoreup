"""Per-task revision ownership; Redis checks remain atomic with writes."""
from contextvars import ContextVar
revision_context = ContextVar("stage_revision", default=None)
lease_context = ContextVar("stage_lease", default=None)

_LUA_LEASE_GUARD = """
local function owns(key, token)
    local raw = redis.call('GET', key)
    if not raw then return false end
    local ok, claim = pcall(cjson.decode, raw)
    return ok and type(claim) == 'table' and claim.lease_token == token
end
"""
LUA_LEASE_UPDATE = _LUA_LEASE_GUARD + """
-- STAGE_LEASE_UPDATE_V1
if not owns(KEYS[1], ARGV[1]) then return 0 end
if ARGV[2] == '' then return redis.call('DEL', KEYS[1]) end
return redis.call('EXPIRE', KEYS[1], ARGV[2])
"""
class ObsoleteRevision(RuntimeError):
    pass
LUA_REVISION_WRITE = _LUA_LEASE_GUARD + """
-- QUALITY_REVISION_WRITE_V1
if KEYS[3] and not owns(KEYS[3], ARGV[4]) then return 0 end
local current = redis.call('HGET', KEYS[1], ARGV[1]) or '0'
if current ~= ARGV[2] then return 0 end
local fields = cjson.decode(ARGV[3])
for field, value in pairs(fields) do redis.call('HSET', KEYS[2], field, value) end
return 1
"""
LUA_REVISION_CAS = _LUA_LEASE_GUARD + """
-- QUALITY_REVISION_CAS_V1
if KEYS[3] and not owns(KEYS[3], ARGV[6]) then return 0 end
if (redis.call('HGET', KEYS[1], ARGV[1]) or '0') ~= ARGV[2] then return 0 end
if (ARGV[3] == 'final_concat_state' or string.sub(ARGV[3], 1, 19) == 'final_concat_state:') and ARGV[5] == 'running' and redis.call('HGET', KEYS[1], 'recovery_terminal') == 'true' then return 0 end
if (redis.call('HGET', KEYS[2], ARGV[3]) or '') ~= ARGV[4] then return 0 end
redis.call('HSET', KEYS[2], ARGV[3], ARGV[5])
if ARGV[7] then redis.call('HSET', KEYS[2], 'updated_at', ARGV[7]) end
return 1
"""

LUA_FINAL_COMPLETE = _LUA_LEASE_GUARD + """
-- FINAL_COMPLETE_V1
if not owns(KEYS[3], ARGV[1]) then return 0 end
if (redis.call('HGET', KEYS[1], 'revision:final_concat') or '0') ~= ARGV[2] then return 0 end
if redis.call('HGET', KEYS[1], ARGV[3]) ~= 'running' then return 0 end
local final_fields = cjson.decode(ARGV[5])
local slot_type = redis.call('TYPE', KEYS[2]).ok
redis.call('HSET', KEYS[1], ARGV[3], 'done')
if slot_type ~= 'set' or (redis.call('HGET', KEYS[1], 'target_languages') or '') ~= ARGV[4] then return 1 end
for _, field in ipairs(final_fields) do
    if redis.call('HGET', KEYS[1], field) ~= 'done' then return 1 end
end
redis.call('SREM', KEYS[2], ARGV[6])
return 1
"""

LUA_EDIT_SEGMENT = """
-- QUALITY_EDIT_SEGMENT_V1
local revision = tonumber(redis.call('HGET', KEYS[1], 'edit_revision') or '0')
if revision ~= tonumber(ARGV[1]) then return -1 end
local fields = cjson.decode(ARGV[2])
local stages = cjson.decode(ARGV[3])
for _, stage in ipairs(stages) do redis.call('HINCRBY', KEYS[1], 'revision:' .. stage, 1) end
redis.call('HSET', KEYS[1], 'edit_revision', revision + 1)
redis.call('RPUSH', KEYS[3], ARGV[4])
for field, value in pairs(fields) do redis.call('HSET', KEYS[2], field, value) end
for i = 4, #KEYS do
    local updates = cjson.decode(ARGV[i + 1])
    for field, value in pairs(updates) do redis.call('HSET', KEYS[i], field, value) end
end
return revision + 1
"""

LUA_REVISION_ENQUEUE = _LUA_LEASE_GUARD + """
-- QUALITY_REVISION_ENQUEUE_V1
if KEYS[3] and not owns(KEYS[3], ARGV[7]) then return -2 end
local current = redis.call('HGET', KEYS[2], ARGV[2]) or '0'
if ARGV[3] ~= '' and current ~= ARGV[3] then return -2 end
local payload = cjson.decode(ARGV[1])
if payload.revision and tostring(payload.revision) ~= (redis.call('HGET', KEYS[2], ARGV[4]) or '0') then return -2 end
payload.revision = redis.call('HGET', KEYS[2], ARGV[4]) or '0'
if ARGV[5] == 'final_concat' and redis.call('HGET', KEYS[2], 'recovery_terminal') == 'true' then return -1 end
if ARGV[5] == 'audio_chunk' and (redis.call('HGET', KEYS[2], 'audio_replay_source_dir') or '') ~= '' then
    local admission = redis.call('HGET', KEYS[2], 'audio_replay_admission')
    if payload.audio_replay_admission and payload.audio_replay_admission ~= admission then return -2 end
    payload.audio_replay_admission = admission or nil  -- unstamped legacy jobs are reconciled in place
end
local val = cjson.encode(payload)
redis.call('LREM', KEYS[1], 0, val)
return redis.call(ARGV[6], KEYS[1], val)
"""

LUA_WORKER_FAIL_JOB = _LUA_LEASE_GUARD + """
-- WORKER_FAIL_JOB_V1
if not KEYS[4] or not owns(KEYS[4], ARGV[5]) then return 0 end
if (redis.call('HGET', KEYS[1], ARGV[1]) or '0') ~= ARGV[2] then return 0 end
local state = redis.call('HGET', KEYS[1], 'status')
if state ~= 'running' and state ~= 'waiting_retry' and state ~= 'pending' then return 0 end
for i = 2, 3 do
    local kind = redis.call('TYPE', KEYS[i]).ok
    if kind ~= 'none' and kind ~= 'set' then return 0 end
end
for field, value in pairs(cjson.decode(ARGV[4])) do redis.call('HSET', KEYS[1], field, value) end
redis.call('HSET', KEYS[1], 'status', 'failed')
redis.call('SREM', KEYS[2], ARGV[3])
redis.call('SREM', KEYS[3], ARGV[3])
return 1
"""
