import redis, json
r = redis.Redis(host="localhost", port=6379, db=0)
print("=" * 80)
print("JOB DEEP AUDIT")
print("=" * 80)
all_jobs = r.smembers("jobs:all")
active_jobs = r.smembers("jobs:active")
completed_jobs = all_jobs - active_jobs
print(f"\nTotal: {len(all_jobs)} | Active: {len(active_jobs)} | Completed/Failed: {len(completed_jobs)}")

stage_order = ["job_init","metadata","download","audio_chunk","stt","translate","tts","overlay_chunk","final_concat","publish"]
running_jobs = []

for jid_bytes in sorted(active_jobs):
    jid = jid_bytes.decode()
    data = r.hgetall(f"job:{jid}")
    if not data: continue
    fields = {k.decode(): v.decode() for k, v in data.items()}
    status = fields.get("status", "?")
    title = fields.get("translated_title", fields.get("title", "?"))[:60]
    current_stage = "unknown"
    for s in stage_order:
        state = fields.get(f"{s}_state", "")
        if state == "running":
            current_stage = s
            break
        elif state == "done":
            current_stage = f"{s}(done)->next"
            continue
        elif state == "pending":
            current_stage = f"{s}(pending)"
            break
    
    if status == "running":
        running_jobs.append({"jid": jid[:8], "stage": current_stage, "title": title})

print(f"\nRunning jobs: {len(running_jobs)}")
for j in running_jobs:
    print(f"  [{j['jid']}] stage={j['stage']:25s} title={j['title']}")
