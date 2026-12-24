use std::collections::{BTreeMap, HashMap};
use std::sync::{
    atomic::{AtomicUsize, Ordering},
    Arc,
};

use axum::{extract::State, http::StatusCode, routing::post, Json, Router};
use providers::{
    compute_tts_fit, normalize_tts_audio, normalize_tts_voice_id, synthesize_batch_cached,
    translate_batch_with_repair, OpenAiTranslateClient, RemoteTtsClient, RoleTier, TierConfig,
    TierRouter, TranslateBatchRequest, TranslateSegmentInput, TtsBatchItem, TtsFitPolicy,
};
use serde_json::{json, Value};

#[derive(Clone)]
struct MockLlmState {
    calls: Arc<AtomicUsize>,
}

async fn mock_chat(
    State(st): State<MockLlmState>,
    Json(body): Json<Value>,
) -> (StatusCode, Json<Value>) {
    let n = st.calls.fetch_add(1, Ordering::SeqCst);
    let user_raw = body["messages"][1]["content"].as_str().unwrap_or("{}");
    let user_json: Value = serde_json::from_str(user_raw).unwrap_or_default();
    let segs = user_json["segments"]
        .as_array()
        .cloned()
        .unwrap_or_default();

    // Call 0: simulate missing segment 1 + bad negation on segment 2 to exercise T06 repair!
    let mut translations = Vec::new();
    for s in segs {
        let idx = s["index"].as_u64().unwrap_or(0);
        if n == 0 && idx == 1 {
            continue; // drop segment 1
        }
        let translated = match idx {
            0 => "Xin chào bạn".to_string(),
            1 => "Hôm nay trời đẹp".to_string(),
            2 if n == 0 => "Bạn có thể đi".to_string(), // dropped negation!
            2 => "Bạn không thể đi".to_string(),        // repaired negation!
            _ => "OK".to_string(),
        };
        translations.push(json!({ "index": idx, "translated": translated }));
    }
    (
        StatusCode::OK,
        Json(json!({
            "choices": [{
                "message": {
                    "content": json!({ "translations": translations }).to_string()
                }
            }]
        })),
    )
}

fn make_test_wav(duration_ms: u32) -> Vec<u8> {
    let rate = 16000u32;
    let samples = (rate * duration_ms / 1000) as usize;
    let data_bytes = (samples * 2) as u32;
    let mut buf = Vec::with_capacity(44 + data_bytes as usize);
    buf.extend_from_slice(b"RIFF");
    buf.extend_from_slice(&(36 + data_bytes).to_le_bytes());
    buf.extend_from_slice(b"WAVE");
    buf.extend_from_slice(b"fmt ");
    buf.extend_from_slice(&16u32.to_le_bytes());
    buf.extend_from_slice(&1u16.to_le_bytes()); // PCM
    buf.extend_from_slice(&1u16.to_le_bytes()); // mono
    buf.extend_from_slice(&rate.to_le_bytes());
    buf.extend_from_slice(&(rate * 2).to_le_bytes());
    buf.extend_from_slice(&2u16.to_le_bytes());
    buf.extend_from_slice(&16u16.to_le_bytes());
    buf.extend_from_slice(b"data");
    buf.extend_from_slice(&data_bytes.to_le_bytes());
    for i in 0..samples {
        let sample: i16 = if i % 2 == 0 { 1200 } else { -1200 };
        buf.extend_from_slice(&sample.to_le_bytes());
    }
    buf
}

async fn mock_tts(State(calls): State<Arc<AtomicUsize>>) -> (StatusCode, Vec<u8>) {
    calls.fetch_add(1, Ordering::SeqCst);
    (StatusCode::OK, make_test_wav(400))
}

#[tokio::test]
async fn t06_t17_translation_isolated_missing_id_and_negation_repair_plus_secret_redaction() {
    let calls = Arc::new(AtomicUsize::new(0));
    let app = Router::new()
        .route("/v1/chat/completions", post(mock_chat))
        .with_state(MockLlmState {
            calls: calls.clone(),
        });
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });

    let secret = "sk-super-secret-lab-token-12345";
    let mut router = TierRouter::new(vec![
        TierConfig {
            tier_id: "balanced-main".into(),
            role_tier: RoleTier::Balanced,
            base_url: format!("http://{addr}/v1"),
            model_id: "gpt-5.6-lab".into(),
            secret_env: String::new(),
            inline_secret: Some(secret.into()),
            timeout_ms: 5000,
            priority: 10,
            enabled: true,
            allow_loopback: true,
        },
        TierConfig {
            tier_id: "economical-backup".into(),
            role_tier: RoleTier::Economical,
            base_url: format!("http://{addr}/v1"),
            model_id: "gpt-5.4-mini-lab".into(),
            secret_env: String::new(),
            inline_secret: None,
            timeout_ms: 5000,
            priority: 20,
            enabled: true,
            allow_loopback: true,
        },
    ])
    .unwrap();

    assert!(!router
        .redact_error(&format!("auth failed with {secret}"))
        .contains(secret));

    let client = OpenAiTranslateClient::new();
    let req = TranslateBatchRequest {
        source_language: "zh".into(),
        target_language: "vi".into(),
        requested_tier: RoleTier::Balanced,
        allow_failover: false,
        tts_normalize: true,
        check_negation: true,
        context_title: Some("Test Drama".into()),
        glossary: BTreeMap::new(),
        context_before: vec!["Câu trước đó".into()],
        context_after: vec!["Câu tiếp theo".into()],
        segments: vec![
            TranslateSegmentInput {
                index: 0,
                start_ms: 0,
                end_ms: 1000,
                text: "你好".into(),
            },
            TranslateSegmentInput {
                index: 1,
                start_ms: 1000,
                end_ms: 2000,
                text: "今天天气很好".into(),
            },
            TranslateSegmentInput {
                index: 2,
                start_ms: 2000,
                end_ms: 3000,
                text: "你不能去".into(),
            },
        ],
    };

    let res = translate_batch_with_repair(&client, &mut router, &req, 2)
        .await
        .unwrap();
    assert_eq!(res.segments.len(), 3);
    assert_eq!(res.repair_rounds, 1);
    assert!(!res.used_failover);
    assert_eq!(res.actual_tiers, vec!["balanced-main".to_string()]);
    assert_eq!(res.segments[2].translated_text, "Bạn không thể đi");
    assert_eq!(calls.load(Ordering::SeqCst), 2);
}

#[tokio::test]
async fn t07_tts_batch_cache_and_fit_policies() {
    let calls = Arc::new(AtomicUsize::new(0));
    let app = Router::new()
        .route("/v1/audio/speech", post(mock_tts))
        .with_state(calls.clone());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });

    let tier = TierConfig {
        tier_id: "tts-mock".into(),
        role_tier: RoleTier::Speech,
        base_url: format!("http://{addr}/v1"),
        model_id: "piper:ngochuyennew".into(),
        secret_env: String::new(),
        inline_secret: None,
        timeout_ms: 5000,
        priority: 1,
        enabled: true,
        allow_loopback: true,
    };
    let client = RemoteTtsClient::new();
    let mut cache = HashMap::new();
    let items = vec![
        TtsBatchItem {
            id: "s0".into(),
            voice_id: "piper:ngochuyennew".into(),
            language: "vi".into(),
            text: "Xin chào".into(),
        },
        TtsBatchItem {
            id: "s1".into(),
            voice_id: "piper:ngochuyennew".into(),
            language: "vi".into(),
            text: "Xin chào".into(), // exact repeat -> cache hit!
        },
    ];
    let res = synthesize_batch_cached(&client, &tier, &items, &mut cache)
        .await
        .unwrap();
    assert_eq!(res.len(), 2);
    assert!(!res[0].from_cache);
    assert!(res[1].from_cache);
    assert_eq!(res[0].duration_ms, 400);
    assert_eq!(calls.load(Ordering::SeqCst), 1);

    let strict = compute_tts_fit(1800, 1000, TtsFitPolicy::Strict);
    assert!(!strict.fits);
    let stretch = compute_tts_fit(1800, 1000, TtsFitPolicy::Stretch);
    assert!(stretch.fits);
    assert!(stretch.padded_window_ms > 1000);
}

#[tokio::test]
async fn tts_voice_normalization_and_wav_passthrough() {
    assert_eq!(
        normalize_tts_voice_id("remote:160119:ngochuyennew"),
        "ngochuyennew"
    );
    assert_eq!(
        normalize_tts_voice_id("remote:160119:BV074_streaming"),
        "BV074_streaming"
    );
    assert_eq!(normalize_tts_voice_id("BV074_streaming"), "BV074_streaming");
    assert_eq!(
        normalize_tts_voice_id("piper:ngochuyennew"),
        "piper:ngochuyennew"
    );
    let wav = make_test_wav(400);
    let (out, dur) = normalize_tts_audio(wav.clone(), "ffmpeg").await.unwrap();
    assert_eq!(dur, 400);
    assert_eq!(out, wav);
}

#[test]
fn tts_text_effect_detection_and_vietnamese_normalization() {
    assert!(providers::is_effect_text("滴滴，"));
    assert!(providers::is_effect_text("Tít tít!"));
    assert!(providers::is_effect_text("Hừ..."));
    assert!(providers::is_effect_text("..."));
    assert!(!providers::is_effect_text("Hừ, anh nghĩ mình là ai?"));
    assert!(!providers::is_effect_text("Xin chào"));

    assert_eq!(
        providers::normalize_tts_text("Giá 1.000$ giảm 25% #hot", "vi"),
        "Giá một nghìn đô la giảm hai mươi lăm phần trăm hot"
    );
    assert_eq!(
        providers::normalize_tts_text("Tỷ lệ 3,05%", "vi"),
        "Tỷ lệ ba phẩy không năm phần trăm"
    );
    assert_eq!(
        providers::normalize_tts_text("Hello [music] 100", "en"),
        "Hello music 100"
    );
}
