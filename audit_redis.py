import redis, json, time
r = redis.Redis(host="localhost", port=6379, db=2)
now = time.time()
print("=" * 80)
print("1. ALL REDIS KEY PATTERNS AND COUNTS")
print("=" * 80)
for pattern in ["queue:*", "worker:*", "inflight:*", "sv2:*", "render_profile*", "browser_profile*", "job:*", "jobs:*", "logs:*", "metrics:*", "lock:*", "recovery_lock:*", "series:*", "source:*", "batch:*", "watcher:*"]:
    keys = r.keys(pattern)
    if keys:
        print(f"  {pattern}: {len(keys)} keys")
        for k in sorted(keys)[:3]:
            print(f"    {k.decode()} (type={r.type(k).decode()})")

print("\n" + "=" * 80)
print("2. ALL QUEUE LENGTHS")
print("=" * 80)
for q in sorted(r.scan_iter("queue:*")):
    print(f"  {q.decode():35s} -> {r.llen(q)} items")

print("\n" + "=" * 80)
print("3. ALL WORKER HEARTBEATS (sorted by age)")
print("=" * 80)
workers = []
for w in r.scan_iter("worker:*"):
    data = r.hgetall(w)
    hb = float(data.get(b"heartbeat_at", 0) or 0)
    status = data.get(b"status", b"").decode()
    wtype = data.get(b"worker_type", b"").decode()
    wname = w.decode().split(":")[-1]
    age = int(now - hb) if hb > 0 else 999999999
    workers.append((age, wname, status, wtype))
workers.sort()
for age, wname, status, wtype in workers:
    if age > 300:
        print(f"  STALE ({age:>10d}s) | {wname:40s} | status={status:10s} | type={wtype}")
    else:
        print(f"  ALIVE ({age:>6d}s)    | {wname:40s} | status={status:10s} | type={wtype}")

print("\n" + "=" * 80)
print("4. ALL INFLIGHT CLAIMS")
print("=" * 80)
inflights = list(r.scan_iter("inflight:*"))
print(f"  Total inflight claims: {len(inflights)}")
