use super::local_graph::{claim, complete, completion, send};
use super::*;

struct Scratch(std::path::PathBuf);
impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}
#[tokio::test]
async fn pg_reuse_restart_fans_out_verified_finals_and_rolls_back_only_shared_lane() {
    let path = std::env::temp_dir().join(unique("reuse-qa"));
    std::fs::create_dir(&path).unwrap();
    let root = Scratch(path);
    let store = test_store().await;
    let restart = || {
        let pg = PgStore::from_pool(store.pool().clone())
            .with_artifact_root(&root.0)
            .unwrap();
        build_router(AppState::new(Arc::new(pg)))
    };
    for (id, lang) in [("a", "vi"), ("b", "vi"), ("c", "en")] {
        sqlx::query("INSERT INTO browser_profiles(profile_id,name,platform,profile_type,config) VALUES($1,$1,'youtube','upload',$2)")
            .bind(id).bind(json!({"language":lang,"inpaint_engine":"skip","delivery_plan_enabled":true}))
            .execute(store.pool()).await.unwrap();
    }
    let input = json!({"job_id":"reuse","source_url":"source.mp4","num_chunks":1,
        "target_channels":["c","b","a"],"target_languages":["vi","en"],"workflow_mode":"subtitle_translated"});
    let (status, first) = send(&restart(), "POST", "/api/v2/jobs", input.clone()).await;
    assert_eq!(status, StatusCode::CREATED, "{first}");
    let outputs = &first["data"]["outputs"];
    assert_eq!(outputs.as_array().unwrap().len(), 3);
    for (i, (id, lane)) in [("a", "vi"), ("b", "vi"), ("c", "en")]
        .iter()
        .copied()
        .enumerate()
    {
        assert_eq!(outputs[i]["channel_id"], id);
        assert_eq!(outputs[i]["lane"], lane);
    }
    sqlx::query("UPDATE browser_profiles SET config=config || jsonb_build_object('zoom',1.5) WHERE profile_id='b'")
        .execute(store.pool()).await.unwrap();
    let app = restart();
    let (status, replay) = send(&app, "POST", "/api/v2/jobs", input).await;
    assert_eq!(status, StatusCode::CREATED);
    assert_eq!(&replay["data"]["outputs"], outputs);
    let mut keys = std::collections::HashMap::new();
    let mut vi_overlay = None;
    for (stage, kind, count) in [
        ("job_init", "source_probed", 1),
        ("audio_chunk", "audio_chunk", 1),
        ("stt", "no_speech", 1),
        ("translate", "no_speech", 2),
        ("overlay_chunk", "rendered_chunk", 2),
        ("final_concat", "finalized", 2),
    ] {
        let tasks = claim(&app, &[stage], 4).await;
        assert_eq!(tasks.len(), count, "{stage}");
        for task in tasks {
            let mut body = if kind == "no_speech" {
                json!({"task_id":task.task_id,"lease_id":task.lease_id,"fencing_token":task.fencing_token,"artifacts":{"kind":kind}})
            } else {
                let mut body = completion(&task, kind);
                let key = body["artifacts"]["path"].as_str().unwrap();
                let file = root.0.join(key);
                std::fs::create_dir_all(file.parent().unwrap()).unwrap();
                std::fs::write(&file, b"abc").unwrap();
                if stage == "overlay_chunk" && task.language == "vi" {
                    vi_overlay = Some(file);
                }
                if stage == "final_concat" {
                    assert!(keys.insert(task.language.clone(), key.to_owned()).is_none());
                }
                if matches!(stage, "job_init" | "audio_chunk") {
                    body["artifacts"]["size_bytes"] = json!(3);
                }
                body
            };
            if stage == "job_init" {
                body["artifacts"]["duration_ms"] = json!(1000);
            }
            let accepted = complete(&app, body.clone()).await;
            assert_eq!(accepted.0, StatusCode::OK, "{stage} {}", accepted.1);
            if stage == "final_concat" {
                assert_eq!(complete(&app, body).await, accepted);
            }
        }
    }
    assert_ne!(keys["vi"], keys["en"]);
    let drafts = || {
        sqlx::query_as::<_,(String,String,String)>(
        "SELECT profile_id,state,final_artifact_key FROM delivery_items WHERE job_id='reuse' ORDER BY profile_id"
    ).fetch_all(store.pool())
    };
    let mut expected = vec![
        ("a".to_owned(), "planned".to_owned(), keys["vi"].clone()),
        ("b".to_owned(), "planned".to_owned(), keys["vi"].clone()),
        ("c".to_owned(), "planned".to_owned(), keys["en"].clone()),
    ];
    assert_eq!(drafts().await.unwrap(), expected);
    let app = restart();
    assert!(claim(&app, &["overlay_chunk", "final_concat"], 4)
        .await
        .is_empty());
    let rollback = json!({"job_id":"reuse","stage":"final_concat","language":"vi","reason":"test","idempotency_key":"redo-vi"});
    let snapshot = || {
        sqlx::query_scalar::<_, Value>(
            "SELECT jsonb_build_array(j.edit_revision, l.final_concat_state, l.final_video_rel_path,
                (SELECT jsonb_agg(r ORDER BY stage, language) FROM stage_revisions r WHERE job_id=j.job_id),
                (SELECT jsonb_agg(t ORDER BY id) FROM stage_tasks t WHERE job_id=j.job_id))
             FROM jobs j JOIN job_language_states l USING (job_id)
             WHERE j.job_id='reuse' AND l.language='vi'",
        )
        .fetch_one(store.pool())
    };
    let before = snapshot().await.unwrap();
    let overlay = vi_overlay.unwrap();
    // Equal length forces a digest check. Reuse the key through the successful retry.
    for damage in ["corrupt", "missing"] {
        if damage == "corrupt" {
            std::fs::write(&overlay, b"xyz").unwrap();
        } else {
            std::fs::remove_file(&overlay).unwrap();
        }
        let (status, result) = send(&app, "POST", "/agent/rollback", rollback.clone()).await;
        assert_eq!(status, StatusCode::CONFLICT, "{damage} {result}");
        assert!(
            result["error"]
                .as_str()
                .unwrap()
                .contains("repair_or_rollback_upstream_artifacts"),
            "{damage} {result}"
        );
        assert_eq!(snapshot().await.unwrap(), before, "{damage}");
        assert_eq!(drafts().await.unwrap(), expected, "{damage}");
    }
    std::fs::write(&overlay, b"abc").unwrap();
    let (status, result) = send(&app, "POST", "/agent/rollback", rollback).await;
    assert_eq!(status, StatusCode::OK, "{result}");
    expected[0].1 = "cancelled".into();
    expected[1].1 = "cancelled".into();
    assert_eq!(drafts().await.unwrap(), expected);
    let redo = claim(&app, &["overlay_chunk", "final_concat"], 4).await;
    assert_eq!(redo.len(), 1);
    assert_eq!(redo[0].language, "vi");
    assert_eq!(redo[0].stage, PipelineStage::FinalConcat);
}

#[tokio::test]
async fn pg_reuse_overlay_audio_first() {
    exercise_overlay(true, false).await;
}

#[tokio::test]
async fn pg_reuse_overlay_video_first() {
    exercise_overlay(false, false).await;
}

#[tokio::test]
async fn pg_reuse_historical_outputs_keep_independent_overlays() {
    exercise_overlay(true, true).await;
}

async fn exercise_overlay(audio_first: bool, historical: bool) {
    use control_plane::ClaimedTask;
    let store = test_store().await;
    let restart = || build_router(AppState::new(store.clone()));
    for (id, voice, speed) in [
        ("a", "voiceA", 1.0),
        ("b", "voiceB", 1.0),
        ("c", "voiceA", 1.25),
    ] {
        sqlx::query("INSERT INTO browser_profiles(profile_id,name,platform,profile_type,config) VALUES($1,$1,'youtube','upload',$2)")
            .bind(id).bind(json!({"language":"vi","inpaint_engine":"skip","voice_id":voice,"final_speed":speed,"separate_vocals":id=="b"}))
            .execute(store.pool()).await.unwrap();
    }
    let (status,job)=send(&restart(),"POST","/api/v2/jobs",json!({"job_id":"pixels","source_url":"source.mp4","num_chunks":1,"target_channels":["c","b","a"],"workflow_mode":"tts_dubbed"})).await;
    assert_eq!(status, StatusCode::CREATED, "{job}");
    let outputs = job["data"]["outputs"].as_array().unwrap();
    assert_eq!(outputs.len(), 3);
    assert!(outputs[0].get("overlay_lane").is_none());
    for alias in &outputs[1..] {
        assert_eq!(alias["overlay_lane"], "vi");
    }
    if historical {
        sqlx::query("UPDATE jobs SET intake_request=jsonb_set(intake_request,'{outputs}',
            (SELECT jsonb_agg(o - 'overlay_lane' ORDER BY n) FROM jsonb_array_elements(intake_request->'outputs') WITH ORDINALITY AS x(o,n))) WHERE job_id='pixels'")
            .execute(store.pool()).await.unwrap();
    }
    let app = &restart();
    let commit = |t: &ClaimedTask, artifacts: Value| json!({"task_id":t.task_id,"lease_id":t.lease_id,"fencing_token":t.fencing_token,"artifacts":artifacts});
    for (stage, kind) in [
        ("job_init", "source_probed"),
        ("audio_chunk", "audio_chunk"),
        ("stt", "transcribed"),
        ("translate", "translated"),
    ] {
        let tasks = claim(app, &[stage], 4).await;
        assert_eq!(tasks.len(), 1, "{stage}");
        let t = &tasks[0];
        let artifact = match stage {
            "job_init" => local_graph::source_probe(t, 1000),
            "audio_chunk" => {
                json!({"kind":kind,"path":t.payload["output_path"],"size_bytes":32044})
            }
            _ => {
                json!({"kind":kind,"segments":[{"start_ms":150,"end_ms":850,"text":if stage=="stt" {"text"} else {"Xin chao"}}]})
            }
        };
        let (s, v) = complete(app, commit(t, artifact)).await;
        assert_eq!(s, StatusCode::OK, "{stage} {v}");
    }
    let stems = claim(app, &["separate_audio"], 4).await;
    assert_eq!(stems.len(), 1);
    let stem = &stems[0];
    let voices = claim(app, &["tts"], 4).await;
    assert_eq!(voices.len(), 2);
    let overlays = claim(app, &["overlay_chunk"], 4).await;
    assert_eq!(overlays.len(), if historical { 3 } else { 1 });
    let video = async {
        for t in &overlays {
            assert_eq!(
                complete(app, completion(t, "rendered_chunk")).await.0,
                StatusCode::OK
            );
        }
    };
    let audio = async {
        for t in &voices {
            assert_eq!(
                t.payload["voice_id"],
                if t.language == "vi" {
                    "voiceA"
                } else {
                    "voiceB"
                }
            );
            let body = commit(
                t,
                json!({"kind":"dubbed_audio","path":t.payload["output_path"],"size_bytes":32044}),
            );
            assert_eq!(complete(app, body).await.0, StatusCode::OK);
        }
    };
    let separation = commit(
        stem,
        json!({"kind":"separated_audio","size_bytes":42,"path":stem.payload["output_path"],"duration_ms":1000,"separation":{}}),
    );
    let mut finals = if audio_first {
        audio.await;
        assert_eq!(complete(app, separation).await.0, StatusCode::OK);
        assert!(claim(app, &["final_concat"], 4).await.is_empty());
        video.await;
        claim(app, &["final_concat"], 4).await
    } else {
        video.await;
        assert!(claim(app, &["final_concat"], 4).await.is_empty());
        audio.await;
        let mut ready = claim(app, &["final_concat"], 4).await;
        assert_eq!(ready.len(), 2);
        assert!(ready.iter().all(|t| t.language != "vi--c2"));
        assert_eq!(complete(app, separation).await.0, StatusCode::OK);
        ready.extend(claim(app, &["final_concat"], 4).await);
        ready
    };
    finals.sort_by_key(|t| t.language.clone());
    assert_eq!(finals.len(), 3);
    let mut paths = std::collections::HashSet::new();
    for (t, lane) in finals.iter().zip(["vi", "vi--c2", "vi--c3"]) {
        assert_eq!(t.language, lane);
        let owner = if historical { lane } else { "vi" };
        let overlay = overlays.iter().find(|v| v.language == owner).unwrap();
        let voice = voices
            .iter()
            .find(|v| v.language == if lane == "vi--c2" { lane } else { "vi" })
            .unwrap();
        assert_eq!(t.payload["overlay_lane"], owner);
        assert_eq!(t.payload["inputs"], json!([overlay.payload["output_path"]]));
        assert_eq!(
            t.payload["dubbed_audio"][0]["path"],
            voice.payload["output_path"]
        );
        assert_eq!(
            t.payload["render_config"]["final_speed"],
            if lane == "vi--c3" { 1.25 } else { 1.0 }
        );
        if lane == "vi--c2" {
            assert_eq!(
                t.payload["accompaniment_artifact_path"],
                stem.payload["output_path"]
            );
        } else {
            assert!(t.payload.get("accompaniment_artifact_path").is_none());
        }
        assert!(paths.insert(t.payload["output_path"].as_str().unwrap()));
        let deps:Vec<(i64,bool)>=sqlx::query_as("SELECT d.depends_on_task_id,d.satisfied FROM task_dependencies d JOIN stage_tasks t ON t.id=d.task_id WHERE t.id=$1 AND t.expected_dependency_count=1 AND d.barrier_generation=t.barrier_generation")
            .bind(t.task_id as i64).fetch_all(store.pool()).await.unwrap();
        assert_eq!(deps, vec![(overlay.task_id as i64, true)]);
    }
    let (s,v)=send(app,"POST","/agent/rollback",json!({"job_id":"pixels","stage":"overlay_chunk","language":"vi--c2","reason":"test","idempotency_key":"redo-pixels"})).await;
    assert_eq!(s, StatusCode::OK, "{v}");
    for t in &finals {
        let stale = !historical || t.language == "vi--c2";
        let cancelled:bool=sqlx::query_scalar("SELECT status='cancelled' AND NOT EXISTS(SELECT 1 FROM stage_leases WHERE task_id=$1) FROM stage_tasks WHERE id=$1").bind(t.task_id as i64).fetch_one(store.pool()).await.unwrap();
        assert_eq!(cancelled, stale);
        let (s, _) = complete(app, completion(t, "finalized")).await;
        if stale {
            assert!(s.is_client_error());
        } else {
            assert_eq!(s, StatusCode::OK);
        }
    }
    let stages = [
        "overlay_chunk",
        "final_concat",
        "stt",
        "translate",
        "tts",
        "separate_audio",
    ];
    let redo = claim(app, &stages, 8).await;
    assert_eq!(redo.len(), 1);
    let t = &redo[0];
    assert_eq!(t.stage, PipelineStage::OverlayChunk);
    assert_eq!(t.language, if historical { "vi--c2" } else { "vi" });
    if !audio_first {
        let (s,v)=send(app,"POST","/internal/workers/fail",json!({"task_id":t.task_id,"lease_id":t.lease_id,"fencing_token":t.fencing_token,"error_kind":"permanent"})).await;
        assert_eq!(s, StatusCode::OK, "{v}");
        assert!(claim(app, &stages, 8).await.is_empty());
    } else {
        assert_eq!(
            complete(app, completion(t, "rendered_chunk")).await.0,
            StatusCode::OK
        );
        let rebuilt = claim(app, &stages, 8).await;
        assert_eq!(rebuilt.len(), if historical { 1 } else { 3 });
        for f in rebuilt {
            assert_eq!(f.stage, PipelineStage::FinalConcat);
            assert_eq!(f.payload["inputs"], json!([t.payload["output_path"]]));
            let deps: Vec<i64> = sqlx::query_scalar(
                "SELECT depends_on_task_id FROM task_dependencies WHERE task_id=$1 AND satisfied",
            )
            .bind(f.task_id as i64)
            .fetch_all(store.pool())
            .await
            .unwrap();
            assert_eq!(deps, vec![t.task_id as i64]);
            assert_eq!(
                complete(app, completion(&f, "finalized")).await.0,
                StatusCode::OK
            );
        }
    }
}

#[tokio::test]
async fn pg_reuse_alias_verifies_ordered_owner_artifacts_across_rollback() {
    use sha2::{Digest, Sha256};
    let path = std::env::temp_dir().join(unique("alias-qa"));
    std::fs::create_dir(&path).unwrap();
    let root = Scratch(path);
    let store = test_store().await;
    let restart = || {
        let pg = PgStore::from_pool(store.pool().clone())
            .with_artifact_root(&root.0)
            .unwrap();
        build_router(AppState::new(Arc::new(pg)))
    };
    let app = restart();
    for (id, speed) in [("a", 1.0), ("b", 1.25)] {
        sqlx::query("INSERT INTO browser_profiles(profile_id,name,platform,profile_type,config) VALUES($1,$1,'youtube','upload',$2)")
            .bind(id).bind(json!({"language":"vi","inpaint_engine":"skip","final_speed":speed}))
            .execute(store.pool()).await.unwrap();
    }
    let (status, job) = send(&app,"POST","/api/v2/jobs",json!({"job_id":"ordered","source_url":"source.mp4","num_chunks":2,"target_channels":["b","a"],"workflow_mode":"subtitle_translated"})).await;
    assert_eq!(status, StatusCode::CREATED, "{job}");
    assert_eq!(job["data"]["outputs"][1]["overlay_lane"], "vi");
    let write = |task: &control_plane::ClaimedTask, bytes: &[u8]| {
        let file = root.0.join(task.payload["output_path"].as_str().unwrap());
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        std::fs::write(file, bytes).unwrap();
    };
    for (stage, kind, count) in [
        ("job_init", "source_probed", 1),
        ("audio_chunk", "audio_chunk", 2),
        ("stt", "no_speech", 2),
        ("translate", "no_speech", 2),
    ] {
        let tasks = claim(&app, &[stage], 4).await;
        assert_eq!(tasks.len(), count, "{stage}");
        for t in tasks {
            let mut body = completion(&t, "initialized");
            if kind == "no_speech" {
                body["artifacts"] = json!({"kind":kind});
            } else {
                write(&t, b"abc");
                body["artifacts"] = if stage == "job_init" {
                    local_graph::source_probe(&t, 2000)
                } else {
                    json!({"kind":kind,"path":t.payload["output_path"],"size_bytes":3})
                };
            }
            let (s, v) = complete(&app, body).await;
            assert_eq!(s, StatusCode::OK, "{stage} {v}");
        }
    }
    let mut old = Value::Null;
    let mut previous_revision = None;
    for round in 0..2 {
        let mut chunks = claim(&app, &["overlay_chunk"], 4).await;
        chunks.sort_by_key(|t| t.chunk_index);
        assert_eq!(chunks.len(), 2);
        let rev = chunks[0].task_revision;
        if let Some(prev) = previous_revision {
            assert!(rev > prev);
        }
        previous_revision = Some(rev);
        let mut refs = vec![Value::Null; 2];
        for (i, t) in chunks.iter().enumerate().rev() {
            assert_eq!(t.chunk_index, Some(i as i32));
            assert_eq!(t.language, "vi");
            assert_eq!(t.task_revision, rev);
            let bytes = format!("revision-{rev}-{}", "x".repeat(i + 1));
            write(t, bytes.as_bytes());
            refs[i] = json!({"path":t.payload["output_path"],"size_bytes":bytes.len(),"sha256":format!("{:x}", Sha256::digest(bytes.as_bytes()))});
            let (s, v) = complete(&app, completion(t, "rendered_chunk")).await;
            assert_eq!(s, StatusCode::OK, "{v}");
            if i == 1 {
                assert!(claim(&app, &["final_concat"], 4).await.is_empty());
            }
        }
        let paths = json!([refs[0]["path"], refs[1]["path"]]);
        assert_ne!(paths[0], paths[1]);
        if round == 0 {
            // Older non-aliased finals relied on their own language for lookup.
            let changed = sqlx::query("UPDATE stage_tasks SET payload=payload-'overlay_lane' WHERE job_id='ordered' AND stage='final_concat' AND language='vi'")
                .execute(store.pool()).await.unwrap();
            assert_eq!(changed.rows_affected(), 1);
        }
        if round == 1 {
            // Replace only the second reference with a real file from the obsolete owner revision.
            assert_ne!(old, paths[1]);
            assert!(root.0.join(old.as_str().unwrap()).is_file());
            let update = |path: Value| {
                sqlx::query("UPDATE stage_tasks SET payload=jsonb_set(payload,'{inputs,1}',$1) WHERE job_id='ordered' AND stage='final_concat' AND language='vi--c2' AND status <> 'cancelled'").bind(path).execute(store.pool())
            };
            assert_eq!(update(old.clone()).await.unwrap().rows_affected(), 1);
            let (s, v) = send(
                &restart(),
                "POST",
                "/internal/workers/claim",
                json!({"worker_id":"fake","stages":["final_concat"],"max_tasks":4}),
            )
            .await;
            assert_eq!(s, StatusCode::NOT_IMPLEMENTED, "{v}");
            assert!(
                v["error"]
                    .as_str()
                    .unwrap()
                    .contains("input artifact is not registered for this revision"),
                "{v}"
            );
            assert_eq!(update(paths[1].clone()).await.unwrap().rows_affected(), 1);
        }
        let mut finals = claim(&restart(), &["final_concat"], 4).await;
        finals.sort_by_key(|t| t.language.clone());
        assert_eq!(finals.len(), 2);
        for (t, lane) in finals.iter().zip(["vi", "vi--c2"]) {
            assert_eq!(t.language, lane);
            if round == 1 || lane != "vi" {
                assert_eq!(t.payload["overlay_lane"], "vi");
            }
            assert_eq!(t.payload["inputs"], paths);
            assert_eq!(t.payload["input_artifacts"], json!(refs));
            if round == 1 {
                write(t, b"final");
                let (s, v) = complete(&app, completion(t, "finalized")).await;
                assert_eq!(s, StatusCode::OK, "{v}");
            }
        }
        if round == 0 {
            old = paths[1].clone();
            let (s,v)=send(&app,"POST","/agent/rollback",json!({"job_id":"ordered","stage":"overlay_chunk","language":"vi--c2","reason":"test","idempotency_key":"redo-ordered"})).await;
            assert_eq!(s, StatusCode::OK, "{v}");
        }
    }
}
