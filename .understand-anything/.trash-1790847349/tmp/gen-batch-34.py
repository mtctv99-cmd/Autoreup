import json, math

UA = "C:/Users/MaiThanhChu/Desktop/reup/Autoreup/.understand-anything"
TMP = UA + "/tmp"
OUT = UA + "/intermediate"

META = {
"sever/core/blackboard.py": ("May khach Redis tap trung quan ly trang thai job, stage, chunk, segment, inflight, khoa va CAS cho pipeline.", ["blackboard","redis-client","trang-thai","cas","trung-tam"]),
"sever/core/enums.py": ("Dinh nghia enum JobStatus, StageState va WorkerRuntimeStatus dung chung toan pipeline.", ["enum","trang-thai","mo-hinh-du-lieu"]),
"sever/core/event_emitter.py": ("Bo phat su kien pipeline, chuyen su kien noi bo toi consumer va telemetry.", ["su-kien","emitter","pipeline"]),
"sever/core/events.py": ("Dinh nghia cau truc PipelineEvent va AuditTrailRecord cho luong su kien.", ["su-kien","kiem-toan","mo-hinh-du-lieu"]),
"sever/core/keys.py": ("Tap ham tien ich sinh key Redis cho job, chunk, segment, inflight va hang doi.", ["redis","khoa-du-lieu","tien-ich"]),
"sever/core/lua_scripts.py": ("Chuoi script Lua Redis phuc vu CAS hash, enqueue chong trung va tao job nguyen tu.", ["redis","lua","cas","nguyen-tu"]),
"sever/core/transitions.py": ("Kiem tra chuyen doi trang thai stage va job hop le, kem loi InvalidTransitionError.", ["chuyen-doi","kiem-chung","loi"]),
"sever/core/url_utils.py": ("Enum SourceType phan loai nguon video, playlist va short_film.", ["enum","nguon-du-lieu","phan-loai"]),
"sever/observer/observer_worker.py": ("Worker quan sat pipeline, phat hien job ket hoac qua han va don thu muc output hong.", ["worker","giam-sat","suc-khoe"]),
"sever/recovery/__init__.py": ("Tai lieu barrel cho tang phuc hoi gom RecoveryWorker, ma tran retry va audit.", ["barrel","entry-point","phuc-hoi"]),
"sever/recovery/audit.py": ("Ghi ban ghi audit trail cho hoat dong phuc hoi.", ["kiem-toan","phuc-hoi","ghi-nhan"]),
"sever/recovery/candidate_builder.py": ("Quet blackboard va xay danh sach ung vien phuc hoi theo queue, inflight va readiness.", ["phuc-hoi","quet-trang-thai","ung-vien"]),
"sever/recovery/classifier.py": ("Phan loai tinh trang phuc hoi va chon rollback, requeue hoac bo qua theo ngan sach retry.", ["phuc-hoi","phan-loai","quyet-dinh"]),
"sever/recovery/models.py": ("Mo hinh QueueState, RuntimeState, RecoveryCandidate va RecoveryAction cua tang phuc hoi.", ["mo-hinh-du-lieu","phuc-hoi","hang-doi"]),
"sever/recovery/recovery_executor.py": ("Quyet dinh va thuc thi hanh dong phuc hoi gom rollback, requeue, promote va don stale.", ["phuc-hoi","thuc-thi","rollback","hang-doi"]),
"sever/recovery/recovery_worker.py": ("Worker chay vong lap phuc hoi runtime, dieu phoi snapshot, classifier va executor.", ["worker","phuc-hoi","vong-lap"]),
"sever/recovery/series_doctor.py": ("Chan doan va khac phuc diem nghen phu thuoc giua cac tap trong series.", ["phuc-hoi","chan-doan","series"]),
"sever/recovery/snapshot.py": ("Xay snapshot phuc hoi tu tin hieu artifact, queue, inflight va readiness.", ["snapshot","phuc-hoi","tin-hieu"]),
"sever/startup/__init__.py": ("Diem vao khoi dong, dieu phoi sanitize roi resume qua run_startup.", ["entry-point","khoi-dong","dieu-phoi"]),
"sever/startup/resume.py": ("Quet job gian doan khi khoi dong, danh dau interrupted va requeue theo pham vi.", ["khoi-dong","phuc-hoi","requeue"]),
"sever/telemetry/delivery_worker.py": ("Worker gui su kien telemetry ra he thong thu thap.", ["worker","telemetry","gui-su-kien"]),
"sever/tests/test_audio_chunk_worker.py": ("Kiem thu worker va service chia doan audio cung khoi tao trang thai chunk.", ["test","kiem-thu","audio-chunk"]),
"sever/tests/test_blackboard.py": ("Bo fixture FakeRedis va kiem thu dien rong cho thao tac blackboard.", ["test","kiem-thu","blackboard","fixture"]),
"sever/tests/test_blackboard_cas.py": ("Kiem thu CAS trang thai stage va job, gom tranh chap va dinh tuyen pham vi.", ["test","kiem-thu","cas"]),
"sever/tests/test_browser_controller.py": ("Kiem thu controller va process trinh duyet, reserve release va quan ly profile.", ["test","kiem-thu","trinh-duyet"]),
"sever/tests/test_events.py": ("Kiem thu su kien pipeline, consumer group va ban ghi audit.", ["test","kiem-thu","su-kien"]),
"sever/tests/test_final_concat_worker.py": ("Kiem thu worker ghep final, thu tu chunk overlay, toc do va giai phong slot.", ["test","kiem-thu","ghep-final"]),
"sever/tests/test_integration.py": ("Kiem thu tich hop worker metadata, download, job-init, publish, STT, translate va TTS.", ["test","kiem-thu","tich-hop"]),
"sever/tests/test_job_init_worker.py": ("Kiem thu worker khoi tao job, playlist, slot pipeline va tu phuc hoi.", ["test","kiem-thu","khoi-tao-job"]),
"sever/tests/test_metadata_download_bilibili.py": ("Kiem thu metadata va download Bilibili, tai khoan, cookie va cau hinh tier.", ["test","kiem-thu","bilibili"]),
"sever/tests/test_observer_worker.py": ("Kiem thu worker quan sat gom heartbeat, timeout ket va don job hong.", ["test","kiem-thu","giam-sat"]),
"sever/tests/test_orphan_job_janitor.py": ("Kiem thu don job mo coi che do dry-run, xoa key va tu choi job authoritative.", ["test","kiem-thu","don-dep"]),
"sever/tests/test_properties.py": ("Kiem thu thuoc tinh P1-P6 cho enum, ma tran chuyen doi, su kien va key.", ["test","kiem-thu","thuoc-tinh"]),
"sever/tests/test_properties_full.py": ("Kiem thu thuoc tinh mo rong cho worker, payload su kien, loi va audit.", ["test","kiem-thu","thuoc-tinh"]),
"sever/tests/test_publish_worker.py": ("Kiem thu worker publish, manifest upload, thumbnail va series short-film.", ["test","kiem-thu","xuat-ban"]),
"sever/tests/test_recovery_classifier.py": ("Kiem thu classifier phuc hoi tren job terminal, artifact thieu va retry.", ["test","kiem-thu","phan-loai"]),
"sever/tests/test_recovery_runtime.py": ("Kiem thu runtime phuc hoi quy mo lon gom quet blackboard va requeue.", ["test","kiem-thu","phuc-hoi","runtime"]),
"sever/tests/test_recovery_snapshot.py": ("Kiem thu snapshot phuc hoi gom queue, inflight, readiness va artifact.", ["test","kiem-thu","snapshot"]),
"sever/tests/test_resume_recovery_runtime.py": ("Kiem thu resume khoi dong ket hop recovery runtime va khoa dong thoi.", ["test","kiem-thu","khoi-dong","phuc-hoi"]),
"sever/tests/test_series_doctor.py": ("Kiem thu chan doan series gom prune, cho, resume va khoi dong lai sach.", ["test","kiem-thu","chan-doan"]),
"sever/tests/test_spillover.py": ("Kiem thu spillover thu muc output khi o dia day hoac mat ket noi.", ["test","kiem-thu","luu-tru"]),
"sever/tests/test_stage_readiness.py": ("Kiem thu dieu kien readiness cua publish, TTS va overlay theo artifact.", ["test","kiem-thu","san-sang"]),
"sever/tests/test_stage_readiness_workflow.py": ("Kiem thu workflow readiness render segment cho subtitle-only va TTS-dubbed.", ["test","kiem-thu","san-sang"]),
"sever/tests/test_stage_worker_base.py": ("Kiem thu lop nen stage worker gom lifecycle, heartbeat va xoa loi.", ["test","kiem-thu","worker","vong-doi"]),
"sever/tests/test_stt_worker.py": ("Kiem thu worker STT, adapter, segment rong va persist count.", ["test","kiem-thu","stt"]),
"sever/tests/test_transitions.py": ("Kiem thu ma tran chuyen doi StageState va JobStatus cung gia tri enum.", ["test","kiem-thu","chuyen-doi"]),
"sever/tests/test_translate_worker.py": ("Kiem thu worker translate, da ngon ngu TTS, overlay va title.", ["test","kiem-thu","dich-thuat"]),
"sever/tests/test_upload_queue_worker_audit.py": ("Kiem thu audit hang doi upload gom manifest, entry, thu tu va ghost.", ["test","kiem-thu","hang-doi","kiem-toan"]),
"sever/tests/test_watcher_worker.py": ("Kiem thu worker watcher gom lenh string va JSON, payload job va scan nguon.", ["test","kiem-thu","giam-sat","lenh"]),
"sever/tests/test_watermark_worker.py": ("Kiem thu worker watermark gom phat hien vung blur va loc sub voi watermark.", ["test","kiem-thu","watermark"]),
"sever/workers/audio_chunk_worker.py": ("Worker chia audio thanh chunk va phat su kien cho stage tiep theo.", ["worker","audio-chunk","pipeline"]),
"sever/workers/job_init_worker.py": ("Worker khoi tao job, xu ly playlist va Bilibili, slot pipeline va trang thai chan.", ["worker","khoi-tao-job","pipeline"]),
}

def cx(n):
    if n < 50:
        return "simple"
    if n <= 200:
        return "moderate"
    return "complex"

def sym_tags(kind, ftags):
    t = []
    for x in [kind] + list(ftags):
        if x not in t:
            t.append(x)
    while len(t) < 3:
        t.append("ma-nguon")
    return t[:4]

for bi in (3, 4):
    ext = json.load(open(TMP + "/ua-file-extract-results-%d.json" % bi, encoding="utf-8"))
    inp = json.load(open(TMP + "/ua-file-analyzer-input-%d.json" % bi, encoding="utf-8"))
    imp = inp["batchImportData"]
    nodes, edges = [], []
    seen = set()
    for r in ext["results"]:
        p = r["path"]
        ne = r.get("nonEmptyLines", 0)
        short, ftags = META[p]
        fid = "file:" + p
        nodes.append({"id": fid, "type": "file", "name": p.split("/")[-1], "filePath": p, "summary": short, "tags": ftags, "complexity": cx(ne)})
        seen.add(fid)
        exps = set(e["name"] for e in (r.get("exports") or []))
        for c in (r.get("classes") or []):
            ln = c["endLine"] - c["startLine"] + 1
            nm = len(c.get("methods") or [])
            if nm >= 2 or ln >= 20 or c["name"] in exps:
                cid = "class:%s:%s" % (p, c["name"])
                ms = ", ".join((c.get("methods") or [])[:6])
                low = short[0].lower() + short[1:]
                nodes.append({"id": cid, "type": "class", "name": c["name"], "filePath": p, "lineRange": [c["startLine"], c["endLine"]], "summary": "Lop %s trong %s gom %d phuong thuc (%s), dam nhan %s" % (c["name"], p.split("/")[-1], nm, ms, low), "tags": sym_tags("lop", ftags), "complexity": cx(ln)})
                seen.add(cid)
                edges.append({"source": fid, "target": cid, "type": "contains", "direction": "forward", "weight": 1.0})
                if c["name"] in exps:
                    edges.append({"source": fid, "target": cid, "type": "exports", "direction": "forward", "weight": 0.8})
        for f in (r.get("functions") or []):
            ln = f["endLine"] - f["startLine"] + 1
            if ln >= 10 or f["name"] in exps:
                nid = "function:%s:%s" % (p, f["name"])
                step = f["name"].lstrip("_").replace("_", " ")
                kind = "kiem-thu" if f["name"].startswith("test_") else "ham"
                low = short[0].lower() + short[1:]
                nodes.append({"id": nid, "type": "function", "name": f["name"], "filePath": p, "lineRange": [f["startLine"], f["endLine"]], "summary": "Ham %s trong %s dam nhan buoc %s thuoc %s" % (f["name"], p.split("/")[-1], step, low), "tags": sym_tags(kind, ftags), "complexity": cx(ln)})
                seen.add(nid)
                edges.append({"source": fid, "target": nid, "type": "contains", "direction": "forward", "weight": 1.0})
                if f["name"] in exps:
                    edges.append({"source": fid, "target": nid, "type": "exports", "direction": "forward", "weight": 0.8})
    exp_imp = sum(len(v) for v in imp.values())
    for src, tgts in imp.items():
        for t in tgts:
            edges.append({"source": "file:" + src, "target": "file:" + t, "type": "imports", "direction": "forward", "weight": 0.7})
    got_imp = sum(1 for e in edges if e["type"] == "imports")
    assert got_imp == exp_imp, (bi, got_imp, exp_imp)
    assert len(set(n["id"] for n in nodes)) == len(nodes)
    assert all(e["source"] != e["target"] for e in edges)
    for n in nodes:
        assert n["summary"] and len(n["tags"]) >= 3, (bi, n["id"])
    files_sorted = sorted(inp["batchFiles"], key=lambda x: x["path"])
    paths = [x["path"] for x in files_sorted]
    nn, ne2 = len(nodes), len(edges)
    if nn <= 60 and ne2 <= 120:
        parts = 1
    else:
        parts = int(math.ceil(max(nn / 60.0, ne2 / 120.0)))
    chunk = int(math.ceil(len(paths) / parts))
    tw_n = 0
    tw_e = 0
    for k in range(1, parts + 1):
        grp = set(paths[(k-1)*chunk:k*chunk])
        pn = [n for n in nodes if n.get("filePath") in grp]
        ids = set(n["id"] for n in pn)
        pe = [e for e in edges if e["source"] in ids]
        for e in pe:
            ok = e["target"] in ids or e["target"].startswith("file:") or e["target"].startswith("function:") or e["target"].startswith("class:")
            assert ok, (bi, k, e)
        if parts == 1:
            fn = "%s/batch-%d.json" % (OUT, bi)
        else:
            fn = "%s/batch-%d-part-%d.json" % (OUT, bi, k)
        json.dump({"nodes": pn, "edges": pe}, open(fn, "w", encoding="utf-8"), ensure_ascii=False)
        tw_n += len(pn)
        tw_e += len(pe)
    assert tw_n == nn and tw_e == ne2, (bi, tw_n, nn, tw_e, ne2)
    print("batch %d: files=%d nodes=%d edges=%d imports=%d parts=%d" % (bi, len(paths), nn, ne2, got_imp, parts))
