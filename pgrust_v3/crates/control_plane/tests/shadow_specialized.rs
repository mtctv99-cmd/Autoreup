//! Opt-in only. Use a disposable loopback PostgreSQL database named pgrust_shadow.
//! Drop the disposable database after the run. Each arm uses a separate random schema.
//! Every worker claims before any completion in a round. Rounds model unit service
//! times, not wall time. The one-job control is not a replay of Python Redis BLPOP.
use axum::{http::StatusCode, Router};
use control_plane::{build_router, AppState, ClaimResponse, ClaimedTask, PgStore};
use discovery::{filter_unseen_episodes, DiscoveredEpisode};
use domain::PipelineStage::*;
use serde_json::{json, Value};
use std::{collections::HashSet, sync::Arc};
use uuid::Uuid;
#[allow(dead_code)]
#[path = "support/local_graph.rs"]
mod local_graph;
use local_graph::{complete, completion, send, source_probe};
async fn test_store() -> Arc<PgStore> {
    use sqlx::postgres::{PgConnectOptions, PgPoolOptions};
    use std::str::FromStr;

    let url = std::env::var("PGRUST_TEST_DATABASE_URL")
        .expect("set PGRUST_TEST_DATABASE_URL for disposable local PostgreSQL");
    let options = PgConnectOptions::from_str(&url).expect("valid test DSN");
    assert_eq!(
        options.get_host(),
        "127.0.0.1",
        "PG tests require a loopback DSN"
    );
    assert_eq!(options.get_database(), Some("pgrust_shadow"));
    let admin = PgPoolOptions::new()
        .connect_with(options.clone())
        .await
        .expect("connect test postgres");
    let schema = format!("test_{}", Uuid::new_v4().simple());
    sqlx::query(&format!("CREATE SCHEMA {schema}"))
        .execute(&admin)
        .await
        .expect("create test schema");
    admin.close().await;
    let pool = PgPoolOptions::new()
        .connect_with(options.options([("search_path", schema)]))
        .await
        .expect("connect test schema");
    control_plane::store::postgres::migrations::run_migrations(&pool)
        .await
        .expect("migrate test schema");
    Arc::new(PgStore::from_pool(pool))
}

// deploy/worker_manager.py SPECIALIZED initial counts. Local files bypass download.
const POOLS: &[(&[&str], usize)] = &[
    (&["job_init", "metadata"], 1),
    (&["download"], 2),
    (&["watermark"], 2),
    (&["audio_chunk"], 2),
    (&["stt"], 2),
    (&["translate"], 6),
    (&["tts"], 3),
    (&["clean_chunk"], 1),
    (&["separate_audio"], 1),
    (&["overlay_chunk"], 2),
    (&["final_concat"], 1),
    (&["thumbnail"], 1),
];

async fn discover(app: &Router) -> HashSet<(String, String)> {
    let mut fixtures: Vec<_> = (1..=60)
        .map(|i| DiscoveredEpisode {
            external_episode_id: format!("film-{i:02}"),
            episode_number: Some(i),
            title: format!("Fixture {i}"),
            episode_url: format!("fixtures/{i}.mp4"),
            subtitle_policy: "auto".into(),
            duration_ms: Some(1000),
        })
        .collect();
    fixtures.push(fixtures[0].clone());
    let episodes = filter_unseen_episodes(&fixtures, &HashSet::new(), None);
    assert_eq!(episodes.len(), 60);
    let mut expected = HashSet::new();
    for ep in episodes {
        let i = ep.episode_number.unwrap();
        let mode = if i % 2 == 0 {
            "tts_dubbed"
        } else {
            "subtitle_translated"
        };
        let lanes = if i % 3 == 0 {
            vec!["vi", "en"]
        } else {
            vec!["vi"]
        };
        let (code,_) = send(app,"POST","/v1/jobs",json!({"job_id":ep.external_episode_id,"source_url":ep.episode_url,"num_chunks":1,"workflow_mode":mode,"target_languages":lanes})).await;
        assert_eq!(code, StatusCode::CREATED);
        for lang in lanes {
            assert!(expected.insert((ep.external_episode_id.clone(), lang.into())));
        }
    }
    expected
}

async fn take(app: &Router, id: &str, stages: &[&str], limit: usize) -> Vec<ClaimedTask> {
    let (code, v) = send(
        app,
        "POST",
        "/internal/workers/claim",
        json!({"worker_id":id,"stages":stages,"max_tasks":limit}),
    )
    .await;
    if code == StatusCode::NO_CONTENT {
        return vec![];
    }
    assert_eq!(code, StatusCode::OK);
    let tasks = serde_json::from_value::<ClaimResponse>(v).unwrap().tasks;
    assert!(tasks.len() <= limit && tasks.iter().all(|t| stages.contains(&t.stage.as_str())));
    tasks
}
fn receipt(t: &ClaimedTask) -> Value {
    let artifacts = match t.stage {
        JobInit => source_probe(t, 1000),
        Metadata => json!({"kind":"metadata","duration_ms":1000}),
        Watermark => json!({"kind":"watermark_plan","regions":[]}),
        AudioChunk | Tts | SeparateAudio => {
            json!({"kind":match t.stage{Tts=>"dubbed_audio",SeparateAudio=>"separated_audio",_=>"audio_chunk"},"path":t.payload["output_path"],"size_bytes":32044})
        }
        Stt | Translate => {
            json!({"kind":if t.stage==Stt{"transcribed"}else{"translated"},"segments":[{"start_ms":150,"end_ms":850,"text":"fixture"}]})
        }
        CleanChunk => return completion(t, "cleaned_chunk"),
        OverlayChunk => return completion(t, "rendered_chunk"),
        FinalConcat => return completion(t, "finalized"),
        Thumbnail => return completion(t, "thumbnail"),
        Download | Publish => panic!("local fixtures only"),
    };
    json!({"task_id":t.task_id,"lease_id":t.lease_id,"fencing_token":t.fencing_token,"artifacts":artifacts})
}

async fn scale(app: &Router, n: usize) -> usize {
    let (code, v) = send(
        app,
        "PUT",
        "/api/scheduler/scale",
        json!({"stage":"overlay_chunk","desired":n}),
    )
    .await;
    assert_eq!(code, StatusCode::OK);
    assert_eq!(v["desired"], json!(n));
    v["desired"].as_u64().unwrap() as usize
}

async fn run(cap: usize) -> (usize, usize) {
    let store = test_store().await;
    let pool = store.pool();
    let app = build_router(AppState::new(Arc::new(
        PgStore::from_pool(pool.clone()).with_backpressure(domain::BackpressureConfig {
            max_active_jobs: cap,
            ..Default::default()
        }),
    )));
    let mut expected = discover(&app).await;
    assert_eq!(expected.len(), 80);
    // Hold the oldest root and lose the next worker. Advance only its retry clock.
    sqlx::query("UPDATE stage_tasks SET run_after=now()+interval '1 day' WHERE job_id='film-01'")
        .execute(pool)
        .await
        .unwrap();
    let lost = take(&app, "init-lost", &["job_init"], 1)
        .await
        .pop()
        .unwrap();
    assert_eq!(lost.job_id, "film-02");
    sqlx::query("UPDATE stage_leases SET expires_at=now()-interval '1 second' WHERE lease_id=$1")
        .bind(lost.lease_id)
        .execute(pool)
        .await
        .unwrap();
    assert_eq!(
        send(&app, "POST", "/internal/reaper/run", Value::Null)
            .await
            .1["reaped"],
        1
    );
    sqlx::query("UPDATE stage_tasks SET run_after=now() WHERE id=$1")
        .bind(lost.task_id as i64)
        .execute(pool)
        .await
        .unwrap();
    let mut pending = take(&app, "init-replacement", &["job_init"], 1).await;
    assert_eq!(pending[0].task_id, lost.task_id);
    assert!(pending[0].fencing_token > lost.fencing_token);
    assert_eq!(complete(&app, receipt(&lost)).await.0, StatusCode::CONFLICT);
    sqlx::query("UPDATE stage_tasks SET run_after=now() WHERE job_id='film-01'")
        .execute(pool)
        .await
        .unwrap();
    let mut roots = vec![];
    let mut ids = HashSet::new();
    let mut paths = HashSet::new();
    let started = std::time::Instant::now();
    let mut overlap = 0;
    let mut rounds = 0;
    let mut render = 2;
    let mut peak = 0;
    let mut tts = 0;
    loop {
        if rounds == 10 {
            render = scale(&app, 0).await;
        }
        if rounds == 16 {
            render = scale(&app, 2).await;
        }
        if rounds > 0 {
            // Skip empty polls only. Eligibility and ordering stay with the store.
            let ready: Vec<String> =
                sqlx::query_scalar("SELECT DISTINCT stage FROM stage_tasks WHERE status='pending'")
                    .fetch_all(pool)
                    .await
                    .unwrap();
            if ready.is_empty() {
                break;
            }
            for &(stages, count) in POOLS {
                if !ready.iter().any(|s| stages.contains(&s.as_str())) {
                    continue;
                }
                let slots = if stages[0] == "overlay_chunk" {
                    render
                } else {
                    count
                };
                for i in 0..slots {
                    let worker = format!("{}-{i}", stages[0]);
                    let mut batch = take(&app, &worker, stages, 1).await;
                    if batch.is_empty() {
                        break;
                    }
                    pending.append(&mut batch);
                }
            }
        }
        rounds += 1;
        assert!(rounds < 1000);
        if pending.is_empty() {
            assert_eq!(render, 0, "stalled at {rounds}");
            continue;
        }
        peak = peak.max(pending.len());
        if pending.iter().any(|a| {
            pending
                .iter()
                .any(|b| a.job_id != b.job_id && a.stage != b.stage)
        }) {
            if overlap == 0 {
                for task in &pending {
                    eprintln!(
                        "cap={cap} tick={rounds} held={} {:?}",
                        task.job_id, task.stage
                    );
                }
            }
            overlap += 1;
        }
        for t in pending.drain(..) {
            assert!(ids.insert(t.task_id));
            if t.stage == JobInit {
                roots.push(t.job_id.clone());
            }
            if t.stage == Tts {
                tts += 1;
            }
            let body = receipt(&t);
            assert_eq!(send(&app,"POST","/internal/workers/heartbeat",json!({"task_id":t.task_id,"lease_id":t.lease_id,"fencing_token":t.fencing_token})).await.0,StatusCode::OK);
            assert_eq!(
                complete(&app, body.clone()).await.0,
                StatusCode::OK,
                "{} {:?}",
                t.job_id,
                t.stage
            );
            if t.stage == FinalConcat {
                assert!(expected.remove(&(t.job_id.clone(), t.language.clone())));
                assert!(paths.insert(body["artifacts"]["path"].as_str().unwrap().to_owned()));
                assert_eq!(complete(&app, body).await.0, StatusCode::OK);
            }
        }
    }
    let mut order: Vec<_> = (1..=60).map(|i| format!("film-{i:02}")).collect();
    order.swap(0, 1);
    assert_eq!(roots, order);
    assert!(expected.is_empty());
    assert_eq!(tts, 40);
    assert_eq!(ids.len(), 640);
    let statuses = sqlx::query_as::<_, (String, i64)>(
        "SELECT status, count(*) FROM stage_tasks GROUP BY status",
    )
    .fetch_all(pool)
    .await
    .unwrap();
    assert_eq!(statuses, [("done".to_owned(), ids.len() as i64)]);
    let attempts = sqlx::query_as::<_, (String, i64)>(
        "SELECT status, count(*) FROM task_attempts GROUP BY status ORDER BY status",
    )
    .fetch_all(pool)
    .await
    .unwrap();
    assert_eq!(
        attempts,
        [("expired".to_owned(), 1), ("succeeded".to_owned(), 640)]
    );
    eprintln!(
        "cap={cap} simulation_elapsed={:?} tasks={statuses:?} attempts={attempts:?}",
        started.elapsed()
    );
    eprintln!("cap={cap} rounds={rounds} cross_job_stage_rounds={overlap} peak_leases={peak} commits={} videos_per_round={:.3}",ids.len(),60.0/rounds as f64);
    (rounds, overlap)
}
#[tokio::test]
#[ignore = "requires isolated disposable pgrust_shadow PostgreSQL"]
async fn specialized_shadow() {
    assert_eq!(POOLS.iter().map(|p| p.1).sum::<usize>(), 24);
    let control = run(1).await;
    let specialized = run(16).await;
    assert_eq!(control.1, 0);
    assert!(specialized.1 > 0);
    assert!(specialized.0 < control.0);
}

#[tokio::test]
#[ignore = "requires isolated disposable pgrust_shadow PostgreSQL"]
async fn fifo_prefetch_skips_blocked_head() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    for id in ["z", "b", "a", "f", "e", "d", "c"] {
        local_graph::intake(&app, id, 1, &["vi"]).await;
    }
    sqlx::query("UPDATE jobs SET is_paused=true WHERE job_id='z'")
        .execute(store.pool())
        .await
        .unwrap();
    let first = take(&app, "prefetch-1", &["job_init"], 3).await;
    let second = take(&app, "prefetch-2", &["job_init"], 3).await;
    let names = |batch: &[ClaimedTask]| batch.iter().map(|t| t.job_id.clone()).collect::<Vec<_>>();
    assert_eq!(names(&first), ["b", "a", "f"]);
    assert_eq!(names(&second), ["e", "d", "c"]);
    assert!(take(&app, "prefetch-3", &["job_init"], 3).await.is_empty());
    sqlx::query("UPDATE jobs SET is_paused=false WHERE job_id='z'")
        .execute(store.pool())
        .await
        .unwrap();
    let resumed = take(&app, "prefetch-3", &["job_init"], 3).await;
    assert_eq!(names(&resumed), ["z"]);
    for t in first.iter().chain(&second).chain(&resumed) {
        assert_eq!(
            complete(&app, completion(t, "initialized")).await.0,
            StatusCode::OK
        );
    }
}
