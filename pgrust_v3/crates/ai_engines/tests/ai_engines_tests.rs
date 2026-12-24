use ai_engines::inpaint::{
    choose_inpaint_backend, composite_roi_back, crop_rgb_roi, mask_quality_metrics, plan_lama_roi,
    InpaintBackend,
};
use ai_engines::separation::{fold_and_verify_stems, SeparationPreset};
use ai_engines::stt::{
    align_paraformer_tokens, pad_vad_segments, split_long_spans_on_energy, split_oversized_segment,
    SentenceSplitConfig,
};
use ai_engines::vision::{
    build_bright_glyph_mask, detect_static_overlays, vote_persistent_bands,
    vote_persistent_regions, Bbox, OcrDetection,
};

#[test]
fn stt_vad_padding_and_paraformer_bpe_alignment() {
    // 300ms padding prevents cutting leading syllable observed on concat_vad seg 5.
    let padded = pad_vad_segments(
        &[(742, 5120), (5400, 7000), (36870, 44128)],
        45507,
        300,
        100,
    );
    assert_eq!(padded, vec![(442, 7300), (36570, 44428)]);

    // Exact pf_2_zh_en.wav tokens/timestamps from sherpa-onnx Paraformer-zh 2023-09-14 benchmark.
    let tokens: Vec<String> = [
        "ye@@", "ster@@", "day", "was", "星", "期", "一", "today", "is", "tu@@", "es@@", "day",
        "明", "天", "是", "星", "期", "三",
    ]
    .into_iter()
    .map(String::from)
    .collect();
    let ts: Vec<f32> = vec![
        0.38, 0.60, 0.90, 1.22, 2.26, 2.50, 2.74, 3.54, 4.06, 4.74, 5.06, 5.18, 5.76, 6.02, 6.24,
        6.86, 7.08, 7.26,
    ];
    let segs = align_paraformer_tokens(
        &tokens,
        &ts,
        22_000,
        30_100,
        Some("yesterday was星期一today is tuesday，明天是星期三。"),
        SentenceSplitConfig::default(),
    )
    .unwrap();
    assert!(!segs.is_empty());
    let joined: String = segs
        .iter()
        .map(|s| s.text.as_str())
        .collect::<Vec<_>>()
        .join(" ");
    assert!(joined.contains("yesterday"), "BPE merge failed: {joined}");
    assert!(joined.contains("tuesday"), "BPE merge failed: {joined}");
    assert!(joined.contains("明天是星期三。"), "punct missing: {joined}");
    // Monotonic non-overlapping timeline inside [22000..30100].
    let mut prev_end = 22_000;
    for s in &segs {
        assert!(s.start_ms >= prev_end && s.end_ms > s.start_ms && s.end_ms <= 30_100);
        prev_end = s.end_ms;
    }
}

#[test]
fn stt_split_oversized_punctuated_segment_is_monotonic() {
    let text = "我靠，这个男人太贵了啊，我要穿立马离开女主女反派多香啊。哇，什么时候在这儿，难道我穿越了？我不是说了，我只喜欢百万以上的珠宝吗？";
    let segs = split_oversized_segment(0, 18_000, text, SentenceSplitConfig::default());
    assert!(segs.len() >= 3, "expected split segments, got {segs:?}");
    let mut prev = 0;
    let mut rebuilt = String::new();
    for s in &segs {
        assert!(s.start_ms >= prev && s.end_ms > s.start_ms && s.end_ms <= 18_000);
        prev = s.end_ms;
        rebuilt.push_str(&s.text);
    }
    assert_eq!(prev, 18_000);
    assert_eq!(rebuilt, text);
    // Short segment stays untouched.
    let short = split_oversized_segment(100, 1500, "你好。", SentenceSplitConfig::default());
    assert_eq!(short.len(), 1);
    assert_eq!(short[0].start_ms, 100);
    assert_eq!(short[0].end_ms, 1500);
}

#[test]
fn stt_split_long_spans_picks_energy_valley() {
    let sr = 1000usize; // 1 sample/ms for clean test
    let mut samples = vec![0.5f32; 20_000];
    // Place a clear silence valley at [8000..8500ms].
    for s in &mut samples[8000..8500] {
        *s = 0.0;
    }
    let spans = split_long_spans_on_energy(&[(0, 20_000)], &samples, sr, 4_000, 12_000);
    assert_eq!(spans.len(), 2);
    assert!(
        (8000..=8500).contains(&spans[0].1),
        "expected cut inside valley [8000..8500], got {:?}",
        spans
    );
    assert_eq!(spans[0].1, spans[1].0);
    assert_eq!(spans[1].1, 20_000);
}

#[test]
fn vision_bright_glyph_mask_static_overlay_and_band_vote() {
    let (w, h) = (80usize, 80usize);
    let mut rgb = vec![100u8; w * h * 3];
    // Draw a bright white bar with dark stroke in the bottom area.
    for y in 60..66 {
        for x in 20..60 {
            let i = (y * w + x) * 3;
            rgb[i..i + 3].copy_from_slice(&[240, 240, 240]);
        }
    }
    for y in 58..68 {
        for x in 18..62 {
            if !(60..66).contains(&y) || !(20..60).contains(&x) {
                let i = (y * w + x) * 3;
                rgb[i..i + 3].copy_from_slice(&[10, 10, 10]);
            }
        }
    }
    let mask = build_bright_glyph_mask(&rgb, w, h).unwrap();
    assert_eq!(mask.len(), w * h);
    let active: usize = mask.iter().filter(|&&v| v == 255).count();
    assert!(
        active > 200 && active < 1500,
        "unexpected mask pixels: {active}"
    );
    assert_eq!(mask[63 * w + 40], 255);
    assert_eq!(mask[10 * w + 10], 0);

    // Temporal static overlay: identical bright box in top-left across 3 frames, noisy middle.
    let mut f0 = vec![40u8; w * h];
    let mut f1 = vec![180u8; w * h];
    let mut f2 = vec![90u8; w * h];
    for f in [&mut f0, &mut f1, &mut f2] {
        for y in 4..12 {
            for x in 4..24 {
                f[y * w + x] = 250;
            }
        }
    }
    let boxes = detect_static_overlays(&[&f0, &f1, &f2], w, h, 6.0, 40.0).unwrap();
    assert!(!boxes.is_empty(), "expected static corner logo bbox");
    assert!(boxes.iter().any(|b| b.x0 <= 6 && b.y0 <= 6 && b.x1 >= 22));

    // Temporal band voting keeps recurring subtitle band, drops one-off scene text.
    let dets = vec![
        OcrDetection {
            frame_idx: 0,
            bbox: Bbox {
                x0: 100,
                y0: 600,
                x1: 500,
                y1: 650,
            },
            score: 0.9,
        },
        OcrDetection {
            frame_idx: 1,
            bbox: Bbox {
                x0: 110,
                y0: 602,
                x1: 490,
                y1: 648,
            },
            score: 0.85,
        },
        OcrDetection {
            frame_idx: 2,
            bbox: Bbox {
                x0: 95,
                y0: 601,
                x1: 510,
                y1: 652,
            },
            score: 0.92,
        },
        OcrDetection {
            frame_idx: 1,
            bbox: Bbox {
                x0: 200,
                y0: 200,
                x1: 280,
                y1: 240,
            },
            score: 0.95,
        },
    ];
    let voted = vote_persistent_bands(&dets, 4, 1280, 0.5, 0.6, 6);
    assert_eq!(voted.len(), 1);
    assert!(voted[0].y0 >= 600 && voted[0].y1 <= 652);
}

#[test]
fn inpaint_lama_roi_roundtrip_and_quality_metrics() {
    assert_eq!(
        choose_inpaint_backend(500, 1000, true),
        InpaintBackend::TeleaRustCpu
    );
    assert_eq!(
        choose_inpaint_backend(3000, 2000, false),
        InpaintBackend::TeleaRustCpu
    );
    assert_eq!(
        choose_inpaint_backend(3000, 2000, true),
        InpaintBackend::LamaOnnxCuda
    );

    let (fw, fh) = (960usize, 540usize);
    let roi = plan_lama_roi(
        Bbox {
            x0: 300,
            y0: 440,
            x1: 660,
            y1: 500,
        },
        fw,
        fh,
        512,
    )
    .unwrap();
    assert_eq!((roi.width, roi.height), (512, 512));
    assert_eq!(roi.y0 + roi.height, fh);

    let gt = vec![120u8; fw * fh * 3];
    let mut frame = gt.clone();
    let mut crop = crop_rgb_roi(&frame, fw, fh, roi).unwrap();
    let mut mask = vec![0u8; 512 * 512];
    mask[100 * 512 + 100] = 255;
    crop[(100 * 512 + 100) * 3] = 130;
    composite_roi_back(&mut frame, fw, fh, roi, &crop, &mask).unwrap();
    assert_eq!(frame[((roi.y0 + 100) * fw + (roi.x0 + 100)) * 3], 130);
    assert_eq!(frame[0], 120);

    let full_mask = vec![255u8; 10];
    let pred = vec![120u8; 30];
    let mut target = vec![120u8; 30];
    target[0] = 130;
    let (psnr, mae) = mask_quality_metrics(&pred, &target, &full_mask).unwrap();
    assert!(psnr > 35.0 && mae > 0.0 && mae < 1.0);
}

#[test]
fn separation_fold_residual_nan_and_license_policy() {
    let mix = vec![0.5f32, -0.4, 0.2];
    let drums = vec![0.1f32, -0.1, 0.0];
    let bass = vec![0.1f32, -0.1, 0.05];
    let other = vec![0.05f32, 0.0, 0.05];
    let vocals = vec![0.25f32, -0.2, 0.1];
    let folded = fold_and_verify_stems(&mix, &drums, &bass, &other, &vocals, 0.01).unwrap();
    assert!(folded.residual_max < 1e-5);
    assert!((folded.no_vocals[0] - 0.25).abs() < 1e-5);

    let nan_voc = vec![f32::NAN, -0.2, 0.1];
    assert!(fold_and_verify_stems(&mix, &drums, &bass, &other, &nan_voc, 0.05).is_err());

    let bad_voc = vec![0.9f32, -0.2, 0.1];
    assert!(fold_and_verify_stems(&mix, &drums, &bass, &other, &bad_voc, 0.05).is_err());

    assert!(SeparationPreset::CharonHtDemucs
        .validate_commercial_policy(false)
        .is_err());
    assert!(SeparationPreset::CharonHtDemucs
        .validate_commercial_policy(true)
        .is_ok());
    assert!(SeparationPreset::MelBandRoFormerOnnx
        .validate_commercial_policy(false)
        .is_ok());
    assert!(SeparationPreset::ScNetOnnx
        .validate_commercial_policy(false)
        .is_ok());
    assert!(SeparationPreset::CharonTigerDnr
        .validate_commercial_policy(false)
        .is_ok());
}

#[test]
fn voted_regions_drop_middle_scene_text_and_classify_subtitle_vs_logo() {
    let frame_count = 8;
    let mut dets = Vec::new();
    for f in 0..frame_count {
        // Big middle title text that must not be blurred.
        dets.push(OcrDetection {
            frame_idx: f,
            bbox: Bbox { x0: 300, y0: 420, x1: 1500, y1: 500 },
            score: 0.95,
        });
        // Bottom wide subtitle band -> subtitle.
        dets.push(OcrDetection {
            frame_idx: f,
            bbox: Bbox { x0: 450, y0: 980, x1: 1450, y1: 1030 },
            score: 0.95,
        });
        // Small top-left channel logo -> logo.
        dets.push(OcrDetection {
            frame_idx: f,
            bbox: Bbox { x0: 40, y0: 30, x1: 240, y1: 90 },
            score: 0.95,
        });
        // One-off scene text -> dropped by vote.
        if f == 0 {
            dets.push(OcrDetection {
                frame_idx: f,
                bbox: Bbox { x0: 700, y0: 100, x1: 1200, y1: 160 },
                score: 0.95,
            });
        }
        // Different top scene titles on nearby centers must not chain into a
        // persistent logo cluster (they vary wildly in width).
        if f == 1 {
            dets.push(OcrDetection {
                frame_idx: f,
                bbox: Bbox { x0: 400, y0: 100, x1: 660, y1: 150 },
                score: 0.95,
            });
        }
        if f == 2 {
            dets.push(OcrDetection {
                frame_idx: f,
                bbox: Bbox { x0: 320, y0: 95, x1: 800, y1: 155 },
                score: 0.95,
            });
        }
        if f == 3 {
            dets.push(OcrDetection {
                frame_idx: f,
                bbox: Bbox { x0: 80, y0: 100, x1: 1240, y1: 150 },
                score: 0.95,
            });
        }
    }
    let regions = vote_persistent_regions(&dets, frame_count, 1920, 1080, 0.3, 0.6, 6);
    assert_eq!(regions.len(), 2, "{regions:?}");
    assert!(regions.iter().any(|r| r.label == "subtitle" && r.bbox.y0 >= 900));
    assert!(regions.iter().any(|r| r.label == "logo" && r.bbox.x0 <= 100 && r.bbox.y0 <= 100));
    assert!(!regions.iter().any(|r| r.bbox.y0 >= 380 && r.bbox.y1 <= 560));
}
