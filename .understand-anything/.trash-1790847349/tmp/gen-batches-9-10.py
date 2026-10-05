import json

UA = 'C:/Users/MaiThanhChu/Desktop/reup/Autoreup/.understand-anything'
KG = json.load(open(UA + '/knowledge-graph.json'))
KG_FILES = {n['id']: n for n in KG.get('nodes', []) if n.get('filePath')}

FILE_META = {
 'sever/tests/test_empirical_pipelining_challenger.py': ('Kiểm thử thực nghiệm pipeline song song: deduplication queue dưới concurrency cao, cô lập queue đa chunk đa ngôn ngữ, race condition TTS-watermark, barrier gating ngoài thứ tự và benchmark pipelined so với tuần tự.', ['test', 'pipeline', 'concurrency', 'benchmarking'], 'complex'),
 'sever/tests/test_ffmpeg_runner.py': ('Unit test cho FFmpegRunner. Kiểm tra fallback binary path, concat an toàn dùng list file, escape path, và fallback duration khi thiếu ffprobe.', ['test', 'ffmpeg', 'unit-test'], 'moderate'),
 'sever/tests/test_hwaccel.py': ('Kiểm thử phát hiện tăng tốc phần cứng: detect_hwaccel các chế độ auto, nvenc, qsv, vaapi và fallback CPU, build encode flags, normalize preset và chọn GPU NVENC tốt nhất.', ['test', 'hwaccel', 'encoding'], 'moderate'),
 'sever/tests/test_m3_concurrency_benchmarks.py': ('Benchmark đồng thời M3: tiết kiệm overlap watermark, overlay chunk0 khởi động trước khi chunk3 xong STT và TTS, mô phỏng đa worker, va chạm barrier watermark-TTS, vòng đời key Redis và cleanup inflight.', ['test', 'concurrency', 'benchmarking', 'pipeline'], 'complex'),
 'sever/tests/test_m4_adversarial_overlay_scale.py': ('Kiểm thử đối kháng mở rộng overlay: burst 8 chunk đồng thời, barrier gating ngoài thứ tự hỗn loạn, lỗi worker dọn file temp và retry phục hồi, ma trận đa ngôn ngữ, race claim inflight, chunk câm hoặc thiếu audio, chống trigger kép và pipeline đa ngôn ngữ bất đối xứng.', ['test', 'adversarial', 'overlay', 'concurrency'], 'complex'),
 'sever/tests/test_m4_challenger2_empirical.py': ('Kiểm thử thực nghiệm đối kháng challenger 2: ghi atomic đồng thời không file hỏng, render lỗi dọn file temp, đọc liên tục trong khi ghi đè atomic, bão duplicate với bảo vệ inflight, stampede worker song song, cô lập chunk giữa các job, fuzzing config tĩnh và race barrier 8 chunk.', ['test', 'adversarial', 'atomic-write', 'concurrency'], 'complex'),
 'sever/tests/test_m4_overlay_worker_scale.py': ('Kiểm thử scale overlay worker: số worker mặc định và env override, registry và reconciler seed và scale, queue item chuẩn hoá có hoặc không ngôn ngữ, dedup consumer, loại claim trùng inflight, 4 worker xử lý 4 chunk, file temp atomic, emit final concat theo thứ tự hoàn thành và render đa ngôn ngữ.', ['test', 'overlay', 'scaling', 'concurrency'], 'complex'),
 'sever/tests/test_m5_acceptance_e2e.py': ('Kiểm thử chấp nhận end-to-end 5 tầng: hợp đồng watermark stride, encoder, registry và streaming, video lỗi, cleanup atomic khi render lỗi, domino readiness tới concat, benchmark workload 17.5 phút, 4 worker render đồng thời, OCR nhanh video dài, toàn vẹn concat stream-copy, fallback CPU và loại trừ claim trùng inflight.', ['test', 'acceptance', 'end-to-end', 'pipeline'], 'complex'),
 'sever/tests/test_opencv_inpaint_service.py': ('Kiểm thử inpaint OpenCV Telea: detect segment subtitle kèm polygon, render overlay inpaint video và mask glyph text giữ frame sạch nguyên vẹn.', ['test', 'inpaint', 'opencv', 'overlay'], 'moderate'),
 'sever/tests/test_overlay_chunk_worker.py': ('Unit test cho OverlayChunkWorker. Kiểm tra merge detected blur regions với profile regions, skip auto-box khi không có regions, và xử lý speechless chunk.', ['test', 'overlay', 'worker', 'unit-test'], 'moderate'),
 'sever/tests/test_pipelined_stage_transitions.py': ('Kiểm thử chuyển stage pipeline: download worker chỉ emit watermark, readiness watermark và translate, STT emit job translate khi xong chunk, translate chờ TTS, TTS emit overlay chunk khi watermark xong và trì hoãn khi watermark đang chạy, watermark emit audio chunk.', ['test', 'pipeline', 'stage-transition', 'readiness'], 'complex'),
 'sever/tests/test_watermark_vision_service.py': ('Unit test cho WatermarkVisionService. Kiểm tra sampling, text box detection, vote regions, và end-to-end detect_regions với fake OCR.', ['test', 'ocr', 'watermark', 'unit-test'], 'moderate'),
 'sever/workers/download_worker.py': ('Pipeline worker orchestrating video download: loads input with Bilibili cookie/profile resolution, downloads via DownloadAdapter, applies default speed, persists results.', ['worker', 'download', 'pipeline', 'tested'], 'complex'),
 'sever/workers/final_concat_worker.py': ('Worker cho stage final_concat. Nối các overlay chunk thành video hoàn chỉnh, hỗ trợ ghép series short film, cleanup intermediate files, persist kết quả vào database và blackboard.', ['worker', 'concat', 'pipeline', 'video-processing'], 'complex'),
 'sever/workers/overlay_chunk_worker.py': ('Worker cho stage overlay_chunk. Load input từ chunk data, gọi OverlayRenderService để render overlay, merge detected blur regions với profile config, persist output và emit next stage.', ['worker', 'overlay', 'pipeline', 'render', 'tested'], 'moderate'),
 'sever/workers/stt_worker.py': ('STTWorker pipeline stage: transcribe audio chunk to text segments, persist to Redis, emit translate queue.', ['pipeline', 'stt', 'worker', 'transcription', 'tested'], 'moderate'),
 'sever/workers/translate_worker.py': ('TranslateWorker pipeline stage: dịch segments sang target languages, persist translated text, emit TTS queue.', ['pipeline', 'translate', 'worker', 'multi-language', 'tested'], 'complex'),
 'sever/workers/tts_worker.py': ('Pipeline worker xu ly TTS stage. Nhan segment hash voi translated text, goi TTS service, persist audio path, emit overlay chunk.', ['worker', 'tts', 'pipeline', 'audio-generation', 'tested'], 'complex'),
 'sever/workers/watermark_worker.py': ('Worker cho stage watermark. Phát hiện vùng watermark/text trên video source dùng vision service hoặc static regions từ job data. Hỗ trợ fallback detector chain và normalize regions.', ['worker', 'watermark', 'pipeline', 'detection'], 'moderate'),
 'sever/adapters.py': ('Entry-point file aggregating all pipeline adapter wrappers (audio chunk, download, metadata, STT, translate, TTS) and re-exporting shared tier config and render profile helpers.', ['entry-point', 'adapter', 'aggregator', 'pipeline', 'tested'], 'moderate'),
 'sever/adapters_audio_chunk.py': ('Provides AudioChunkAdapter that splits audio into timed segments and AudioChunkResult dataclass carrying chunk paths and split points.', ['adapter', 'audio', 'chunk', 'pipeline-stage'], 'simple'),
 'sever/adapters_download.py': ('Large DownloadAdapter orchestrating BBDown, yt-dlp, and browser-based download strategies with cookie/auth handling, video duration validation, and timeout monitoring.', ['adapter', 'download', 'video', 'bilibili', 'tested'], 'complex'),
 'sever/adapters_metadata.py': ('MetadataAdapter fetching video metadata via BilibiliService, detecting source language, downloading thumbnails, and producing MetadataResult.', ['adapter', 'metadata', 'bilibili', 'pipeline-stage'], 'moderate'),
 'sever/adapters_stt.py': ('Bộ chuyển đổi STT: wrapper cho faster_whisper, whisper_timestamped với xử lý segment nâng cao (merge, split, trim).', ['stt', 'speech-to-text', 'wrapper', 'audio-processing'], 'complex'),
 'sever/adapters_translate.py': ('TranslateAdapter wrapping TranslationService, providing translator resolution and segment-to-batch conversion for pipeline translation stage.', ['adapter', 'translation', 'pipeline-stage'], 'simple'),
 'sever/services/translation_service.py': ('Core translation service supporting multi-tier LLM translation with Redis-backed cooldowns, validation, prompt construction, and title/segment translation.', ['service', 'translation', 'llm', 'pipeline-core'], 'complex'),
 'sever/tests/test_adapters.py': ('Comprehensive tests for all adapter modules, verifying public surfaces stay narrow, download/fallback behavior, TTS engine resolution, and architecture invariants.', ['test', 'adapter', 'architecture', 'regression'], 'complex'),
 'sever/tests/test_download_vip_fallback.py': ('Kiểm thử fallback VIP khi tải: adapter báo lỗi VIP required, BBDown ngắn fallback sang yt-dlp, worker đánh dấu failed với lỗi vĩnh viễn và apply default speed giữ intro trim.', ['test', 'download', 'vip-fallback'], 'moderate'),
 'sever/tests/test_metadata_series_title_reuse.py': ('Kiểm thử MetadataWorker series title reuse caching và move output dir idempotency.', ['test', 'metadata', 'series-title', 'caching'], 'moderate'),
 'sever/tests/test_stt_token_timestamps.py': ('Kiểm thử STT token timestamp preservation: split/merge segments by audio islands, punctuation, target duration.', ['test', 'stt', 'token-timestamps', 'segmentation'], 'complex'),
 'sever/workers/metadata_worker.py': ('Pipeline worker that fetches metadata, resolves/reuses series titles, translates title, relocates thumbnail, and persists enriched job fields.', ['worker', 'metadata', 'pipeline', 'title-translation', 'tested'], 'complex'),
}

CLASS_SUMMARY = {
 'DownloadWorker': 'Worker tải video: resolve cookie và profile Bilibili, tải qua DownloadAdapter, áp tốc độ mặc định, persist kết quả và emit stage watermark.',
 'FinalConcatWorker': 'Worker nối cuối: ghép overlay chunk thành video hoàn chỉnh, hỗ trợ series short film, cleanup artifact, persist DB và blackboard rồi emit publish.',
 'OverlayChunkWorker': 'Worker render overlay từng chunk: chuẩn bị vùng phụ đề động, gọi OverlayRenderService, merge blur region phát hiện được với cấu hình và emit final concat.',
 'STTWorker': 'Worker chuyển giọng nói thành text từng audio chunk qua STT service, persist segment và emit queue translate.',
 'TranslateWorker': 'Worker dịch segment sang các ngôn ngữ đích qua translation service, persist bản dịch và emit queue TTS.',
 'TTSWorker': 'Worker tổng hợp giọng nói: resolve voice theo ngôn ngữ và kênh, gọi TTS engine, chuẩn hoá tốc độ audio, hỗ trợ xử lý batch và emit overlay chunk.',
 'WatermarkWorker': 'Worker phát hiện vùng watermark trên video nguồn qua chuỗi detector fallback, chuẩn hoá region và emit audio chunk.',
 'MetadataWorker': 'Worker lấy metadata video, tái dùng và cache series title, dịch tiêu đề, di dời thumbnail và persist job fields.',
 'DownloadAdapter': 'Adapter tải video đa chiến lược BBDown, yt-dlp và browser fallback, kèm xác thực thời lượng và giám sát timeout.',
 'MetadataAdapter': 'Adapter lấy metadata Bilibili, nhận diện ngôn ngữ nguồn và tạo tiêu đề output an toàn.',
 'STTTranscriber': 'Transcriber quản lý vòng đời model STT với lazy load, idle cleanup, transcribe chunk và chuẩn hoá timestamp câu.',
 'STTAdapter': 'Adapter hậu xử lý segment STT: tách theo silence, merge mảnh vỡ, trim theo audio và token timestamp, lấp gap và chia segment dài.',
 'TranslateAdapter': 'Adapter bọc TranslationService, resolve translator và chuyển segment thành batch dịch.',
 'TranslationService': 'Service dịch đa tầng LLM với cooldown theo tier trên Redis, salvage và parse JSON/SSE response, validate và dịch tiêu đề.',
 'TranslationValidator': 'Validator làm sạch text dịch, phát hiện ký tự Hán và kiểm tra tính hợp lệ bản dịch.',
 'AudioChunkAdapter': 'Adapter chia audio thành các chunk theo mốc thời gian cho pipeline STT.',
}

KW_PHRASE = [
 ('deduplication', 'loại trùng lặp queue'), ('dedup', 'loại trùng lặp'),
 ('race_condition', 'điều kiện race'), ('race', 'điều kiện race'),
 ('barrier', 'cổng barrier'), ('inflight', 'claim inflight'),
 ('benchmark', 'đo hiệu năng'), ('latency', 'độ trễ'),
 ('concurrency', 'đồng thời'), ('concurrent', 'đồng thời'),
 ('fallback', 'cơ chế fallback'), ('reencode', 'mã hoá lại'),
 ('concat', 'nối video'), ('overlay', 'overlay'),
 ('watermark', 'watermark'), ('inpaint', 'inpaint Telea'),
 ('ocr', 'OCR'), ('subtitle', 'phụ đề'),
 ('hwaccel', 'tăng tốc phần cứng'), ('nvenc', 'encoder NVENC'),
 ('vaapi', 'VAAPI'), ('qsv', 'QSV'), ('hw_encode', 'mã hoá phần cứng'),
 ('ffmpeg', 'FFmpeg'), ('ffprobe', 'ffprobe'),
 ('stt', 'nhận dạng giọng nói'), ('transcrib', 'nhận dạng giọng nói'),
 ('translat', 'dịch thuật'), ('tts', 'tổng hợp giọng nói'),
 ('token_timestamps', 'token timestamp'), ('timestamps', 'timestamp'),
 ('trim', 'cắt xén'), ('split', 'chia segment'), ('merge', 'gộp segment'),
 ('segment', 'segment'), ('chunk', 'chunk'),
 ('download', 'tải video'), ('vip', 'VIP'), ('cookie', 'cookie'),
 ('playlist', 'playlist'), ('ytdlp', 'yt-dlp'), ('bbdown', 'BBDown'),
 ('metadata', 'metadata'), ('series_title', 'tiêu đề series'),
 ('registry', 'registry'), ('reconciler', 'reconciler'), ('scaling', 'mở rộng'),
 ('atomic', 'ghi atomic'), ('adversarial', 'đối kháng'),
 ('acceptance', 'chấp nhận'), ('e2e', 'đầu cuối'),
 ('readiness', 'sẵn sàng stage'), ('transition', 'chuyển stage'),
 ('pipeline', 'pipeline'), ('worker', 'worker'),
 ('queue', 'hàng đợi'), ('redis', 'Redis'),
 ('zoom', 'zoom'), ('mute', 'tắt tiếng'), ('audio', 'audio'),
 ('adapter', 'adapter'), ('bridge', 'bridge'),
 ('surface', 'bề mặt public'), ('narrow', 'thu hẹp'),
 ('detect', 'phát hiện'), ('vote', 'bình chọn vùng'),
 ('glyph', 'glyph chữ'), ('mask', 'mask'),
 ('speed', 'tốc độ'), ('cfr', 'CFR'), ('duration', 'thời lượng'),
 ('preset', 'preset'), ('gpu', 'GPU'),
]

def intent_phrases(name):
    low = name.lower()
    out = []
    for kw, ph in KW_PHRASE:
        if kw in low and ph not in out:
            out.append(ph)
        if len(out) == 2:
            break
    return out or ['hành vi mục tiêu']

FILE_DOMAIN = {
 'test_ffmpeg_runner': 'ffmpeg', 'test_hwaccel': 'hwaccel',
 'test_empirical_pipelining_challenger': 'pipeline',
 'test_m3_concurrency_benchmarks': 'concurrency',
 'test_m4_adversarial_overlay_scale': 'overlay',
 'test_m4_challenger2_empirical': 'atomic-write',
 'test_m4_overlay_worker_scale': 'overlay',
 'test_m5_acceptance_e2e': 'pipeline',
 'test_opencv_inpaint_service': 'inpaint',
 'test_overlay_chunk_worker': 'overlay',
 'test_pipelined_stage_transitions': 'pipeline',
 'test_watermark_vision_service': 'watermark',
 'test_adapters': 'adapter', 'test_download_vip_fallback': 'download',
 'test_metadata_series_title_reuse': 'metadata',
 'test_stt_token_timestamps': 'stt',
}

def file_kind_tag(path):
    base = path.split('/')[-1].replace('.py', '')
    if 'benchmark' in base or 'm3_' in base or 'm5_' in base:
        return 'benchmark'
    if 'adversarial' in base or 'challenger' in base:
        return 'adversarial'
    if 'acceptance' in base or 'e2e' in base:
        return 'acceptance'
    if base.startswith('test_'):
        return 'unit-test'
    if '/workers/' in path:
        return 'worker'
    if 'adapters' in base:
        return 'adapter'
    return 'service'

def cx(lines, th):
    if lines < th[0]:
        return 'simple'
    if lines < th[1]:
        return 'moderate'
    return 'complex'

def build_batch(bi):
    inp = json.load(open(UA + '/tmp/ua-file-analyzer-input-%d.json' % bi))
    ext = json.load(open(UA + '/tmp/ua-file-extract-results-%d.json' % bi))
    res_map = {r['path']: r for r in ext['results']}
    nodes, edges = [], []
    for f in inp['batchFiles']:
        p = f['path']
        r = res_map[p]
        base = p.split('/')[-1]
        stem = base.replace('.py', '')
        if p in FILE_META:
            summary, tags, _c = FILE_META[p]
        else:
            summary, tags, _c = FILE_META[p]
        non_empty = r.get('nonEmptyLines', f['sizeLines'])
        comp = 'simple' if non_empty < 50 else ('moderate' if non_empty < 200 else 'complex')
        nodes.append({'id': 'file:' + p, 'type': 'file', 'name': base,
                      'filePath': p, 'summary': summary, 'tags': tags, 'complexity': comp})
        exp_names = set(e['name'] for e in r.get('exports', []))
        for fn in r.get('functions', []):
            ln = fn['endLine'] - fn['startLine'] + 1
            exported = fn['name'] in exp_names
            if not (ln >= 10 or exported):
                continue
            fid = 'function:%s:%s' % (p, fn['name'])
            if fn['name'].startswith('test_'):
                dom = FILE_DOMAIN.get(stem, 'pipeline')
                ph = intent_phrases(fn['name'])
                s = 'Hàm kiểm thử %s kiểm tra %s trong %s.' % (fn['name'], ' và '.join(ph), base)
                t = ['test', dom, file_kind_tag(p)]
            elif fn['name'].startswith('_'):
                s = 'Hàm hỗ trợ %s dựng fixture, worker hoặc mock dùng chung cho các kiểm thử trong %s.' % (fn['name'], base)
                t = ['test', FILE_DOMAIN.get(stem, 'pipeline'), 'helper']
            else:
                ph = intent_phrases(fn['name'])
                s = 'Hàm %s xử lý %s trong %s.' % (fn['name'], ' và '.join(ph), base)
                t = ['utility', FILE_DOMAIN.get(stem, 'pipeline'), 'helper']
            nodes.append({'id': fid, 'type': 'function', 'name': fn['name'],
                          'filePath': p, 'lineRange': [fn['startLine'], fn['endLine']],
                          'summary': s, 'tags': t, 'complexity': cx(ln, (15, 50))})
            edges.append({'source': 'file:' + p, 'target': fid, 'type': 'contains', 'direction': 'forward', 'weight': 1.0})
            if exported:
                edges.append({'source': 'file:' + p, 'target': fid, 'type': 'exports', 'direction': 'forward', 'weight': 0.8})
        for cl in r.get('classes', []):
            ln = cl['endLine'] - cl['startLine'] + 1
            exported = cl['name'] in exp_names
            if not (len(cl.get('methods', [])) >= 2 or ln >= 20 or exported):
                continue
            cid = 'class:%s:%s' % (p, cl['name'])
            if cl['name'] in CLASS_SUMMARY:
                s = CLASS_SUMMARY[cl['name']]
            elif cl['name'].startswith('_'):
                s = 'Lớp mock %s mô phỏng service hoặc adapter cho kiểm thử trong %s.' % (cl['name'], base)
            elif cl['name'].startswith('Test'):
                s = 'Nhóm kiểm thử %s gom các case kiểm tra %s trong %s.' % (cl['name'], ' và '.join(intent_phrases(cl['name'])), base)
            else:
                s = 'Lớp %s trong %s.' % (cl['name'], base)
            if cl['name'].startswith('Test'):
                t = ['test', FILE_DOMAIN.get(stem, 'pipeline'), file_kind_tag(p)]
            elif cl['name'].startswith('_'):
                t = ['test', FILE_DOMAIN.get(stem, 'pipeline'), 'mock']
            else:
                t = [file_kind_tag(p), FILE_DOMAIN.get(stem, 'pipeline'), 'class']
            nodes.append({'id': cid, 'type': 'class', 'name': cl['name'],
                          'filePath': p, 'lineRange': [cl['startLine'], cl['endLine']],
                          'summary': s, 'tags': t, 'complexity': cx(ln, (50, 200))})
            edges.append({'source': 'file:' + p, 'target': cid, 'type': 'contains', 'direction': 'forward', 'weight': 1.0})
            if exported:
                edges.append({'source': 'file:' + p, 'target': cid, 'type': 'exports', 'direction': 'forward', 'weight': 0.8})
    for fp, targets in inp['batchImportData'].items():
        for t in targets:
            edges.append({'source': 'file:' + fp, 'target': 'file:' + t, 'type': 'imports', 'direction': 'forward', 'weight': 0.7})
    in_batch = set(f['path'] for f in inp['batchFiles'])
    for fp, targets in inp['batchImportData'].items():
        if '/tests/' not in fp:
            continue
        for t in targets:
            if '/tests/' in t or t == fp or t not in in_batch:
                continue
            if ('file:' + fp) == ('file:' + t):
                continue
            edges.append({'source': 'file:' + t, 'target': 'file:' + fp, 'type': 'tested_by', 'direction': 'forward', 'weight': 0.5})
    return inp, nodes, edges

def write_parts(bi, inp, nodes, edges):
    files_sorted = sorted(f['path'] for f in inp['batchFiles'])
    node_count, edge_count = len(nodes), len(edges)
    parts = max(1, -(-max(node_count / 60, edge_count / 120) // 1) if False else 0)
    import math
    parts = max(1, math.ceil(max(node_count / 60, edge_count / 120)))
    while True:
        size = math.ceil(len(files_sorted) / parts)
        chunks = [files_sorted[i:i + size] for i in range(0, len(files_sorted), size)]
        ok = True
        for ch in chunks:
            ns = [n for n in nodes if n.get('filePath') in ch]
            ids = set(n['id'] for n in ns)
            es = [e for e in edges if e['source'] in ids]
            if len(ns) > 60 or len(es) > 120:
                ok = False
                break
        if ok or parts >= len(files_sorted):
            break
        parts += 1
    out_files = []
    for k, ch in enumerate(chunks, 1):
        ns = [n for n in nodes if n.get('filePath') in ch]
        ids = set(n['id'] for n in ns)
        es = [e for e in edges if e['source'] in ids]
        if len(chunks) == 1:
            fn = UA + '/intermediate/batch-%d.json' % bi
        else:
            fn = UA + '/intermediate/batch-%d-part-%d.json' % (bi, k)
        json.dump({'nodes': ns, 'edges': es}, open(fn, 'w'), ensure_ascii=False)
        json.load(open(fn))
        n_imp = sum(1 for e in es if e['type'] == 'imports')
        out_files.append((fn, len(ns), len(es), n_imp))
    return out_files

for bi in [9, 10]:
    inp, nodes, edges = build_batch(bi)
    exp_imp = sum(len(v) for v in inp['batchImportData'].values())
    got_imp = sum(1 for e in edges if e['type'] == 'imports')
    assert got_imp == exp_imp, (bi, got_imp, exp_imp)
    files = [n for n in nodes if n['type'] == 'file']
    assert len(files) == len(inp['batchFiles']), (bi, len(files))
    ids = [n['id'] for n in nodes]
    assert len(ids) == len(set(ids)), 'dup ids batch %d' % bi
    for e in edges:
        assert e['source'] != e['target'], e
    outs = write_parts(bi, inp, nodes, edges)
    print('BATCH %d: nodes=%d edges=%d imports=%d (expect %d)' % (bi, len(nodes), len(edges), got_imp, exp_imp))
    for fn, nn, ne, ni in outs:
        print('  %s nodes=%d edges=%d imports=%d' % (fn.split('/')[-1], nn, ne, ni))
