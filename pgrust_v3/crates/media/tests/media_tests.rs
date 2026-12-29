use std::path::PathBuf;
use std::process::Command;
use serde_json::json;

use domain::AudioMode;
use media::{
    build_ass_subtitles, build_audio_chunk_args, build_final_concat_args, build_overlay_chunk_args,
    split_subtitle_cues,
    build_thumbnail_frame_args, coalesce_blur_regions, concat_chunks_with_verified_fallback,
    merge_overlap_segments, probe_media_sync, render_chunk_with_nvenc_fallback,
    validate_full_decode_sync, verify_stream_copy_compatible, AssStyleConfig, AudioChunkPlan,
    OverlayChunkPlan, SttSegment, SubtitleCue, WatermarkEngine, WatermarkRegion,
};

#[test]
fn watermark_regions_accept_detector_field_names() {
    let region: WatermarkRegion = serde_json::from_value(json!({
        "x": 12,
        "y": 700,
        "w": 640,
        "h": 54,
        "label": "subtitle"
    }))
    .expect("detector region should deserialize");
    assert_eq!(region.width, 640);
    assert_eq!(region.height, 54);
    assert_eq!(region.kind, "subtitle");
}

#[test]
fn t05_audio_chunk_plan_and_stt_overlap_dedup() {
    let plan = AudioChunkPlan::build(10_000, 3, 400);
    assert_eq!(plan.chunks.len(), 3);
    assert_eq!(plan.chunks[0].nominal_start_ms, 0);
    assert_eq!(plan.chunks[0].extract_start_ms, 0);
    assert_eq!(
        plan.chunks[0].extract_end_ms,
        plan.chunks[0].nominal_end_ms + 400
    );
    assert_eq!(
        plan.chunks[1].extract_start_ms,
        plan.chunks[1].nominal_start_ms - 400
    );

    let windows: Vec<(u32, u64, u64)> = plan
        .chunks
        .iter()
        .map(|c| (c.chunk_index, c.nominal_start_ms, c.nominal_end_ms))
        .collect();
    let raw = vec![
        SttSegment {
            start_ms: 500,
            end_ms: 2100,
            text: "Hello world".into(),
            chunk_index: 0,
        },
        SttSegment {
            start_ms: 3150,
            end_ms: 3650,
            text: "Boundary phrase".into(),
            chunk_index: 0,
        },
        SttSegment {
            start_ms: 3150,
            end_ms: 3650,
            text: "Boundary phrase".into(),
            chunk_index: 1,
        },
        SttSegment {
            start_ms: 7000,
            end_ms: 9500,
            text: "Final line".into(),
            chunk_index: 2,
        },
    ];
    let merged = merge_overlap_segments(&windows, &raw);
    assert_eq!(merged.len(), 3);
    assert_eq!(merged[1].text, "Boundary phrase");
    assert_eq!(merged[1].chunk_index, 1);
}

#[test]
fn watermark_coalescing_prevents_filter_explosion() {
    let regions: Vec<WatermarkRegion> = (0..25)
        .map(|i| WatermarkRegion {
            x: 100 + i * 2,
            y: 600,
            width: 40,
            height: 30,
            start_ms: None,
            end_ms: None,
            kind: "subtitle".into(),
        })
        .collect();
    let coalesced = coalesce_blur_regions(&regions, 1280, 720, 16);
    assert_eq!(coalesced.len(), 1);
    assert!(coalesced[0].width >= 80);
}

#[test]
fn ass_and_ffmpeg_argv_preserve_native_geometry_and_unicode() {
    let cues = vec![SubtitleCue {
        start_ms: 1000,
        end_ms: 3500,
        text: "Xin chào Việt Nam".into(),
    }];
    let ass = build_ass_subtitles(&cues, 1080, 1920, &AssStyleConfig::default());
    assert!(ass.contains("PlayResX: 1080"));
    assert!(ass.contains("PlayResY: 1920"));
    assert!(ass.contains("Xin chào Việt Nam"));

    let args = build_overlay_chunk_args(&OverlayChunkPlan {
        source_video: "src.mp4".into(),
        output_path: "out.mp4".into(),
        start_ms: 0,
        duration_ms: 4000,
        video_width: 1080,
        video_height: 1920,
        audio_mode: AudioMode::TtsDubbed,
        dubbed_wav: Some("tts.wav".into()),
        vocals_wav: None,
        ass_path: Some("subs.ass".into()),
        blur_regions: vec![],
        watermark_engine: WatermarkEngine::Skip,
        video_encoder: "libx264".into(),
        threads: 2,
        duck_db: -20.0,
        speech_intervals_ms: vec![(1000, 3500)],
        zoom: 1.35,
        flip: true,
    });
    let fc = args
        .windows(2)
        .find(|w| w[0] == "-filter_complex")
        .map(|w| w[1].clone())
        .unwrap();
    assert!(fc.contains("hflip"));
    assert!(fc.contains("crop=800:1422"));
    assert!(fc.contains("scale=1080:1920:flags=lanczos,setsar=1"));
    assert!(fc.find("hflip").unwrap() < fc.find("subtitles=").unwrap());

    let ov = media::build_final_overlays_args(&media::FinalOverlayPlan {
        input_video: "in.mp4".into(),
        output_path: "out.mp4".into(),
        video_width: 1920,
        video_height: 1080,
        video_encoder: "h264_nvenc".into(),
        threads: 2,
        logo_path: Some("logo.png".into()),
        logo_size_px: 278,
        logo_opacity: 0.85,
        logo_margin_h: 22,
        logo_margin_v: 20,
        truck_sprite_path: Some("truck_sprite.png".into()),
        truck_count: 4,
        truck_spacing_secs: 4.0,
        truck_travel_secs: 6.0,
        truck_height_px: 60,
        truck_width_px: 106,
        ai_badge_enabled: true,
        ai_badge_text: "16+ | Nội dung được tạo bởi AI".into(),
        ai_badge_label: "AI".into(),
        ai_badge_color: "#0066FF".into(),
        ai_badge_bar_height: 34,
        ai_badge_margin_x: 18,
        ai_badge_margin_y: 18,
        font_file: None,
        final_speed: 1.0,
    });
    let ov_fc = ov
        .windows(2)
        .find(|w| w[0] == "-filter_complex")
        .map(|w| w[1].clone())
        .unwrap();
    assert!(ov_fc.contains("[logo]"));
    assert!(ov_fc.contains("split=4"));
    assert!(!ov_fc.contains("drawbox="));
    assert_eq!(ov_fc.matches("drawtext=").count(), 4);
    assert!(ov_fc.contains("16+ | Nội dung được tạo bởi AI"));
    assert!(ov_fc.contains("min(main_w,-106+"));
    assert!(ov_fc.contains("y='h-text_h-4'"));
    assert!(
        ov_fc
            .find("16+ | Nội dung được tạo bởi AI")
            .unwrap()
            < ov_fc.find("][tk0]overlay").unwrap(),
        "AI text must be drawn behind the truck overlay"
    );
    assert!(ov.windows(2).any(|w| w == ["-c:a", "copy"]));

    let concat_args = build_final_concat_args("concat.txt", "final.mp4", true, 2);
    assert!(concat_args.windows(2).any(|w| w == ["-c:v", "copy"]));
    let thumb_args = build_thumbnail_frame_args("final.mp4", "thumb.jpg", 1200, 2);
    assert!(thumb_args.contains(&"mjpeg".to_string()));
}

#[test]
fn real_ffmpeg_probe_audio_extract_and_decode_validation() {
    let Ok(out) = Command::new("ffmpeg").arg("-version").output() else {
        return;
    };
    if !out.status.success() {
        return;
    }
    let dir = std::env::temp_dir().join(format!("pgrust_media_test_{}", std::process::id()));
    let _ = std::fs::create_dir_all(&dir);
    let mp4: PathBuf = dir.join("sample.mp4");
    let wav: PathBuf = dir.join("chunk0.wav");

    let status = Command::new("ffmpeg")
        .args([
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:r=24:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=f=440:r=48000:d=2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-y",
        ])
        .arg(&mp4)
        .status()
        .unwrap();
    assert!(status.success());

    let probe = probe_media_sync("ffprobe", &mp4).unwrap();
    assert_eq!(probe.video.as_ref().unwrap().width, Some(320));
    assert_eq!(probe.video.as_ref().unwrap().height, Some(180));
    assert!(probe.duration_ms >= 1900);
    validate_full_decode_sync("ffmpeg", &mp4).unwrap();

    let plan = AudioChunkPlan::build(probe.duration_ms, 2, 200);
    let args = build_audio_chunk_args(
        mp4.to_str().unwrap(),
        wav.to_str().unwrap(),
        &plan.chunks[0],
        probe.audio.is_some(),
    );
    let st = Command::new("ffmpeg").args(&args).status().unwrap();
    assert!(st.success());
    assert!(std::fs::metadata(&wav).unwrap().len() > 1000);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn t08_t09_t10_t15_render_three_modes_stream_copy_fallback_and_thumbnail() {
    let Ok(out) = Command::new("ffmpeg").arg("-version").output() else {
        return;
    };
    if !out.status.success() {
        return;
    }
    let dir = std::env::temp_dir().join(format!("pgrust_phase5_test_{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();

    let src = dir.join("source_480x270.mp4");
    let diff_src = dir.join("source_320x180.mp4");
    let tts_wav = dir.join("tts.wav");
    let vocals_wav = dir.join("vocals.wav");

    for (path, size) in [(&src, "480x270"), (&diff_src, "320x180")] {
        let st = Command::new("ffmpeg")
            .args([
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                &format!("testsrc2=s={size}:r=24:d=2"),
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:r=48000:d=2",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-y",
            ])
            .arg(path)
            .status()
            .unwrap();
        assert!(st.success());
    }

    for (wav, freq) in [(&tts_wav, "660"), (&vocals_wav, "520")] {
        let st = Command::new("ffmpeg")
            .args([
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                &format!("sine=f={freq}:r=16000:d=1"),
                "-c:a",
                "pcm_s16le",
                "-y",
            ])
            .arg(wav)
            .status()
            .unwrap();
        assert!(st.success());
    }

    let ass_path = dir.join("subs.ass");
    let ass = build_ass_subtitles(
        &[SubtitleCue {
            start_ms: 100,
            end_ms: 900,
            text: "Xin chào Việt Nam".into(),
        }],
        480,
        270,
        &AssStyleConfig::default(),
    );
    std::fs::write(&ass_path, ass).unwrap();

    // Render 2 chunks across SubtitleOnly, TtsDubbed (with ducking + boxblur), and OriginalVocals.
    for (idx, mode) in [
        AudioMode::SubtitleOnly,
        AudioMode::TtsDubbed,
        AudioMode::OriginalVocals,
    ]
    .iter()
    .enumerate()
    {
        let c0 = dir.join(format!("m{idx}_c0.mp4"));
        let c1 = dir.join(format!("m{idx}_c1.mp4"));
        for (ci, out_chunk) in [(0u64, &c0), (1u64, &c1)] {
            let plan = OverlayChunkPlan {
                source_video: src.to_string_lossy().to_string(),
                output_path: out_chunk.to_string_lossy().to_string(),
                start_ms: ci * 1000,
                duration_ms: 1000,
                video_width: 480,
                video_height: 270,
                audio_mode: *mode,
                dubbed_wav: (*mode == AudioMode::TtsDubbed)
                    .then(|| tts_wav.to_string_lossy().to_string()),
                vocals_wav: (*mode == AudioMode::OriginalVocals)
                    .then(|| vocals_wav.to_string_lossy().to_string()),
                ass_path: Some(ass_path.to_string_lossy().to_string()),
                blur_regions: vec![WatermarkRegion {
                    x: 40,
                    y: 200,
                    width: 400,
                    height: 40,
                    start_ms: None,
                    end_ms: None,
                    kind: "subtitle".into(),
                }],
                watermark_engine: WatermarkEngine::Boxblur,
                video_encoder: "libx264".into(),
                threads: 2,
                duck_db: -20.0,
                speech_intervals_ms: vec![(100, 900)],
                zoom: 1.0,
                flip: false,
            };
            let res = render_chunk_with_nvenc_fallback("ffmpeg", &plan).unwrap();
            assert_eq!(res.used_encoder, "libx264");
        }

        let manifest = dir.join(format!("m{idx}_concat.txt"));
        let final_mp4 = dir.join(format!("m{idx}_final.mp4"));
        let concat_res = concat_chunks_with_verified_fallback(
            "ffmpeg",
            "ffprobe",
            &[c0.as_path(), c1.as_path()],
            &manifest,
            &final_mp4,
            2,
        )
        .unwrap();
        assert!(concat_res.used_stream_copy);
        let probe = probe_media_sync("ffprobe", &final_mp4).unwrap();
        assert_eq!(probe.video.as_ref().unwrap().width, Some(480));
        assert_eq!(probe.video.as_ref().unwrap().height, Some(270));
        assert!(probe.duration_ms >= 1800);
    }

    // Heterogeneous streams trigger verified fallback from stream-copy to re-encode (T09).
    let chunk_a = dir.join("m0_c0.mp4");
    assert!(
        !verify_stream_copy_compatible("ffprobe", &[chunk_a.as_path(), diff_src.as_path()])
            .unwrap()
    );
    let fallback_manifest = dir.join("fallback_concat.txt");
    let fallback_out = dir.join("fallback_final.mp4");
    let fb_res = concat_chunks_with_verified_fallback(
        "ffmpeg",
        "ffprobe",
        &[chunk_a.as_path(), diff_src.as_path()],
        &fallback_manifest,
        &fallback_out,
        2,
    )
    .unwrap();
    assert!(!fb_res.used_stream_copy);
    assert!(fb_res.fell_back_to_reencode);

    // Thumbnail generation (T08)
    let thumb_jpg = dir.join("thumb.jpg");
    let thumb_args =
        build_thumbnail_frame_args(&src.to_string_lossy(), &thumb_jpg.to_string_lossy(), 500, 2);
    let st = Command::new("ffmpeg").args(&thumb_args).status().unwrap();
    assert!(st.success());
    assert!(std::fs::metadata(&thumb_jpg).unwrap().len() > 500);

    // NVENC failure falls back cleanly to CPU libx264 (T10)
    let nv_out = dir.join("nvenc_or_cpu.mp4");
    let nv_res = render_chunk_with_nvenc_fallback(
        "ffmpeg",
        &OverlayChunkPlan {
            source_video: src.to_string_lossy().to_string(),
            output_path: nv_out.to_string_lossy().to_string(),
            start_ms: 0,
            duration_ms: 1000,
            video_width: 480,
            video_height: 270,
            audio_mode: AudioMode::SubtitleOnly,
            dubbed_wav: None,
            vocals_wav: None,
            ass_path: None,
            blur_regions: vec![],
            watermark_engine: WatermarkEngine::Skip,
            video_encoder: "h264_nvenc".into(),
            threads: 2,
            duck_db: -20.0,
            speech_intervals_ms: vec![],
            zoom: 1.0,
            flip: false,
        },
    )
    .unwrap();
    assert!(nv_res.used_encoder == "h264_nvenc" || nv_res.used_encoder == "libx264");
    validate_full_decode_sync("ffmpeg", &nv_out).unwrap();

    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn worker_error_kinds_and_ai_cli_defaults() {
    let rl = media::WorkerExecError::RateLimit {
        retry_after_ms: None,
        code: "stt_rate_limited",
        msg: "429".into(),
    };
    assert_eq!(rl.retry_after_ms(), None);
    assert_eq!(rl.kind_str(), "rate_limit");
    assert_eq!(rl.code_str(), "stt_rate_limited");
    let oom = media::WorkerExecError::GpuOom {
        code: "gpu_oom",
        msg: "oom".into(),
    };
    assert_eq!(oom.kind_str(), "gpu_oom");
    assert_eq!(oom.code_str(), "gpu_oom");

    let cfg = media::MediaWorkerConfig::new(PathBuf::from("/tmp/w"), PathBuf::from("/tmp/s"));
    assert_eq!(cfg.stt_provider, "cpu");
    assert_eq!(cfg.ocr_model_set, "ppocrv6-tiny");
    assert!(!cfg.allow_research_weights);
    assert!(!cfg.lama_gpu_enabled);
}

#[test]
fn split_subtitle_cues_breaks_long_text_at_punctuation_proportionally() {
    let cues = vec![SubtitleCue {
        start_ms: 1_000,
        end_ms: 5_000,
        text: "Đó là nguyên văn trong tuyên bố bằng văn bản của Jensen Huang gửi Hạ viện ngày mười tháng mười hai; theo tôi, đây không phải Nvidia chịu nhún."
            .into(),
    }];
    let split = split_subtitle_cues(&cues, 52);
    assert!(split.len() >= 2, "{split:?}");
    assert_eq!(split[0].start_ms, 1_000);
    assert_eq!(split.last().unwrap().end_ms, 5_000);
    for pair in split.windows(2) {
        assert_eq!(pair[0].end_ms, pair[1].start_ms);
    }
    assert!(split.iter().all(|c| c.end_ms > c.start_ms));
    assert!(split.iter().any(|c| c.text.contains("theo tôi")));
    // Decimal numbers should not be split incorrectly.
    let short = vec![SubtitleCue {
        start_ms: 0,
        end_ms: 2_000,
        text: "Nvidia 2.0 và 1,35 lần".into(),
    }];
    assert_eq!(split_subtitle_cues(&short, 52), short);
    // A short leading clause must not swallow the following clause past max_chars.
    let comma = vec![SubtitleCue {
        start_ms: 0,
        end_ms: 3_000,
        text: "Tuy nhiên, ông ấy đã đồng ý ngay lập tức rồi rời đi.".into(),
    }];
    let comma_split = split_subtitle_cues(&comma, 40);
    assert!(comma_split.len() >= 2, "{comma_split:?}");
    assert_eq!(comma_split[0].text, "Tuy nhiên,");
    assert!(comma_split.iter().all(|c| c.text.chars().count() <= 40));
    // A long clause without punctuation is wrapped into readable lines.
    let plain = vec![SubtitleCue {
        start_ms: 0,
        end_ms: 4_000,
        text: "Nvidia không còn chỉ là một công ty công nghệ Mỹ thành công mà còn là trụ cột an ninh quốc gia".into(),
    }];
    let plain_split = split_subtitle_cues(&plain, 40);
    assert!(plain_split.len() >= 2, "{plain_split:?}");
    assert!(plain_split.iter().all(|c| c.text.chars().count() <= 40));
}
