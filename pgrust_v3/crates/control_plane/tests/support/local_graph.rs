use axum::{
    body::Body,
    http::{Request, StatusCode},
    Router,
};
use control_plane::{ClaimResponse, ClaimedTask};
use serde_json::{json, Value};
use tower::ServiceExt;

pub async fn send(app: &Router, method: &str, path: &str, body: Value) -> (StatusCode, Value) {
    let request = Request::builder()
        .method(method)
        .uri(path)
        .header("content-type", "application/json")
        .body(Body::from(body.to_string()))
        .unwrap();
    let response = app.clone().oneshot(request).await.unwrap();
    let status = response.status();
    let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
        .await
        .unwrap();
    (
        status,
        serde_json::from_slice(&bytes).unwrap_or_else(|_| json!(String::from_utf8_lossy(&bytes))),
    )
}

pub async fn intake(app: &Router, job: &str, chunks: u32, languages: &[&str]) -> Value {
    let (status, view) = send(app, "POST", "/v1/jobs", json!({
        "job_id":job, "source_url":"fixtures/input.mp4", "num_chunks":chunks, "target_languages":languages
    })).await;
    assert_eq!(status, StatusCode::CREATED, "{view}");
    assert_eq!(view["pending_tasks"], 1);
    view
}

pub async fn claim(app: &Router, stages: &[&str], max: usize) -> Vec<ClaimedTask> {
    let (status, body) = send(
        app,
        "POST",
        "/internal/workers/claim",
        json!({"worker_id":"fake", "stages":stages, "max_tasks":max}),
    )
    .await;
    if status == StatusCode::NO_CONTENT {
        assert_eq!(body, "");
        return vec![];
    }
    assert_eq!(status, StatusCode::OK, "{body}");
    serde_json::from_value::<ClaimResponse>(body).unwrap().tasks
}

pub fn completion(task: &ClaimedTask, kind: &str) -> Value {
    let mut output = json!({"kind":kind});
    if kind != "initialized" {
        assert!(task.payload["output_path"].is_string());
        output["path"] = task.payload["output_path"].clone();
    }
    json!({"task_id":task.task_id,"lease_id":task.lease_id,"fencing_token":task.fencing_token,"artifacts":output})
}

pub fn source_probe(task: &ClaimedTask, duration_ms: u64) -> Value {
    json!({"kind":"source_probed", "duration_ms":duration_ms, "path":task.payload["output_path"], "size_bytes":3})
}

pub async fn complete(app: &Router, body: Value) -> (StatusCode, Value) {
    send(app, "POST", "/internal/workers/complete", body).await
}

pub async fn finish_watermark(app: &Router, regions: Value) {
    let task = claim(app, &["watermark"], 1)
        .await
        .pop()
        .expect("watermark task");
    let body = json!({
        "task_id": task.task_id,
        "lease_id": task.lease_id,
        "fencing_token": task.fencing_token,
        "artifacts": {"kind": "watermark_plan", "regions": regions},
    });
    assert_eq!(complete(app, body).await.0, StatusCode::OK);
}

pub async fn intake_replays_without_replacing_job(app: &Router) {
    let body = json!({"job_id":"idempotent-intake", "source_url":"fixtures/input.mp4",
                     "num_chunks":1, "target_languages":["vi"], "priority_boost":2});
    let submit = || send(app, "POST", "/v1/jobs", body.clone());
    let (first, replay) = tokio::join!(submit(), submit());
    assert_eq!(first.0, StatusCode::CREATED, "{}", first.1);
    assert_eq!(replay, first);
    assert_eq!(send(app, "POST", "/agent/reprioritize", json!({
        "job_id":"idempotent-intake","idempotency_key":"change-priority","priority_boost":5,"reason":"test"
    })).await.0, StatusCode::OK);
    assert_eq!(
        submit().await.1["priority_boost"],
        5,
        "replay must not reset runtime state"
    );
    let mut conflict = body;
    conflict["source_url"] = json!("fixtures/other.mp4");
    assert_eq!(
        send(app, "POST", "/v1/jobs", conflict).await.0,
        StatusCode::CONFLICT
    );
    let roots = claim(app, &["job_init"], 2).await;
    assert_eq!(roots.len(), 1);
    assert_eq!(roots[0].payload["source_path"], "fixtures/input.mp4");
}

pub async fn pause_respects_live_lease_and_blocks_next_claim(app: &Router) {
    intake(app, "pausable", 1, &["vi"]).await;
    let root = claim(app, &["job_init"], 1).await.pop().unwrap();
    let change = |paused: bool, key: &str| {
        json!({"job_id":"pausable", "paused":paused,
        "idempotency_key":key, "reason":"test"})
    };
    let pause = send(app, "POST", "/v1/jobs/pause", change(true, "pause-1")).await;
    assert_eq!(pause.0, StatusCode::OK, "{}", pause.1);
    assert_eq!(
        complete(app, completion(&root, "initialized")).await.0,
        StatusCode::OK
    );
    assert!(claim(app, &["overlay_chunk"], 1).await.is_empty());
    assert_eq!(
        send(app, "GET", "/jobs/progress", Value::Null).await.1[0]["is_paused"],
        true
    );
    let resume = send(app, "POST", "/v1/jobs/pause", change(false, "resume-1")).await;
    assert_eq!(resume.0, StatusCode::OK, "{}", resume.1);
    assert_eq!(
        send(app, "POST", "/v1/jobs/pause", change(true, "pause-1")).await,
        pause
    );
    assert_eq!(
        send(app, "POST", "/v1/jobs/pause", change(false, "pause-1"))
            .await
            .0,
        StatusCode::CONFLICT
    );
    assert_eq!(claim(app, &["overlay_chunk"], 1).await.len(), 1);
}

pub async fn pending_intake_does_not_starve_roots(app: &Router) {
    for i in 0..17 {
        intake(app, &format!("queued-{i}"), 1, &["vi"]).await;
    }
    let roots = claim(app, &["job_init"], 17).await;
    assert_eq!(
        roots.len(),
        16,
        "pending jobs must not consume running capacity or let claim exceed it"
    );
    assert!(claim(app, &["job_init"], 1).await.is_empty());
    assert_eq!(
        complete(app, completion(&roots[0], "initialized")).await.0,
        StatusCode::OK
    );
    let chunk = claim(app, &["overlay_chunk"], 1).await.pop().unwrap();
    assert_eq!(
        complete(app, completion(&chunk, "rendered_chunk")).await.0,
        StatusCode::OK
    );
    let final_task = claim(app, &["final_concat"], 1).await.pop().unwrap();
    assert_eq!(
        complete(app, completion(&final_task, "finalized")).await.0,
        StatusCode::OK
    );
    assert_eq!(claim(app, &["job_init"], 1).await.len(), 1);
}

pub async fn rollback_before_first_claim_respects_job_quota(app: &Router) {
    for i in 0..16 {
        intake(app, &format!("active-{i}"), 1, &["vi"]).await;
    }
    let roots = claim(app, &["job_init"], 16).await;
    assert_eq!(roots.len(), 16);

    let rollback = |job: &str| json!({"job_id":job,"stage":"job_init","idempotency_key":format!("rollback-{job}"),"reason":"test"});
    intake(app, "unstarted", 1, &["vi"]).await;
    let (status, body) = send(app, "POST", "/agent/rollback", rollback("unstarted")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert!(
        claim(app, &["job_init"], 1).await.is_empty(),
        "rollback before first claim must not bypass the full job quota"
    );
    let (status, views) = send(app, "GET", "/jobs/progress", Value::Null).await;
    assert_eq!(status, StatusCode::OK);
    let unstarted = views
        .as_array()
        .unwrap()
        .iter()
        .find(|v| v["job_id"] == "unstarted")
        .unwrap();
    assert_eq!(unstarted["status"], "pending");
    assert_eq!(unstarted["pending_tasks"], 1);

    let active = &roots[0].job_id;
    let (status, body) = send(app, "POST", "/agent/rollback", rollback(active)).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    let root = claim(app, &["job_init"], 1)
        .await
        .pop()
        .expect("an admitted job can restart at full quota");
    assert_eq!(&root.job_id, active);
    assert_eq!(root.task_revision, 1);
    assert_eq!(
        complete(app, completion(&root, "initialized")).await.0,
        StatusCode::OK
    );
    let chunk = claim(app, &["overlay_chunk"], 1).await.pop().unwrap();
    assert_eq!(
        complete(app, completion(&chunk, "rendered_chunk")).await.0,
        StatusCode::OK
    );
    let final_task = claim(app, &["final_concat"], 1).await.pop().unwrap();
    assert_eq!(
        complete(app, completion(&final_task, "finalized")).await.0,
        StatusCode::OK
    );

    let root = claim(app, &["job_init"], 1)
        .await
        .pop()
        .expect("job starts once capacity frees");
    assert_eq!(root.job_id, "unstarted");
    assert_eq!(root.task_revision, 1);
}

pub async fn thumbnail_failure_does_not_invalidate_final(app: &Router) {
    assert_eq!(
        send(
            app,
            "POST",
            "/v1/jobs",
            json!({"job_id":"poster", "source_url":"input.mp4",
        "num_chunks":1, "target_languages":["vi"], "workflow_mode":"subtitle_only"})
        )
        .await
        .0,
        StatusCode::CREATED
    );
    let output = |t: &ClaimedTask, artifacts: Value| {
        json!({"task_id":t.task_id,"lease_id":t.lease_id,
        "fencing_token":t.fencing_token,"artifacts":artifacts})
    };
    let root = claim(app, &["job_init"], 1).await.pop().unwrap();
    assert_eq!(
        complete(app, output(&root, source_probe(&root, 1000)))
            .await
            .0,
        StatusCode::OK
    );
    let tracked = claim(app, &["metadata"], 1).await;
    assert_eq!(tracked.len(), 1);
    for task in tracked {
        assert_eq!(task.stage, domain::PipelineStage::Metadata);
        let artifact = json!({"kind":"metadata","duration_ms":1000});
        assert_eq!(
            complete(app, output(&task, artifact)).await.0,
            StatusCode::OK
        );
    }
    finish_watermark(app, json!([])).await;
    let poster = claim(app, &["thumbnail"], 1)
        .await
        .pop()
        .expect("thumbnail starts after metadata independently of final");
    assert_eq!(
        send(
            app,
            "POST",
            "/internal/workers/fail",
            json!({"task_id":poster.task_id,
        "lease_id":poster.lease_id,"fencing_token":poster.fencing_token,"error_kind":"permanent"})
        )
        .await
        .0,
        StatusCode::OK
    );
    let audio = claim(app, &["audio_chunk"], 1).await.pop().unwrap();
    assert_eq!(
        complete(
            app,
            output(
                &audio,
                json!({"kind":"audio_chunk","path":audio.payload["output_path"],"size_bytes":32044})
            )
        )
        .await
        .0,
        StatusCode::OK
    );
    let stt = claim(app, &["stt"], 1).await.pop().unwrap();
    assert_eq!(
        complete(app, output(&stt, json!({"kind":"no_speech"})))
            .await
            .0,
        StatusCode::OK
    );
    let render = claim(app, &["overlay_chunk"], 1).await.pop().unwrap();
    assert_eq!(
        complete(app, completion(&render, "rendered_chunk")).await.0,
        StatusCode::OK
    );
    let final_task = claim(app, &["final_concat"], 1).await.pop().unwrap();
    assert_eq!(
        complete(app, completion(&final_task, "finalized")).await.0,
        StatusCode::OK
    );
    let (_, progress) = send(app, "GET", "/jobs/progress", Value::Null).await;
    assert_eq!(progress[0]["status"], "ready_local");
    assert_eq!(progress[0]["pending_tasks"], 0);
    assert_eq!(progress[0]["thumbnail_state"], "failed");
    assert_eq!(
        send(
            app,
            "POST",
            "/agent/rollback",
            json!({"job_id":"poster","stage":"thumbnail",
        "idempotency_key":"retry-thumbnail","reason":"test"})
        )
        .await
        .0,
        StatusCode::OK
    );
    assert!(claim(app, &["final_concat", "overlay_chunk"], 2)
        .await
        .is_empty());
    let poster = claim(app, &["thumbnail"], 1).await.pop().unwrap();
    assert!(poster.payload["output_path"]
        .as_str()
        .unwrap()
        .ends_with("/output.jpg"));
    assert_eq!(
        complete(app, completion(&poster, "thumbnail")).await.0,
        StatusCode::OK
    );
    let (_, progress) = send(app, "GET", "/jobs/progress", Value::Null).await;
    assert_eq!(progress[0]["status"], "ready_local");
    assert_eq!(progress[0]["thumbnail_state"], "done");
}

pub async fn translated_subtitles_wait_for_their_own_lane(app: &Router, dubbed: bool) {
    let mode = if dubbed {
        "tts_dubbed"
    } else {
        "subtitle_translated"
    };
    let input = json!({"job_id":"translated", "source_url":"source.mp4", "num_chunks":1,
        "target_languages":["vi", "en"], "workflow_mode":mode});
    let (status, body) = send(app, "POST", "/v1/jobs", input).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    let commit = |t: &ClaimedTask, artifacts| {
        json!({"task_id":t.task_id,"lease_id":t.lease_id,
        "fencing_token":t.fencing_token,"artifacts":artifacts})
    };
    let probe = claim(app, &["job_init"], 1).await.pop().unwrap();
    assert_eq!(
        complete(app, commit(&probe, source_probe(&probe, 1000)))
            .await
            .0,
        StatusCode::OK
    );
    finish_watermark(app, json!([])).await;
    let audio = claim(app, &["audio_chunk"], 1).await.pop().unwrap();
    assert_eq!(
        complete(
            app,
            commit(
                &audio,
                json!({"kind":"audio_chunk","path":audio.payload["output_path"],"size_bytes":32044})
            )
        )
        .await
        .0,
        StatusCode::OK
    );
    let stt = claim(app, &["stt"], 1).await.pop().unwrap();
    let speech =
        json!({"kind":"transcribed","segments":[{"start_ms":150,"end_ms":850,"text":"你好"}]});
    assert_eq!(complete(app, commit(&stt, speech)).await.0, StatusCode::OK);
    assert!(claim(app, &["overlay_chunk", "tts"], 4).await.is_empty());
    let tasks = claim(app, &["translate"], 2).await;
    assert_eq!(tasks.len(), 2);
    for (lane, text) in [("en", "Hello"), ("vi", "Xin chào")] {
        let task = tasks.iter().find(|task| task.language == lane).unwrap();
        let translated =
            json!({"kind":"translated","segments":[{"start_ms":150,"end_ms":850,"text":text}]});
        let mut shifted = translated.clone();
        shifted["segments"][0]["start_ms"] = json!(160);
        assert_eq!(
            complete(app, commit(task, shifted)).await.0,
            StatusCode::BAD_REQUEST
        );
        assert_eq!(
            complete(app, commit(task, translated.clone())).await.0,
            StatusCode::OK
        );
        let mut dubbed_audio = None;
        if dubbed {
            assert!(claim(app, &["overlay_chunk"], 2).await.is_empty());
            let tts = claim(app, &["tts"], 2).await;
            assert_eq!(tts.len(), 1);
            let tts = &tts[0];
            assert_eq!(tts.language, lane);
            assert_eq!(tts.payload["transcript"], translated);
            assert_eq!(tts.payload["start_ms"], 0);
            assert_eq!(tts.payload["end_ms"], 1000);
            assert!(tts.payload["output_path"]
                .as_str()
                .unwrap()
                .ends_with(".wav"));
            assert_eq!(
                complete(app, commit(tts, json!({"kind":"no_speech"})))
                    .await
                    .0,
                StatusCode::BAD_REQUEST
            );
            let output =
                json!({"kind":"dubbed_audio","path":tts.payload["output_path"],"size_bytes":32044});
            assert_eq!(
                complete(app, commit(tts, output.clone())).await.0,
                StatusCode::OK
            );
            dubbed_audio = Some(output);
        }
        let rendered = claim(app, &["overlay_chunk", "tts"], 2).await;
        assert_eq!(rendered.len(), 1);
        assert_eq!(rendered[0].language, lane);
        assert_eq!(rendered[0].payload["transcript"], translated);
        assert_eq!(
            complete(app, completion(&rendered[0], "rendered_chunk"))
                .await
                .0,
            StatusCode::OK
        );
        let final_task = claim(app, &["final_concat"], 2).await;
        assert_eq!(final_task.len(), 1);
        assert_eq!(final_task[0].payload["transcripts"], json!([translated]));
        if let Some(audio) = dubbed_audio {
            assert_eq!(final_task[0].payload["dubbed_audio"], json!([audio]));
        }
        assert_eq!(
            complete(app, completion(&final_task[0], "finalized"))
                .await
                .0,
            StatusCode::OK
        );
    }
}

pub async fn real_media(app: &Router) {
    let request = json!({"job_id":"media", "source_url":"fixtures/input.mp4", "num_chunks":2,
        "target_languages":["vi","en"], "workflow_mode":"subtitle_only"});
    let mut unsupported = request.clone();
    unsupported["workflow_mode"] = json!("unsupported_mode");
    assert!(send(app, "POST", "/v1/jobs", unsupported)
        .await
        .0
        .is_client_error());
    assert_eq!(
        send(app, "POST", "/v1/jobs", request).await.0,
        StatusCode::CREATED
    );
    let output = |t: &ClaimedTask, artifacts: Value| json!({"task_id":t.task_id,"lease_id":t.lease_id,"fencing_token":t.fencing_token,"artifacts":artifacts});
    let rollback = |stage, lane, key| json!({"job_id":"media","stage":stage,"language":lane,"idempotency_key":key,"reason":"test"});
    let root = claim(app, &["job_init"], 1).await.pop().unwrap();
    assert_eq!(root.payload["workflow_mode"], "subtitle_only");
    assert_eq!(
        complete(app, completion(&root, "initialized")).await.0,
        StatusCode::BAD_REQUEST
    );
    assert_eq!(
        complete(app, output(&root, source_probe(&root, 1))).await.0,
        StatusCode::BAD_REQUEST
    );
    let probe = source_probe(&root, 2001);
    assert_eq!(
        complete(app, output(&root, probe.clone())).await.0,
        StatusCode::OK
    );
    let mut audio = claim(app, &["audio_chunk"], 2).await;
    audio.sort_by_key(|t| t.chunk_index);
    assert_eq!(audio.len(), 2);
    assert_eq!(audio[0].payload["start_ms"], 0);
    assert_eq!(audio[0].payload["end_ms"], 1000);
    assert_eq!(audio[1].payload["start_ms"], 1000);
    assert_eq!(audio[1].payload["end_ms"], 2001);
    let wav = |task: &ClaimedTask| json!({"kind":"audio_chunk","path":task.payload["output_path"],"size_bytes":32044});
    assert_eq!(
        complete(app, output(&audio[0], wav(&audio[1]))).await.0,
        StatusCode::BAD_REQUEST
    );
    assert_eq!(
        send(
            app,
            "POST",
            "/agent/rollback",
            rollback("job_init", "", "restart")
        )
        .await
        .0,
        StatusCode::OK
    );
    assert_eq!(
        complete(app, output(&audio[0], wav(&audio[0]))).await.0,
        StatusCode::CONFLICT
    );
    let root = claim(app, &["job_init"], 1).await.pop().unwrap();
    assert_eq!(root.payload["workflow_mode"], "subtitle_only");
    assert_eq!(
        complete(app, output(&root, probe)).await.0,
        StatusCode::BAD_REQUEST
    );
    assert_eq!(
        complete(app, output(&root, source_probe(&root, 2001)))
            .await
            .0,
        StatusCode::OK
    );
    finish_watermark(app, json!([])).await;
    let audio = claim(app, &["audio_chunk"], 2).await;
    assert!(audio
        .iter()
        .all(|task| task.payload["source_artifact_path"] == root.payload["output_path"]));
    assert_eq!(audio.len(), 2);
    for task in &audio {
        assert_eq!(task.task_revision, 1);
        assert!(task.language.is_empty());
        assert!(task.payload["output_path"]
            .as_str()
            .unwrap()
            .ends_with("/output.wav"));
        let body = output(task, wav(task));
        let response = complete(app, body.clone()).await;
        assert_eq!(response.0, StatusCode::OK);
        assert_eq!(complete(app, body).await, response);
    }
    let mut stt = claim(app, &["stt"], 2).await;
    stt.sort_by_key(|t| t.chunk_index);
    assert_eq!(stt.len(), 2);
    for (i, task) in stt.iter().enumerate() {
        assert!(task.language.is_empty());
        assert_eq!(task.task_revision, 1);
        assert_eq!(
            task.payload["audio"],
            wav(audio
                .iter()
                .find(|a| a.chunk_index == Some(i as i32))
                .unwrap())
        );
    }
    for invalid in [
        json!({"kind":"transcribed","segments":[]}),
        json!({"kind":"transcribed","segments":[{"start_ms":900,"end_ms":1200,"text":"out of range"}]}),
        json!({"kind":"no_speech","segments":[]}),
    ] {
        assert_eq!(
            complete(app, output(&stt[0], invalid)).await.0,
            StatusCode::BAD_REQUEST
        );
    }
    let spoken =
        json!({"kind":"transcribed","segments":[{"start_ms":125,"end_ms":875,"text":"hello"}]});
    let silent = json!({"kind":"no_speech"});
    assert_eq!(
        complete(app, output(&stt[0], spoken.clone())).await.0,
        StatusCode::OK
    );
    let first = claim(app, &["overlay_chunk", "tts", "translate", "publish"], 4).await;
    assert_eq!(first.len(), 2);
    for task in &first {
        assert_eq!(task.chunk_index, Some(0));
        assert_eq!(task.payload["transcript"], spoken);
        assert_eq!(
            complete(app, completion(task, "rendered_chunk")).await.0,
            StatusCode::OK
        );
    }
    assert!(claim(app, &["final_concat"], 2).await.is_empty());
    assert_eq!(
        complete(app, output(&stt[1], silent.clone())).await.0,
        StatusCode::OK
    );
    let second = claim(app, &["overlay_chunk", "tts", "translate", "publish"], 4).await;
    assert_eq!(second.len(), 2);
    for task in &second {
        assert_eq!(task.chunk_index, Some(1));
        assert_eq!(task.payload["workflow_mode"], "subtitle_only");
        assert_eq!(task.payload["start_ms"], 1000);
        assert_eq!(task.payload["end_ms"], 2001);
        assert_eq!(task.payload["transcript"], silent);
        assert_eq!(
            complete(app, completion(task, "rendered_chunk")).await.0,
            StatusCode::OK
        );
    }
    let finals = claim(app, &["final_concat"], 2).await;
    assert_eq!(finals.len(), 2);
    for task in &finals {
        let paths: Vec<_> = [&first, &second]
            .into_iter()
            .map(|chunks| {
                &chunks
                    .iter()
                    .find(|chunk| chunk.language == task.language)
                    .unwrap()
                    .payload["output_path"]
            })
            .collect();
        assert_eq!(task.payload["inputs"], json!(paths));
        assert_eq!(task.payload["transcripts"], json!([spoken, silent]));
        assert_eq!(
            task.payload["source_artifact_path"],
            root.payload["output_path"]
        );
        assert_eq!(
            complete(app, completion(task, "finalized")).await.0,
            StatusCode::OK
        );
    }
    let (_, view) = send(app, "GET", "/jobs/progress", Value::Null).await;
    assert_eq!(view[0]["status"], "ready_local");
    assert_eq!(
        send(
            app,
            "POST",
            "/agent/rollback",
            rollback("overlay_chunk", "vi", "rerender")
        )
        .await
        .0,
        StatusCode::OK
    );
    let chunks = claim(app, &["overlay_chunk", "audio_chunk", "stt"], 4).await;
    assert_eq!(chunks.len(), 2);
    assert!(chunks
        .iter()
        .all(|task| task.language == "vi" && task.task_revision == 2));
    for (index, task) in chunks.iter().enumerate() {
        assert_eq!(
            &task.payload["transcript"],
            if task.chunk_index == Some(0) {
                &spoken
            } else {
                &silent
            }
        );
        assert_eq!(
            complete(app, completion(task, "rendered_chunk")).await.0,
            StatusCode::OK
        );
        if index == 0 {
            assert!(
                claim(app, &["final_concat"], 2).await.is_empty(),
                "must wait for both current overlay chunks"
            );
        }
    }
    let finals = claim(app, &["final_concat", "translate", "tts", "publish"], 2).await;
    assert_eq!(finals.len(), 1);
    assert_eq!(finals[0].language, "vi");
    assert_eq!(
        complete(app, completion(&finals[0], "finalized")).await.0,
        StatusCode::OK
    );
    let (_, view) = send(app, "GET", "/jobs/progress", Value::Null).await;
    assert_eq!(view[0]["status"], "ready_local");
    automatic_media(app).await;
}

async fn automatic_media(app: &Router) {
    let request = json!({"job_id":"automatic", "source_url":"fixtures/input.mp4",
        "target_languages":["vi"], "workflow_mode":"subtitle_only"});
    assert_eq!(send(app, "POST", "/v1/jobs", request.clone()).await.0, StatusCode::CREATED);
    let root = claim(app, &["job_init"], 1).await.pop().unwrap();
    assert_eq!(root.payload["auto_chunks"], true);
    let mut body = completion(&root, "source_probed");
    body["artifacts"] = source_probe(&root, 620_000);
    assert_eq!(complete(app, body.clone()).await.0, StatusCode::BAD_REQUEST);
    body["artifacts"]["boundaries_ms"] = json!([0, 199_000, 620_000]);
    assert_eq!(complete(app, body.clone()).await.0, StatusCode::BAD_REQUEST);
    body["artifacts"]["boundaries_ms"] = json!([0, 281_000, 620_000]);
    assert_eq!(complete(app, body.clone()).await.0, StatusCode::OK);
    assert_eq!(complete(app, body).await.0, StatusCode::OK);
    let (status, view) = send(app, "POST", "/v1/jobs", request).await;
    assert!(status.is_success(), "{view}");
    assert_eq!(view["num_chunks"], 2);
    let mut audio = claim(app, &["audio_chunk"], 3).await;
    audio.sort_by_key(|t| t.chunk_index);
    assert_eq!(audio.len(), 2);
    assert_eq!(audio[0].payload["start_ms"], 0);
    assert_eq!(audio[0].payload["end_ms"], 281_000);
    assert_eq!(audio[1].payload["start_ms"], 281_000);
    assert_eq!(audio[1].payload["end_ms"], 620_000);
}

pub async fn graph(app: &Router, job: &str) {
    intake(app, job, 2, &["vi", "en"]).await;
    let (status, _) = send(
        app,
        "POST",
        "/tasks",
        json!({"job_id":job,"stage":"publish"}),
    )
    .await;
    assert!(status.is_client_error());
    let (status, _) = send(app, "POST", "/agent/rollback", json!({"job_id":job,"stage":"publish","idempotency_key":format!("publish-{job}"),"reason":"test"})).await;
    assert!(status.is_client_error());
    let init = claim(app, &["job_init"], 1).await.pop().unwrap();
    assert_eq!(init.payload["source_path"], "fixtures/input.mp4");
    let body = completion(&init, "initialized");
    let mut poisoned = body.clone();
    poisoned["next_items"] = json!([{"stage":"publish"}]);
    poisoned["set_remaining_chunks"] = json!(0);
    poisoned["set_job_status"] = json!("ready_for_upload");
    assert_eq!(complete(app, poisoned).await.0, StatusCode::BAD_REQUEST);
    let (status, original) = complete(app, body.clone()).await;
    assert_eq!(status, StatusCode::OK, "{original}");
    assert_eq!(original["enqueued_task_ids"].as_array().unwrap().len(), 4);
    assert_eq!(complete(app, body.clone()).await, (status, original));
    let mut changed = body;
    changed["artifacts"] = json!({"kind":"finalized", "path":"other.mp4"});
    assert_eq!(complete(app, changed).await.0, StatusCode::CONFLICT);
    let chunks = claim(app, &["overlay_chunk"], 4).await;
    assert_eq!(chunks.len(), 4);
    let vi: Vec<_> = chunks.iter().filter(|t| t.language == "vi").collect();
    let en: Vec<_> = chunks.iter().filter(|t| t.language == "en").collect();
    assert_eq!(vi.len(), 2);
    assert_eq!(en.len(), 2);
    let mut wrong_path = completion(vi[0], "rendered_chunk");
    wrong_path["artifacts"]["path"] = vi[1].payload["output_path"].clone();
    assert_eq!(complete(app, wrong_path).await.0, StatusCode::BAD_REQUEST);
    let mut rendered = completion(vi[0], "rendered_chunk");
    rendered["artifacts"]["cleanup"] = json!({"engine":"lama", "infer_ms":95.2});
    let mut malformed = rendered.clone();
    malformed["artifacts"]["cleanup"] = json!("other.mp4");
    assert_eq!(complete(app, malformed).await.0, StatusCode::BAD_REQUEST);
    let mut unknown = rendered.clone();
    unknown["artifacts"]["other"] = json!(true);
    assert_eq!(complete(app, unknown).await.0, StatusCode::BAD_REQUEST);
    let (left, right) = tokio::join!(
        complete(app, rendered),
        complete(app, completion(vi[1], "rendered_chunk"))
    );
    let mut created = 0;
    for (status, body) in [left, right] {
        assert_eq!(status, StatusCode::OK, "{body}");
        created += body["enqueued_task_ids"].as_array().unwrap().len();
    }
    assert_eq!(created, 1);
    let mut finals = claim(app, &["final_concat", "publish"], 4).await;
    assert_eq!(finals.len(), 1);
    let vi_final = finals.pop().unwrap();
    assert_eq!(vi_final.language, "vi");
    let mut inputs = vi.clone();
    inputs.sort_by_key(|t| t.chunk_index);
    assert_eq!(
        vi_final.payload["inputs"],
        json!([
            inputs[0].payload["output_path"],
            inputs[1].payload["output_path"]
        ])
    );
    assert_eq!(
        complete(app, completion(&vi_final, "finalized")).await.0,
        StatusCode::OK
    );
    assert_eq!(
        complete(app, completion(en[0], "rendered_chunk")).await.0,
        StatusCode::OK
    );
    assert!(claim(app, &["final_concat"], 2).await.is_empty());
    assert_eq!(
        complete(app, completion(en[1], "rendered_chunk")).await.0,
        StatusCode::OK
    );
    let en_final = claim(app, &["final_concat"], 1).await.pop().unwrap();
    assert_eq!(en_final.language, "en");
    assert_eq!(
        complete(app, completion(&en_final, "finalized")).await.0,
        StatusCode::OK
    );
    let (status, views) = send(app, "GET", "/jobs/progress", Value::Null).await;
    assert_eq!(status, StatusCode::OK);
    let view = views
        .as_array()
        .unwrap()
        .iter()
        .find(|v| v["job_id"] == job)
        .unwrap();
    assert_eq!(view["status"], "ready_local");
    assert_eq!(view["remaining_chunks"], 0);
    assert!(claim(app, &["publish"], 4).await.is_empty());

    let (status, result) = send(app, "POST", "/agent/rollback", json!({
        "job_id":job,"stage":"overlay_chunk","language":"vi","idempotency_key":format!("vi-{job}"),"reason":"rerender"
    })).await;
    assert_eq!(status, StatusCode::OK, "{result}");
    let mut revision = claim(app, &["overlay_chunk"], 4).await;
    assert_eq!(revision.len(), 2);
    revision.sort_by_key(|t| t.chunk_index);
    for (new, old) in revision.iter().zip(&inputs) {
        assert_eq!(new.language, "vi");
        assert!(new.task_revision > old.task_revision);
        assert_ne!(new.payload["output_path"], old.payload["output_path"]);
    }
    let failure = |task: &ClaimedTask| json!({"task_id":task.task_id,"lease_id":task.lease_id,"fencing_token":task.fencing_token,"error_kind":"permanent"});
    assert_eq!(
        send(app, "POST", "/internal/workers/fail", failure(&revision[0]))
            .await
            .0,
        StatusCode::OK
    );
    assert_eq!(
        complete(app, completion(&revision[1], "rendered_chunk"))
            .await
            .0,
        StatusCode::OK
    );
    assert!(
        claim(app, &["final_concat"], 2).await.is_empty(),
        "must not mix old chunks with new revision"
    );
}

// Shared memory/Postgres admission regression. A paused lease still owns its slot.
pub async fn fifo_resume(app: &Router) {
    intake(app, "z-old", 1, &["vi"]).await;
    intake(app, "a-new", 1, &["vi"]).await;
    let tasks = claim(app, &["job_init"], 5).await;
    assert_eq!(tasks.len(), 1);
    assert_eq!(tasks[0].job_id, "z-old");
    let pause = |job: &str, paused: bool| json!({"job_id":job,"paused":paused,"reason":"test",
        "idempotency_key":format!("{job}-{paused}")});
    assert_eq!(send(app,"POST","/v1/jobs/pause",pause("z-old",true)).await.0,StatusCode::OK);
    assert!(claim(app, &["job_init"], 1).await.is_empty());
    assert_eq!(complete(app,completion(&tasks[0],"initialized")).await.0,StatusCode::OK);
    let second = claim(app, &["job_init"], 1).await;
    assert_eq!(second[0].job_id, "a-new");
    assert_eq!(send(app,"POST","/v1/jobs/pause",pause("z-old",false)).await.0,StatusCode::OK);
    assert!(claim(app, &["overlay_chunk"], 1).await.is_empty());
    assert_eq!(complete(app,completion(&second[0],"initialized")).await.0,StatusCode::OK);
    assert_eq!(send(app,"POST","/v1/jobs/pause",pause("a-new",true)).await.0,StatusCode::OK);
    assert_eq!(claim(app, &["overlay_chunk"], 1).await[0].job_id,"z-old");
}
