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
# Returns the new queue length.
LUA_ENQUEUE_DEDUP = """
local key = KEYS[1]
local val = ARGV[1]
for i = 2, #ARGV do
    redis.call('LREM', key, 0, ARGV[i])
end
redis.call('LREM', key, 0, val)
return redis.call('RPUSH', key, val)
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
