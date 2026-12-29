use axum::{
    extract::{Path, Query, State},
    http::{header, StatusCode},
    response::{IntoResponse, Response},
    Json,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashSet;

use super::{ApiError, AppState};
use crate::{
    models::{
        ActivateConfigRequest, CancelJobRequest, ConfigSnapshot, CreateJobRequest, DrainRequest,
        PipelineSettings, RollbackRequest,
    },
    settings,
    store::StoreError,
};
use domain::PipelineStage;

fn v2_ok(data: Value) -> Json<Value> {
    Json(json!({ "data": data, "meta": {}, "error": null }))
}

#[derive(Deserialize)]
pub(super) struct V2JobsQuery {
    status: Option<String>,
    offset: Option<usize>,
    limit: Option<usize>,
}

pub(super) async fn v2_list_jobs(
    State(state): State<AppState>,
    Query(q): Query<V2JobsQuery>,
) -> Result<impl IntoResponse, ApiError> {
    let all = state.store.list_jobs_progress().await?;
    let filtered: Vec<_> = all
        .into_iter()
        .filter(|j| {
            let Some(ref want) = q.status else {
                return true;
            };
            serde_json::to_value(j.status)
                .ok()
                .and_then(|v| v.as_str().map(|s| s == want))
                .unwrap_or(false)
        })
        .collect();
    let total = filtered.len();
    let offset = q.offset.unwrap_or(0);
    let limit = q.limit.unwrap_or(50).clamp(1, 200);
    let items: Vec<_> = filtered.into_iter().skip(offset).take(limit).collect();
    Ok((
        StatusCode::OK,
        v2_ok(json!({ "items": items, "total": total, "offset": offset, "limit": limit })),
    ))
}

#[derive(Deserialize)]
pub(super) struct V2CreateJobBody {
    #[serde(default)]
    job_id: Option<String>,
    source_url: String,
    #[serde(default)]
    title: String,
    #[serde(default, alias = "languages")]
    target_languages: Option<Vec<String>>,
    #[serde(default)]
    num_chunks: Option<u32>,
    #[serde(default)]
    priority_boost: i32,
    #[serde(default)]
    workflow_mode: Option<crate::models::WorkflowMode>,
    #[serde(default, alias = "video_type", alias = "content_type")]
    download_type: Option<String>,
    #[serde(default)]
    source_id: Option<String>,
    #[serde(default)]
    voice_id: Option<String>,
    #[serde(default)]
    target_channels: Option<Vec<String>>,
    #[serde(default)]
    series_key: Option<String>,
    #[serde(default)]
    episode_number: Option<i32>,
    #[serde(default)]
    subtitle_policy: Option<String>,
    #[serde(default)]
    render_profile_id: Option<String>,
    #[serde(default)]
    series_title_reuse: bool,
    #[serde(default)]
    intro_trim_seconds: Option<f64>,
}

fn validate_intro_trim(value: Option<f64>) -> Result<f64, StoreError> {
    let trim = value.unwrap_or(0.0);
    if !trim.is_finite() || !(0.0..=86_400.0).contains(&trim) {
        return Err(StoreError::InvalidInput(
            "invalid intro_trim_seconds (must be 0..=86400)".into(),
        ));
    }
    Ok(trim)
}

fn trim_opt(
    value: Option<String>,
    field: &str,
    max_len: usize,
) -> Result<Option<String>, StoreError> {
    let Some(raw) = value else {
        return Ok(None);
    };
    let value = raw.trim();
    if value.is_empty() {
        return Ok(None);
    }
    if value.len() > max_len || value.chars().any(char::is_control) {
        return Err(StoreError::InvalidInput(format!("invalid {field}")));
    }
    Ok(Some(value.to_string()))
}

fn validate_channels(values: Option<Vec<String>>) -> Result<Vec<String>, StoreError> {
    let channels: Vec<String> = values
        .unwrap_or_default()
        .into_iter()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
        .collect();
    if channels.len() > 32
        || channels.iter().any(|channel| {
            channel.len() > 128
                || channel
                    .bytes()
                    .any(|b| !(b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b':')))
        })
    {
        return Err(StoreError::InvalidInput("invalid target_channels".into()));
    }
    Ok(channels)
}

fn normalize_languages_opt(values: Option<Vec<String>>) -> Vec<String> {
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for raw in values.unwrap_or_default() {
        let lang = raw.trim().to_ascii_lowercase();
        if !lang.is_empty() && seen.insert(lang.clone()) {
            out.push(lang);
        }
    }
    out
}

async fn resolve_target_languages(
    state: &AppState,
    explicit: Option<Vec<String>>,
    target_channels: &[String],
) -> Result<Vec<String>, StoreError> {
    let normalized = normalize_languages_opt(explicit);
    if !normalized.is_empty() && target_channels.is_empty() {
        return Ok(normalized);
    }
    if !target_channels.is_empty() {
        let profiles = state.store.list_browser_profiles().await?;
        let mut wanted: HashSet<&str> = target_channels.iter().map(String::as_str).collect();
        let mut langs = std::collections::BTreeSet::new();
        for profile in profiles {
            let pid = profile_str(&profile, "profile_id")
                .or_else(|| profile_str(&profile, "id"))
                .unwrap_or("");
            if wanted.remove(pid) {
                if let Some(lang) = profile_str(&profile, "language") {
                    let lower = lang.to_ascii_lowercase();
                    if !lower.is_empty() {
                        langs.insert(lower);
                    }
                }
            }
        }
        if let Some(id) = wanted.into_iter().min() {
            return Err(StoreError::InvalidInput(format!("unknown channel: {id}")));
        }
        if !normalized.is_empty() {
            return Ok(normalized);
        }
        if !langs.is_empty() {
            return Ok(langs.into_iter().collect());
        }
    }
    Ok(vec!["vi".to_string()])
}

pub(super) async fn v2_create_job(
    State(state): State<AppState>,
    Json(body): Json<V2CreateJobBody>,
) -> Result<impl IntoResponse, ApiError> {
    let source_url = body.source_url.trim().to_string();
    let intro_trim_seconds = validate_intro_trim(body.intro_trim_seconds)?;
    let target_channels = validate_channels(body.target_channels)?;
    let target_languages =
        resolve_target_languages(&state, body.target_languages, &target_channels).await?;
    let voice_id = trim_opt(body.voice_id, "voice_id", 128)?;
    let render_profile_id = trim_opt(body.render_profile_id, "render_profile_id", 128)?;
    let kind = body
        .download_type
        .as_deref()
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "video".into());

    if kind == "short_film" || kind == "playlist" {
        let wf = body
            .workflow_mode
            .unwrap_or(crate::models::WorkflowMode::TtsDubbed);
        let source_req = json!({
            "url": source_url,
            "name": body.title.trim(),
            "target_channels": target_channels,
            "target_languages": target_languages,
            "voice_id": voice_id,
            "render_profile_id": render_profile_id,
            "intro_trim_seconds": intro_trim_seconds,
            "series_title_reuse": body.series_title_reuse,
            "workflow_mode": wf,
            "num_chunks": body.num_chunks.unwrap_or(0),
        });
        let created = state.store.compat_source_create(&kind, &source_req).await?;
        state.notify_work();
        let id = created["id"].as_str().unwrap_or("").to_string();
        let mut data = created;
        if let Some(obj) = data.as_object_mut() {
            obj.insert("job_id".into(), json!(id));
            obj.insert("source_id".into(), json!(id));
            obj.insert("download_type".into(), json!(kind));
        }
        return Ok((StatusCode::CREATED, v2_ok(data)));
    }
    if kind != "video" && kind != "single" {
        return Err(StoreError::InvalidInput(format!(
            "invalid download_type '{kind}' (expected video, playlist, or short_film)"
        ))
        .into());
    }

    let is_remote = source_url.starts_with("http://") || source_url.starts_with("https://");
    let workflow_mode = body
        .workflow_mode
        .or_else(|| is_remote.then_some(crate::models::WorkflowMode::TtsDubbed));
    let job_id = body
        .job_id
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| format!("ui_{}", &uuid::Uuid::new_v4().simple().to_string()[..12]));
    let req = CreateJobRequest {
        job_id,
        source_url,
        title: body.title,
        target_languages,
        // Zero means automatic only for the media graph. Legacy local jobs need a count.
        num_chunks: body
            .num_chunks
            .unwrap_or(0)
            .max(u32::from(workflow_mode.is_none())),
        priority_boost: body.priority_boost,
        workflow_mode,
        source_id: trim_opt(body.source_id, "source_id", 128)?,
        voice_id,
        target_channels,
        series_key: trim_opt(body.series_key, "series_key", 128)?,
        episode_number: body.episode_number,
        subtitle_policy: trim_opt(body.subtitle_policy, "subtitle_policy", 64)?,
        render_profile_id,
        series_title_reuse: body.series_title_reuse,
        intro_trim_seconds,
    };
    let view = state.store.intake_v2_job(req).await?;
    state.notify_work();
    Ok((StatusCode::CREATED, v2_ok(json!(view))))
}

pub(super) async fn v2_job_counts(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let jobs = state.store.list_jobs_progress().await?;
    let mut by_status = serde_json::Map::new();
    for job in &jobs {
        let status = serde_json::to_value(job.status)
            .ok()
            .and_then(|v| v.as_str().map(str::to_owned))
            .unwrap_or_else(|| "unknown".to_string());
        let count = by_status.entry(status).or_insert_with(|| json!(0));
        if let Some(n) = count.as_u64() {
            *count = json!(n + 1);
        }
    }
    Ok((
        StatusCode::OK,
        v2_ok(json!({ "total": jobs.len(), "by_status": by_status })),
    ))
}

pub(super) async fn v2_job_detail(
    State(state): State<AppState>,
    Path(job_id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    if job_id.is_empty() || job_id.len() > 100 || job_id.contains('\0') {
        return Err(StoreError::InvalidInput("invalid job id".into()).into());
    }
    let detail = state.store.job_detail(&job_id).await?;
    let mut stages = serde_json::Map::new();
    stages.insert("thumbnail".into(), json!(detail.job.thumbnail_state));
    if let Some(first_lane) = detail.lanes.first() {
        stages.insert("final_concat".into(), json!(first_lane.state));
    }
    Ok((
        StatusCode::OK,
        v2_ok(json!({
            "job_id": detail.job.job_id,
            "title": detail.job.title,
            "status": detail.job.status,
            "current_stage": detail.job.current_stage,
            "is_paused": detail.job.is_paused,
            "draining": detail.job.draining,
            "num_chunks": detail.job.num_chunks,
            "remaining_chunks": detail.job.remaining_chunks,
            "completion_pct": detail.job.completion_pct,
            "thumbnail_state": detail.job.thumbnail_state, "outputs":detail.job.outputs,"stage_progress":detail.stage_progress,"cleanup_reports":detail.cleanup_reports,
            "stage_attempts":detail.stage_attempts,"cost_estimate":detail.cost_estimate,
            "workflow_mode": detail.workflow_mode,
            "config_version_id": detail.config_version_id,
            "lanes": detail.lanes,
            "stages": stages,
            "job": detail.job,
        })),
    ))
}

pub(super) async fn v2_delete_job(
    State(state): State<AppState>,
    Path(job_id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    if job_id.is_empty() || job_id.len() > 100 || job_id.contains('\0') {
        return Err(StoreError::InvalidInput("invalid job id".into()).into());
    }
    let res = state
        .store
        .cancel_job(CancelJobRequest {
            idempotency_key: format!("v2-delete-{job_id}"),
            job_id,
            reason: "operator_deleted_via_ui".into(),
        })
        .await?;
    Ok((StatusCode::OK, v2_ok(json!(res))))
}

#[derive(Deserialize)]
pub(super) struct RetryBody {
    #[serde(default)]
    stage: Option<String>,
    #[serde(default)]
    language: Option<String>,
    #[serde(default)]
    chunk_index: Option<i32>,
    #[serde(default)]
    segment_index: Option<i32>,
    #[serde(default)]
    reason: Option<String>,
}

pub(super) async fn v2_retry_job(
    State(state): State<AppState>,
    Path(job_id): Path<String>,
    body: Option<Json<RetryBody>>,
) -> Result<impl IntoResponse, ApiError> {
    if job_id.is_empty() || job_id.len() > 100 || job_id.contains('\0') {
        return Err(StoreError::InvalidInput("invalid job id".into()).into());
    }
    let b = body.map(|Json(v)| v).unwrap_or(RetryBody {
        stage: None,
        language: None,
        chunk_index: None,
        segment_index: None,
        reason: None,
    });
    let stage = match b.stage.as_deref() {
        Some(raw) => {
            PipelineStage::parse(raw).map_err(|e| StoreError::InvalidInput(e.to_string()))?
        }
        None => PipelineStage::JobInit,
    };
    let res = state
        .store
        .rollback_job(RollbackRequest {
            idempotency_key: format!("v2-retry-{}-{}", job_id, uuid::Uuid::new_v4().simple()),
            job_id,
            stage,
            language: b.language.unwrap_or_default(),
            chunk_index: b.chunk_index,
            segment_index: b.segment_index,
            known_languages: vec![],
            reason: b.reason.unwrap_or_else(|| "ui_retry".into()),
        })
        .await?;
    state.notify_work();
    Ok((StatusCode::OK, v2_ok(json!(res))))
}

pub(super) async fn v2_job_audit(
    State(state): State<AppState>,
    Path(job_id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    if job_id.is_empty() || job_id.len() > 100 || job_id.contains('\0') {
        return Err(StoreError::InvalidInput("invalid job id".into()).into());
    }
    let events = state.store.list_job_events(&job_id, None, 100).await?;
    let records: Vec<Value> = events
        .into_iter()
        .map(|ev| {
            json!({
                "job_id": ev.job_id,
                "stage": ev.stage,
                "attempt": ev.fencing_token.unwrap_or(1),
                "decision": ev.to_state,
                "language": ev.language,
                "ts": ev.at_ms,
                "actor": "control_plane",
            })
        })
        .collect();
    Ok((StatusCode::OK, v2_ok(json!(records))))
}

#[derive(Deserialize)]
pub(super) struct CancelBody {
    #[serde(default)]
    idempotency_key: Option<String>,
    #[serde(default)]
    reason: Option<String>,
}

pub(super) async fn v2_cancel_job(
    State(state): State<AppState>,
    Path(job_id): Path<String>,
    body: Option<Json<CancelBody>>,
) -> Result<impl IntoResponse, ApiError> {
    if job_id.is_empty() || job_id.len() > 100 || job_id.contains('\0') {
        return Err(StoreError::InvalidInput("invalid job id".into()).into());
    }
    let (key, reason) = match body {
        Some(Json(b)) => (
            b.idempotency_key
                .unwrap_or_else(|| format!("v2-cancel-{job_id}")),
            b.reason.unwrap_or_else(|| "operator_cancelled".into()),
        ),
        None => (format!("v2-cancel-{job_id}"), "operator_cancelled".into()),
    };
    let res = state
        .store
        .cancel_job(CancelJobRequest {
            idempotency_key: key,
            job_id,
            reason,
        })
        .await?;
    Ok((StatusCode::OK, v2_ok(json!(res))))
}

#[derive(Deserialize)]
pub(super) struct EventStreamQuery {
    after_event_id: Option<i64>,
    limit: Option<u32>,
}

/// Cursor-resumable SSE snapshot feed (`after_event_id`) so UI/clients reconnect cleanly without F5 (`T14`).
pub(super) async fn v2_job_events_stream(
    State(state): State<AppState>,
    Path(job_id): Path<String>,
    Query(q): Query<EventStreamQuery>,
) -> Result<impl IntoResponse, ApiError> {
    if job_id.is_empty() || job_id.len() > 100 || job_id.contains('\0') {
        return Err(StoreError::InvalidInput("invalid job id".into()).into());
    }
    let limit = q.limit.unwrap_or(100).clamp(1, 200);
    let mut events = state.store.list_job_events(&job_id, None, limit).await?;
    events.sort_by_key(|e| e.event_id);
    if let Some(after) = q.after_event_id {
        events.retain(|e| e.event_id > after);
    }
    let mut sse = String::new();
    for ev in &events {
        sse.push_str(&format!(
            "id: {}\nevent: stage_event\ndata: {}\n\n",
            ev.event_id,
            serde_json::to_string(ev).unwrap_or_else(|_| "{}".into())
        ));
    }
    if events.is_empty() {
        sse.push_str(": keepalive\n\n");
    }
    Ok((
        [
            (header::CONTENT_TYPE, "text/event-stream; charset=utf-8"),
            (header::CACHE_CONTROL, "no-cache"),
        ],
        sse,
    ))
}

#[derive(Debug, Clone)]
struct LocalProcInfo {
    pid: u32,
    kind: String,
    worker_id: Option<String>,
    stages: Vec<String>,
    rss_mb: Option<f64>,
    uptime_sec: Option<u64>,
}

#[cfg_attr(not(any(target_os = "linux", test)), allow(dead_code))]
fn parse_vm_rss_mb(status_txt: &str) -> Option<f64> {
    let kb: u64 = status_txt
        .lines()
        .find_map(|l| l.strip_prefix("VmRSS:"))?
        .split_whitespace()
        .next()?
        .parse()
        .ok()?;
    Some((kb as f64 / 102.4).round() / 10.0)
}

#[cfg(target_os = "linux")]
fn proc_rss_and_uptime(pid: u32) -> (Option<f64>, Option<u64>) {
    let rss_mb = std::fs::read_to_string(format!("/proc/{pid}/status"))
        .ok()
        .and_then(|s| parse_vm_rss_mb(&s));
    let uptime_sec = std::fs::metadata(format!("/proc/{pid}"))
        .ok()
        .and_then(|m| m.modified().ok())
        .and_then(|t| t.elapsed().ok())
        .map(|d| d.as_secs());
    (rss_mb, uptime_sec)
}

#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
fn proc_flag(args: &[String], flag: &str) -> Option<String> {
    args.windows(2).find(|w| w[0] == flag).map(|w| w[1].clone())
}

fn scan_local_processes() -> Vec<LocalProcInfo> {
    #[cfg(not(target_os = "linux"))]
    {
        Vec::new()
    }
    #[cfg(target_os = "linux")]
    {
        let mut out = Vec::new();
        let Ok(entries) = std::fs::read_dir("/proc") else {
            return out;
        };
        for entry in entries.flatten() {
            let name = entry.file_name();
            let Some(name_s) = name.to_str() else {
                continue;
            };
            if !name_s.chars().all(|c| c.is_ascii_digit()) {
                continue;
            }
            let Ok(pid) = name_s.parse::<u32>() else {
                continue;
            };
            let Ok(raw) = std::fs::read(format!("/proc/{pid}/cmdline")) else {
                continue;
            };
            if raw.is_empty() {
                continue;
            }
            let args: Vec<String> = raw
                .split(|b| *b == 0)
                .filter(|s| !s.is_empty())
                .map(|s| String::from_utf8_lossy(s).into_owned())
                .collect();
            if args.is_empty() {
                continue;
            }
            let exe = args[0].rsplit('/').next().unwrap_or(&args[0]);
            let info = match exe {
                "pgrust_worker" => {
                    let stages: Vec<String> = proc_flag(&args, "--stages")
                        .map(|s| {
                            s.split(',')
                                .map(str::trim)
                                .filter(|v| !v.is_empty())
                                .map(str::to_string)
                                .collect()
                        })
                        .unwrap_or_default();
                    let kind = if stages.iter().any(|s| s == "overlay_chunk") {
                        "render"
                    } else if stages.iter().any(|s| s == "download") {
                        "download"
                    } else {
                        "worker"
                    };
                    Some((kind.to_string(), proc_flag(&args, "--worker-id"), stages))
                }
                "download_worker" => Some((
                    "download".into(),
                    proc_flag(&args, "--worker-id").or_else(|| Some("download_worker".into())),
                    vec!["download".into()],
                )),
                "upload_worker" => Some((
                    "upload".into(),
                    proc_flag(&args, "--worker-id")
                        .or_else(|| Some(format!("upload-worker-{pid}"))),
                    vec!["upload".into()],
                )),
                "discovery_worker" => Some((
                    "discovery".into(),
                    Some("discovery_worker".into()),
                    vec!["discovery".into()],
                )),
                "control_plane" => {
                    Some(("control_plane".into(), Some("control_plane".into()), vec![]))
                }
                _ => {
                    if args
                        .iter()
                        .any(|a| a == "browser_tool.py" || a.ends_with("/browser_tool.py"))
                    {
                        Some((
                            "browser".into(),
                            Some("browser_tool".into()),
                            vec!["browser".into()],
                        ))
                    } else if args.iter().any(|a| {
                        a == "vite"
                            || a.ends_with("/vite")
                            || a == "vite.js"
                            || a.ends_with("/vite.js")
                    }) && args.iter().any(|a| a == "preview")
                    {
                        Some(("ui".into(), Some("ui".into()), vec![]))
                    } else {
                        None
                    }
                }
            };
            if let Some((kind, worker_id, stages)) = info {
                let (rss_mb, uptime_sec) = proc_rss_and_uptime(pid);
                out.push(LocalProcInfo {
                    pid,
                    kind,
                    worker_id,
                    stages,
                    rss_mb,
                    uptime_sec,
                });
            }
        }
        out.sort_by_key(|p| p.pid);
        out
    }
}

fn expected_tool_count(name: &str, default: usize) -> usize {
    std::env::var(format!(
        "PGRUST_EXPECTED_{}_WORKERS",
        name.to_ascii_uppercase()
    ))
    .ok()
    .and_then(|v| v.trim().parse::<usize>().ok())
    .unwrap_or(default)
}

async fn probe_json(url: &str, timeout_ms: u64) -> Option<Value> {
    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_millis(timeout_ms))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .ok()?;
    let resp = client.get(url).send().await.ok()?;
    if !resp.status().is_success() {
        return None;
    }
    resp.json::<Value>().await.ok()
}

fn tool_status(instances: usize, expected: usize) -> &'static str {
    if instances == 0 {
        "down"
    } else if expected > 0 && instances < expected {
        "degraded"
    } else {
        "ok"
    }
}

fn build_tool_entry_from_procs(
    name: &str,
    kind: &str,
    expected: usize,
    procs: &[LocalProcInfo],
    detail: Value,
) -> Value {
    let matched: Vec<&LocalProcInfo> = procs.iter().filter(|p| p.kind == name).collect();
    let pids: Vec<u32> = matched.iter().map(|p| p.pid).collect();
    let workers: Vec<String> = matched
        .iter()
        .filter(|p| p.kind != "control_plane" && p.kind != "ui")
        .filter_map(|p| p.worker_id.clone())
        .collect();
    let rss_vals: Vec<f64> = matched.iter().filter_map(|p| p.rss_mb).collect();
    let total_rss_mb =
        (!rss_vals.is_empty()).then(|| (rss_vals.into_iter().sum::<f64>() * 10.0).round() / 10.0);
    build_tool_entry(
        name,
        kind,
        pids.len(),
        expected,
        workers,
        pids,
        total_rss_mb,
        detail,
    )
}

#[allow(clippy::too_many_arguments)]
fn build_tool_entry(
    name: &str,
    kind: &str,
    instances: usize,
    expected: usize,
    workers: Vec<String>,
    pids: Vec<u32>,
    total_rss_mb: Option<f64>,
    detail: Value,
) -> Value {
    json!({
        "name": name,
        "kind": kind,
        "status": tool_status(instances, expected),
        "instances": instances,
        "expected": expected,
        "scaleable": matches!(kind, "worker_pool" | "tool"),
        "scale_unit": "process",
        "workers": workers,
        "pids": pids,
        "total_rss_mb": total_rss_mb,
        "detail": detail,
    })
}

async fn build_worker_inventory(
    state: &AppState,
) -> Result<(Vec<Value>, Vec<Value>, Value), StoreError> {
    let procs = scan_local_processes();
    let db_workers = state.store.list_workers().await?;
    let health = state.store.health().await?;
    let summary = state.store.compat_tool_summary().await?;
    let now_ms = chrono_fallback_iso() as i64;

    let expected_render = expected_tool_count("render", 2);
    let expected_download = expected_tool_count("download", 1);
    let expected_discovery = expected_tool_count("discovery", 1);
    let expected_browser = expected_tool_count("browser", 1);
    let expected_control = expected_tool_count("control_plane", 1);
    let expected_ui = expected_tool_count("ui", 1);

    let count_kind = |kind: &str| procs.iter().filter(|p| p.kind == kind).count();
    let render_count = count_kind("render");
    let download_count = count_kind("download");

    let mut workers: Vec<Value> = Vec::new();
    let mut seen_ids: HashSet<String> = HashSet::new();
    for w in db_workers {
        let proc = procs
            .iter()
            .find(|p| p.worker_id.as_deref() == Some(w.worker_id.as_str()));
        let kind = if w.stages.iter().any(|s| s == "overlay_chunk") {
            "render"
        } else if w.stages.iter().any(|s| s == "download") {
            "download"
        } else {
            "worker"
        };
        let age_sec = ((now_ms - w.last_seen_ms).max(0) / 1000) as u64;
        let alive = proc.is_some();
        let status = if alive && age_sec <= 90 {
            "running"
        } else if alive {
            "stale"
        } else if age_sec <= 60 {
            "running"
        } else {
            "stopped"
        };
        let (pool_running, pool_expected) = match kind {
            "render" => (render_count, expected_render),
            "download" => (download_count, expected_download),
            _ => (usize::from(alive), 1),
        };
        seen_ids.insert(w.worker_id.clone());
        workers.push(json!({
            "worker_id": w.worker_id,
            "name": w.worker_id,
            "admission": w.admission,
            "node_id": w.node_id,
            "kind": kind,
            "tool": kind,
            "stages": w.stages,
            "last_seen_ms": w.last_seen_ms,
            "heartbeat_age_sec": age_sec,
            "active_leases": w.active_leases,
            "assignments": w.assignments,
            "current_job_id": w.current_job_id.filter(|_| status == "running"),
            "stage": w.stage.filter(|_| status == "running"),
            "status": status,
            "running": usize::from(status == "running"),
            "expected": 1,
            "pool_running": pool_running,
            "pool_expected": pool_expected,
            "stale_instances": usize::from(status == "stale"),
            "queue_size": w.stages.iter().collect::<HashSet<_>>().into_iter().filter_map(|stage| health.stage_queues.get(stage)).map(|q| q.pending).sum::<usize>(),
            "pid": proc.map(|p| p.pid),
            "rss_mb": proc.and_then(|p| p.rss_mb),
            "uptime_sec": proc.and_then(|p| p.uptime_sec),
            "alive": alive,
            "activity_status": if w.active_leases > 0 { "active" } else { "idle" },
        }));
    }

    for p in &procs {
        if matches!(p.kind.as_str(), "discovery" | "browser" | "ui" | "upload") {
            let wid = p.worker_id.clone().unwrap_or_else(|| p.kind.clone());
            if seen_ids.insert(wid.clone()) {
                workers.push(json!({
                    "worker_id": wid,
                    "name": wid,
                    "node_id": "local",
                    "kind": p.kind,
                    "tool": p.kind,
                    "stages": p.stages,
                    "admission": {"state":"unknown"},
                    "last_seen_ms": null,
                    "heartbeat_age_sec": null,
                    "active_leases": 0,
                    "assignments": [],
                    "current_job_id": null,
                    "stage": null,
                    "status": "running",
                    "running": 1,
                    "expected": 1,
                    "pool_running": 1,
                    "pool_expected": 1,
                    "stale_instances": 0,
                    "queue_size": null,
                    "pid": p.pid,
                    "rss_mb": p.rss_mb,
                    "uptime_sec": p.uptime_sec,
                    "alive": true,
                    "activity_status": "idle",
                }));
            }
        }
    }

    let browser_probe = probe_json(&format!("{}/health", browser_tool_base_url()), 600).await;
    let provider_probe = probe_json("http://127.0.0.1:18080/health", 600).await;

    let discovery_detail = json!({
        "health": discovery::health::status(),
        "summary": summary.get("discovery").cloned().unwrap_or_else(|| json!({})),
        "items": summary.get("discovery_items").cloned().unwrap_or_else(|| json!({})),
    });
    let browser_detail = json!({
        "endpoint": browser_tool_base_url(),
        "health": browser_probe,
        "profiles": summary.get("browser_profiles").cloned().unwrap_or_else(|| json!({})),
    });

    let tools = vec![
        build_tool_entry_from_procs(
            "control_plane",
            "service",
            expected_control,
            &procs,
            json!({"bind": "127.0.0.1:18001"}),
        ),
        build_tool_entry_from_procs(
            "render",
            "worker_pool",
            expected_render,
            &procs,
            json!({
                "stages": ["job_init","metadata","watermark","separate_audio","audio_chunk","stt","clean_chunk","translate","tts","overlay_chunk","final_concat","thumbnail"],
                "video_encoder": "h264_nvenc",
                "fallback_encoder": "libx264",
                "gpu_slots_busy": health.gpu_slots_busy,
                "gpu_slots_total": health.gpu_slots_total,
            }),
        ),
        build_tool_entry_from_procs(
            "download",
            "worker_pool",
            expected_download,
            &procs,
            json!({"stages": ["download"], "download_engine": "auto"}),
        ),
        build_tool_entry_from_procs(
            "discovery",
            "tool",
            expected_discovery,
            &procs,
            discovery_detail,
        ),
        build_tool_entry_from_procs("browser", "tool", expected_browser, &procs, browser_detail),
        build_tool_entry(
            "provider_18080",
            "external",
            usize::from(provider_probe.is_some()),
            1,
            vec![],
            vec![],
            None,
            json!({"endpoint": "127.0.0.1:18080", "health": provider_probe}),
        ),
        build_tool_entry(
            "postgres",
            "datastore",
            1,
            1,
            vec![],
            vec![],
            None,
            json!({"database": "pgrust_prod", "status": health.status}),
        ),
        build_tool_entry_from_procs("ui", "service", expected_ui, &procs, json!({"port": 15173})),
    ];

    Ok((
        workers,
        tools,
        json!({
            "generated_at": now_ms,
            "health": health,
            "summary": summary,
        }),
    ))
}

pub(super) async fn v2_workers(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let (workers, _, meta) = build_worker_inventory(&state).await?;
    Ok((
        StatusCode::OK,
        v2_ok(json!({ "workers": workers, "health": meta["health"], "control_mode": "drain" })),
    ))
}

pub(super) async fn v2_tools(State(state): State<AppState>) -> Result<impl IntoResponse, ApiError> {
    let (_, tools, meta) = build_worker_inventory(&state).await?;
    Ok((
        StatusCode::OK,
        v2_ok(json!({ "tools": tools, "meta": meta })),
    ))
}

pub(super) async fn v2_worker_detail(
    State(state): State<AppState>,
    Path(worker_id): Path<String>,
) -> Result<Response, ApiError> {
    let (workers, tools, _) = build_worker_inventory(&state).await?;
    if let Some(worker) = workers
        .iter()
        .find(|w| {
            w["worker_id"].as_str() == Some(worker_id.as_str())
                || w["name"].as_str() == Some(worker_id.as_str())
        })
        .cloned()
    {
        let kind = worker["kind"].as_str().unwrap_or("");
        let tool_name = match kind {
            "render" => Some("render"),
            "download" => Some("download"),
            "discovery" => Some("discovery"),
            "browser" => Some("browser"),
            _ => None,
        };
        if let Some(tn) = tool_name {
            if let Some(tool) = tools.iter().find(|t| t["name"].as_str() == Some(tn)) {
                let mut detailed = worker;
                detailed["tool"] = tool.clone();
                return Ok((StatusCode::OK, v2_ok(detailed)).into_response());
            }
        }
        return Ok((StatusCode::OK, v2_ok(worker)).into_response());
    }
    if let Some(tool) = tools
        .iter()
        .find(|t| t["name"].as_str() == Some(worker_id.as_str()))
        .cloned()
    {
        let detail = json!({
            "worker_id": tool["name"],
            "name": tool["name"],
            "kind": tool["kind"],
            "status": tool["status"],
            "running": tool["instances"],
            "expected": tool["expected"],
            "instances": tool["instances"],
            "pids": tool["pids"],
            "total_rss_mb": tool["total_rss_mb"],
            "workers": tool["workers"],
            "detail": tool["detail"],
            "tool": tool,
        });
        return Ok((StatusCode::OK, v2_ok(detail)).into_response());
    }
    Err(StoreError::NotFound(format!("worker/tool {worker_id}")).into())
}

fn control_not_implemented(worker_id: &str, action: &str, body: Option<&Value>) -> Response {
    let msg = format!(
        "Worker/tool '{worker_id}' action '{action}' is managed by systemd unit autoreup-v2-stack.service; \
         use `systemctl --user restart autoreup-v2-stack.service` or edit scripts/start_stack.sh to change tool scale."
    );
    (
        StatusCode::NOT_IMPLEMENTED,
        Json(json!({
            "success": false,
            "detail": msg,
            "message": msg,
            "worker_id": worker_id,
            "action": action,
            "requested": body.cloned().unwrap_or(Value::Null),
        })),
    )
        .into_response()
}

pub(super) async fn v2_worker_control(
    State(state): State<AppState>,
    Path((worker_id, action)): Path<(String, String)>,
    body: Option<Json<Value>>,
) -> Result<Response, ApiError> {
    if action == "scale" {
        let mut value = body
            .map(|Json(v)| v)
            .filter(Value::is_object)
            .ok_or_else(|| crate::StoreError::InvalidInput("scale request required".into()))?;
        value["stage"] = json!(worker_id);
        let request = serde_json::from_value(value)
            .map_err(|e| crate::StoreError::InvalidInput(e.to_string()))?;
        let Json(result) = super::scheduler::set_scale(State(state), Json(request)).await?;
        return Ok(v2_ok(result).into_response());
    }
    Ok(control_not_implemented(
        &worker_id,
        &action,
        body.as_ref().map(|Json(v)| v),
    ))
}

pub(super) async fn v2_system_control(
    State(state): State<AppState>,
    Path(action): Path<String>,
) -> Result<Response, ApiError> {
    let key = format!("ui-control-{}-{}", action, chrono_fallback_iso());
    match action.to_ascii_lowercase().as_str() {
        "pause" | "drain" => {
            let res = state
                .store
                .set_drain(DrainRequest {
                    idempotency_key: key,
                    job_id: None,
                    drain: true,
                    reason: "ui_system_control".into(),
                })
                .await?;
            Ok((
                StatusCode::OK,
                v2_ok(json!({ "action": "drain", "draining": true, "result": res })),
            )
                .into_response())
        }
        "resume" | "unpause" | "start" => {
            let res = state
                .store
                .set_drain(DrainRequest {
                    idempotency_key: key,
                    job_id: None,
                    drain: false,
                    reason: "ui_system_control".into(),
                })
                .await?;
            state.notify_work();
            Ok((
                StatusCode::OK,
                v2_ok(json!({ "action": "resume", "draining": false, "result": res })),
            )
                .into_response())
        }
        "heal" | "reap" => {
            let summary = state.store.doctor_heal(false, 3600, false).await?;
            if summary["reaped_leases"].as_u64().unwrap_or(0) > 0
                || !summary["rescued_jobs"].as_array().is_none_or(Vec::is_empty)
            {
                state.notify_work();
            }
            Ok((
                StatusCode::OK,
                v2_ok(json!({ "action": "heal", "doctor": summary })),
            )
                .into_response())
        }
        _ => Ok(control_not_implemented("all", &action, None)),
    }
}

#[derive(Deserialize)]
pub(super) struct LogsQuery {
    limit: Option<usize>,
    source: Option<String>,
}

fn log_source_file(source: &str) -> Option<&'static str> {
    match source {
        "control_plane" => Some("control_plane.log"),
        "render-1" | "worker-1" => Some("worker-1.log"),
        "render-2" | "worker-2" => Some("worker-2.log"),
        "download" | "download-worker" => Some("download-worker.log"),
        "discovery" => Some("discovery.log"),
        "browser" | "browser-tool" => Some("browser-tool.log"),
        "ui" => Some("ui.log"),
        "doctor_heal" => Some("doctor_heal.log"),
        "backup" => Some("backup.log"),
        _ => None,
    }
}

fn redact_log_line(line: &str) -> String {
    let mut out = line.to_string();
    for marker in [
        "Bearer ",
        "api_key=",
        "token=",
        "SESSDATA=",
        "bili_jct=",
        "password=",
        "secret=",
    ] {
        if let Some(pos) = out.find(marker) {
            let start = pos + marker.len();
            let end = out[start..]
                .find(|c: char| c.is_whitespace() || c == ';' || c == '&' || c == '"' || c == '\'')
                .map(|off| start + off)
                .unwrap_or(out.len());
            if end > start {
                out.replace_range(start..end, "[REDACTED]");
            }
        }
    }
    out
}

fn read_log_tail(file_name: &str, limit: usize) -> Result<Vec<Value>, StoreError> {
    use std::io::{Read, Seek, SeekFrom};
    let root = std::env::var("PGRUST_DEPLOY_ROOT")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .map(std::path::PathBuf::from)
        .unwrap_or_else(|| std::path::PathBuf::from("."));
    let path = root.join("logs").join(file_name);
    let mut file = std::fs::File::open(&path)
        .map_err(|e| StoreError::NotFound(format!("log {file_name}: {e}")))?;
    let len = file
        .metadata()
        .map_err(|e| StoreError::Unavailable(format!("log metadata: {e}")))?
        .len();
    const MAX_TAIL_BYTES: u64 = 65_536;
    if len > MAX_TAIL_BYTES {
        file.seek(SeekFrom::End(-(MAX_TAIL_BYTES as i64)))
            .map_err(|e| StoreError::Unavailable(format!("log seek: {e}")))?;
    }
    let mut buf = Vec::new();
    file.read_to_end(&mut buf)
        .map_err(|e| StoreError::Unavailable(format!("log read: {e}")))?;
    let text = String::from_utf8_lossy(&buf);
    let mut lines: Vec<&str> = text.lines().collect();
    if len > MAX_TAIL_BYTES && !lines.is_empty() {
        lines.remove(0);
    }
    let start = lines.len().saturating_sub(limit);
    let entries = lines[start..]
        .iter()
        .map(|line| {
            let clean = redact_log_line(line);
            let level = if clean.contains("ERROR") || clean.contains("PANIC") {
                "ERROR"
            } else if clean.contains("WARN") {
                "WARN"
            } else {
                "INFO"
            };
            json!({
                "timestamp": null,
                "level": level,
                "source": file_name,
                "message": clean,
            })
        })
        .collect();
    Ok(entries)
}

pub(super) async fn v2_system_logs(
    State(state): State<AppState>,
    Query(q): Query<LogsQuery>,
) -> Result<impl IntoResponse, ApiError> {
    let limit = q.limit.unwrap_or(50).clamp(1, 200);
    let source = q.source.as_deref().unwrap_or("actions").trim();
    if !source.is_empty() && source != "actions" {
        let Some(file_name) = log_source_file(source) else {
            return Err(StoreError::InvalidInput(format!("unknown log source: {source}")).into());
        };
        let entries = read_log_tail(file_name, limit)?;
        return Ok((
            StatusCode::OK,
            v2_ok(json!({ "source": source, "logs": entries })),
        ));
    }
    let actions = state.store.list_agent_actions(limit).await?;
    let entries: Vec<Value> = actions
        .into_iter()
        .map(|a| {
            json!({
                "timestamp": chrono_fallback_iso(),
                "level": "INFO",
                "source": "actions",
                "message": format!("{} ({}): {}", a.action_type, a.idempotency_key, a.detail),
            })
        })
        .collect();
    Ok((
        StatusCode::OK,
        v2_ok(json!({ "source": "actions", "logs": entries })),
    ))
}

pub(super) fn chrono_fallback_iso() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

pub(super) async fn v2_system_status(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let health = state.store.health().await?;
    let mut status = json!(health);
    status["version"] = json!(env!("CARGO_PKG_VERSION"));
    Ok((StatusCode::OK, v2_ok(status)))
}

pub(super) async fn v2_hardware_metrics(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let health = state.store.health().await?;
    let (cpu_pct, ram_pct, used_gb, total_gb) = read_host_metrics();
    let gpus = read_gpu_metrics();
    let disks = read_disk_metrics();
    Ok((
        StatusCode::OK,
        v2_ok(json!({
            "cpu": { "percent": cpu_pct, "temp": null },
            "ram": { "percent": ram_pct, "used_gb": used_gb, "total_gb": total_gb },
            "disks": disks,
            "gpus": gpus,
            "gpu_slots_total": health.gpu_slots_total,
            "gpu_slots_busy": health.gpu_slots_busy,
            "active_jobs": health.active_jobs,
        })),
    ))
}

#[cfg(any(target_os = "linux", test))]
fn parse_nvidia_smi_csv(raw: &str) -> Vec<Value> {
    raw.lines()
        .filter_map(|line| {
            let cols: Vec<&str> = line.split(',').map(str::trim).collect();
            if cols.len() < 6 {
                return None;
            }
            let index = cols[0].parse::<u32>().ok()?;
            let util = cols[2].parse::<f64>().unwrap_or(0.0);
            let mem_used = cols[3].parse::<u64>().unwrap_or(0);
            let mem_total = cols[4].parse::<u64>().unwrap_or(0);
            let temp = cols[5].parse::<f64>().ok();
            Some(json!({
                "index": index,
                "name": cols[1],
                "utilization": util,
                "memory_used_mb": mem_used,
                "memory_total_mb": mem_total,
                "temp_c": temp,
            }))
        })
        .collect()
}

fn read_gpu_metrics() -> Vec<Value> {
    #[cfg(target_os = "linux")]
    {
        if let Ok(out) = std::process::Command::new("nvidia-smi")
            .args([
                "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits",
            ])
            .output()
        {
            if out.status.success() {
                return parse_nvidia_smi_csv(&String::from_utf8_lossy(&out.stdout));
            }
        }
    }
    Vec::new()
}

#[cfg(any(target_os = "linux", test))]
fn parse_df_pb1(raw: &str) -> Vec<Value> {
    let mut seen_mounts = HashSet::new();
    let mut disks = Vec::new();
    for line in raw.lines().skip(1) {
        let cols: Vec<&str> = line.split_whitespace().collect();
        if cols.len() < 6 {
            continue;
        }
        let mount = cols[5];
        if !seen_mounts.insert(mount.to_string()) {
            continue;
        }
        let total_b = cols[1].parse::<f64>().unwrap_or(0.0);
        let used_b = cols[2].parse::<f64>().unwrap_or(0.0);
        let avail_b = cols[3].parse::<f64>().unwrap_or(0.0);
        if total_b <= 0.0 {
            continue;
        }
        const GIB: f64 = 1_073_741_824.0;
        let round1 = |v: f64| (v * 10.0).round() / 10.0;
        disks.push(json!({
            "mount": mount,
            "total_gb": round1(total_b / GIB),
            "used_gb": round1(used_b / GIB),
            "free_gb": round1(avail_b / GIB),
            "percent": ((used_b / total_b) * 100.0).round(),
        }));
    }
    disks
}

fn read_disk_metrics() -> Vec<Value> {
    #[cfg(target_os = "linux")]
    {
        let mut paths = vec!["/".to_string()];
        if let Ok(art) = std::env::var("PGRUST_ARTIFACT_ROOT") {
            let trimmed = art.trim();
            if !trimmed.is_empty() && std::path::Path::new(trimmed).exists() {
                paths.push(trimmed.to_string());
            }
        }
        if let Ok(out) = std::process::Command::new("df")
            .arg("-PB1")
            .args(&paths)
            .output()
        {
            if out.status.success() {
                return parse_df_pb1(&String::from_utf8_lossy(&out.stdout));
            }
        }
    }
    Vec::new()
}

fn read_host_metrics() -> (f64, f64, f64, f64) {
    #[cfg(target_os = "linux")]
    {
        let cpu_pct = std::fs::read_to_string("/proc/loadavg")
            .ok()
            .and_then(|s| s.split_whitespace().next()?.parse::<f64>().ok())
            .map(|load| (load * 25.0).clamp(0.0, 100.0).round())
            .unwrap_or(0.0);
        if let Ok(mem) = std::fs::read_to_string("/proc/meminfo") {
            let mut total_kb = 0.0_f64;
            let mut avail_kb = 0.0_f64;
            for line in mem.lines() {
                if let Some(rest) = line.strip_prefix("MemTotal:") {
                    total_kb = rest
                        .split_whitespace()
                        .next()
                        .and_then(|v| v.parse().ok())
                        .unwrap_or(0.0);
                } else if let Some(rest) = line.strip_prefix("MemAvailable:") {
                    avail_kb = rest
                        .split_whitespace()
                        .next()
                        .and_then(|v| v.parse().ok())
                        .unwrap_or(0.0);
                }
            }
            if total_kb > 0.0 {
                let total_gb = ((total_kb / 1_048_576.0) * 10.0).round() / 10.0;
                let used_gb = (((total_kb - avail_kb) / 1_048_576.0) * 10.0).round() / 10.0;
                let pct = (((total_kb - avail_kb) / total_kb) * 100.0).round();
                return (cpu_pct, pct, used_gb, total_gb);
            }
        }
    }
    (0.0, 0.0, 0.0, 0.0)
}

pub(super) async fn ws_status(
    State(state): State<AppState>,
    req: axum::extract::Request,
) -> Response {
    use base64::{engine::general_purpose::STANDARD, Engine as _};
    use hyper_util::rt::TokioIo;
    use sha1::{Digest, Sha1};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    let Some(key) = req
        .headers()
        .get("sec-websocket-key")
        .and_then(|v| v.to_str().ok())
    else {
        return StatusCode::BAD_REQUEST.into_response();
    };
    let mut hasher = Sha1::new();
    hasher.update(key.as_bytes());
    hasher.update(b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11");
    let accept = STANDARD.encode(hasher.finalize());

    tokio::spawn(async move {
        let Ok(upgraded) = hyper::upgrade::on(req).await else {
            return;
        };
        let mut io = TokioIo::new(upgraded);
        let mut ticker = tokio::time::interval(std::time::Duration::from_secs(3));
        let mut read_buf = [0u8; 256];
        loop {
            tokio::select! {
                _ = ticker.tick() => {
                    let Ok(workers) = state.store.list_workers().await else { continue };
                    let now_ms = chrono_fallback_iso() as i64;
                    let mapped: Vec<Value> = workers
                        .into_iter()
                        .map(|w| {
                            let age = (now_ms - w.last_seen_ms).max(0) / 1000;
                            json!({
                            "worker_id": w.worker_id,
                            "name": w.worker_id,
                            "admission": w.admission,
                            "status": if age <= 60 { "running" } else { "stale" },
                            "running": usize::from(age <= 60),
                            "expected": 1,
                            "heartbeat_age_sec": age,
                            "last_seen_ms": w.last_seen_ms,
                            "active_leases": w.active_leases,
                            "assignments": w.assignments,
                            "current_job_id": w.current_job_id.filter(|_| age <= 60),
                            "stage": w.stage.filter(|_| age <= 60),
                        })})
                        .collect();
                    let payload = json!({ "workers": mapped }).to_string();
                    let frame = encode_ws_text(payload.as_bytes());
                    if io.write_all(&frame).await.is_err() {
                        break;
                    }
                }
                res = io.read(&mut read_buf) => {
                    match res {
                        Ok(0) | Err(_) => break,
                        Ok(n) if n > 0 && (read_buf[0] & 0x0f) == 0x8 => break,
                        Ok(_) => {}
                    }
                }
            }
        }
    });

    axum::response::Response::builder()
        .status(StatusCode::SWITCHING_PROTOCOLS)
        .header(header::UPGRADE, "websocket")
        .header(header::CONNECTION, "Upgrade")
        .header("sec-websocket-accept", accept)
        .body(axum::body::Body::empty())
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

fn encode_ws_text(payload: &[u8]) -> Vec<u8> {
    let mut frame = Vec::with_capacity(payload.len() + 10);
    frame.push(0x81);
    if payload.len() < 126 {
        frame.push(payload.len() as u8);
    } else if payload.len() <= u16::MAX as usize {
        frame.push(126);
        frame.extend_from_slice(&(payload.len() as u16).to_be_bytes());
    } else {
        frame.push(127);
        frame.extend_from_slice(&(payload.len() as u64).to_be_bytes());
    }
    frame.extend_from_slice(payload);
    frame
}

async fn settings_view(state: &AppState, cfg: ConfigSnapshot) -> Result<Value, StoreError> {
    let providers = state.store.compat_providers_list().await?;
    let raw = serde_json::to_value(&cfg.settings)
        .map_err(|e| StoreError::Unavailable(format!("serialize settings: {e}")))?;
    let hydrated = settings::hydrate_settings_view(raw, &providers);
    Ok(json!({
        "version_id": cfg.version_id,
        "settings": hydrated,
    }))
}

pub(super) async fn v2_get_settings(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let cfg = state.store.active_config().await?;
    let view = settings_view(&state, cfg).await?;
    Ok((StatusCode::OK, v2_ok(view)))
}

pub(super) async fn v2_settings_history(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let items = state.store.list_config_history(50).await?;
    if items.is_empty() {
        let cfg = state.store.active_config().await?;
        return Ok((
            StatusCode::OK,
            v2_ok(json!({
                "items": [{
                    "version_id": cfg.version_id.to_string(),
                    "timestamp": chrono_fallback_iso(),
                    "actor": "control_plane",
                    "reason": "active_config",
                    "snapshot": cfg.settings,
                }]
            })),
        ));
    }
    Ok((StatusCode::OK, v2_ok(json!({ "items": items }))))
}

#[derive(Deserialize)]
pub(super) struct V2ActivateSettingsBody {
    #[serde(default)]
    settings: Option<Value>,
    #[serde(default)]
    expected_version_id: Option<Value>,
}

pub(super) async fn v2_activate_settings(
    State(state): State<AppState>,
    Json(body): Json<V2ActivateSettingsBody>,
) -> Result<impl IntoResponse, ApiError> {
    let active = state.store.active_config().await?;
    let incoming = match body.settings {
        None | Some(Value::Null) => serde_json::Map::new(),
        Some(Value::Object(map)) => map,
        Some(_) => {
            return Err(StoreError::InvalidInput("settings must be an object".into()).into())
        }
    };
    let mut merged = serde_json::to_value(&active.settings)
        .map_err(|e| StoreError::Unavailable(format!("serialize settings: {e}")))?;
    let Some(obj) = merged.as_object_mut() else {
        return Err(StoreError::Unavailable("active settings is not an object".into()).into());
    };
    for (key, value) in incoming {
        obj.insert(key, value);
    }
    settings::strip_derived_settings_keys(&mut merged);
    settings::scrub_secrets(&mut merged);
    let parsed = serde_json::from_value::<PipelineSettings>(merged)
        .map_err(|e| StoreError::InvalidInput(format!("invalid settings: {e}")))?;
    if !(1..=16).contains(&parsed.render_threads) {
        return Err(
            StoreError::InvalidInput("invalid render_threads (must be 1..=16)".into()).into(),
        );
    }
    let expected_version_id =
        parse_version_id(&body.expected_version_id)?.unwrap_or(active.version_id);
    let cfg = state
        .store
        .activate_config(ActivateConfigRequest {
            expected_version_id,
            settings: parsed,
        })
        .await?;
    let view = settings_view(&state, cfg).await?;
    Ok((StatusCode::OK, v2_ok(view)))
}

#[derive(Deserialize, Default)]
pub(super) struct RollbackSettingsBody {
    #[serde(default)]
    target_version_id: Option<Value>,
    #[serde(default)]
    version_id: Option<Value>,
}

fn parse_version_id(value: &Option<Value>) -> Result<Option<i64>, StoreError> {
    match value {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                return Ok(None);
            }
            trimmed
                .parse::<i64>()
                .ok()
                .filter(|&id| id > 0)
                .map(Some)
                .ok_or_else(|| StoreError::InvalidInput("invalid target version id".into()))
        }
        Some(Value::Number(n)) => n
            .as_i64()
            .filter(|&id| id > 0)
            .map(Some)
            .ok_or_else(|| StoreError::InvalidInput("invalid target version id".into())),
        Some(_) => Err(StoreError::InvalidInput("invalid target version id".into())),
    }
}

pub(super) async fn v2_rollback_settings(
    State(state): State<AppState>,
    body: axum::body::Bytes,
) -> Result<impl IntoResponse, ApiError> {
    let req: RollbackSettingsBody = if body.iter().all(u8::is_ascii_whitespace) {
        RollbackSettingsBody::default()
    } else {
        serde_json::from_slice(&body)
            .map_err(|_| StoreError::InvalidInput("invalid rollback request body".into()))?
    };
    let target = parse_version_id(&req.target_version_id)?.or(parse_version_id(&req.version_id)?);
    let cfg = state.store.rollback_config(target).await?;
    Ok((StatusCode::OK, v2_ok(json!(cfg))))
}

#[derive(Deserialize)]
pub(super) struct SourcePreviewBody {
    source_url: String,
}

pub(super) async fn v2_sources_preview(
    Json(req): Json<SourcePreviewBody>,
) -> Result<impl IntoResponse, ApiError> {
    let raw = req.source_url.trim();
    let desc = discovery::classify_source(raw).map_err(|e| match e {
        discovery::SourceError::Invalid(msg) | discovery::SourceError::PolicyDenied(msg) => {
            StoreError::InvalidInput(msg)
        }
    })?;
    let source = desc.provider.as_str();
    let source_name = match source {
        "bilibili" => "Bilibili",
        "iqiyi" => "iQIYI",
        "youtube" => "YouTube",
        "local" => "Local",
        _ => "Other",
    };
    // Preview only returns metadata; episode enumeration is intentionally left empty
    // (iQIYI enumeration is prohibited by policy and no external calls are made here).
    Ok((
        StatusCode::OK,
        v2_ok(json!({
            "source": source,
            "source_name": source_name,
            "episodes": [],
        })),
    ))
}

#[derive(Deserialize)]
pub(super) struct VoiceTestBody {
    voice_id: String,
}

fn normalize_voice_id(raw: &str) -> String {
    let trimmed = raw.trim();
    if let Some(rest) = trimmed.strip_prefix("remote:") {
        if let Some((_, voice)) = rest.split_once(':') {
            let voice = voice.trim();
            if !voice.is_empty() {
                return voice.to_string();
            }
        }
    }
    trimmed.to_string()
}

fn env_nonempty(name: &str) -> Option<String> {
    std::env::var(name)
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
}

fn tts_gateway_secret() -> Option<String> {
    if let Ok(env_name) = std::env::var("PGRUST_TTS_SECRET_ENV") {
        let env_name = env_name.trim();
        if !env_name.is_empty() {
            if let Some(secret) = env_nonempty(env_name) {
                return Some(secret);
            }
        }
    }
    env_nonempty("PGRUST_TTS_KEY")
}

fn voice_test_error(status: StatusCode, message: &str) -> Response {
    (
        status,
        Json(json!({ "success": false, "detail": message, "message": message })),
    )
        .into_response()
}

pub(super) async fn v2_test_voice(
    State(state): State<AppState>,
    Json(body): Json<VoiceTestBody>,
) -> Response {
    let raw = body.voice_id.trim();
    if raw.is_empty() || raw.len() > 200 || raw.chars().any(char::is_control) {
        return voice_test_error(StatusCode::BAD_REQUEST, "invalid voice_id");
    }
    let voice = normalize_voice_id(raw);
    if voice.is_empty() {
        return voice_test_error(StatusCode::BAD_REQUEST, "invalid voice_id");
    }
    let runtime = state
        .store
        .runtime_config()
        .await
        .unwrap_or_else(|_| json!({}));
    let runtime_tts = runtime.get("tts");
    let runtime_base = runtime_tts
        .and_then(|tts| tts.get("base_url"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|base| !base.is_empty())
        .map(str::to_string);
    let runtime_secret_env = runtime_tts
        .and_then(|tts| tts.get("secret_env"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|name| !name.is_empty())
        .map(str::to_string);
    let Some(base) = runtime_base.or_else(|| env_nonempty("PGRUST_TTS_URL")) else {
        return voice_test_error(
            StatusCode::SERVICE_UNAVAILABLE,
            "TTS gateway is not configured",
        );
    };
    let base = base.trim_end_matches('/');
    let url = if base.ends_with("/v1") {
        format!("{base}/audio/speech")
    } else {
        format!("{base}/v1/audio/speech")
    };
    let Ok(client) = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(30))
        .redirect(reqwest::redirect::Policy::none())
        .build()
    else {
        return voice_test_error(StatusCode::BAD_GATEWAY, "TTS gateway client unavailable");
    };
    let mut request = client.post(&url).json(&json!({
        "model": voice,
        "voice": voice,
        "input": "Xin chào",
        "response_format": "wav",
    }));
    if let Some(secret) = runtime_secret_env
        .and_then(|name| env_nonempty(&name))
        .or_else(tts_gateway_secret)
    {
        request = request.bearer_auth(secret);
    }
    let resp = match request.send().await {
        Ok(resp) => resp,
        Err(_) => return voice_test_error(StatusCode::BAD_GATEWAY, "TTS gateway unavailable"),
    };
    let status = resp.status();
    if !status.is_success() {
        return voice_test_error(
            StatusCode::BAD_GATEWAY,
            &format!("TTS gateway returned HTTP {}", status.as_u16()),
        );
    }
    let bytes = match resp.bytes().await {
        Ok(bytes) if !bytes.is_empty() && bytes.len() <= 20 * 1024 * 1024 => bytes,
        _ => {
            return voice_test_error(
                StatusCode::BAD_GATEWAY,
                "TTS gateway returned invalid audio",
            )
        }
    };
    let mime = if bytes.len() >= 12 && &bytes[0..4] == b"RIFF" && &bytes[8..12] == b"WAVE" {
        "audio/wav"
    } else {
        "audio/mpeg"
    };
    use base64::{engine::general_purpose::STANDARD, Engine as _};
    let encoded = STANDARD.encode(&bytes);
    let audio_url = format!("data:{mime};base64,{encoded}");
    (
        StatusCode::OK,
        Json(json!({
            "url": audio_url,
            "data": { "url": audio_url },
            "error": null
        })),
    )
        .into_response()
}

pub(super) async fn v2_upload_queue_stats(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let health = state.store.health().await?;
    let totals = state.store.upload_queue_stats().await?;
    Ok((
        StatusCode::OK,
        v2_ok(json!({
            "totals": totals,
            "active_jobs": health.active_jobs,
            "draining": health.draining_all,
        })),
    ))
}

pub(super) async fn v2_upload_queue_entries(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let entries = state.store.list_upload_queue_entries(200).await?;
    Ok((StatusCode::OK, Json(json!({ "entries": entries }))))
}

#[derive(Deserialize, Default)]
pub(super) struct BrowserProfilesQuery {
    #[serde(rename = "type")]
    profile_type: Option<String>,
    platform: Option<String>,
}

pub(super) async fn v2_profiles_browser(
    State(state): State<AppState>,
    Query(q): Query<BrowserProfilesQuery>,
) -> Result<impl IntoResponse, ApiError> {
    let type_filter = q
        .profile_type
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_ascii_lowercase);
    let platform_filter = q
        .platform
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_ascii_lowercase);

    let profiles: Vec<Value> = state
        .store
        .list_browser_profiles()
        .await?
        .into_iter()
        .filter(|p| {
            let ptype = p["profile_type"]
                .as_str()
                .unwrap_or("upload")
                .to_ascii_lowercase();
            let plat = p["platform"].as_str().unwrap_or("").to_ascii_lowercase();
            type_filter.as_ref().is_none_or(|t| &ptype == t)
                && platform_filter.as_ref().is_none_or(|pl| &plat == pl)
        })
        .map(|mut p| {
            if let Some(obj) = p.as_object_mut() {
                if let Some(id) = obj.get("profile_id").cloned() {
                    obj.insert("id".into(), id);
                }
                if let Some(kind) = obj.get("profile_type").cloned() {
                    obj.insert("type".into(), kind);
                }
                if let Some(health) = obj.get("session_status").cloned() {
                    obj.insert("health".into(), health);
                }
            }
            p
        })
        .collect();
    let upload_profiles: Vec<&Value> = profiles
        .iter()
        .filter(|p| p["profile_type"].as_str().unwrap_or("upload") == "upload")
        .collect();
    Ok((
        StatusCode::OK,
        Json(json!({ "upload_profiles": upload_profiles, "profiles": profiles })),
    ))
}

fn browser_tool_base_url() -> String {
    std::env::var("PGRUST_BROWSER_TOOL_URL")
        .ok()
        .map(|v| v.trim().trim_end_matches('/').to_string())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| "http://127.0.0.1:18092".into())
}

async fn browser_tool_post_timeout(
    path: &str,
    body: &Value,
    timeout_secs: u64,
) -> Result<(u16, Value), StoreError> {
    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(timeout_secs))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|e| StoreError::Unavailable(format!("browser tool client: {e}")))?;
    let url = format!("{}{}", browser_tool_base_url(), path);
    let resp = client
        .post(&url)
        .json(body)
        .send()
        .await
        .map_err(|e| StoreError::Unavailable(format!("browser tool unavailable: {e}")))?;
    let status = resp.status().as_u16();
    let parsed: Value = resp.json().await.unwrap_or_else(|_| json!({}));
    Ok((status, parsed))
}

async fn browser_tool_post(path: &str, body: &Value) -> Result<(u16, Value), StoreError> {
    browser_tool_post_timeout(path, body, 20).await
}

fn profile_str<'a>(profile: &'a Value, key: &str) -> Option<&'a str> {
    profile
        .get(key)
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
}

async fn browser_profile_or_404(state: &AppState, profile_id: &str) -> Result<Value, ApiError> {
    let profiles = state.store.list_browser_profiles().await?;
    profiles
        .into_iter()
        .find(|p| {
            profile_str(p, "profile_id") == Some(profile_id)
                || profile_str(p, "id") == Some(profile_id)
        })
        .ok_or_else(|| StoreError::NotFound(format!("browser profile {profile_id}")).into())
}

fn browser_profile_descriptor(profile_id: &str, profile: &Value) -> Value {
    let platform = profile_str(profile, "platform").unwrap_or("").to_string();
    let profile_path = profile_str(profile, "profile_path")
        .or_else(|| profile_str(profile, "path"))
        .map(str::to_string)
        .unwrap_or_else(|| format!("data/browser_profiles/{profile_id}"));
    let url = if platform.eq_ignore_ascii_case("facebook") {
        if let Some(u) = profile_str(profile, "page_url").filter(|u| u.starts_with("http")) {
            u.to_string()
        } else if let Some(target) = profile_str(profile, "page_target") {
            if target.starts_with("http") {
                target.to_string()
            } else {
                format!("https://www.facebook.com/{target}")
            }
        } else {
            "https://www.facebook.com".to_string()
        }
    } else {
        match platform.to_ascii_lowercase().as_str() {
            "youtube" => "https://studio.youtube.com".into(),
            "tiktok" => "https://www.tiktok.com/upload".into(),
            "bilibili" => "https://member.bilibili.com/platform/upload/video/frame".into(),
            _ => "about:blank".into(),
        }
    };
    json!({
        "profile_id": profile_id,
        "profile_path": profile_path,
        "platform": platform,
        "url": url,
        "requested_by": "api",
    })
}

fn tool_error_response(status: u16, body: &Value) -> Response {
    let msg = body
        .get("error")
        .and_then(Value::as_str)
        .unwrap_or("browser tool request failed")
        .to_string();
    let code = StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_GATEWAY);
    (
        code,
        Json(json!({ "success": false, "detail": msg, "message": msg })),
    )
        .into_response()
}

pub(super) async fn v2_browser_profile_open(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
) -> Result<Response, ApiError> {
    let profile = browser_profile_or_404(&state, &profile_id).await?;
    let desc = browser_profile_descriptor(&profile_id, &profile);
    let (status, body) = browser_tool_post("/open", &desc).await?;
    if status >= 400 {
        return Ok(tool_error_response(status, &body));
    }
    Ok((
        StatusCode::OK,
        Json(json!({
            "success": true,
            "message": body.get("message").and_then(Value::as_str).unwrap_or("Browser opened"),
            "data": body,
        })),
    )
        .into_response())
}

pub(super) async fn v2_browser_profile_close(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
) -> Result<Response, ApiError> {
    let profile = browser_profile_or_404(&state, &profile_id).await?;
    let mut desc = browser_profile_descriptor(&profile_id, &profile);
    desc.as_object_mut().map(|o| o.remove("url"));
    let (status, body) = browser_tool_post("/close", &desc).await?;
    if status >= 400 {
        return Ok(tool_error_response(status, &body));
    }
    Ok((
        StatusCode::OK,
        Json(json!({
            "success": true,
            "message": body.get("message").and_then(Value::as_str).unwrap_or("Browser closed"),
            "data": body,
        })),
    )
        .into_response())
}

pub(super) async fn v2_browser_profile_status(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
) -> Result<Response, ApiError> {
    let profile = browser_profile_or_404(&state, &profile_id).await?;
    let desc = browser_profile_descriptor(&profile_id, &profile);
    let (status, body) = browser_tool_post("/readiness", &desc).await?;
    if status >= 400 {
        return Ok(tool_error_response(status, &body));
    }
    let valid = body
        .get("cookies_valid")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let state_str = body
        .get("status")
        .and_then(Value::as_str)
        .unwrap_or(if valid { "healthy" } else { "login_required" });
    let _ = state
        .store
        .compat_browser_profile_upsert(
            Some(&profile_id),
            &json!({ "session_status": state_str, "cookies_valid": valid }),
        )
        .await;
    Ok((StatusCode::OK, v2_ok(body)).into_response())
}

pub(super) async fn v2_browser_profile_reserve(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
    Json(req): Json<Value>,
) -> Result<Response, ApiError> {
    let profile = browser_profile_or_404(&state, &profile_id).await?;
    let mut desc = browser_profile_descriptor(&profile_id, &profile);
    if let Some(obj) = desc.as_object_mut() {
        obj.insert(
            "reserved_by".into(),
            req.get("reserved_by").cloned().unwrap_or(json!("api")),
        );
        if let Some(ttl) = req.get("ttl_secs") {
            obj.insert("ttl_secs".into(), ttl.clone());
        }
    }
    let (status, body) = browser_tool_post("/reserve", &desc).await?;
    if status >= 400 {
        return Ok(tool_error_response(status, &body));
    }
    Ok((StatusCode::OK, v2_ok(body)).into_response())
}

pub(super) async fn v2_browser_profile_release(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
    Json(req): Json<Value>,
) -> Result<Response, ApiError> {
    let profile = browser_profile_or_404(&state, &profile_id).await?;
    let mut desc = browser_profile_descriptor(&profile_id, &profile);
    if let Some(obj) = desc.as_object_mut() {
        obj.insert(
            "reserved_by".into(),
            req.get("reserved_by").cloned().unwrap_or(json!("api")),
        );
    }
    let (status, body) = browser_tool_post("/release", &desc).await?;
    if status >= 400 {
        return Ok(tool_error_response(status, &body));
    }
    Ok((StatusCode::OK, v2_ok(body)).into_response())
}

pub(super) async fn v2_browser_profile_facebook_login(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
) -> Result<Response, ApiError> {
    let profile = browser_profile_or_404(&state, &profile_id).await?;
    let platform = profile_str(&profile, "platform").unwrap_or("");
    if !platform.eq_ignore_ascii_case("facebook") {
        let msg = "Profile này không phải Facebook profile.";
        return Ok((
            StatusCode::BAD_REQUEST,
            Json(json!({ "success": false, "detail": msg, "message": msg })),
        )
            .into_response());
    }
    if let Some(role) = profile_str(&profile, "facebook_role") {
        if !role.eq_ignore_ascii_case("login") {
            let msg = "Chỉ login từ Facebook login identity profile.";
            return Ok((
                StatusCode::BAD_REQUEST,
                Json(json!({ "success": false, "detail": msg, "message": msg })),
            )
                .into_response());
        }
    }
    let mut desc = browser_profile_descriptor(&profile_id, &profile);
    if let Some(obj) = desc.as_object_mut() {
        obj.insert("url".into(), json!("https://www.facebook.com"));
    }
    let (status, body) = browser_tool_post("/open", &desc).await?;
    if status >= 400 {
        return Ok(tool_error_response(status, &body));
    }
    Ok((
        StatusCode::OK,
        Json(json!({
            "success": true,
            "message": "Browser mở — vui lòng đăng nhập Facebook trong cửa sổ trình duyệt.",
            "data": body,
        })),
    )
        .into_response())
}

pub(super) async fn v2_browser_profile_facebook_readiness(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
) -> Result<Response, ApiError> {
    let profile = browser_profile_or_404(&state, &profile_id).await?;
    let platform = profile_str(&profile, "platform").unwrap_or("");
    if !platform.eq_ignore_ascii_case("facebook") {
        let msg = "Profile này không phải Facebook profile.";
        return Ok((
            StatusCode::BAD_REQUEST,
            Json(json!({ "success": false, "detail": msg, "message": msg })),
        )
            .into_response());
    }
    let desc = browser_profile_descriptor(&profile_id, &profile);
    let (status, body) = browser_tool_post("/readiness", &desc).await?;
    if status >= 400 {
        return Ok(tool_error_response(status, &body));
    }
    let logged_in = body
        .get("logged_in")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let state_str = body
        .get("status")
        .and_then(Value::as_str)
        .unwrap_or(if logged_in {
            "healthy"
        } else {
            "login_required"
        });
    let _ = state
        .store
        .compat_browser_profile_upsert(
            Some(&profile_id),
            &json!({ "session_status": state_str, "cookies_valid": logged_in }),
        )
        .await;
    Ok((
        StatusCode::OK,
        Json(json!({
            "success": true,
            "data": { "logged_in": logged_in, "status": state_str },
            "logged_in": logged_in,
            "status": state_str,
        })),
    )
        .into_response())
}

fn require_facebook_login_profile(profile: &Value) -> Option<Response> {
    let platform = profile_str(profile, "platform").unwrap_or("");
    if !platform.eq_ignore_ascii_case("facebook") {
        let msg = "Profile này không phải Facebook profile.";
        return Some(
            (
                StatusCode::BAD_REQUEST,
                Json(json!({
                    "success": false,
                    "data": { "status": "unsupported_platform", "message": msg, "pages": [] },
                    "detail": msg,
                    "message": msg,
                })),
            )
                .into_response(),
        );
    }
    if let Some(role) = profile_str(profile, "facebook_role") {
        if !role.eq_ignore_ascii_case("login") {
            let msg = "Chỉ thao tác Page từ Facebook login identity profile.";
            return Some(
                (
                    StatusCode::BAD_REQUEST,
                    Json(json!({
                        "success": false,
                        "data": { "status": "login_identity_required", "message": msg, "pages": [] },
                        "detail": msg,
                        "message": msg,
                    })),
                )
                    .into_response(),
            );
        }
    }
    None
}

fn normalize_facebook_page_candidates(raw: &[Value]) -> Vec<(String, String, String, String)> {
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for item in raw {
        let name = item
            .get("page_name")
            .or_else(|| item.get("name"))
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");
        let url = item
            .get("page_url")
            .or_else(|| item.get("url"))
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");
        let explicit_id = item
            .get("page_id")
            .or_else(|| item.get("page_target"))
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");
        let page_id = if !explicit_id.is_empty() {
            explicit_id.to_string()
        } else if let Some(pos) = url.find("id=") {
            url[pos + 3..]
                .split('&')
                .next()
                .unwrap_or("")
                .trim()
                .to_string()
        } else {
            url.trim_end_matches('/')
                .rsplit('/')
                .next()
                .unwrap_or("")
                .to_string()
        };
        let target: String = page_id
            .chars()
            .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.'))
            .take(96)
            .collect();
        if name.is_empty() || target.is_empty() || !seen.insert(target.clone()) {
            continue;
        }
        let clean_url = if url.starts_with("http") {
            url.to_string()
        } else {
            format!("https://www.facebook.com/{target}")
        };
        out.push((target.clone(), target, name.to_string(), clean_url));
    }
    out
}

pub(super) async fn v2_browser_profile_facebook_pages_scan(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
) -> Result<Response, ApiError> {
    let profile = browser_profile_or_404(&state, &profile_id).await?;
    if let Some(err_resp) = require_facebook_login_profile(&profile) {
        return Ok(err_resp);
    }
    let desc = browser_profile_descriptor(&profile_id, &profile);
    let (status, body) = browser_tool_post_timeout("/facebook-pages/scan", &desc, 90).await?;
    if status >= 400 {
        return Ok(tool_error_response(status, &body));
    }
    let raw_pages = body
        .get("pages")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let pages: Vec<Value> = normalize_facebook_page_candidates(&raw_pages)
        .into_iter()
        .map(|(target, pid, name, url)| {
            json!({
                "page_target": target,
                "page_id": pid,
                "page_name": name,
                "page_url": url,
            })
        })
        .collect();
    let scan_status = body
        .get("status")
        .and_then(Value::as_str)
        .unwrap_or(if pages.is_empty() {
            "no_pages_found"
        } else {
            "pages_found"
        });
    let ok = !pages.is_empty();
    let msg = body
        .get("message")
        .and_then(Value::as_str)
        .map(str::to_string)
        .unwrap_or_else(|| {
            if ok {
                format!("Tìm thấy {} Facebook Page.", pages.len())
            } else {
                "Không tìm thấy Page. Hãy đăng nhập Facebook, đóng cửa sổ trình duyệt rồi scan lại."
                    .into()
            }
        });
    Ok((
        StatusCode::OK,
        Json(json!({
            "success": ok,
            "data": { "status": scan_status, "message": msg, "pages": pages },
            "pages": pages,
            "status": scan_status,
            "message": msg,
        })),
    )
        .into_response())
}

pub(super) async fn v2_browser_profile_facebook_pages_save(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
    Json(req): Json<Value>,
) -> Result<Response, ApiError> {
    let profile = browser_profile_or_404(&state, &profile_id).await?;
    if let Some(err_resp) = require_facebook_login_profile(&profile) {
        return Ok(err_resp);
    }
    let raw_pages = req
        .get("pages")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let normalized = normalize_facebook_page_candidates(&raw_pages);
    if normalized.is_empty() {
        let msg = "Danh sách pages rỗng hoặc không hợp lệ. Quét Pages trước.";
        return Ok((
            StatusCode::BAD_REQUEST,
            Json(json!({ "success": false, "detail": msg, "message": msg })),
        )
            .into_response());
    }
    let mut saved = Vec::new();
    for (page_target, page_id, page_name, page_url) in normalized {
        let payload = json!({
            "id": page_target,
            "profile_id": page_target,
            "name": page_name,
            "platform": "facebook",
            "type": "upload",
            "facebook_role": "page",
            "parent_profile_id": profile_id,
            "page_target": page_target,
            "page_id": page_id,
            "page_name": page_name,
            "page_url": page_url,
            "profile_path": format!("data/browser_profiles/{page_target}"),
            "fanpage_ready": true,
            "has_cookies": true,
            "cookies_valid": true,
            "session_status": "healthy",
        });
        state
            .store
            .compat_browser_profile_upsert(Some(&page_target), &payload)
            .await?;
        saved.push(json!({
            "id": page_target,
            "page_id": page_id,
            "page_name": page_name,
            "page_url": page_url,
            "page_target": page_target,
        }));
    }
    let msg = format!("Đã lưu {} Facebook Page.", saved.len());
    Ok((
        StatusCode::OK,
        Json(json!({ "success": true, "message": msg, "data": { "saved": saved } })),
    )
        .into_response())
}

pub(super) async fn v2_youtube_oauth_status(Path(_profile_id): Path<String>) -> impl IntoResponse {
    // V2 upload/OAuth is out of scope; keep the legacy UI polling endpoint quiet.
    Json(json!({ "connected": false }))
}

#[derive(Deserialize)]
pub(super) struct VoicesQuery {
    engine: Option<String>,
    language: Option<String>,
}

pub(super) async fn v2_profiles_voices(
    State(state): State<AppState>,
    Query(q): Query<VoicesQuery>,
) -> Result<impl IntoResponse, ApiError> {
    let voices = state
        .store
        .compat_voices_list(q.engine.as_deref(), q.language.as_deref())
        .await?;
    Ok((StatusCode::OK, Json(json!({ "voices": voices }))))
}

pub(super) async fn v2_upsert_voice(
    State(state): State<AppState>,
    Json(req): Json<Value>,
) -> Result<impl IntoResponse, ApiError> {
    let voice = state.store.compat_voice_upsert(&req).await?;
    Ok((StatusCode::OK, v2_ok(voice)))
}

pub(super) async fn v2_delete_voice(
    State(state): State<AppState>,
    Path(voice_id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    let deleted = state.store.compat_voice_delete(&voice_id).await?;
    if !deleted {
        return Err(StoreError::NotFound(format!("voice {voice_id}")).into());
    }
    Ok((
        StatusCode::OK,
        v2_ok(json!({ "voice_id": voice_id, "deleted": true })),
    ))
}

pub(super) async fn v2_providers_list(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let items = state.store.compat_providers_list().await?;
    Ok((
        StatusCode::OK,
        Json(json!({ "success": true, "data": items, "providers": items, "error": null })),
    ))
}

pub(super) async fn v2_provider_create(
    State(state): State<AppState>,
    Json(req): Json<Value>,
) -> Result<impl IntoResponse, ApiError> {
    let created = state.store.compat_provider_upsert(None, &req).await?;
    Ok((
        StatusCode::OK,
        Json(json!({ "success": true, "data": created, "error": null })),
    ))
}

pub(super) async fn v2_provider_update(
    State(state): State<AppState>,
    Path(provider_id): Path<String>,
    Json(req): Json<Value>,
) -> Result<impl IntoResponse, ApiError> {
    let updated = state
        .store
        .compat_provider_upsert(Some(&provider_id), &req)
        .await?;
    Ok((
        StatusCode::OK,
        Json(json!({ "success": true, "data": updated, "error": null })),
    ))
}

pub(super) async fn v2_provider_delete(
    State(state): State<AppState>,
    Path(provider_id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    let deleted = state.store.compat_provider_delete(&provider_id).await?;
    if !deleted {
        return Err(StoreError::NotFound(format!("provider {provider_id}")).into());
    }
    Ok((
        StatusCode::OK,
        Json(
            json!({ "success": true, "data": { "id": provider_id, "deleted": true }, "error": null }),
        ),
    ))
}

pub(super) async fn v2_provider_connect(
    State(state): State<AppState>,
    Path(provider_id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    let res = state.store.compat_provider_connect(&provider_id).await?;
    let count = res["count"].as_u64().unwrap_or(0);
    Ok((
        StatusCode::OK,
        Json(json!({
            "success": true,
            "data": res,
            "message": format!("Connected — loaded {count} entries"),
            "error": null
        })),
    ))
}

pub(super) async fn v2_test_tier(
    State(state): State<AppState>,
    Json(body): Json<Value>,
) -> Result<impl IntoResponse, ApiError> {
    let tier = body.get("tier").unwrap_or(&body);
    let provider_id = tier
        .get("provider_id")
        .or_else(|| tier.get("provider"))
        .and_then(settings::value_to_id)
        .unwrap_or_default();
    let model = tier
        .get("model")
        .or_else(|| tier.get("model_id"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let providers = state.store.compat_providers_list().await?;
    let matched = providers.iter().find(|p| {
        p["provider_id"].as_str() == Some(provider_id.as_str())
            || p["name"].as_str() == Some(provider_id.as_str())
    });
    let Some(p) = matched else {
        return Ok((
            StatusCode::OK,
            Json(json!({
                "success": false,
                "data": { "success": false, "provider": provider_id, "model": model, "message": "Provider not found in provider_configs" },
                "message": "Provider not found in provider_configs"
            })),
        ));
    };
    let pid = p["provider_id"].as_str().unwrap_or(provider_id.as_str());
    match state.store.compat_provider_connect(pid).await {
        Ok(res) => Ok((
            StatusCode::OK,
            Json(json!({
                "success": true,
                "data": {
                    "success": true,
                    "provider": pid,
                    "model": model,
                    "output": format!("Reachable ({} models)", res["count"].as_u64().unwrap_or(0)),
                    "message": "Tier endpoint reachable"
                },
                "message": "Tier endpoint reachable"
            })),
        )),
        Err(e) => Ok((
            StatusCode::OK,
            Json(json!({
                "success": false,
                "data": { "success": false, "provider": pid, "model": model, "message": e.to_string() },
                "message": e.to_string()
            })),
        )),
    }
}

pub(super) async fn v2_browser_profile_create(
    State(state): State<AppState>,
    Json(req): Json<Value>,
) -> Result<impl IntoResponse, ApiError> {
    let profile = state
        .store
        .compat_browser_profile_upsert(None, &req)
        .await?;
    Ok((
        StatusCode::OK,
        Json(json!({ "success": true, "data": profile, "profile": profile, "error": null })),
    ))
}

pub(super) async fn v2_browser_profile_update(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
    Json(req): Json<Value>,
) -> Result<impl IntoResponse, ApiError> {
    let profile = state
        .store
        .compat_browser_profile_upsert(Some(&profile_id), &req)
        .await?;
    Ok((
        StatusCode::OK,
        Json(json!({ "success": true, "data": profile, "profile": profile, "error": null })),
    ))
}

pub(super) async fn v2_browser_profile_delete(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    let deleted = state
        .store
        .compat_browser_profile_delete(&profile_id)
        .await?;
    if !deleted {
        return Err(StoreError::NotFound(format!("profile {profile_id}")).into());
    }
    Ok((
        StatusCode::OK,
        Json(
            json!({ "success": true, "data": { "id": profile_id, "deleted": true }, "error": null }),
        ),
    ))
}

pub(super) async fn v2_profiles_languages() -> impl IntoResponse {
    (
        StatusCode::OK,
        v2_ok(json!({
            "vi": "Tiếng Việt",
            "en": "English",
            "zh": "中文"
        })),
    )
}

pub(super) async fn v2_short_films(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let items = state.store.compat_source_list("short_film").await?;
    Ok((
        StatusCode::OK,
        Json(json!({ "success": true, "data": items, "error": null })),
    ))
}

pub(super) async fn v2_create_short_film(
    State(state): State<AppState>,
    Json(req): Json<Value>,
) -> Result<impl IntoResponse, ApiError> {
    let created = state.store.compat_source_create("short_film", &req).await?;
    state.notify_work();
    Ok((
        StatusCode::OK,
        Json(json!({ "success": true, "data": created, "error": null })),
    ))
}

pub(super) async fn v2_delete_short_film(
    State(state): State<AppState>,
    Path(source_id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    let deleted = state.store.compat_source_delete(&source_id).await?;
    Ok((
        StatusCode::OK,
        Json(
            json!({ "success": true, "data": { "id": source_id, "deleted": deleted }, "error": null }),
        ),
    ))
}

pub(super) async fn v2_playlists(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let playlists = state.store.compat_source_list("playlist").await?;
    Ok((StatusCode::OK, v2_ok(json!({ "playlists": playlists }))))
}

pub(super) async fn v2_create_playlist(
    State(state): State<AppState>,
    Json(req): Json<Value>,
) -> Result<impl IntoResponse, ApiError> {
    let kind = if req.get("source_type").and_then(Value::as_str) == Some("short_film") {
        "short_film"
    } else {
        "playlist"
    };
    let created = state.store.compat_source_create(kind, &req).await?;
    state.notify_work();
    Ok((StatusCode::OK, v2_ok(created)))
}

pub(super) async fn v2_update_playlist(
    State(state): State<AppState>,
    Path(source_id): Path<String>,
    Json(patch): Json<Value>,
) -> Result<impl IntoResponse, ApiError> {
    let updated = state
        .store
        .compat_source_update(&source_id, &patch)
        .await?
        .ok_or_else(|| StoreError::NotFound(format!("source {source_id}")))?;
    state.notify_work();
    Ok((StatusCode::OK, v2_ok(updated)))
}

pub(super) async fn v2_delete_playlist(
    State(state): State<AppState>,
    Path(source_id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    let deleted = state.store.compat_source_delete(&source_id).await?;
    if !deleted {
        return Err(StoreError::NotFound(format!("source {source_id}")).into());
    }
    Ok((
        StatusCode::OK,
        v2_ok(json!({ "id": source_id, "deleted": true })),
    ))
}

pub(super) async fn v2_rescan_playlist(
    State(state): State<AppState>,
    Path(source_id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    let found = state.store.compat_source_rescan(&source_id).await?;
    if !found {
        return Err(StoreError::NotFound(format!("source {source_id}")).into());
    }
    state.notify_work();
    Ok((
        StatusCode::OK,
        v2_ok(json!({ "message": format!("Rescan requested for playlist {source_id}") })),
    ))
}

pub(super) async fn v2_playlist_videos(
    State(state): State<AppState>,
    Path(source_id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    let videos = state.store.compat_source_videos(&source_id, 1000).await?;
    Ok((StatusCode::OK, v2_ok(json!({ "videos": videos }))))
}

pub(super) async fn v2_delete_playlist_video(
    State(state): State<AppState>,
    Path((source_id, video_id)): Path<(String, String)>,
) -> Result<impl IntoResponse, ApiError> {
    let removed = state
        .store
        .compat_source_remove_video(&source_id, &video_id)
        .await?;
    Ok((
        StatusCode::OK,
        v2_ok(json!({ "removed": removed, "video_id": video_id })),
    ))
}

pub(super) async fn v2_reorder_playlist(
    State(state): State<AppState>,
    Path(source_id): Path<String>,
    Json(body): Json<Value>,
) -> Result<impl IntoResponse, ApiError> {
    let video_ids: Vec<String> = body
        .get("video_ids")
        .and_then(Value::as_array)
        .map(|vals| {
            vals.iter()
                .filter_map(|v| v.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    let ok = state
        .store
        .compat_source_reorder(&source_id, &video_ids)
        .await?;
    Ok((StatusCode::OK, v2_ok(json!({ "reordered": ok }))))
}

pub(super) async fn v2_profile_contact(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    let contact = state
        .store
        .compat_profile_contact(&profile_id)
        .await?
        .ok_or_else(|| StoreError::NotFound(format!("tiktok profile {profile_id}")))?;
    Ok((StatusCode::OK, Json(contact)))
}

#[cfg(test)]
mod worker_inventory_tests {
    use super::*;

    #[test]
    fn parse_vm_rss_and_tool_status() {
        assert_eq!(
            parse_vm_rss_mb("Name:\tx\nVmRSS:\t   25684 kB\n"),
            Some(25.1)
        );
        assert_eq!(parse_vm_rss_mb("Name:\tx\n"), None);
        assert_eq!(tool_status(0, 2), "down");
        assert_eq!(tool_status(1, 2), "degraded");
        assert_eq!(tool_status(2, 2), "ok");
    }

    #[test]
    fn parse_gpu_and_df_metrics() {
        let gpus = parse_nvidia_smi_csv(
            "0, NVIDIA GeForce RTX 3080, 12, 4402, 10240, 58\n\
             1, NVIDIA GeForce RTX 3060 Ti, 0, 5485, 8192, 48\n",
        );
        assert_eq!(gpus.len(), 2);
        assert_eq!(gpus[0]["index"], 0);
        assert_eq!(gpus[0]["memory_used_mb"], 4402);
        assert_eq!(gpus[1]["temp_c"], 48.0);

        let df = parse_df_pb1(
            "Filesystem 1B-blocks Used Available Capacity Mounted on\n\
             /dev/nvme0n1p2 502511333376 364000000000 112000000000 77% /\n\
             /dev/nvme1n1p2 1006097723392 435939180544 519691042816 46% /media/reup/Data_sv4\n\
             /dev/nvme1n1p2 1006097723392 435939180544 519691042816 46% /media/reup/Data_sv4\n",
        );
        assert_eq!(df.len(), 2);
        assert_eq!(df[0]["mount"], "/");
        assert_eq!(df[1]["mount"], "/media/reup/Data_sv4");
    }

    #[test]
    fn log_redaction_and_facebook_page_normalize() {
        assert_eq!(
            redact_log_line("GET /api Authorization: Bearer secret123 ok"),
            "GET /api Authorization: Bearer [REDACTED] ok"
        );
        assert_eq!(
            redact_log_line("cookie SESSDATA=abc123; bili_jct=xyz789; done"),
            "cookie SESSDATA=[REDACTED]; bili_jct=[REDACTED]; done"
        );
        assert!(log_source_file("../../etc/passwd").is_none());
        assert_eq!(log_source_file("render-1"), Some("worker-1.log"));

        let pages = normalize_facebook_page_candidates(&[
            json!({"name": "Page A", "url": "https://www.facebook.com/profile.php?id=123456&ref=abc"}),
            json!({"name": "Dup", "url": "https://www.facebook.com/profile.php?id=123456"}),
            json!({"page_name": "Page B", "page_url": "https://www.facebook.com/pages/MyPage/98765/"}),
        ]);
        assert_eq!(pages.len(), 2);
        assert_eq!(pages[0].0, "123456");
        assert_eq!(pages[1].0, "98765");
    }
}
