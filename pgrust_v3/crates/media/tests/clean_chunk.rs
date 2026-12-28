use media::{probe_media_sync, MediaWorkerConfig, MediaWorkerExecutor};
use serde_json::{json, Value};
use std::{fs, path::Path, process::Command};
use uuid::Uuid;
use worker_sdk::{ClaimedTask, ControlPlaneClient, TaskContext, WorkerConfig};

fn context(stage: &str, language: &str, payload: Value) -> TaskContext {
    TaskContext::new(
        ControlPlaneClient::new("http://127.0.0.1:1", None).unwrap(),
        ClaimedTask {
            task_id: 1,
            job_id: "clean-test".into(),
            stage: stage.into(),
            language: language.into(),
            chunk_index: (stage != "separate_audio").then_some(1),
            segment_index: None,
            item_key: "test".into(),
            task_revision: 1,
            lease_id: Uuid::new_v4(),
            fencing_token: 1,
            lease_ttl_secs: 240,
            lease_expires_at_ms: i64::MAX,
            priority_score: 1.0,
            payload,
        },
        &WorkerConfig::new("local", &[stage]),
    )
}
fn ffmpeg(root: &Path, args: &[&str]) -> Vec<u8> {
    let output = Command::new("ffmpeg")
        .current_dir(root)
        .args(["-v", "error", "-nostdin"])
        .args(args)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    output.stdout
}
#[tokio::test]
async fn clean_once_then_render_two_channels_with_absolute_cues() {
    if ["ffmpeg", "ffprobe"]
        .iter()
        .any(|bin| Command::new(bin).arg("-version").output().is_err())
    {
        return;
    }
    let root = std::env::temp_dir().join(Uuid::new_v4().to_string());
    let worker =
        MediaWorkerExecutor::new(MediaWorkerConfig::new(root.clone(), root.clone())).unwrap();
    ffmpeg(
        &root,
        &[
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:r=25:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=500:duration=2",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "source.mp4",
        ],
    );
    let mut payload = json!({"workflow_mode":"subtitle_only","source_artifact_path":"source.mp4","output_path":"clean.mp4","start_ms":1000,"end_ms":2000,"render_config":{"inpaint_engine":"skip","zoom":1.2,"flip":true},"transcript":{"segments":[{"start_ms":1100,"end_ms":1900,"text":"Subtitle"}]}});
    let clean = worker
        .execute(&context("clean_chunk", "", payload.clone()))
        .await
        .unwrap();
    assert_eq!(clean["kind"], "cleaned_chunk");
    let video_hash = |path: &str, start: &str| {
        ffmpeg(
            &root,
            &[
                "-ss", start, "-t", "1", "-i", path, "-map", "0:v:0", "-f", "hash", "-",
            ],
        )
    };
    assert_eq!(video_hash("source.mp4", "1"), video_hash("clean.mp4", "0"));
    let probe = probe_media_sync("ffprobe", &root.join("clean.mp4")).unwrap();
    assert_eq!(probe.audio.unwrap().codec_name, "alac");
    payload["clean_artifact_path"] = json!("clean.mp4");
    payload["render_config"] = json!({"inpaint_engine":"lama"}); // absent LaMa must never run again
    for id in ["vi--c1", "vi--c2"] {
        payload["output_path"] = json!(format!("{id}.mp4"));
        let result = worker
            .execute(&context("overlay_chunk", id, payload.clone()))
            .await
            .unwrap();
        assert_eq!(result["cleanup"]["engine"], "reused");
        let probe =
            probe_media_sync("ffprobe", &root.join(result["path"].as_str().unwrap())).unwrap();
        assert_eq!(probe.video.unwrap().nb_read_packets, Some(25));
        assert!(probe.audio.is_some());
        payload["transcript"] = json!({"kind":"no_speech"});
    }
    assert_ne!(video_hash("vi--c1.mp4", "0"), video_hash("vi--c2.mp4", "0"));
    let separate = json!({"source_artifact_path":"source.mp4","output_path":"separated.wav"});
    let error = worker
        .execute(&context("separate_audio", "", separate.clone()))
        .await
        .unwrap_err();
    assert_eq!(error.code_str(), "sep_unconfigured");
    assert!(!root.join("separated.wav").exists());
    let mut final_payload = json!({"workflow_mode":"subtitle_only","source_artifact_path":"source.mp4","output_path":"final.mp4","inputs":["vi--c1.mp4","vi--c2.mp4"],"separate_vocals":true});
    let error = worker
        .execute(&context("final_concat", "vi--c1", final_payload.clone()))
        .await
        .unwrap_err();
    assert_eq!(error.code_str(), "sep_unconfigured");
    let python = if cfg!(windows) { "python" } else { "python3" };
    if Command::new(python).arg("--version").output().is_ok() {
        // Exercise real extraction, CLI arguments, validation and immutable publication.
        let script = root.join("fake_separator.py");
        fs::write(
            &script,
            r#"import json, shutil, sys, pathlib
assert sys.argv[3] == '--tiger-onnx'
shutil.copyfile(sys.argv[1], pathlib.Path(sys.argv[2]) / 'no_vocals.wav')
print(json.dumps({'ok': True, 'engine': 'test'}))"#,
        )
        .unwrap();
        let mut cfg = MediaWorkerConfig::new(root.clone(), root.clone());
        cfg.sep_bin = Some(python.into());
        cfg.sep_model = Some(script.display().to_string());
        cfg.sep_preset = ai_engines::separation::SeparationPreset::TigerOnnx;
        let gpu_worker = MediaWorkerExecutor::new(cfg).unwrap();
        let published = gpu_worker
            .execute(&context("separate_audio", "", separate))
            .await
            .unwrap();
        assert_eq!(published["kind"], "separated_audio");
        assert_eq!(published["separation"]["engine"], "test");
        assert!(published["size_bytes"].as_u64().unwrap() > 0);
        final_payload["accompaniment_artifact_path"] = published["path"].clone();
    } else {
        ffmpeg(
            &root,
            &[
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=880:duration=2",
                "background.wav",
            ],
        );
        final_payload["accompaniment_artifact_path"] = json!("background.wav");
    }
    let result = worker
        .execute(&context("final_concat", "vi--c1", final_payload))
        .await
        .unwrap();
    assert_eq!(result["qa"]["status"], "ok");
    assert_eq!(clean["cleanup"]["qa"]["status"], "not_measured");
    let final_probe = probe_media_sync("ffprobe", &root.join("final.mp4")).unwrap();
    assert!(final_probe.audio.is_some() && final_probe.duration_ms.abs_diff(2000) < 100);
    fs::remove_dir_all(root).unwrap();
}
