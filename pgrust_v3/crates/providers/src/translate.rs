use std::collections::{BTreeMap, HashMap, HashSet};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use thiserror::Error;

use crate::router::{ProviderErrorClass, RoleTier, TierAttempt, TierConfig, TierRouter};

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TranslateSegmentInput {
    pub index: usize,
    pub start_ms: u64,
    pub end_ms: u64,
    pub text: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TranslatedSegmentOutput {
    pub index: usize,
    pub start_ms: u64,
    pub end_ms: u64,
    pub source_text: String,
    pub translated_text: String,
    pub tier_id: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TranslateBatchRequest {
    pub source_language: String,
    pub target_language: String,
    pub requested_tier: RoleTier,
    pub allow_failover: bool,
    pub tts_normalize: bool,
    pub check_negation: bool,
    pub context_title: Option<String>,
    pub glossary: BTreeMap<String, String>,
    #[serde(default)]
    pub context_before: Vec<String>,
    #[serde(default)]
    pub context_after: Vec<String>,
    pub segments: Vec<TranslateSegmentInput>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TranslateBatchResult {
    pub requested_tier: RoleTier,
    pub actual_tiers: Vec<String>,
    pub used_failover: bool,
    pub repair_rounds: usize,
    pub attempts: Vec<TierAttempt>,
    pub segments: Vec<TranslatedSegmentOutput>,
}

#[derive(Debug, Error)]
pub enum TranslationError {
    #[error("invalid batch input: {0}")]
    InvalidInput(String),
    #[error("all translation tiers failed ({remaining} segments missing)")]
    Exhausted {
        remaining: usize,
        attempts: Vec<TierAttempt>,
    },
}

impl TranslationError {
    /// A quota without a valid header still requires scheduler backoff.
    pub fn is_quota(&self) -> bool {
        matches!(self, Self::Exhausted { attempts, .. } if attempts.iter().any(|a| a.error_class == Some(ProviderErrorClass::Quota)))
    }

    pub fn retry_after_ms(&self) -> Option<u64> {
        let Self::Exhausted { attempts, .. } = self else {
            return None;
        };
        attempts
            .iter()
            .filter(|a| a.error_class == Some(ProviderErrorClass::Quota))
            .filter_map(|a| a.retry_after_ms)
            .max()
    }
}

fn contains_cjk(s: &str) -> bool {
    s.chars().any(|c| {
        ('\u{4E00}'..='\u{9FFF}').contains(&c)
            || ('\u{3400}'..='\u{4DBF}').contains(&c)
            || ('\u{F900}'..='\u{FAFF}').contains(&c)
    })
}

fn target_has_script(target_lang: &str, s: &str) -> bool {
    match target_lang {
        "vi" | "en" | "id" | "ms" => s
            .chars()
            .any(|c| c.is_ascii_alphabetic() || ('\u{00C0}'..='\u{1EF9}').contains(&c)),
        "th" => s.chars().any(|c| ('\u{0E00}'..='\u{0E7F}').contains(&c)),
        "lo" => s.chars().any(|c| ('\u{0E80}'..='\u{0EFF}').contains(&c)),
        "km" => s.chars().any(|c| ('\u{1780}'..='\u{17FF}').contains(&c)),
        "hi" => s.chars().any(|c| ('\u{0900}'..='\u{097F}').contains(&c)),
        "ja" => s
            .chars()
            .any(|c| ('\u{3040}'..='\u{30FF}').contains(&c) || contains_cjk(s)),
        "ko" => s.chars().any(|c| {
            ('\u{AC00}'..='\u{D7AF}').contains(&c) || ('\u{1100}'..='\u{11FF}').contains(&c)
        }),
        _ => s.chars().any(|c| c.is_alphanumeric()),
    }
}

fn clean_translated_text(raw: &str) -> String {
    let mut s = raw.trim().to_string();
    if s.starts_with("```") {
        if let Some(nl) = s.find('\n') {
            s = s[nl + 1..].trim().to_string();
        } else {
            s = s.trim_start_matches('`').trim().to_string();
        }
    }
    if s.ends_with("```") {
        s = s.trim_end_matches('`').trim().to_string();
    }
    loop {
        let low = s.to_ascii_lowercase();
        let prefixes = [
            "đây là bản dịch:",
            "đây là bản dịch",
            "bản dịch:",
            "kết quả dịch:",
            "dịch:",
            "translation:",
            "result:",
            "you said:",
            "current request:",
            "translated:",
        ];
        let mut stripped = false;
        for p in prefixes {
            if low.starts_with(p) {
                s = s[p.len()..].trim_start().to_string();
                stripped = true;
                break;
            }
        }
        if !stripped {
            break;
        }
    }
    s.trim().to_string()
}

fn contains_source_negation(s: &str) -> bool {
    let lower = s.to_lowercase();
    [
        "没有", "沒", "从未", "绝不", "不能", "不可以", "不要", "不用", "无法", "未能", "未曾",
        "禁止", "否认", "别再", "not ", "don't", "never",
    ]
    .iter()
    .any(|m| lower.contains(m))
}

fn contains_target_negation(s: &str, target_lang: &str) -> bool {
    let lower = s.to_lowercase();
    match target_lang {
        "vi" => [
            "không",
            "chưa",
            "đừng",
            "chớ",
            "chẳng",
            "không thể",
            "không được",
            "cấm",
            "ngừng",
        ]
        .iter()
        .any(|m| lower.contains(m)),
        "en" => ["not", "n't", "never", "no ", "cannot", "stop", "forbid"]
            .iter()
            .any(|m| lower.contains(m)),
        _ => true,
    }
}

/// Validates a single translated segment against timeline, passthrough, TTS normalization,
/// confirmed glossary terms, and negation preservation (`T06`).
pub fn validate_translated_segment(
    src: &TranslateSegmentInput,
    translated: &str,
    target_lang: &str,
    tts_normalize: bool,
    check_negation: bool,
    glossary: &BTreeMap<String, String>,
) -> Result<String, String> {
    let cleaned = clean_translated_text(translated);
    if cleaned.is_empty() {
        return Err("empty translation".into());
    }
    if cleaned.len() > 4096 {
        return Err("translation exceeds 4096 bytes".into());
    }
    if cleaned.contains("```") || cleaned.contains("{\"translations\"") {
        return Err("unparsed markdown/json wrapper".into());
    }
    if cleaned.eq_ignore_ascii_case(src.text.trim())
        && contains_cjk(&src.text)
        && target_lang != "zh"
    {
        return Err("passthrough source text rejected".into());
    }
    if !matches!(target_lang, "zh" | "ja") && contains_cjk(&cleaned) {
        return Err("leftover CJK characters in translation".into());
    }
    if src.text.chars().count() > 10
        && cleaned.chars().count() < 2
        && !matches!(target_lang, "zh" | "ja")
    {
        return Err("translation too short".into());
    }
    if !target_has_script(target_lang, &cleaned) {
        return Err("target script mismatch".into());
    }
    if tts_normalize
        && cleaned
            .chars()
            .any(|c| c.is_ascii_digit() || matches!(c, '%' | '$' | '#'))
    {
        return Err("unnormalized digits or TTS symbols".into());
    }
    if check_negation
        && contains_source_negation(&src.text)
        && !contains_target_negation(&cleaned, target_lang)
    {
        return Err("negation lost in translation".into());
    }
    for (src_term, dst_term) in glossary {
        if !src_term.is_empty()
            && !dst_term.is_empty()
            && src.text.contains(src_term)
            && !cleaned.to_lowercase().contains(&dst_term.to_lowercase())
        {
            return Err(format!("missing glossary term {dst_term}"));
        }
    }
    Ok(cleaned)
}

/// Extracts a translations JSON payload from provider content, tolerating code fences,
/// leading prose, `[...]` arrays, and truncated arrays with complete leading objects.
fn parse_translation_payload(content: &str) -> Option<Value> {
    let mut clean = content.trim();
    if let Some(fence_start) = clean.find("```") {
        let after = &clean[fence_start + 3..];
        let after = after
            .strip_prefix("json")
            .or_else(|| after.strip_prefix("JSON"))
            .unwrap_or(after)
            .trim_start();
        clean = after.split("```").next().unwrap_or(after).trim();
    }
    if let Ok(v) = serde_json::from_str::<Value>(clean) {
        return Some(v);
    }
    let brace = clean.find('{');
    let bracket = clean.find('[');
    let starts: Vec<usize> = match (brace, bracket) {
        (Some(b), Some(k)) if b < k => vec![b, k],
        (Some(b), Some(k)) => vec![k, b],
        (Some(b), None) => vec![b],
        (None, Some(k)) => vec![k],
        (None, None) => vec![],
    };
    if let Some(&start) = starts.first() {
        let slice = &clean[start..];
        if let Ok(v) = serde_json::from_str::<Value>(slice) {
            return Some(v);
        }
        if let Some(Ok(v)) = serde_json::Deserializer::from_str(slice)
            .into_iter::<Value>()
            .next()
        {
            if slice.trim_start().starts_with('{') {
                return Some(v);
            }
        }
    }
    // Salvage complete top-level objects from a truncated array: [{...},{...},{"ind...
    let mut objects = Vec::new();
    let bytes = clean.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i] != b'{' {
            i += 1;
            continue;
        }
        let start = i;
        let mut depth = 0i32;
        let mut in_str = false;
        let mut esc = false;
        while i < bytes.len() {
            let b = bytes[i];
            if in_str {
                if esc {
                    esc = false;
                } else if b == b'\\' {
                    esc = true;
                } else if b == b'"' {
                    in_str = false;
                }
            } else {
                match b {
                    b'"' => in_str = true,
                    b'{' => depth += 1,
                    b'}' => {
                        depth -= 1;
                        if depth == 0 {
                            i += 1;
                            if let Ok(v) = serde_json::from_str::<Value>(&clean[start..i]) {
                                objects.push(v);
                            }
                            break;
                        }
                    }
                    _ => {}
                }
            }
            i += 1;
        }
        if depth != 0 {
            break;
        }
    }
    if objects.is_empty() {
        None
    } else {
        Some(Value::Array(objects))
    }
}

pub struct OpenAiTranslateClient {
    http: reqwest::Client,
}

impl Default for OpenAiTranslateClient {
    fn default() -> Self {
        Self::new()
    }
}

impl OpenAiTranslateClient {
    pub fn new() -> Self {
        Self {
            http: reqwest::Client::new(),
        }
    }

    pub async fn call_tier(
        &self,
        tier: &TierConfig,
        segments: &[TranslateSegmentInput],
        req: &TranslateBatchRequest,
        repair_feedback: Option<&str>,
    ) -> Result<HashMap<usize, String>, (ProviderErrorClass, String)> {
        self.call_tier_typed(tier, segments, req, repair_feedback)
            .await
            .map_err(|e| (e.class, e.message))
    }

    async fn call_tier_typed(
        &self,
        tier: &TierConfig,
        segments: &[TranslateSegmentInput],
        req: &TranslateBatchRequest,
        repair_feedback: Option<&str>,
    ) -> Result<HashMap<usize, String>, crate::ProviderFailure> {
        let base = tier.base_url.trim_end_matches('/');
        let url = if base.ends_with("/chat/completions") {
            base.to_string()
        } else {
            format!("{base}/chat/completions")
        };

        let mut sys = format!(
            "You are a professional dubbing/localization screenwriter. Translate each supplied segment from {} to {} for natural voiceover, not word-for-word. Return ONLY a JSON object {{\"translations\":[{{\"index\":0,\"translated\":\"...\"}}]}} with exactly the requested segment indices.\n\
             Rules:\n\
             - Do not use chain-of-thought, internal reasoning, or explanations; output the final JSON immediately.\n\
             - Keep every segment self-contained: translate only its own text; never merge neighboring/context segments or invent missing clauses.\n\
             - Keep character names, places and confirmed glossary terms consistent; preserve negation exactly (không/chưa/đừng/chớ/not/never) and never flip its meaning.\n\
             - Use title and read-only context for continuity of speaker relationships, pronouns and names; context_before/context_after are NOT translation targets and must not appear in the output.\n\
             - Keep phrasing natural and concise to fit each segment's duration_ms (~500ms slack) without losing meaning; for very short segments (<1500ms), prioritize complete meaning over trimming words.\n\
             - If tts_normalize is enabled, spell out ALL numbers and symbols as spoken words; never leave Arabic digits, %, $, # or math symbols in the translation.\n",
            req.source_language, req.target_language
        );
        if req.target_language == "vi" {
            sys.push_str(
                "- Vietnamese dialogue style: choose natural kinship/address pairs that fit the relationship (anh-em, chị-em, tôi-cô, tôi-anh, con-mẹ, con-cha/bố, ta-ngươi, huynh-muội); never let both speakers call each other \"anh\" or both self-refer as \"em\". Convert Chinese idioms into natural Vietnamese equivalents and remove artifacts like ~ @ # $ % ^ & * _ + = / \\ | { } [ ] or emojis.\n",
            );
        }
        if req.tts_normalize {
            sys.push_str("Spell out all numbers and symbols as spoken words.\n");
        }
        if let Some(fb) = repair_feedback {
            sys.push_str(&format!(" REPAIR REQUIRED: {fb}"));
        }

        let items: Vec<serde_json::Value> = segments
            .iter()
            .map(|s| {
                serde_json::json!({
                    "index": s.index,
                    "text": s.text,
                    "duration_ms": s.end_ms.saturating_sub(s.start_ms),
                })
            })
            .collect();

        let mut user_payload = serde_json::json!({
            "title": req.context_title,
            "glossary": req.glossary,
            "segments": items,
        });
        if !req.context_before.is_empty() {
            user_payload["context_before"] = serde_json::json!(req.context_before);
        }
        if !req.context_after.is_empty() {
            user_payload["context_after"] = serde_json::json!(req.context_after);
        }
        let body = serde_json::json!({
            "model": tier.model_id,
            "temperature": 0.2,
            "stream": false,
            "response_format": { "type": "json_object" },
            "messages": [
                { "role": "system", "content": sys },
                { "role": "user", "content": user_payload.to_string() }
            ]
        });

        let mut builder = self
            .http
            .post(&url)
            .timeout(Duration::from_millis(tier.timeout_ms.max(500)))
            .json(&body);
        if let Some(secret) = tier.resolve_secret() {
            builder = builder.bearer_auth(secret);
        }

        let resp = builder
            .send()
            .await
            .map_err(|e| (ProviderErrorClass::Transient, e.to_string()))?;
        let status = resp.status().as_u16();
        if let Some(error) = crate::ProviderFailure::rate_limit(&resp, "") {
            return Err(error);
        }
        let text = resp
            .text()
            .await
            .map_err(|e| (ProviderErrorClass::Transient, e.to_string()))?;
        if status >= 400 {
            let class = match status {
                401 | 403 => ProviderErrorClass::Authentication,
                400 | 404 | 422 => ProviderErrorClass::Configuration,
                _ => ProviderErrorClass::Transient,
            };
            return Err((
                class,
                format!(
                    "HTTP {status}: {}",
                    text.chars().take(300).collect::<String>()
                ),
            )
                .into());
        }

        let root: serde_json::Value = serde_json::from_str(&text).map_err(|e| {
            (
                ProviderErrorClass::InvalidResponse,
                format!("invalid envelope JSON: {e}"),
            )
        })?;
        let content = root["choices"][0]["message"]["content"]
            .as_str()
            .ok_or_else(|| {
                (
                    ProviderErrorClass::InvalidResponse,
                    "missing choices[0].message.content".into(),
                )
            })?;
        let payload = parse_translation_payload(content).ok_or_else(|| {
            (
                ProviderErrorClass::InvalidResponse,
                format!(
                    "invalid translation JSON: {}",
                    content.chars().take(200).collect::<String>()
                ),
            )
        })?;
        let arr = payload
            .as_array()
            .or_else(|| payload.get("translations").and_then(Value::as_array))
            .or_else(|| payload.get("segments").and_then(Value::as_array))
            .or_else(|| payload.get("data").and_then(Value::as_array))
            .ok_or_else(|| {
                (
                    ProviderErrorClass::InvalidResponse,
                    "missing translations array".into(),
                )
            })?;

        let mut map = HashMap::new();
        let mut duplicates = HashSet::new();
        for item in arr {
            let Some(idx) = item["index"].as_u64().map(|v| v as usize) else {
                continue;
            };
            let Some(tr) = item["translated"].as_str() else {
                continue;
            };
            if let std::collections::hash_map::Entry::Vacant(e) = map.entry(idx) {
                e.insert(tr.to_string());
            } else {
                duplicates.insert(idx);
            }
        }
        for dup in duplicates {
            map.remove(&dup);
        }
        Ok(map)
    }
}

/// Translates a batch with isolated retry of ONLY missing/invalid segment IDs (`T06`),
/// recording requested vs actual tiers (no silent downgrade).
pub async fn translate_batch_with_repair(
    client: &OpenAiTranslateClient,
    router: &mut TierRouter,
    req: &TranslateBatchRequest,
    max_repair_rounds: usize,
) -> Result<TranslateBatchResult, TranslationError> {
    if req.segments.is_empty() {
        return Err(TranslationError::InvalidInput("empty segment batch".into()));
    }

    let mut resolved: HashMap<usize, TranslatedSegmentOutput> = HashMap::new();
    let mut attempts: Vec<TierAttempt> = Vec::new();
    let mut repair_rounds = 0usize;
    let mut repair_feedback: Option<String> = None;

    for round in 0..=max_repair_rounds {
        let pending: Vec<TranslateSegmentInput> = req
            .segments
            .iter()
            .filter(|s| !resolved.contains_key(&s.index))
            .cloned()
            .collect();
        if pending.is_empty() {
            break;
        }
        if round > 0 {
            repair_rounds += 1;
        }

        let candidates = router.candidates(req.requested_tier, req.allow_failover);
        if candidates.is_empty() {
            break;
        }
        for tier in candidates {
            let still_missing: Vec<TranslateSegmentInput> = pending
                .iter()
                .filter(|s| !resolved.contains_key(&s.index))
                .cloned()
                .collect();
            if still_missing.is_empty() {
                break;
            }
            match client
                .call_tier_typed(&tier, &still_missing, req, repair_feedback.as_deref())
                .await
            {
                Ok(map) => {
                    let mut rejections = Vec::new();
                    let mut accepted_any = false;
                    for seg in &still_missing {
                        let Some(raw) = map.get(&seg.index) else {
                            rejections.push(format!("missing index {}", seg.index));
                            continue;
                        };
                        match validate_translated_segment(
                            seg,
                            raw,
                            &req.target_language,
                            req.tts_normalize,
                            req.check_negation,
                            &req.glossary,
                        ) {
                            Ok(clean) => {
                                accepted_any = true;
                                resolved.insert(
                                    seg.index,
                                    TranslatedSegmentOutput {
                                        index: seg.index,
                                        start_ms: seg.start_ms,
                                        end_ms: seg.end_ms,
                                        source_text: seg.text.clone(),
                                        translated_text: clean,
                                        tier_id: tier.tier_id.clone(),
                                    },
                                );
                            }
                            Err(reason) => {
                                rejections.push(format!("index {}: {reason}", seg.index));
                            }
                        }
                    }
                    if !rejections.is_empty() {
                        repair_feedback = Some(rejections.join("; "));
                    }
                    attempts.push(TierAttempt {
                        tier_id: tier.tier_id.clone(),
                        role_tier: tier.role_tier,
                        model_id: tier.model_id.clone(),
                        succeeded: accepted_any && rejections.is_empty(),
                        error_class: if rejections.is_empty() {
                            None
                        } else {
                            Some(ProviderErrorClass::InvalidResponse)
                        },
                        retry_after_ms: None,
                        detail: if rejections.is_empty() {
                            None
                        } else {
                            Some(rejections.join("; "))
                        },
                    });
                }
                Err(crate::ProviderFailure {
                    class,
                    message: detail,
                    retry_after_ms,
                }) => {
                    router.mark_failure(&tier.tier_id, class, retry_after_ms);
                    attempts.push(TierAttempt {
                        tier_id: tier.tier_id.clone(),
                        role_tier: tier.role_tier,
                        model_id: tier.model_id.clone(),
                        succeeded: false,
                        error_class: Some(class),
                        retry_after_ms,
                        detail: Some(router.redact_error(&detail)),
                    });
                }
            }
        }
    }

    if resolved.len() != req.segments.len() {
        return Err(TranslationError::Exhausted {
            remaining: req.segments.len() - resolved.len(),
            attempts,
        });
    }

    let mut ordered = Vec::with_capacity(req.segments.len());
    let mut used_tiers = Vec::new();
    for seg in &req.segments {
        let item = resolved.remove(&seg.index).expect("checked complete");
        if !used_tiers.contains(&item.tier_id) {
            used_tiers.push(item.tier_id.clone());
        }
        ordered.push(item);
    }
    let used_failover = attempts
        .iter()
        .any(|a| a.succeeded && a.role_tier != req.requested_tier);

    Ok(TranslateBatchResult {
        requested_tier: req.requested_tier,
        actual_tiers: used_tiers,
        used_failover,
        repair_rounds,
        attempts,
        segments: ordered,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn quota_allows_failover_and_reports_longest_hint() {
        use axum::{http::StatusCode, routing::post, Json, Router};
        use serde_json::json;
        let app = Router::new()
            .route(
                "/slow/chat/completions",
                post(|| async { (StatusCode::TOO_MANY_REQUESTS, [("retry-after", "19")]) }),
            )
            .route(
                "/fast/chat/completions",
                post(|| async { (StatusCode::PAYMENT_REQUIRED, [("retry-after", "3.5")]) }),
            )
            .route(
                "/none/chat/completions",
                post(|| async { StatusCode::TOO_MANY_REQUESTS }),
            )
            .route(
                "/busy/chat/completions",
                post(|| async { (StatusCode::SERVICE_UNAVAILABLE, [("retry-after", "17")]) }),
            )
            .route(
                "/offline/chat/completions",
                post(|| async { StatusCode::SERVICE_UNAVAILABLE }),
            )
            .route(
                "/bad/chat/completions",
                post(|| async { StatusCode::BAD_GATEWAY }),
            )
            .route(
                "/ok/chat/completions",
                post(|| async {
                    let content = json!({"translations":[{"index":0,"translated":"Hello there"}]})
                        .to_string();
                    Json(json!({"choices":[{"message":{"content":content}}]}))
                }),
            );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let tier = |id: &str| TierConfig {
            tier_id: id.into(),
            role_tier: if id == "slow" {
                RoleTier::Balanced
            } else {
                RoleTier::Economical
            },
            base_url: format!("http://{addr}/{id}"),
            model_id: "mock".into(),
            secret_env: String::new(),
            inline_secret: None,
            timeout_ms: 3000,
            priority: 1,
            enabled: true,
            allow_loopback: true,
        };
        let client = OpenAiTranslateClient {
            http: reqwest::Client::builder().no_proxy().build().unwrap(),
        };
        let req = TranslateBatchRequest {
            source_language: "fr".into(),
            target_language: "en".into(),
            requested_tier: RoleTier::Balanced,
            allow_failover: true,
            tts_normalize: false,
            check_negation: false,
            context_title: None,
            glossary: BTreeMap::new(),
            context_before: vec![],
            context_after: vec![],
            segments: vec![TranslateSegmentInput {
                index: 0,
                start_ms: 0,
                end_ms: 1000,
                text: "Bonjour".into(),
            }],
        };
        let mut router = TierRouter::new(vec![tier("slow"), tier("ok")]).unwrap();
        let out = translate_batch_with_repair(&client, &mut router, &req, 0)
            .await
            .unwrap();
        assert_eq!(out.attempts[0].retry_after_ms, Some(19000));
        assert_eq!(out.segments[0].tier_id, "ok");
        for (ids, quota, wait) in [
            (vec!["slow", "fast", "none", "bad"], true, Some(19000)),
            (vec!["none"], true, None),
            (vec!["bad"], false, None),
            (vec!["busy"], true, Some(17000)),
            (vec!["offline"], false, None),
        ] {
            let mut router = TierRouter::new(ids.into_iter().map(tier).collect()).unwrap();
            let err = translate_batch_with_repair(&client, &mut router, &req, 2)
                .await
                .unwrap_err();
            if !quota {
                assert!(matches!(&err, TranslationError::Exhausted { attempts, .. }
                    if attempts[0].error_class == Some(ProviderErrorClass::Transient)));
            }
            assert_eq!(err.is_quota(), quota);
            assert_eq!(err.retry_after_ms(), wait);
        }
        server.abort();
    }

    #[test]
    fn parses_fenced_and_truncated_translation_payloads() {
        let fenced = "```json\n{\"translations\":[{\"index\":0,\"translated\":\"Xin chào\"}]}\n```";
        let v = parse_translation_payload(fenced).unwrap();
        assert_eq!(v["translations"][0]["translated"], "Xin chào");

        let truncated = "[{\"index\":0,\"translated\":\"Một\"},{\"index\":1,\"trunc";
        let v = parse_translation_payload(truncated).unwrap();
        let arr = v.as_array().unwrap();
        assert_eq!(arr.len(), 1);
        assert_eq!(arr[0]["translated"], "Một");
    }

    #[test]
    fn cleans_and_validates_translated_segments() {
        let src = TranslateSegmentInput {
            index: 0,
            start_ms: 0,
            end_ms: 2000,
            text: "你好世界".into(),
        };
        let empty = BTreeMap::new();
        assert_eq!(
            validate_translated_segment(
                &src,
                "Bản dịch: Xin chào thế giới",
                "vi",
                true,
                true,
                &empty
            )
            .unwrap(),
            "Xin chào thế giới"
        );
        assert!(validate_translated_segment(&src, "Xin chào 123", "vi", true, true, &empty).is_err());
        assert!(validate_translated_segment(&src, "Xin chào", "th", true, true, &empty).is_err());
        assert!(validate_translated_segment(&src, "你好", "vi", false, true, &empty).is_err());

        let neg = TranslateSegmentInput {
            index: 1,
            start_ms: 2000,
            end_ms: 4000,
            text: "你不能去".into(),
        };
        assert!(
            validate_translated_segment(&neg, "Bạn có thể đi", "vi", false, true, &empty).is_err()
        );
        assert_eq!(
            validate_translated_segment(&neg, "Bạn không thể đi", "vi", false, true, &empty)
                .unwrap(),
            "Bạn không thể đi"
        );

        let idiom = TranslateSegmentInput {
            index: 2,
            start_ms: 4000,
            end_ms: 6000,
            text: "你要不再看看呢？别人不如兄弟。".into(),
        };
        assert!(validate_translated_segment(
            &idiom,
            "Cậu xem lại thử xem? Người ngoài sao bằng anh em.",
            "vi",
            true,
            true,
            &empty
        )
        .is_ok());
    }
}
