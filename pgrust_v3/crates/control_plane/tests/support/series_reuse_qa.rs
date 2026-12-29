use super::local_graph::{claim, complete, completion, send};
use super::*;
use control_plane::ClaimedTask;

struct Fixture {
    app: axum::Router,
    store: Arc<PgStore>,
    root: std::path::PathBuf,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

impl Fixture {
    async fn new() -> Self {
        let root = std::env::temp_dir().join(unique("series-qa"));
        std::fs::create_dir(&root).unwrap();
        let store = test_store().await;
        let app = build_router(AppState::new(Arc::new(
            (*store).clone().with_artifact_root(&root).unwrap(),
        )));
        sqlx::query(r#"INSERT INTO series(series_key,content_type,config) VALUES ('sf','short_film','{"excluded_episodes":[2]}')"#).execute(store.pool()).await.unwrap();
        for (id, lang, voice) in [
            ("a", "vi", "voiceA"),
            ("b", "vi", "voiceA"),
            ("c", "vi", "voiceA"),
            ("d", "vi", "voiceB"),
            ("e", "en", "voiceA"),
        ] {
            sqlx::query("INSERT INTO browser_profiles(profile_id,name,platform,profile_type,config) VALUES($1,$1,'youtube','upload',$2)")
                .bind(id).bind(json!({"language":lang,"voice_id":voice,"inpaint_engine":"skip","delivery_plan_enabled":true})).execute(store.pool()).await.unwrap();
        }
        Self { app, store, root }
    }

    async fn intake(&self, input: Value) -> Value {
        let (status, v) = send(&self.app, "POST", "/api/v2/jobs", input).await;
        assert_eq!(status, StatusCode::CREATED, "{v}");
        v["data"]["outputs"].clone()
    }

    fn write(&self, path: &Value) {
        let file = self.root.join(path.as_str().unwrap());
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        std::fs::write(file, b"abc").unwrap();
    }

    async fn prepare(&self, jobs: usize, overlays: usize) -> Vec<ClaimedTask> {
        let mut rendered = Vec::new();
        for (stage, kind, count) in [
            ("job_init", "source_probed", jobs),
            ("audio_chunk", "audio_chunk", jobs),
            ("stt", "no_speech", jobs),
            ("translate", "no_speech", jobs),
            ("overlay_chunk", "rendered_chunk", overlays),
        ] {
            let tasks = claim(&self.app, &[stage], 8).await;
            assert_eq!(tasks.len(), count, "{stage}");
            for t in tasks {
                let mut body = if kind == "no_speech" {
                    json!({"task_id":t.task_id,"lease_id":t.lease_id,"fencing_token":t.fencing_token,"artifacts":{"kind":kind}})
                } else {
                    let mut body = completion(&t, kind);
                    self.write(&body["artifacts"]["path"]);
                    if matches!(stage, "job_init" | "audio_chunk") {
                        body["artifacts"]["size_bytes"] = json!(3);
                    }
                    body
                };
                if stage == "job_init" {
                    body["artifacts"]["duration_ms"] = json!(1000);
                }
                let (status, v) = complete(&self.app, body).await;
                assert_eq!(status, StatusCode::OK, "{stage} {v}");
                if stage == "overlay_chunk" {
                    rendered.push(t);
                }
            }
        }
        rendered
    }

    async fn next(&self) -> ClaimedTask {
        let mut tasks = claim(&self.app, &["final_concat"], 4).await;
        assert_eq!(tasks.len(), 1);
        tasks.pop().unwrap()
    }

    fn final_body(&self, t: &ClaimedTask) -> Value {
        let mut body = completion(t, "finalized");
        self.write(&body["artifacts"]["path"]);
        let full = &t.payload["series_concat"]["output_path"];
        if !full.is_null() {
            self.write(full);
            body["artifacts"]["full_series_path"] = full.clone();
        }
        body
    }

    async fn finish(&self, t: &ClaimedTask) {
        let body = self.final_body(t);
        let accepted = complete(&self.app, body.clone()).await;
        assert_eq!(accepted.0, StatusCode::OK, "{}", accepted.1);
        assert_eq!(complete(&self.app, body).await, accepted);
    }

    async fn pair(&self, other: &str) -> ClaimedTask {
        for (n, id) in [(1, "b"), (3, other)] {
            let input = episode(n, id);
            let outputs = self.intake(input.clone()).await;
            assert_eq!(outputs.as_array().unwrap().len(), 2);
            assert_eq!(outputs[0]["channel_id"], "a");
            assert_eq!(outputs[1]["channel_id"], id);
            for i in 0..2 {
                assert_eq!(outputs[i]["lane"], "vi");
            }
            assert_eq!(self.intake(input).await, outputs);
        }
        self.prepare(2, 2).await;
        let first = self.next().await;
        assert!(first.payload["series_concat"].is_null());
        self.finish(&first).await;
        first
    }

    async fn rollback(&self, t: &ClaimedTask) {
        let (s,v)=send(&self.app,"POST","/agent/rollback",json!({"job_id":t.job_id,"stage":"final_concat","language":t.language,"reason":"test","idempotency_key":"redo-series"})).await;
        assert_eq!(s, StatusCode::OK, "{v}");
    }
}

fn episode(n: i32, other: &str) -> Value {
    json!({"job_id":format!("ep{n}"),"source_url":format!("ep{n}.mp4"),"num_chunks":1,"series_key":"sf","episode_number":n,"target_languages":["vi"],"target_channels":[other,"a"],"workflow_mode":"subtitle_translated"})
}

#[tokio::test]
async fn manual_and_series_keep_voice_and_language_variants() {
    let f = Fixture::new().await;
    for series in [false, true] {
        let mut input = json!({"job_id":"manual","source_url":"manual.mp4","num_chunks":1,"target_languages":["vi","en"],"target_channels":["e","d","b","a"],"workflow_mode":"tts_dubbed"});
        if series {
            input["job_id"] = json!("episode");
            input["series_key"] = json!("sf");
            input["episode_number"] = json!(1);
        }
        let o = f.intake(input).await;
        assert_eq!(o.as_array().unwrap().len(), 4);
        for (i, id) in ["a", "b", "d", "e"].iter().copied().enumerate() {
            assert_eq!(o[i]["channel_id"], id);
        }
        assert_eq!(o[0]["lane"], o[1]["lane"]);
        assert_ne!(o[0]["tts_lane"], o[2]["tts_lane"]);
        let lanes: Vec<String> =
            sqlx::query_scalar("SELECT language FROM job_language_states WHERE job_id=$1")
                .bind(if series { "episode" } else { "manual" })
                .fetch_all(f.store.pool())
                .await
                .unwrap();
        assert_eq!(lanes.len(), 3);
        for i in [0, 2, 3] {
            assert!(lanes.iter().any(|lane| o[i]["lane"] == lane.as_str()));
        }
    }
}

#[tokio::test]
async fn second_member_mismatch_blocks_aggregate() {
    let f = Fixture::new().await;
    f.pair("c").await;
    let last = f.next().await;
    assert!(last.payload["series_concat"].is_null());
    f.finish(&last).await;
}

#[tokio::test]
async fn same_lane_and_members_cannot_hide_different_target_language() {
    let f = Fixture::new().await;
    let first = f.pair("b").await;
    // Simulate a historical snapshot whose lane identifier survived a language change.
    sqlx::query(r#"UPDATE jobs SET intake_request=jsonb_set(jsonb_set(intake_request,'{outputs,0,target_language}','"en"'),'{outputs,1,target_language}','"en"') WHERE job_id=$1"#).bind(&first.job_id).execute(f.store.pool()).await.unwrap();
    assert!(f.next().await.payload["series_concat"].is_null());
}

#[tokio::test]
async fn aggregate_skips_excluded_episode_and_retry_preserves_each_draft() {
    let f = Fixture::new().await;
    sqlx::query("INSERT INTO jobs(job_id,source_url,series_key,episode_number,status) VALUES ('excluded','skip.mp4','sf',2,'failed')").execute(f.store.pool()).await.unwrap();
    let first = f.pair("b").await;
    let failed = f.next().await;
    assert_ne!(first.job_id, failed.job_id);
    let (status,v)=send(&f.app,"POST","/internal/workers/fail",json!({"task_id":failed.task_id,"lease_id":failed.lease_id,"fencing_token":failed.fencing_token,"error_kind":"permanent"})).await;
    assert_eq!(status, StatusCode::OK, "{v}");
    let (s, review) = send(&f.app, "GET", "/api/v2/maintenance", Value::Null).await;
    assert_eq!(s, StatusCode::OK);
    let task = &review["tasks"][0];
    assert_eq!(task["task_id"], failed.task_id);
    assert_eq!(task["can_retry"], true);
    let retry = || {
        send(
            &f.app,
            "POST",
            "/api/v2/maintenance/retry",
            json!({"task_id":failed.task_id,"revision":task["revision"],"delay_seconds":0}),
        )
    };
    let (s, v) = retry().await;
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(retry().await.0, StatusCode::CONFLICT);
    let last = f.next().await;
    assert_eq!(last.task_id, failed.task_id);
    assert!(last.fencing_token > failed.fencing_token);
    assert_ne!(last.lease_id, failed.lease_id);
    let failed_path = failed.payload["series_concat"]["output_path"]
        .as_str()
        .unwrap();
    let retry_path = last.payload["series_concat"]["output_path"]
        .as_str()
        .unwrap();
    assert_ne!(
        failed_path, retry_path,
        "same-task retry reused the failed archive"
    );
    assert!(failed_path.ends_with(&format!("_{}.mp4", failed.lease_id)));
    assert!(retry_path.ends_with(&format!("_{}.mp4", last.lease_id)));
    let series = &last.payload["series_concat"];
    let eps = series["episodes"].as_array().unwrap();
    assert_eq!(eps.len(), 2);
    for (ep, n) in eps.iter().zip([1, 3]) {
        assert_eq!(ep["episode_number"], n);
        if first.job_id == format!("ep{n}") {
            assert_eq!(ep["path"], first.payload["output_path"]);
            assert_eq!(ep["current"], false);
        } else {
            assert_eq!(ep["current"], true);
        }
    }
    f.finish(&last).await;
    assert_ne!(first.payload["output_path"], last.payload["output_path"]);
    // A late write by the failed attempt must leave the published retry intact.
    std::fs::write(f.root.join(failed_path), b"stale").unwrap();
    assert_eq!(
        std::fs::read(f.root.join(retry_path)).unwrap().as_slice(),
        b"abc"
    );
    f.check_archive("same-task retry", Some(retry_path), &["ep1", "ep3"], 2)
        .await;
    for t in [&first, &last] {
        let rows:Vec<(String,String,String,String)>=sqlx::query_as("SELECT d.profile_id,d.final_artifact_key,l.final_video_rel_path,l.full_series_rel_path FROM delivery_items d JOIN job_language_states l USING(job_id) WHERE d.job_id=$1 AND d.state='planned' ORDER BY d.profile_id").bind(&t.job_id).fetch_all(f.store.pool()).await.unwrap();
        assert_eq!(rows.len(), 2);
        for ((id, key, path, full), expected) in rows.into_iter().zip(["a", "b"]) {
            assert_eq!(id, expected);
            assert_eq!(key, path);
            assert_eq!(t.payload["output_path"], path);
            assert_eq!(series["output_path"], full);
        }
    }
    assert!(claim(&f.app, &["final_concat"], 4).await.is_empty());
}

#[tokio::test]
async fn cancellation_clears_published_series_only_for_included_episodes() {
    let f = Fixture::new().await;
    sqlx::query("INSERT INTO jobs(job_id,source_url,series_key,episode_number,status) VALUES ('excluded','skip.mp4','sf',2,'failed')")
        .execute(f.store.pool()).await.unwrap();
    let first = f.pair("b").await;
    let last = f.next().await;
    f.finish(&last).await;
    let full = last.payload["series_concat"]["output_path"]
        .as_str()
        .unwrap();
    f.check_archive("published", Some(full), &["ep1", "ep3"], 2)
        .await;
    for (job, expected) in [("excluded", Some(full)), (first.job_id.as_str(), None)] {
        f.store
            .cancel_job(control_plane::CancelJobRequest {
                idempotency_key: unique("cancel"),
                job_id: job.into(),
                reason: "test".into(),
            })
            .await
            .unwrap();
        f.check_archive(job, expected, &["ep1", "ep3"], 2).await;
    }
}

#[tokio::test]
async fn rollback_of_prior_episode_prevents_stale_aggregate_publication() {
    let f = Fixture::new().await;
    let first = f.pair("b").await;
    let last = f.next().await;
    assert!(last.payload["series_concat"]["output_path"].is_string());
    let stale = f.final_body(&last);
    f.rollback(&first).await;
    let (status, v) = complete(&f.app, stale).await;
    // A server may reject the lease or retain only the current episode final.
    assert!(
        status == StatusCode::OK || status.is_client_error(),
        "{status} {v}"
    );
    let clean:bool=sqlx::query_scalar("SELECT NOT EXISTS(SELECT FROM job_language_states WHERE coalesce(full_series_rel_path,'')<>'') AND NOT EXISTS(SELECT FROM series WHERE coalesce(full_series_artifact_key,'')<>'')").fetch_one(f.store.pool()).await.unwrap();
    assert!(clean);
    let cancelled:Vec<String>=sqlx::query_scalar("SELECT profile_id FROM delivery_items WHERE job_id=$1 AND state='cancelled' ORDER BY profile_id").bind(&first.job_id).fetch_all(f.store.pool()).await.unwrap();
    assert_eq!(cancelled, ["a", "b"]);
}

#[tokio::test]
async fn replay_keeps_pre_sharing_series_lanes_through_finalization() {
    let f = Fixture::new().await;
    // Seed two real lane states, then restore identical settings before the first claim.
    sqlx::query("UPDATE browser_profiles SET config=config || jsonb_build_object('zoom',1.5) WHERE profile_id='b'").execute(f.store.pool()).await.unwrap();
    let input = episode(1, "b");
    let original = f.intake(input.clone()).await;
    assert_ne!(original[0]["lane"], original[1]["lane"]);
    // Legacy snapshots had no overlay owner, even for identical visuals.
    sqlx::query("UPDATE jobs SET intake_request=jsonb_set(intake_request,'{outputs,1,channel_config}',intake_request#>'{outputs,0,channel_config}') #- '{outputs,0,overlay_lane}' #- '{outputs,1,overlay_lane}' WHERE job_id='ep1'").execute(f.store.pool()).await.unwrap();
    sqlx::query("UPDATE browser_profiles SET config=config-'zoom' WHERE profile_id='b'")
        .execute(f.store.pool())
        .await
        .unwrap();
    let replay = f.intake(input).await;
    for i in 0..2 {
        assert_eq!(replay[i]["lane"], original[i]["lane"]);
        assert!(replay[i].get("overlay_lane").is_none());
    }
    let legacy = f.prepare(1, 2).await;
    assert_ne!(legacy[0].language, legacy[1].language);
    assert_ne!(
        legacy[0].payload["output_path"],
        legacy[1].payload["output_path"]
    );
    let finals = claim(&f.app, &["final_concat"], 4).await;
    assert_eq!(finals.len(), 2);
    for t in finals {
        let own = legacy.iter().find(|o| o.language == t.language).unwrap();
        assert_eq!(t.payload["overlay_lane"], t.language);
        assert_eq!(t.payload["inputs"], json!([own.payload["output_path"]]));
        f.finish(&t).await;
    }
    let drafts:Vec<(String,String)>=sqlx::query_as("SELECT profile_id,final_artifact_key FROM delivery_items WHERE job_id='ep1' AND state='planned' ORDER BY profile_id").fetch_all(f.store.pool()).await.unwrap();
    assert_eq!(drafts.len(), 2);
    assert_eq!(drafts[0].0, "a");
    assert_eq!(drafts[1].0, "b");
    assert_ne!(drafts[0].1, drafts[1].1);
    let next = f.intake(episode(3, "b")).await;
    assert_eq!(next.as_array().unwrap().len(), 2);
    for i in 0..2 {
        assert_eq!(next[i]["lane"], original[i]["lane"]);
    }
    // New episodes keep both final lanes but render compatible visuals once.
    assert_eq!(next[1]["overlay_lane"], next[0]["lane"]);
    let shared = f.prepare(1, 1).await;
    assert_eq!(next[0]["lane"], shared[0].language);
    let finals = claim(&f.app, &["final_concat"], 4).await;
    assert_eq!(finals.len(), 2);
    assert_ne!(finals[0].language, finals[1].language);
    assert_ne!(
        finals[0].payload["output_path"],
        finals[1].payload["output_path"]
    );
    assert_ne!(
        finals[0].payload["series_concat"]["output_path"],
        finals[1].payload["series_concat"]["output_path"]
    );
    for t in finals {
        assert_eq!(t.payload["overlay_lane"], shared[0].language);
        assert_eq!(
            t.payload["inputs"],
            json!([shared[0].payload["output_path"]])
        );
        let index = (0..2usize)
            .find(|&i| original[i]["lane"] == t.language.as_str())
            .unwrap();
        assert_eq!(
            t.payload["series_concat"]["episodes"][0]["path"],
            drafts[index].1
        );
        f.finish(&t).await;
        let published: Vec<String> = sqlx::query_scalar("SELECT full_series_rel_path FROM job_language_states WHERE job_id IN ('ep1','ep3') AND language=$1")
            .bind(&t.language).fetch_all(f.store.pool()).await.unwrap();
        let archive = t.payload["series_concat"]["output_path"].as_str().unwrap();
        assert_eq!(published, [archive, archive]);
    }
}

impl Fixture {
    async fn exclude(&self, numbers: &[i32]) {
        sqlx::query("UPDATE series SET config=jsonb_set(config,'{excluded_episodes}',$1) WHERE series_key='sf'")
            .bind(json!(numbers)).execute(self.store.pool()).await.unwrap();
    }

    async fn check_archive(&self, stage: &str, path: Option<&str>, members: &[&str], count: usize) {
        let archive: Option<String> = sqlx::query_scalar(
            "SELECT nullif(full_series_artifact_key,'') FROM series WHERE series_key='sf'",
        )
        .fetch_one(self.store.pool())
        .await
        .unwrap();
        assert_eq!(archive.as_deref(), path, "series archive at {stage}");
        let rows: Vec<(String, Option<String>)> = sqlx::query_as("SELECT job_id,nullif(full_series_rel_path,'') FROM job_language_states JOIN jobs USING(job_id) WHERE series_key='sf'")
            .fetch_all(self.store.pool()).await.unwrap();
        assert_eq!(rows.len(), count);
        for (job, pointer) in rows {
            assert_eq!(
                pointer.as_deref(),
                path.filter(|_| members.contains(&job.as_str())),
                "{stage}: {job}"
            );
        }
    }

    async fn stale(&self, task: &ClaimedTask, count: usize) {
        assert!(task.payload["series_concat"]["output_path"].is_string());
        let (status, result) = complete(&self.app, self.final_body(task)).await;
        assert!(
            matches!(
                status,
                StatusCode::OK
                    | StatusCode::CONFLICT
                    | StatusCode::BAD_REQUEST
                    | StatusCode::UNPROCESSABLE_ENTITY
            ),
            "{status} {result}"
        );
        self.check_archive("stale completion", None, &[], count)
            .await;
        if status == StatusCode::OK {
            let path: String = sqlx::query_scalar("SELECT final_video_rel_path FROM job_language_states WHERE job_id=$1 AND language='vi'")
                .bind(&task.job_id).fetch_one(self.store.pool()).await.unwrap();
            assert_eq!(task.payload["output_path"], path);
        }
    }
}

#[tokio::test]
async fn completed_episode_joining_during_lease_blocks_publication() {
    changed_exclusions(true).await;
}

#[tokio::test]
async fn completed_episode_leaving_during_lease_blocks_publication() {
    changed_exclusions(false).await;
}

async fn changed_exclusions(joining: bool) {
    let f = Fixture::new().await;
    f.intake(episode(2, "b")).await;
    f.prepare(1, 1).await;
    let second = f.next().await;
    assert!(second.payload["series_concat"].is_null());
    f.finish(&second).await;
    f.pair("b").await;
    if !joining {
        f.exclude(&[]).await;
    }
    let last = f.next().await;
    let episodes = last.payload["series_concat"]["episodes"]
        .as_array()
        .unwrap();
    assert_eq!(episodes.len(), if joining { 2 } else { 3 });
    assert_eq!(
        episodes
            .iter()
            .any(|e| e["path"] == second.payload["output_path"]),
        !joining
    );
    f.exclude(if joining { &[] } else { &[2] }).await;
    f.stale(&last, 3).await;
}

#[tokio::test]
async fn sibling_digest_change_at_same_path_blocks_publication() {
    let f = Fixture::new().await;
    let first = f.pair("b").await;
    let last = f.next().await;
    let path = first.payload["output_path"].as_str().unwrap();
    std::fs::write(f.root.join(path), b"xyz").unwrap();
    let changed = sqlx::query(
        "UPDATE artifacts SET sha256=sha256(convert_to('xyz','UTF8')) WHERE storage_key=$1",
    )
    .bind(path)
    .execute(f.store.pool())
    .await
    .unwrap();
    assert_eq!(changed.rows_affected(), 1);
    f.stale(&last, 2).await;
}

#[tokio::test]
async fn sibling_path_change_with_same_bytes_blocks_publication() {
    let f = Fixture::new().await;
    let first = f.pair("b").await;
    let last = f.next().await;
    let path = first.payload["output_path"].as_str().unwrap();
    let replacement = format!("{path}.replacement.mp4");
    f.write(&json!(replacement));
    for query in [
        "UPDATE artifacts SET storage_key=$2 WHERE storage_key=$1",
        "UPDATE job_language_states SET final_video_rel_path=$2 WHERE final_video_rel_path=$1",
    ] {
        assert_eq!(
            sqlx::query(query)
                .bind(path)
                .bind(&replacement)
                .execute(f.store.pool())
                .await
                .unwrap()
                .rows_affected(),
            1
        );
    }
    f.stale(&last, 2).await;
}

#[tokio::test]
async fn intake_clears_archive_and_rebuild_skips_departed_member() {
    let f = Fixture::new().await;
    f.pair("b").await;
    let last = f.next().await;
    f.finish(&last).await;
    let full = last.payload["series_concat"]["output_path"]
        .as_str()
        .unwrap();
    f.check_archive("initial publication", Some(full), &["ep1", "ep3"], 2)
        .await;
    f.intake(episode(4, "b")).await;
    f.check_archive("episode 4 intake", None, &[], 3).await;
    f.prepare(1, 1).await;
    let fourth = f.next().await;
    f.finish(&fourth).await;
    let rebuilt = fourth.payload["series_concat"]["output_path"]
        .as_str()
        .unwrap();
    assert_ne!(rebuilt, full);
    f.check_archive(
        "episode 4 rebuild",
        Some(rebuilt),
        &["ep1", "ep3", "ep4"],
        3,
    )
    .await;
    f.exclude(&[2, 3]).await;
    let status = "SELECT config->>'status' FROM series WHERE series_key='sf'";
    assert_eq!(
        sqlx::query_scalar::<_, String>(status)
            .fetch_one(f.store.pool())
            .await
            .unwrap(),
        "ready"
    );
    f.rollback(&fourth).await;
    f.check_archive("episode 4 rollback", None, &[], 3).await;
    assert_eq!(
        sqlx::query_scalar::<_, String>(status)
            .fetch_one(f.store.pool())
            .await
            .unwrap(),
        "queued"
    );
    let fresh = f.next().await;
    let eps = fresh.payload["series_concat"]["episodes"]
        .as_array()
        .unwrap();
    assert_eq!(eps.len(), 2);
    assert_eq!(eps[0]["episode_number"], 1);
    assert_eq!(eps[1]["episode_number"], 4);
    f.finish(&fresh).await;
    let latest = fresh.payload["series_concat"]["output_path"]
        .as_str()
        .unwrap();
    assert_ne!(latest, rebuilt);
    assert_ne!(latest, full);
    f.check_archive("rebuild after exclusion", Some(latest), &["ep1", "ep4"], 3)
        .await;
}

#[tokio::test]
async fn excluded_split_producers_do_not_disable_active_sharing() {
    let f = Fixture::new().await;
    let active = f.intake(episode(1, "b")).await;
    assert_eq!(active[0]["lane"], "vi");
    assert_eq!(active[1]["lane"], "vi");
    sqlx::query("UPDATE browser_profiles SET config=config || jsonb_build_object('zoom',1.5) WHERE profile_id='b'").execute(f.store.pool()).await.unwrap();
    let legacy = f.intake(episode(2, "b")).await;
    assert_ne!(legacy[0]["lane"], legacy[1]["lane"]);
    sqlx::query("UPDATE jobs SET intake_request=jsonb_set(intake_request,'{outputs,1,channel_config}',intake_request#>'{outputs,0,channel_config}') WHERE job_id='ep2'").execute(f.store.pool()).await.unwrap();
    sqlx::query("UPDATE browser_profiles SET config=config-'zoom' WHERE profile_id='b'")
        .execute(f.store.pool())
        .await
        .unwrap();
    let next = f.intake(episode(3, "b")).await;
    assert_eq!(next[0]["lane"], "vi");
    assert_eq!(next[1]["lane"], "vi");
    f.prepare(3, 4).await;
    for _ in 0..4 {
        let task = claim(&f.app, &["final_concat"], 1).await.pop().unwrap();
        f.finish(&task).await;
    }
    let full: String =
        sqlx::query_scalar("SELECT full_series_artifact_key FROM series WHERE series_key='sf'")
            .fetch_one(f.store.pool())
            .await
            .unwrap();
    f.check_archive("split producers", Some(&full), &["ep1", "ep3"], 4)
        .await;
}

#[tokio::test]
async fn episode_order_change_with_same_participants_blocks_publication() {
    let f = Fixture::new().await;
    f.pair("b").await;
    let last = f.next().await;
    swap_episodes(&f).await;
    f.stale(&last, 2).await;
}

async fn swap_episodes(f: &Fixture) {
    // Keep the episode set contiguous and both artifact identities unchanged.
    for (from, to) in [(1, 4), (3, 1), (4, 3)] {
        let changed = sqlx::query(
            "UPDATE jobs SET episode_number=$2 WHERE series_key='sf' AND episode_number=$1",
        )
        .bind(from)
        .bind(to)
        .execute(f.store.pool())
        .await
        .unwrap();
        assert_eq!(changed.rows_affected(), 1);
    }
}

#[tokio::test]
async fn translation_rollback_waits_for_exclusion_before_locking_archived_lane() {
    let f = Fixture::new().await;
    let first = f.pair("b").await;
    let last = f.next().await;
    f.finish(&last).await;
    let full = last.payload["series_concat"]["output_path"]
        .as_str()
        .unwrap();
    f.check_archive(
        "before translation rollback",
        Some(full),
        &["ep1", "ep3"],
        2,
    )
    .await;
    sqlx::query("INSERT INTO discovery_cursors(source_id,source_type,canonical_url) VALUES ('sf','short_film','sf')")
        .execute(f.store.pool()).await.unwrap();

    // Stop the real exclusion transaction after it takes the advisory lock.
    let mut gate = f.store.pool().begin().await.unwrap();
    sqlx::query("SELECT 1 FROM series WHERE series_key='sf' FOR UPDATE")
        .fetch_one(&mut *gate)
        .await
        .unwrap();
    let update = async {
        f.store
            .compat_source_update("sf", &json!({"excluded_episodes":[2,3]}))
            .await
            .unwrap()
            .unwrap();
    };
    let rollback = async {
        let updater = loop {
            if let Some(pid) = sqlx::query_scalar::<_, i32>(
                "SELECT pid FROM pg_locks WHERE relation='series'::regclass AND pg_backend_pid()=ANY(pg_blocking_pids(pid)) LIMIT 1",
            ).fetch_optional(&mut *gate).await.unwrap() {
                break pid;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        };
        let request = send(
            &f.app,
            "POST",
            "/agent/rollback",
            json!({
                "job_id":first.job_id,"stage":"translate","language":"vi",
                "reason":"test","idempotency_key":"redo-translation"
            }),
        );
        let release = async {
            // Scope the waiter to this fixture's jobs table. Other schemas can share sf.
            while !sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT FROM pg_locks WHERE relation='jobs'::regclass AND mode='RowExclusiveLock' AND $1=ANY(pg_blocking_pids(pid)))",
            ).bind(updater).fetch_one(&mut *gate).await.unwrap() {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            // The old ordering already held this row while waiting on the updater.
            sqlx::query("SELECT 1 FROM job_language_states WHERE job_id=$1 AND language='vi' FOR UPDATE NOWAIT")
                .bind(&first.job_id).fetch_one(&mut *gate).await.unwrap();
            gate.commit().await.unwrap();
        };
        let ((status, body), ()) = tokio::join!(request, release);
        assert_eq!(status, StatusCode::OK, "{body}");
    };
    tokio::time::timeout(Duration::from_secs(15), async {
        tokio::join!(update, rollback);
    })
    .await
    .expect("exclusion and rollback must both finish");
    f.check_archive("after translation rollback", None, &[], 2)
        .await;
    let config: Value = sqlx::query_scalar("SELECT config FROM series WHERE series_key='sf'")
        .fetch_one(f.store.pool())
        .await
        .unwrap();
    assert_eq!(config["excluded_episodes"], json!([2, 3]));
    assert_eq!(config["status"], "queued");
}

fn media_tool(name: &str) -> std::process::Command {
    let mut cmd = std::process::Command::new(
        std::env::var_os(format!("{}_BIN", name.to_ascii_uppercase()))
            .unwrap_or_else(|| name.into()),
    );
    cmd.env_remove("FFREPORT");
    cmd
}

async fn repair_fixture(invalid: bool) -> Option<Fixture> {
    for name in ["ffmpeg", "ffprobe"] {
        match media_tool(name).arg("-version").output() {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                eprintln!("Skipping series repair PG test because {name} is missing. Set FFMPEG_BIN and FFPROBE_BIN or PATH.");
                return None;
            }
            result => assert!(result.unwrap().status.success(), "{name} preflight failed"),
        }
    }
    let mut f = Fixture::new().await;
    enable_recovery(&mut f);
    f.exclude(&[]).await;
    sqlx::query("INSERT INTO discovery_cursors(source_id,source_type,canonical_url) VALUES ('sf','short_film','sf')")
        .execute(f.store.pool()).await.unwrap();
    for n in [1, 3] {
        f.intake(episode(n, "b")).await;
    }
    f.prepare(2, 2).await;
    for _ in 0..2 {
        let task = f.next().await;
        assert!(task.payload["series_concat"].is_null());
        let body = completion(&task, "finalized");
        let key = body["artifacts"]["path"].as_str().unwrap();
        let file = f.root.join(key);
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        if invalid && task.job_id == "ep3" {
            std::fs::write(&file, b"invalid mp4").unwrap();
        } else {
            let color = if task.job_id == "ep1" { "red" } else { "blue" };
            let output = media_tool("ffmpeg")
                .args([
                    "-nostdin",
                    "-v",
                    "error",
                    "-n",
                    "-f",
                    "lavfi",
                    "-i",
                    &format!("color={color}:size=64x64:rate=10:duration=1"),
                    "-c:v",
                    "mpeg4",
                    "-threads",
                    "1",
                    "-f",
                    "mp4",
                ])
                .arg(&file)
                .output()
                .unwrap();
            assert!(
                output.status.success(),
                "FFmpeg fixture requires lavfi color and MPEG-4 encoding"
            );
        }
        let (status, v) = complete(&f.app, body.clone()).await;
        assert_eq!(status, StatusCode::OK, "{v}");
        let bytes = std::fs::read(file).unwrap();
        let registered: bool = sqlx::query_scalar("SELECT EXISTS(SELECT FROM artifacts WHERE storage_key=$1 AND size_bytes=octet_length($2::bytea) AND sha256=sha256($2::bytea))")
            .bind(key).bind(bytes).fetch_one(f.store.pool()).await.unwrap();
        assert!(registered);
    }
    f.check_archive("gap", None, &[], 2).await;
    f.store
        .compat_source_update("sf", &json!({"excluded_episodes":[2]}))
        .await
        .unwrap()
        .unwrap();
    f.check_archive("exclusion", None, &[], 2).await;
    Some(f)
}

impl Fixture {
    async fn episode_snapshot(&self) -> Value {
        sqlx::query_scalar(
            "SELECT jsonb_build_array(
            (SELECT jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)) FROM stage_tasks t),
            (SELECT jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)) FROM task_attempts t),
            (SELECT jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)) FROM task_dependencies t),
            (SELECT jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)) FROM artifacts t),
            (SELECT jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)) FROM delivery_items t),
            (SELECT jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)) FROM delivery_attempts t),
            (SELECT jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)) FROM outbox t),
            (SELECT jsonb_agg(final_video_rel_path ORDER BY job_id) FROM job_language_states))",
        )
        .fetch_one(self.store.pool())
        .await
        .unwrap()
    }

    async fn assert_deferred(&self, reason: &str) {
        let deferred: bool = sqlx::query_scalar("SELECT lease_id IS NULL AND lease_until IS NULL AND due_at>now() AND last_result=$1 FROM series_archive_repairs WHERE series_key='sf' AND language='vi'")
            .bind(reason).fetch_one(self.store.pool()).await.unwrap();
        assert!(deferred, "expected deferred repair with result {reason}");
    }
}

#[tokio::test]
async fn archive_repair_after_exclusion_publishes_once_and_skips_current() {
    let Some(f) = repair_fixture(false).await else {
        return;
    };
    let before = f.episode_snapshot().await;
    assert_eq!(before[4].as_array().unwrap().len(), 4);
    assert!(before[5].is_null());
    let (a, b) = tokio::join!(
        f.store.repair_series_archive_once(),
        f.store.repair_series_archive_once()
    );
    assert_ne!(a.unwrap(), b.unwrap());
    let key: String = sqlx::query_scalar(
        "SELECT published_path FROM series_archive_repairs WHERE series_key='sf' AND language='vi'",
    )
    .fetch_one(f.store.pool())
    .await
    .unwrap();
    let id = key
        .strip_prefix("series-repairs/")
        .unwrap()
        .strip_suffix("/full.mp4")
        .unwrap();
    Uuid::parse_str(id).unwrap();
    f.check_archive("repair", Some(&key), &["ep1", "ep3"], 2)
        .await;
    let probe = media_tool("ffprobe")
        .args([
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-count_frames",
            "-show_entries",
            "stream=nb_read_frames",
            "-of",
            "csv=p=0",
        ])
        .arg(f.root.join(&key))
        .output()
        .unwrap();
    assert!(probe.status.success());
    assert_eq!(String::from_utf8(probe.stdout).unwrap().trim(), "20");
    sqlx::query("UPDATE series_archive_repairs SET due_at=now()")
        .execute(f.store.pool())
        .await
        .unwrap();
    assert!(!f.store.repair_series_archive_once().await.unwrap());
    f.assert_deferred("current").await;
    f.check_archive("current", Some(&key), &["ep1", "ep3"], 2)
        .await;
    assert_eq!(f.episode_snapshot().await, before);
}

#[tokio::test]
async fn archive_repair_recovers_expired_lease() {
    let Some(f) = repair_fixture(false).await else {
        return;
    };
    sqlx::query("INSERT INTO series_archive_repairs(series_key,language,lease_id,lease_until) VALUES ('sf','vi',$1,now()+interval '1 hour') ON CONFLICT(series_key,language) DO UPDATE SET due_at=now(),lease_id=$1,lease_until=excluded.lease_until")
        .bind(Uuid::new_v4()).execute(f.store.pool()).await.unwrap();
    assert!(!f.store.repair_series_archive_once().await.unwrap());
    f.check_archive("live lease", None, &[], 2).await;
    sqlx::query("UPDATE series_archive_repairs SET lease_until=now()-interval '1 second'")
        .execute(f.store.pool())
        .await
        .unwrap();
    assert!(f.store.repair_series_archive_once().await.unwrap());
    f.assert_deferred("published").await;
}

#[tokio::test]
async fn archive_repair_defers_registered_invalid_media() {
    let Some(f) = repair_fixture(true).await else {
        return;
    };
    let before = f.episode_snapshot().await;
    assert!(!f.store.repair_series_archive_once().await.unwrap());
    f.assert_deferred("assembly_failed").await;
    f.check_archive("invalid", None, &[], 2).await;
    assert_eq!(f.episode_snapshot().await, before);
}

#[tokio::test]
async fn archive_repair_rechecks_exclusions_before_publication() {
    invalidate_assembly(false).await;
}

#[tokio::test]
async fn archive_repair_replaced_claim_cannot_publish_or_clear_successor() {
    invalidate_assembly(true).await;
}

async fn invalidate_assembly(replace_claim: bool) {
    let Some(f) = repair_fixture(false).await else {
        return;
    };
    let repair = f.store.repair_series_archive_once();
    tokio::pin!(repair);
    // Pause polling the repair as soon as assembly creates its workspace, after snapshot commit.
    let dir = f.root.join("series-repairs");
    tokio::select! {
        biased;
        _ = async { while !dir.exists() { tokio::task::yield_now().await; } } => (),
        result = &mut repair => panic!("repair finished before assembly gate: {result:?}"),
        _ = tokio::time::sleep(Duration::from_secs(15)) => panic!("assembly gate timed out"),
    }
    let successor = Uuid::new_v4();
    if replace_claim {
        let changed = sqlx::query("UPDATE series_archive_repairs SET lease_id=$1, lease_until=now()+interval '1 hour' WHERE series_key='sf' AND language='vi' AND lease_id IS NOT NULL")
            .bind(successor).execute(f.store.pool()).await.unwrap();
        assert_eq!(changed.rows_affected(), 1);
    } else {
        f.exclude(&[]).await;
    }
    assert!(!tokio::time::timeout(Duration::from_secs(30), repair)
        .await
        .unwrap()
        .unwrap());
    if replace_claim {
        let retained: bool = sqlx::query_scalar("SELECT lease_id=$1 AND lease_until>now() AND published_path IS NULL AND published_digest IS NULL FROM series_archive_repairs WHERE series_key='sf' AND language='vi'")
            .bind(successor).fetch_one(f.store.pool()).await.unwrap();
        assert!(retained);
    } else {
        f.assert_deferred("changed").await;
    }
    f.check_archive("stale", None, &[], 2).await;
    assert!(!std::fs::read_dir(dir).unwrap().any(|entry| entry
        .unwrap()
        .path()
        .join("full.mp4")
        .exists()));
}

fn enable_recovery(f: &mut Fixture) {
    let volume = Uuid::new_v4();
    std::fs::write(f.root.join(".pgrust-volume-id"), volume.to_string()).unwrap();
    f.store = Arc::new(
        (*f.store)
            .clone()
            .with_artifact_root(&f.root)
            .unwrap()
            .with_artifact_recovery(volume, None),
    );
}

impl Fixture {
    async fn check_due(&self) -> bool {
        sqlx::query("UPDATE series_archive_repairs SET due_at=now() WHERE series_key='sf' AND language='vi'")
            .execute(self.store.pool()).await.unwrap();
        tokio::time::timeout(
            Duration::from_secs(30),
            self.store.repair_series_archive_once(),
        )
        .await
        .expect("archive check timed out")
        .unwrap()
    }

    async fn verified_publication(&self) -> (String, String) {
        let (key, digest): (String, Vec<u8>) = sqlx::query_as("SELECT published_path,published_digest FROM series_archive_repairs WHERE series_key='sf' AND language='vi'")
            .fetch_one(self.store.pool()).await.unwrap();
        self.check_archive("proof", Some(&key), &["ep1", "ep3"], 2)
            .await;
        let proof: Value = serde_json::from_slice(&digest).unwrap();
        let bytes = std::fs::read(self.root.join(&key)).unwrap();
        assert!(bytes.len() > 1);
        assert_eq!(proof["bytes"], json!(bytes.len()));
        let hash: String = sqlx::query_scalar("SELECT encode(sha256($1::bytea),'hex')")
            .bind(bytes)
            .fetch_one(self.store.pool())
            .await
            .unwrap();
        assert_eq!(proof["sha256"], hash);
        (key, proof["inputs"].as_str().unwrap().to_owned())
    }

    async fn assert_current(&self, expected: &(String, String)) {
        let archives = || {
            let mut paths = Vec::new();
            let dir = self.root.join("series-repairs");
            if dir.exists() {
                for entry in std::fs::read_dir(dir).unwrap() {
                    let path = entry.unwrap().path().join("full.mp4");
                    if path.exists() {
                        paths.push(path);
                    }
                }
            }
            paths.sort();
            paths
        };
        let before = archives();
        assert!(!self.check_due().await);
        self.assert_deferred("current").await;
        assert_eq!(archives(), before);
        assert_eq!(&self.verified_publication().await, expected);
    }
}

#[tokio::test]
async fn missing_or_empty_archive_keeps_episode_completion_and_history() {
    for missing in [true, false] {
        let f = Fixture::new().await;
        let first = f.pair("b").await;
        let last = f.next().await;
        let body = f.final_body(&last);
        let archive = f
            .root
            .join(body["artifacts"]["full_series_path"].as_str().unwrap());
        if missing {
            std::fs::remove_file(archive).unwrap();
        } else {
            std::fs::write(archive, b"").unwrap();
        }

        let history = || async {
            sqlx::query_scalar::<_, Value>(
                "SELECT jsonb_agg(to_jsonb(d) ORDER BY d.profile_id) FROM delivery_items d WHERE job_id=$1",
            )
            .bind(&first.job_id)
            .fetch_one(f.store.pool())
            .await
            .unwrap()
        };
        let before = history().await;
        assert_eq!(before.as_array().unwrap().len(), 2);
        let accepted = complete(&f.app, body.clone()).await;
        assert_eq!(accepted.0, StatusCode::OK, "missing={missing}");
        let snapshot = f.episode_snapshot().await;
        assert_eq!(complete(&f.app, body).await, accepted);
        assert_eq!(f.episode_snapshot().await, snapshot);
        assert_eq!(history().await, before);
        f.check_archive("invalid optional archive", None, &[], 2)
            .await;

        let (artifacts, path): (Value, String) = sqlx::query_as(
            "SELECT t.artifacts, l.final_video_rel_path FROM stage_tasks t
             JOIN job_language_states l ON l.job_id=t.job_id AND l.language='vi'
             JOIN task_attempts a ON a.task_id=t.id AND a.lease_id=$2
             JOIN artifacts r ON r.task_id=t.id AND r.storage_key=l.final_video_rel_path
             WHERE t.id=$1 AND t.status='done' AND a.status='succeeded'
               AND NOT EXISTS (SELECT FROM stage_leases WHERE task_id=t.id)",
        )
        .bind(i64::try_from(last.task_id).expect("task ID must fit PostgreSQL BIGINT"))
        .bind(last.lease_id)
        .fetch_one(f.store.pool())
        .await
        .unwrap();
        assert_eq!(last.payload["output_path"], path);
        assert_eq!(artifacts["path"], path);
        assert!(artifacts.get("full_series_path").is_none());
    }
}

#[tokio::test]
async fn archive_repair_accepts_completion_proof_without_reassembly() {
    let mut f = Fixture::new().await;
    enable_recovery(&mut f);
    f.pair("b").await;
    let last = f.next().await;
    f.finish(&last).await;
    let published = f.verified_publication().await;
    assert_eq!(last.payload["series_concat"]["output_path"], published.0);
    f.assert_current(&published).await;
}

#[tokio::test]
async fn archive_repair_rebuilds_nonempty_truncated_archive() {
    rebuild_invalid_proof(false).await;
}

#[tokio::test]
async fn archive_repair_rebuilds_reordered_episodes_with_unchanged_finals() {
    rebuild_invalid_proof(true).await;
}

async fn rebuild_invalid_proof(reorder: bool) {
    let Some(f) = repair_fixture(false).await else {
        return;
    };
    let before = f.episode_snapshot().await;
    assert!(f.check_due().await);
    let old = f.verified_publication().await;
    f.assert_current(&old).await;
    if reorder {
        swap_episodes(&f).await;
    } else {
        std::fs::OpenOptions::new()
            .write(true)
            .open(f.root.join(&old.0))
            .unwrap()
            .set_len(1)
            .unwrap();
    }
    assert!(f.check_due().await);
    f.assert_deferred("published").await;
    let new = f.verified_publication().await;
    assert_ne!(old.0, new.0);
    assert_eq!(old.1 != new.1, reorder);
    f.assert_current(&new).await;
    assert_eq!(f.episode_snapshot().await, before);
}

#[tokio::test]
async fn archive_repair_gc_marks_history_claims_and_publication_before_sweeping() {
    use std::fs::{self, File};
    use std::time::SystemTime;

    let mut f = Fixture::new().await;
    enable_recovery(&mut f);
    f.intake(episode(1, "b")).await;
    let old = SystemTime::now() - Duration::from_secs(3600);
    let stage = |id: Uuid, name: &str| {
        let key = format!("series-repairs/{id}/{name}");
        let path = f.root.join(&key);
        let dir = path.parent().unwrap();
        fs::create_dir_all(dir).unwrap();
        fs::write(&path, b"test").unwrap();
        File::options()
            .write(true)
            .open(&path)
            .unwrap()
            .set_modified(old)
            .unwrap();
        // Both the file and its parent must predate the grace period.
        #[cfg(windows)]
        let parent = {
            use std::os::windows::fs::OpenOptionsExt;
            File::options()
                .access_mode(0x100) // FILE_WRITE_ATTRIBUTES
                .custom_flags(0x02000000) // FILE_FLAG_BACKUP_SEMANTICS
                .open(dir)
                .unwrap()
        };
        #[cfg(not(windows))]
        let parent = File::open(dir).unwrap();
        parent.set_modified(old).unwrap();
        key
    };
    let live = Uuid::new_v4();
    let expired = Uuid::new_v4();
    let active = stage(live, "0.mp4");
    let pending = stage(expired, "full.mp4");
    let published = stage(Uuid::new_v4(), "full.mp4");
    let history = stage(Uuid::new_v4(), "full.mp4");
    let orphan = stage(Uuid::new_v4(), "0.mp4");

    sqlx::query(
        "INSERT INTO series_archive_repairs(series_key,language,lease_id,lease_until,published_path)
         VALUES ('sf','vi',$1,now()+interval '1 hour',$3), ('sf','en',$2,now()-interval '1 hour',NULL)
         ON CONFLICT(series_key,language) DO UPDATE SET lease_id=excluded.lease_id,
             lease_until=excluded.lease_until,published_path=excluded.published_path",
    )
    .bind(live)
    .bind(expired)
    .bind(&published)
    .execute(f.store.pool())
    .await
    .unwrap();
    sqlx::query(
        "INSERT INTO delivery_items(job_id,destination,platform,final_artifact_key,intent_key,state)
         VALUES ('ep1','a','youtube',$1,'gc-history','cancelled')",
    )
    .bind(f.root.join(&history).to_string_lossy().into_owned())
    .execute(f.store.pool())
    .await
    .unwrap();

    for dry_run in [true, false] {
        let result = f
            .store
            .gc_artifacts(control_plane::ArtifactGcRequest {
                grace_period_secs: 300,
                dry_run,
            })
            .await
            .unwrap();
        assert_eq!(result.scanned_files, 5);
        assert_eq!(result.referenced_files, 4);
        assert_eq!(result.deleted_files, 1);
        assert_eq!(result.reclaimed_bytes, 4);
        for key in [&history, &active, &pending, &published] {
            assert!(f.root.join(key).is_file(), "lost {key}, dry_run={dry_run}");
        }
        assert_eq!(f.root.join(&orphan).exists(), dry_run);
    }
}

#[tokio::test]
async fn archive_repair_cursor_wraps_and_resumes_between_languages() {
    let mut f = Fixture::new().await;
    enable_recovery(&mut f);
    let pool = f.store.pool();
    let cursor = || async {
        sqlx::query_as::<_, (String, String, bool)>(
            "SELECT job_id, language, next_scan > now()+interval '10 seconds' FROM series_archive_cursor",
        )
        .fetch_one(pool)
        .await
        .unwrap()
    };
    let lanes = || async {
        sqlx::query_as::<_, (String, String)>(
            "SELECT language, last_result FROM series_archive_repairs ORDER BY language",
        )
        .fetch_all(pool)
        .await
        .unwrap()
    };
    let rescan = "UPDATE series_archive_cursor SET next_scan=now()";
    assert!(!f.store.repair_series_archive_once().await.unwrap());
    assert_eq!(cursor().await, (String::new(), String::new(), true));

    // 127 unrelated rows leave exactly one slot for the first episode lane.
    let mut tx = pool.begin().await.unwrap();
    for n in 0..127 {
        let job = format!("a{n:03}");
        sqlx::query("INSERT INTO jobs(job_id,source_url,status) VALUES ($1,$1,'failed')")
            .bind(&job)
            .execute(&mut *tx)
            .await
            .unwrap();
        sqlx::query("INSERT INTO job_language_states(job_id,language) VALUES ($1,'vi')")
            .bind(job)
            .execute(&mut *tx)
            .await
            .unwrap();
    }
    sqlx::query("INSERT INTO jobs(job_id,source_url,series_key,episode_number,status) VALUES ('z','z.mp4','sf',1,'failed')")
        .execute(&mut *tx).await.unwrap();
    sqlx::query("INSERT INTO job_language_states(job_id,language) VALUES ('z','vi'),('z','en')")
        .execute(&mut *tx)
        .await
        .unwrap();
    sqlx::query(rescan).execute(&mut *tx).await.unwrap();
    tx.commit().await.unwrap();

    let mut lock = pool.begin().await.unwrap();
    sqlx::query("SELECT singleton FROM series_archive_cursor FOR UPDATE")
        .fetch_one(&mut *lock)
        .await
        .unwrap();
    let skipped =
        tokio::time::timeout(Duration::from_secs(5), f.store.repair_series_archive_once());
    assert!(!skipped.await.unwrap().unwrap());
    lock.rollback().await.unwrap();
    assert!(lanes().await.is_empty());

    assert!(!f.store.repair_series_archive_once().await.unwrap());
    assert_eq!(cursor().await, ("z".into(), "en".into(), false));
    let mut expected = vec![(String::from("en"), String::from("waiting"))];
    assert_eq!(lanes().await, expected);
    sqlx::query(rescan).execute(pool).await.unwrap();
    assert!(!f.store.repair_series_archive_once().await.unwrap());
    expected.push(("vi".into(), "waiting".into()));
    assert_eq!(lanes().await, expected);
    assert_eq!(cursor().await, (String::new(), String::new(), true));
}
