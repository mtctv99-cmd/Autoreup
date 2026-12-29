use domain::{JobStatus, PipelineStage};
use serde::Deserialize;
use serde_json::{json, Value};
use uuid::Uuid;

use super::StoreError;
use crate::{CommitRequest, CreateJobRequest, EnqueueTaskRequest, RollbackRequest, WorkflowMode};
use PipelineStage::{
    AudioChunk, CleanChunk, Download, FinalConcat, JobInit, Metadata, OverlayChunk, SeparateAudio,
    Stt, Thumbnail, Translate, Tts, Watermark,
};

/// Immutable output ownership. No profile credentials belong in the job snapshot.
#[derive(Clone, serde::Serialize, Deserialize, Debug)]
pub(super) struct ChannelOutput {
    pub lane: String,
    pub channel_id: Option<String>,
    pub target_language: String,
    pub tts_lane: String,
    pub voice_id: Option<String>,
    pub separate_vocals: bool,
    #[serde(default)]
    pub shared_separation: bool,
    #[serde(default)]
    pub skip_cleanup: bool,
    pub clean_lane: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub overlay_lane: Option<String>,
    pub channel_config: Value,
}

fn channel_language(langs: &[String], configured: &str, id: &str) -> Result<String, StoreError> {
    let configured = configured.trim();
    if configured.is_empty() {
        return langs
            .first()
            .cloned()
            .ok_or_else(|| StoreError::InvalidInput("missing target language".into()));
    }
    langs
        .iter()
        .find(|lang| lang.eq_ignore_ascii_case(configured))
        .cloned()
        .ok_or_else(|| {
            StoreError::InvalidInput(format!(
                "channel {id} language {configured} is absent from target_languages"
            ))
        })
}

/// Snapshot only explicit, typed fields consumed by video_render. Keep defaults
/// at lease time and never copy arbitrary profile data into task payloads.
pub(super) fn subtitle_overrides(cfg: &Value) -> Option<Value> {
    let sub = cfg.get("subtitle")?.as_object()?;
    let mut style = serde_json::Map::new();
    for (key, value) in sub {
        let supported = match key.as_str() {
            "font_family" => value.as_str().is_some_and(|s| !s.trim().is_empty()),
            "font_size" | "margin_v" => value.is_u64(),
            "plain" | "bold" => value.is_boolean(),
            "outline_width" => value.is_number(),
            "primary_color" | "font_color" | "outline_color" => value.as_str().is_some_and(|s| {
                s.len() == 7 && s.starts_with('#') && s[1..].bytes().all(|b| b.is_ascii_hexdigit())
            }),
            _ => false,
        };
        if supported {
            style.insert(key.clone(), value.clone());
        }
    }
    // The UI writes font_color, but the renderer prefers primary_color.
    if let Some(color) = style.remove("font_color") {
        style.entry("primary_color").or_insert(color);
    }
    (!style.is_empty()).then_some(Value::Object(style))
}

pub(super) fn plan_outputs(
    langs: &[String],
    profiles: &[(String, Value)],
    resolve: impl Fn(&Value) -> Value,
    voice: Option<&str>,
) -> Result<Vec<ChannelOutput>, StoreError> {
    let mut outputs: Vec<ChannelOutput> = Vec::new();
    let mut selected = Vec::new();
    for (id, cfg) in profiles {
        let configured = match &cfg["language"] {
            Value::Null => "",
            Value::String(lang) => lang.as_str(),
            _ => {
                return Err(StoreError::InvalidInput(format!(
                    "invalid language for channel {id}"
                )))
            }
        };
        selected.push((
            Some(id.clone()),
            cfg.clone(),
            channel_language(langs, configured, id)?,
        ));
    }
    for lang in langs {
        if !selected.iter().any(|(_, _, l)| l == lang) {
            selected.push((None, json!({}), lang.clone()));
        }
    }
    for (channel_id, cfg, target_language) in selected {
        let mut lane = target_language.clone();
        let mut n = 2;
        while outputs.iter().any(|o| o.lane == lane)
            || (lane != target_language && langs.contains(&lane))
        {
            lane = format!("{target_language}--c{n}");
            n += 1;
        }
        let voice_id = voice
            .or_else(|| cfg["voice_id"].as_str())
            .map(str::trim)
            .filter(|v| !v.is_empty())
            .map(str::to_owned);
        let tts_lane = outputs
            .iter()
            .find(|o| o.target_language == target_language && o.voice_id == voice_id)
            .map(|o| o.lane.clone())
            .unwrap_or_else(|| lane.clone());
        let mut channel_config = json!({});
        let resolved = resolve(&cfg);
        let cleanup_keys = [
            "remove_sub",
            "remove_watermark",
            "inpaint_engine",
            "inpaint_regions",
        ];
        for key in cleanup_keys {
            if let Some(v) = resolved.get(key) {
                channel_config[key] = v.clone();
            }
        }
        if channel_config["inpaint_engine"].is_null() {
            channel_config["inpaint_engine"] = json!("auto");
        }
        let clean_lane = outputs
            .iter()
            .find(|o| {
                cleanup_keys
                    .iter()
                    .all(|k| o.channel_config[*k] == channel_config[*k])
            })
            .map(|o| o.clean_lane.clone())
            .unwrap_or_else(|| {
                if outputs.is_empty() {
                    String::new()
                } else {
                    lane.clone()
                }
            });
        let skip_cleanup = (resolved["remove_sub"] == false
            && resolved["remove_watermark"] == false)
            || resolved["inpaint_engine"] == "skip";
        for key in ["zoom", "flip", "final_speed", "platform"] {
            if let Some(v) = cfg.get(key) {
                channel_config[key] = v.clone();
            }
        }
        if let Some(style) = subtitle_overrides(&cfg) {
            channel_config["subtitle"] = style;
        }
        let separate_vocals = cfg["separate_vocals"].as_bool().unwrap_or(false);
        outputs.push(ChannelOutput {
            lane,
            channel_id,
            target_language,
            tts_lane,
            voice_id,
            separate_vocals,
            shared_separation: separate_vocals,
            skip_cleanup,
            clean_lane,
            overlay_lane: None,
            channel_config,
        });
    }
    Ok(outputs)
}

/// Keep every destination in the intake snapshot. Equivalent destinations share
/// the first producer within this job, including eligible series episodes.
pub(super) fn share_render_lanes(outputs: &mut [ChannelOutput], mode: WorkflowMode) {
    for i in 0..outputs.len() {
        let (previous, rest) = outputs.split_at_mut(i);
        let output = &mut rest[0];
        if let Some(owner) = previous.iter().find(|other| {
            other.target_language == output.target_language
                && other.channel_config == output.channel_config
                && other.clean_lane == output.clean_lane
                && other.skip_cleanup == output.skip_cleanup
                && other.shared_separation == output.shared_separation
                && other.separate_vocals == output.separate_vocals
                && (mode != WorkflowMode::TtsDubbed || other.tts_lane == output.tts_lane)
        }) {
            output.lane.clone_from(&owner.lane);
        }
    }
}

impl ChannelOutput {
    pub(crate) fn overlay_owner(&self) -> &str {
        self.overlay_lane.as_deref().unwrap_or(&self.lane)
    }
}

/// Intake only, after final sharing. Caption source is job-wide for each language.
pub(crate) fn share_overlay_lanes(outputs: &mut [ChannelOutput]) {
    let mut primaries: Vec<(&ChannelOutput, Value)> = Vec::new();
    for output in outputs {
        let mut visual = output.channel_config.clone();
        if let Some(config) = visual.as_object_mut() {
            config.remove("final_speed");
        }
        if let Some((owner, _)) = primaries.iter().find(|(other, config)| {
            other.target_language == output.target_language
                && other.clean_lane == output.clean_lane
                && other.skip_cleanup == output.skip_cleanup
                && *config == visual
        }) {
            output.overlay_lane = (owner.lane != output.lane).then(|| owner.lane.clone());
        } else {
            output.overlay_lane = None;
            primaries.push((output, visual));
        }
    }
}

/// Schedule and count producers in intake order, preserving legacy lane IDs.
pub(super) fn retain_producers(outputs: &mut Vec<ChannelOutput>) {
    let mut seen = std::collections::HashSet::new();
    outputs.retain(|output| seen.insert(output.lane.clone()));
}

pub(super) struct Graph<'a> {
    pub job: &'a str,
    pub source: &'a str,
    pub title: &'a str,
    pub source_language: &'a str,
    pub chunks: u32,
    pub auto_chunks: bool,
    pub lanes: &'a [String],
    pub outputs: &'a [ChannelOutput],
    pub mode: Option<WorkflowMode>,
    pub voice_id: Option<&'a str>,
    pub intro_trim_seconds: f64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Segment<'a> {
    start_ms: u64,
    end_ms: u64,
    text: &'a str,
}

#[derive(Deserialize)]
struct Window {
    start_ms: u64,
    end_ms: u64,
}

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum Output<'a> {
    Initialized,
    Downloaded {
        path: &'a str,
        size_bytes: u64,
        #[serde(default, rename = "duration_ms")]
        _duration_ms: Option<u64>,
        #[serde(default, rename = "engine")]
        _engine: Option<String>,
        #[serde(default)]
        download_speed: Option<f64>,
    },
    Metadata {
        duration_ms: u64,
        #[serde(default, rename = "thumbnail_url")]
        _thumbnail_url: Option<&'a str>,
        #[serde(default, rename = "source_title")]
        _source_title: Option<&'a str>,
    },
    WatermarkPlan {
        #[serde(default)]
        regions: Vec<Value>,
    },
    SourceProbed {
        duration_ms: u64,
        #[serde(default)]
        boundaries_ms: Option<Vec<u64>>,
        path: &'a str,
        size_bytes: u64,
    },
    AudioChunk {
        path: &'a str,
        size_bytes: u64,
    },
    SeparatedAudio {
        path: &'a str,
        size_bytes: u64,
        #[serde(default, rename = "duration_ms")]
        _duration_ms: Option<u64>,
        #[serde(default, rename = "separation")]
        _separation: Option<Value>,
    },
    DubbedAudio {
        path: &'a str,
        size_bytes: u64,
    },
    Transcribed {
        #[serde(borrow)]
        segments: Vec<Segment<'a>>,
    },
    Translated {
        #[serde(borrow)]
        segments: Vec<Segment<'a>>,
    },
    NoSpeech {},
    CleanedChunk {
        path: &'a str,
        #[serde(default, rename = "cleanup")]
        _cleanup: Option<serde_json::Map<String, Value>>,
        #[serde(default, rename = "duration_ms")]
        _duration_ms: Option<u64>,
        #[serde(default, rename = "size_bytes")]
        _size_bytes: Option<u64>,
    },
    RenderedChunk {
        path: &'a str,
        #[serde(default, rename = "duration_ms")]
        _duration_ms: Option<u64>,
        #[serde(default, rename = "size_bytes")]
        _size_bytes: Option<u64>,
        // Optional diagnostic report emitted by the real renderer. Never a storage key.
        #[serde(default, rename = "cleanup")]
        _cleanup: Option<serde_json::Map<String, Value>>,
    },
    Finalized {
        #[serde(default, rename = "qa")]
        _qa: Option<serde_json::Map<String, Value>>,
        path: &'a str,
        #[serde(default)]
        full_series_path: Option<&'a str>,
    },
    Thumbnail {
        path: &'a str,
    },
}

pub(super) fn output_path(
    stage: PipelineStage,
    task: u64,
    revision: u64,
    attempt: Uuid,
    mode: Option<WorkflowMode>,
) -> Option<String> {
    let ext = match stage {
        Download => "mp4",
        JobInit if mode.is_some() => "mp4",
        SeparateAudio | AudioChunk | Tts => "wav",
        Thumbnail => "jpg",
        CleanChunk | OverlayChunk | FinalConcat => "mp4",
        _ => return None,
    };
    Some(format!("attempts/{task}/{revision}/{attempt}/output.{ext}"))
}

pub(super) fn validate_output(
    req: &CommitRequest,
    stage: PipelineStage,
    revision: u64,
    job_mode: Option<WorkflowMode>,
    num_chunks: u32,
    payload: &Value,
) -> Result<(), StoreError> {
    if !req.next_items.is_empty()
        || req.set_remaining_chunks.is_some()
        || req.set_job_status.is_some()
    {
        return Err(StoreError::InvalidInput(
            "v1 worker can only commit typed output".into(),
        ));
    }
    let expected = output_path(stage, req.task_id, revision, req.lease_id, job_mode);
    let real = job_mode.is_some();
    let valid = match (stage, Output::deserialize(&req.artifacts)) {
        (
            Download,
            Ok(Output::Downloaded {
                path, size_bytes, ..
            }),
        ) => expected.as_deref() == Some(path) && (1..=8 * 1024_u64.pow(3)).contains(&size_bytes),
        (Metadata, Ok(Output::Metadata { duration_ms, .. })) => real && duration_ms > 0,
        (Watermark, Ok(Output::WatermarkPlan { regions })) => real && regions.len() <= 64,
        (JobInit, Ok(Output::Initialized)) => !real,
        (
            JobInit,
            Ok(Output::SourceProbed {
                duration_ms,
                boundaries_ms,
                path,
                size_bytes,
            }),
        ) => {
            real && match boundaries_ms {
                Some(bounds) => {
                    payload["auto_chunks"] == true
                        && domain::chunking::valid_automatic_boundaries(duration_ms, &bounds)
                }
                None => {
                    payload["auto_chunks"] != true
                        && (u64::from(num_chunks)..=86_400_000).contains(&duration_ms)
                }
            } && (1..=8 * 1024_u64.pow(3)).contains(&size_bytes)
                && expected.as_deref() == Some(path)
        }
        (
            SeparateAudio,
            Ok(Output::SeparatedAudio {
                path, size_bytes, ..
            }),
        ) => real && size_bytes > 0 && expected.as_deref() == Some(path),
        (AudioChunk, Ok(Output::AudioChunk { path, size_bytes })) => {
            real && size_bytes > 0 && expected.as_deref() == Some(path)
        }
        (Stt, Ok(Output::NoSpeech {})) => real,
        (Stt, Ok(Output::Transcribed { segments })) if real && !segments.is_empty() => {
            let window = Window::deserialize(payload)
                .map_err(|_| StoreError::Unavailable("missing STT timeline".into()))?;
            let mut previous_end = window.start_ms;
            segments.into_iter().all(|segment| {
                let valid = segment.start_ms >= previous_end
                    && segment.end_ms > segment.start_ms
                    && segment.end_ms <= window.end_ms
                    && !segment.text.trim().is_empty();
                previous_end = segment.end_ms;
                valid
            })
        }
        (Translate, Ok(output))
            if matches!(
                job_mode,
                Some(
                    WorkflowMode::SubtitleTranslated
                        | WorkflowMode::TtsDubbed
                        | WorkflowMode::OriginalVocals
                )
            ) =>
        {
            match (Output::deserialize(&payload["transcript"]), output) {
                (Ok(Output::NoSpeech {}), Output::NoSpeech {}) => true,
                (Ok(Output::Transcribed { segments: source }), Output::Translated { segments }) => {
                    !source.is_empty()
                        && segments.len() == source.len()
                        && source.iter().zip(segments).all(|(a, b)| {
                            a.start_ms == b.start_ms
                                && a.end_ms == b.end_ms
                                && !b.text.trim().is_empty()
                                && b.text.len() <= 4096
                        })
                }
                _ => false,
            }
        }
        (Tts, Ok(output)) if job_mode == Some(WorkflowMode::TtsDubbed) => {
            match (Output::deserialize(&payload["transcript"]), output) {
                (Ok(Output::NoSpeech {}), Output::NoSpeech {}) => true,
                (Ok(Output::Translated { segments }), Output::DubbedAudio { path, size_bytes }) => {
                    !segments.is_empty() && size_bytes > 0 && expected.as_deref() == Some(path)
                }
                _ => false,
            }
        }
        (Thumbnail, Ok(Output::Thumbnail { path })) => real && expected.as_deref() == Some(path),
        (CleanChunk, Ok(Output::CleanedChunk { path, .. }))
        | (OverlayChunk, Ok(Output::RenderedChunk { path, .. })) => {
            expected.as_deref() == Some(path)
        }
        (
            FinalConcat,
            Ok(Output::Finalized {
                path,
                full_series_path,
                ..
            }),
        ) => {
            expected.as_deref() == Some(path)
                && full_series_path
                    .is_none_or(|series| domain::validate_relative_storage_key(series).is_ok())
        }
        _ => false,
    };
    if !valid {
        return Err(StoreError::InvalidInput(
            "invalid stage output kind, attempt path or source timeline".into(),
        ));
    }
    Ok(())
}

/// Before automatic intake the API materialized an omitted count as 1.
/// Replaying such an intake must reuse its original one-chunk graph.
pub(super) fn matches_intake(stored: Option<&Value>, incoming: Option<&Value>) -> bool {
    let (Some(stored), Some(incoming)) = (stored, incoming) else {
        return false;
    };
    let mut a = stored.clone();
    let mut b = incoming.clone();
    for v in [&mut a, &mut b] {
        if let Some(obj) = v.as_object_mut() {
            obj.remove("outputs");
        }
    }
    let (stored, incoming) = (&a, &b);
    if stored["num_chunks"] == 1 && incoming["num_chunks"] == 0 {
        let mut old_default = incoming.clone();
        old_default["num_chunks"] = json!(1);
        return &old_default == stored;
    }
    stored == incoming
}

pub(super) fn validate_intake(req: &CreateJobRequest) -> Result<(), StoreError> {
    let remote = req.source_url.starts_with("http://") || req.source_url.starts_with("https://");
    if remote {
        if req.source_url.len() > 1024 || req.workflow_mode.is_none() {
            return Err(StoreError::InvalidInput(
                "remote source requires workflow_mode and URL <= 1024 chars".into(),
            ));
        }
        let desc = discovery::classify_source(&req.source_url)
            .map_err(|e| StoreError::InvalidInput(e.to_string()))?;
        if matches!(desc.provider, discovery::SourceProvider::Iqiyi) {
            return Err(StoreError::InvalidInput(
                "source policy denies automated download for this provider".into(),
            ));
        }
    }
    let safe = |s: &str, max| {
        !s.is_empty()
            && s.len() <= max
            && s.bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
    };
    if !safe(&req.job_id, 100)
        || req.num_chunks > 128
        || (req.num_chunks == 0 && req.workflow_mode.is_none())
        || req.target_languages.is_empty()
        || req.target_languages.len() > 8
        || req
            .target_languages
            .iter()
            .enumerate()
            .any(|(i, lane)| !safe(lane, 24) || req.target_languages[..i].contains(lane))
        || (!remote && req.source_url.len() > 512)
        || (!remote
            && (!req
                .source_url
                .rsplit_once('.')
                .is_some_and(|(_, ext)| ext.eq_ignore_ascii_case("mp4"))
                || !req.source_url.split('/').all(|part| {
                    let base = part
                        .split('.')
                        .next()
                        .unwrap_or_default()
                        .to_ascii_uppercase();
                    let numbered_device = base.len() == 4
                        && (base.starts_with("COM") || base.starts_with("LPT"))
                        && matches!(base.as_bytes()[3], b'1'..=b'9');
                    !part.is_empty()
                        && !part.ends_with('.')
                        && !matches!(base.as_str(), "CON" | "PRN" | "AUX" | "NUL")
                        && !numbered_device
                        && part
                            .bytes()
                            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
                })))
    {
        return Err(StoreError::InvalidInput(
            "v1 requires a portable relative MP4 path, 1Ã¢â‚¬â€œ128 chunks (0 for automatic media) and 1Ã¢â‚¬â€œ8 distinct lanes".into(),
        ));
    }
    Ok(())
}

pub(super) fn transient_retry(previous: u32) -> (u32, Option<i64>) {
    let count = previous.saturating_add(1);
    (count, (count < 5).then(|| 1_000_i64 << count))
}

#[derive(Clone)]
pub(super) struct Task {
    pub stage: PipelineStage,
    pub lane: String,
    pub chunk: Option<i32>,
    pub output: Option<Value>,
    pub failed: bool,
}

pub(super) fn metadata_state(tasks: &[Task]) -> &'static str {
    match tasks.iter().find(|t| t.stage == Metadata) {
        Some(task) if task.output.is_some() => "done",
        Some(task) if task.failed => "failed",
        _ => "pending",
    }
}

pub(super) fn thumbnail_state(tasks: &[Task]) -> &'static str {
    match tasks.iter().find(|t| t.stage == Thumbnail) {
        Some(task) if task.output.is_some() => "done",
        Some(task) if task.failed => "failed",
        None if tasks.iter().any(|t| t.stage == Metadata && t.failed) => "failed",
        _ => "pending",
    }
}

impl Task {
    fn path(&self) -> Option<&str> {
        self.output.as_ref()?.get("path")?.as_str()
    }
}

impl Graph<'_> {
    fn output(&self, lane: &str) -> Option<&ChannelOutput> {
        self.outputs.iter().find(|o| o.lane == lane)
    }
    fn task(
        &self,
        stage: PipelineStage,
        lane: &str,
        chunk_index: Option<i32>,
        mut payload: Value,
    ) -> EnqueueTaskRequest {
        if stage == Watermark {
            if let Some(o) = self
                .outputs
                .iter()
                .find(|o| !o.skip_cleanup)
                .or(self.outputs.first())
            {
                payload["channel_config"] = o.channel_config.clone();
            }
        }
        if matches!(stage, CleanChunk | Tts | OverlayChunk | FinalConcat) {
            if let Some(o) = self.outputs.iter().find(|o| {
                if stage == CleanChunk {
                    o.clean_lane == lane
                } else {
                    o.lane == lane
                }
            }) {
                payload["target_language"] = json!(o.target_language);
                payload["channel_id"] = json!(o.channel_id);
                payload["channel_config"] = o.channel_config.clone();
                payload["clean_lane"] = json!(o.clean_lane);
                payload["tts_lane"] = json!(o.tts_lane);
                if stage == FinalConcat {
                    payload["overlay_lane"] = json!(o.overlay_owner());
                }
                payload["separate_vocals"] =
                    json!(o.separate_vocals && self.mode != Some(WorkflowMode::OriginalVocals));
                if stage == Tts {
                    if let Some(v) = &o.voice_id {
                        payload["voice_id"] = json!(v);
                    }
                }
            }
        }
        EnqueueTaskRequest {
            job_id: self.job.into(),
            stage,
            language: lane.into(),
            chunk_index,
            segment_index: None,
            payload,
        }
    }

    fn source_payload(&self) -> Value {
        let mut payload = json!({"source_path": self.source, "num_chunks": self.chunks});
        if self.auto_chunks {
            payload["auto_chunks"] = json!(true);
        }
        if let Some(mode) = self.mode {
            payload["workflow_mode"] = json!(mode);
        }
        payload
    }

    fn source_is_remote(&self) -> bool {
        self.source.starts_with("http://") || self.source.starts_with("https://")
    }

    pub fn root(&self) -> EnqueueTaskRequest {
        if self.source_is_remote() {
            return self.task(
                Download,
                "",
                None,
                json!({
                    "source_url": self.source,
                    "workflow_mode": self.mode,
                    "intro_trim_seconds": self.intro_trim_seconds,
                }),
            );
        }
        self.task(JobInit, "", None, self.source_payload())
    }

    fn window(&self, duration: u64, chunk: i32) -> (u64, u64) {
        let boundary = |index| (u128::from(duration) * index / u128::from(self.chunks)) as u64;
        (boundary(chunk as u128), boundary(chunk as u128 + 1))
    }

    fn download_speed(&self, tasks: &[Task]) -> f64 {
        tasks
            .iter()
            .find(|task| task.stage == Download)
            .and_then(|task| task.output.as_ref())
            .and_then(|out| out.get("download_speed"))
            .and_then(Value::as_f64)
            .filter(|v| v.is_finite() && *v > 0.0)
            .unwrap_or(1.0)
    }

    fn probe<'a>(&self, tasks: &'a [Task]) -> Option<(u64, &'a str)> {
        let probe = tasks
            .iter()
            .find(|task| task.stage == JobInit)?
            .output
            .as_ref()?;
        let Output::SourceProbed {
            duration_ms, path, ..
        } = Output::deserialize(probe).ok()?
        else {
            return None;
        };
        Some((duration_ms, path))
    }

    fn window_from_probe(&self, tasks: &[Task], chunk: i32) -> Option<(u64, u64)> {
        let probe = tasks.iter().find(|t| t.stage == JobInit)?.output.as_ref()?;
        if let Some(bounds) = probe["boundaries_ms"].as_array() {
            let i = usize::try_from(chunk).ok()?;
            return Some((bounds.get(i)?.as_u64()?, bounds.get(i + 1)?.as_u64()?));
        }
        Some(self.window(probe["duration_ms"].as_u64()?, chunk))
    }

    fn thumbnail_language(&self) -> &'static str {
        const BASES: [&str; 15] = [
            "en", "vi", "zh", "es", "fr", "de", "it", "pt", "ja", "ko", "th", "id", "ru", "ar",
            "hi",
        ];
        // Snapshot lane names may contain producer suffixes such as --c2.
        let mut common = None;
        for lane in self.lanes {
            let target = if self.outputs.is_empty() {
                lane.as_str()
            } else if let Some(output) = self.output(lane) {
                &output.target_language
            } else {
                return "none";
            };
            let mut parts = target.trim().split(['-', '_']);
            let base = parts.next().unwrap_or_default();
            let Some(language) = BASES.into_iter().find(|s| s.eq_ignore_ascii_case(base)) else {
                return "none";
            };
            if parts.any(|p| p.is_empty() || !p.bytes().all(|b| b.is_ascii_alphanumeric()))
                || common.is_some_and(|previous| previous != language)
            {
                return "none";
            }
            common = Some(language);
        }
        common.unwrap_or("none")
    }

    fn thumbnail(&self, tasks: &[Task]) -> Option<EnqueueTaskRequest> {
        let mut payload = self.source_payload();
        payload["thumbnail_language"] = json!(self.thumbnail_language());
        payload["source_artifact_path"] = json!(self.probe(tasks)?.1);
        payload["title"] = json!(self.title);
        if let Some(meta) = tasks
            .iter()
            .find(|t| t.stage == Metadata)
            .and_then(|t| t.output.as_ref())
        {
            if let Some(url) = meta
                .get("thumbnail_url")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|u| !u.is_empty())
            {
                payload["metadata_thumbnail_url"] = json!(url);
            }
            if let Some(title) = meta
                .get("source_title")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|t| !t.is_empty())
            {
                payload["metadata_title"] = json!(title);
            }
        }
        Some(self.task(Thumbnail, "", None, payload))
    }

    fn metadata(&self, tasks: &[Task]) -> Option<EnqueueTaskRequest> {
        let (duration_ms, path) = self.probe(tasks)?;
        let mut payload = json!({
            "source_artifact_path": path,
            "workflow_mode": self.mode,
            "source_url": self.source,
            "title": self.title,
        });
        if duration_ms > 0 {
            payload["duration_ms"] = json!(duration_ms);
        }
        Some(self.task(Metadata, "", None, payload))
    }

    fn watermark(&self, tasks: &[Task]) -> Option<EnqueueTaskRequest> {
        if !self.outputs.is_empty() && self.outputs.iter().all(|o| o.skip_cleanup) {
            return None;
        }
        Some(self.task(
            Watermark,
            "",
            None,
            json!({
                "source_artifact_path": self.probe(tasks)?.1,
                "workflow_mode": self.mode,
            }),
        ))
    }

    fn uses_translation(&self) -> bool {
        matches!(
            self.mode,
            Some(
                WorkflowMode::SubtitleTranslated
                    | WorkflowMode::TtsDubbed
                    | WorkflowMode::OriginalVocals
            )
        )
    }

    fn caption_source<'b>(&self, lane: &'b str) -> (PipelineStage, &'b str) {
        if self.uses_translation() {
            (Translate, lane)
        } else {
            (Stt, "")
        }
    }

    fn stt_texts(&self, tasks: &[Task], chunk: i32) -> Vec<String> {
        tasks
            .iter()
            .find(|t| t.stage == Stt && t.chunk == Some(chunk))
            .and_then(|t| t.output.as_ref())
            .and_then(|out| match Output::deserialize(out) {
                Ok(Output::Transcribed { segments }) => Some(
                    segments
                        .into_iter()
                        .map(|s| s.text.trim().to_string())
                        .filter(|s| !s.is_empty())
                        .collect(),
                ),
                _ => None,
            })
            .unwrap_or_default()
    }

    fn previous_translated(&self, tasks: &[Task], lane: &str, chunk: i32) -> Vec<String> {
        let mut lines = Vec::new();
        let start = chunk.saturating_sub(2).max(0);
        for c in start..chunk {
            if let Some(out) = tasks
                .iter()
                .find(|t| {
                    t.stage == Translate
                        && t.lane == self.output(lane).map_or(lane, |o| &o.target_language)
                        && t.chunk == Some(c)
                })
                .and_then(|t| t.output.as_ref())
            {
                if let Ok(Output::Translated { segments }) = Output::deserialize(out) {
                    for s in segments {
                        let text = s.text.trim();
                        if !text.is_empty() {
                            lines.push(text.to_string());
                        }
                    }
                }
            }
        }
        let skip = lines.len().saturating_sub(6);
        lines.split_off(skip)
    }

    fn translate(&self, lane: &str, chunk: i32, tasks: &[Task]) -> Option<EnqueueTaskRequest> {
        let transcript = tasks
            .iter()
            .find(|t| t.stage == Stt && t.chunk == Some(chunk))?
            .output
            .as_ref()?;
        let mut context_before = self.previous_translated(tasks, lane, chunk);
        if chunk > 0 {
            let mut before = self.stt_texts(tasks, chunk - 1);
            let keep = before.len().saturating_sub(2);
            before.drain(..keep);
            context_before.extend(before);
        }
        let mut context_after = if chunk + 1 < self.chunks as i32 {
            self.stt_texts(tasks, chunk + 1)
        } else {
            Vec::new()
        };
        context_after.truncate(2);
        Some(self.task(
            Translate,
            lane,
            Some(chunk),
            json!({
                "transcript": transcript,
                "workflow_mode": self.mode,
                "source_language": self.source_language,
                "context_title": self.title,
                "context_before": context_before,
                "context_after": context_after,
            }),
        ))
    }

    fn tts(&self, lane: &str, chunk: i32, tasks: &[Task]) -> Option<EnqueueTaskRequest> {
        let (start, end) = self.window_from_probe(tasks, chunk)?;
        let transcript = tasks
            .iter()
            .find(|t| {
                t.stage == Translate
                    && t.lane == self.output(lane).map_or(lane, |o| &o.target_language)
                    && t.chunk == Some(chunk)
            })?
            .output
            .as_ref()?;
        let mut payload = json!({"transcript":transcript, "workflow_mode":self.mode,
            "start_ms":start,"end_ms":end});
        if self.outputs.is_empty() && (lane == "vi" || self.lanes.len() == 1) {
            if let Some(voice_id) = self.voice_id.map(str::trim).filter(|v| !v.is_empty()) {
                payload["voice_id"] = json!(voice_id);
            }
        }
        Some(self.task(Tts, lane, Some(chunk), payload))
    }

    fn render(&self, lane: &str, chunk: i32, tasks: &[Task]) -> Option<EnqueueTaskRequest> {
        self.video(OverlayChunk, lane, chunk, tasks)
    }
    fn video(
        &self,
        kind: PipelineStage,
        lane: &str,
        chunk: i32,
        tasks: &[Task],
    ) -> Option<EnqueueTaskRequest> {
        if self.outputs.is_empty() && self.mode == Some(WorkflowMode::TtsDubbed) {
            tasks
                .iter()
                .find(|t| t.stage == Tts && t.lane == lane && t.chunk == Some(chunk))?
                .output
                .as_ref()?;
        }
        let mut payload = self.source_payload();
        if self.mode.is_some() {
            let watermark =
                if kind == OverlayChunk && self.output(lane).is_some_and(|o| o.skip_cleanup) {
                    &Value::Null
                } else {
                    tasks
                        .iter()
                        .find(|t| t.stage == Watermark)?
                        .output
                        .as_ref()?
                };
            let (_, source) = self.probe(tasks)?;
            let (start, end) = self.window_from_probe(tasks, chunk)?;
            payload["source_artifact_path"] = json!(source);
            let (stage, owner) = if kind == CleanChunk {
                (Stt, "")
            } else if let Some(o) = self.output(lane) {
                if !o.skip_cleanup {
                    payload["clean_artifact_path"] = json!(tasks
                        .iter()
                        .find(|t| t.stage == CleanChunk
                            && t.lane == o.clean_lane
                            && t.chunk == Some(chunk))?
                        .path()?);
                }
                self.caption_source(&o.target_language)
            } else {
                self.caption_source(lane)
            };
            let transcript = tasks
                .iter()
                .find(|t| t.stage == stage && t.lane == owner && t.chunk == Some(chunk))?
                .output
                .as_ref()?;
            payload["start_ms"] = json!(start);
            payload["end_ms"] = json!(end);
            payload["transcript"] = transcript.clone();
            if let Some(regions) = watermark
                .get("regions")
                .and_then(Value::as_array)
                .filter(|regions| !regions.is_empty())
            {
                payload["blur_regions"] = json!(regions);
            }
            payload["watermark_engine"] = json!("auto");
        }
        Some(self.task(kind, lane, Some(chunk), payload))
    }

    fn ordered<'a, T>(
        &self,
        stage: PipelineStage,
        lane: &str,
        tasks: &'a [Task],
        select: impl Fn(&'a Task) -> Option<T>,
    ) -> Option<Vec<T>> {
        let mut slots: Vec<_> = (0..self.chunks).map(|_| None).collect();
        for task in tasks.iter().filter(|t| t.stage == stage && t.lane == lane) {
            if let Some(slot) = task.chunk.and_then(|i| slots.get_mut(i as usize)) {
                *slot = select(task);
            }
        }
        slots.into_iter().collect()
    }

    fn separation(&self, tasks: &[Task]) -> Option<EnqueueTaskRequest> {
        if self.mode == Some(WorkflowMode::OriginalVocals)
            || !self.outputs.iter().any(|o| o.shared_separation)
        {
            return None;
        }
        Some(self.task(SeparateAudio,"",None,json!({"source_artifact_path":self.probe(tasks)?.1,"workflow_mode":self.mode,"separate_vocals":true})))
    }

    fn final_task(&self, lane: &str, tasks: &[Task]) -> Option<EnqueueTaskRequest> {
        let overlay = self.output(lane).map_or(lane, ChannelOutput::overlay_owner);
        let inputs = self.ordered(OverlayChunk, overlay, tasks, Task::path)?;
        let payload = if let Some(mode) = self.mode {
            let (stage, owner) =
                self.caption_source(self.output(lane).map_or(lane, |o| &o.target_language));
            let transcripts = self.ordered(stage, owner, tasks, |task| task.output.as_ref())?;
            let mut payload = json!({"inputs": inputs, "workflow_mode": mode,
                "source_artifact_path": self.probe(tasks)?.1, "transcripts": transcripts,
                "download_speed": self.download_speed(tasks)});
            if mode != WorkflowMode::OriginalVocals
                && self.output(lane).is_some_and(|o| o.shared_separation)
            {
                payload["accompaniment_artifact_path"] =
                    json!(tasks.iter().find(|t| t.stage == SeparateAudio)?.path()?);
            }
            if let Some(bounds) = tasks
                .iter()
                .find(|t| t.stage == JobInit)?
                .output
                .as_ref()?
                .get("boundaries_ms")
            {
                payload["boundaries_ms"] = bounds.clone();
            }
            if mode == WorkflowMode::TtsDubbed {
                payload["dubbed_audio"] = json!(self.ordered(
                    Tts,
                    self.output(lane).map_or(lane, |o| &o.tts_lane),
                    tasks,
                    |task| task.output.as_ref()
                )?);
            }
            payload
        } else {
            json!({"inputs": inputs})
        };
        Some(self.task(FinalConcat, lane, None, payload))
    }

    pub fn successors(
        &self,
        stage: PipelineStage,
        lane: &str,
        chunk: Option<i32>,
        tasks: &[Task],
    ) -> Vec<EnqueueTaskRequest> {
        if !self.outputs.is_empty()
            && matches!(
                stage,
                SeparateAudio | Stt | Watermark | Translate | CleanChunk | Tts | OverlayChunk
            )
        {
            let mut next = Vec::new();
            let mut emitted = std::collections::HashSet::new();
            let mut emit = |candidate: Option<EnqueueTaskRequest>| {
                if let Some(q) = candidate {
                    if !tasks.iter().any(|t| {
                        t.stage == q.stage && t.lane == q.language && t.chunk == q.chunk_index
                    }) && emitted.insert((q.stage, q.language.clone(), q.chunk_index))
                    {
                        next.push(q);
                    }
                }
            };
            if matches!(stage, SeparateAudio | Tts | OverlayChunk) {
                for o in self.outputs {
                    if (stage == SeparateAudio && o.shared_separation)
                        || (stage == Tts && o.tts_lane == lane)
                        || (stage == OverlayChunk && o.overlay_owner() == lane)
                    {
                        emit(self.final_task(&o.lane, tasks));
                    }
                }
            } else {
                let range = if stage == Watermark {
                    0..self.chunks as i32
                } else if let Some(i) = chunk {
                    i..i + 1
                } else {
                    return next;
                };
                for i in range {
                    for (index, o) in self.outputs.iter().enumerate() {
                        if !o.skip_cleanup
                            && matches!(stage, Stt | Watermark)
                            && !self.outputs[..index]
                                .iter()
                                .any(|other| other.clean_lane == o.clean_lane)
                        {
                            emit(self.video(CleanChunk, &o.clean_lane, i, tasks));
                        }
                        if stage == Stt && self.uses_translation() && o.target_language == o.lane {
                            emit(self.translate(&o.target_language, i, tasks));
                        }
                        if stage == Translate
                            && o.target_language == lane
                            && self.mode == Some(WorkflowMode::TtsDubbed)
                            && o.tts_lane == o.lane
                        {
                            emit(self.tts(&o.lane, i, tasks));
                        }
                        if o.overlay_lane.is_none()
                            && ((o.skip_cleanup && stage == Stt)
                                || (stage == Translate && o.target_language == lane)
                                || (stage == CleanChunk && o.clean_lane == lane))
                        {
                            emit(self.render(&o.lane, i, tasks));
                        }
                    }
                }
            }
            return next;
        }
        match stage {
            Download => {
                let Some(downloaded) = tasks
                    .iter()
                    .find(|t| t.stage == Download)
                    .and_then(Task::path)
                else {
                    return vec![];
                };
                let mut payload = json!({
                    "source_artifact_path": downloaded,
                    "workflow_mode": self.mode,
                });
                if self.auto_chunks {
                    payload["auto_chunks"] = json!(true);
                    payload["num_chunks"] = json!(self.chunks);
                }
                vec![self.task(JobInit, "", None, payload)]
            }
            JobInit if self.mode.is_some() => {
                let mut out: Vec<_> = (0..self.chunks as i32)
                    .filter_map(|chunk| {
                        let (_, source) = self.probe(tasks)?;
                        let (start, end) = self.window_from_probe(tasks, chunk)?;
                        Some(self.task(
                            AudioChunk,
                            "",
                            Some(chunk),
                            json!({"source_artifact_path": source, "start_ms": start, "end_ms": end}),
                        ))
                    })
                    .collect();
                out.extend(self.separation(tasks));
                out.extend(self.metadata(tasks));
                out.extend(self.watermark(tasks));
                out
            }
            JobInit => self
                .lanes
                .iter()
                .flat_map(|lane| {
                    (0..self.chunks as i32).filter_map(move |chunk| self.render(lane, chunk, tasks))
                })
                .collect(),
            AudioChunk => chunk
                .and_then(|chunk| {
                    let (start, end) = self.window_from_probe(tasks, chunk)?;
                    let audio = tasks
                        .iter()
                        .find(|t| t.stage == AudioChunk && t.chunk == Some(chunk))?
                        .output
                        .as_ref()?;
                    Some(self.task(
                        Stt,
                        "",
                        Some(chunk),
                        json!({"audio": audio, "start_ms": start, "end_ms": end}),
                    ))
                })
                .into_iter()
                .collect(),
            Watermark if self.mode.is_some() => self
                .lanes
                .iter()
                .flat_map(|lane| {
                    (0..self.chunks as i32).filter_map(move |chunk| self.render(lane, chunk, tasks))
                })
                .collect(),
            Stt => chunk
                .into_iter()
                .flat_map(|chunk| {
                    self.lanes.iter().filter_map(move |lane| {
                        if self.uses_translation() {
                            self.translate(lane, chunk, tasks)
                        } else {
                            self.render(lane, chunk, tasks)
                        }
                    })
                })
                .collect(),
            Translate if self.mode == Some(WorkflowMode::TtsDubbed) => chunk
                .and_then(|chunk| self.tts(lane, chunk, tasks))
                .into_iter()
                .collect(),
            Translate | Tts => chunk
                .and_then(|chunk| self.render(lane, chunk, tasks))
                .into_iter()
                .collect(),
            OverlayChunk
                if !tasks
                    .iter()
                    .any(|t| t.stage == FinalConcat && t.lane == lane) =>
            {
                self.final_task(lane, tasks).into_iter().collect()
            }
            Metadata if self.mode.is_some() => self.thumbnail(tasks).into_iter().collect(),
            _ => vec![],
        }
    }

    pub fn rollback(
        &self,
        req: &RollbackRequest,
        tasks: &[Task],
    ) -> Result<Vec<EnqueueTaskRequest>, StoreError> {
        if req.chunk_index.is_none() && req.segment_index.is_none() {
            if req.stage == JobInit && req.language.is_empty() {
                return Ok(vec![self.root()]);
            }
            if req.stage == Watermark && req.language.is_empty() && !self.outputs.is_empty() {
                return Ok(self.watermark(tasks).into_iter().collect());
            }
            if req.stage == SeparateAudio && req.language.is_empty() {
                return Ok(self.separation(tasks).into_iter().collect());
            }
            if matches!(req.stage, Metadata | Thumbnail) {
                if self.mode.is_none() || !req.language.is_empty() || req.job_id != self.job {
                    return Err(StoreError::InvalidInput(
                        "expected a job-wide side task".into(),
                    ));
                }
                let restart = match req.stage {
                    Metadata => self.metadata(tasks),
                    Thumbnail if metadata_state(tasks) == "done" => self.thumbnail(tasks),
                    _ => None,
                };
                return restart.map(|task| vec![task]).ok_or_else(|| {
                    StoreError::InvalidInput("missing committed side task prerequisites".into())
                });
            }
            if req.stage == CleanChunk && !self.outputs.is_empty() {
                // An empty request selects all groups. A selected output can itself
                // consume the group whose persisted key is the empty string.
                let selected = if req.language.is_empty() {
                    None
                } else {
                    let output = self
                        .output(&req.language)
                        .filter(|o| !o.skip_cleanup)
                        .ok_or_else(|| {
                            StoreError::InvalidInput("expected a cleanup consumer lane".into())
                        })?;
                    Some(&output.clean_lane)
                };
                let groups: std::collections::BTreeSet<_> = self
                    .outputs
                    .iter()
                    .filter(|o| !o.skip_cleanup)
                    .map(|o| &o.clean_lane)
                    .filter(|key| selected.is_none_or(|lane| lane == *key))
                    .collect();
                if let Some(tasks) = groups
                    .into_iter()
                    .flat_map(|key| {
                        (0..self.chunks as i32).map(move |i| self.video(CleanChunk, key, i, tasks))
                    })
                    .collect::<Option<Vec<_>>>()
                {
                    return Ok(tasks);
                }
            }
            if self.lanes.contains(&req.language)
                && self.output(&req.language).is_none_or(|o| match req.stage {
                    Tts => o.tts_lane == o.lane,
                    Translate => o.target_language == o.lane,
                    _ => true,
                })
            {
                if req.stage == Tts && self.mode == Some(WorkflowMode::TtsDubbed) {
                    if let Some(restart) = (0..self.chunks as i32)
                        .map(|chunk| self.tts(&req.language, chunk, tasks))
                        .collect::<Option<Vec<_>>>()
                    {
                        return Ok(restart);
                    }
                }
                if req.stage == Translate && self.uses_translation() {
                    if let Some(restart) = (0..self.chunks as i32)
                        .map(|chunk| self.translate(&req.language, chunk, tasks))
                        .collect::<Option<Vec<_>>>()
                    {
                        return Ok(restart);
                    }
                }
                if req.stage == OverlayChunk
                    && tasks
                        .iter()
                        .any(|t| t.stage == JobInit && t.output.is_some())
                {
                    let owner = self
                        .output(&req.language)
                        .map_or(req.language.as_str(), ChannelOutput::overlay_owner);
                    if let Some(restart) = (0..self.chunks as i32)
                        .map(|chunk| self.render(owner, chunk, tasks))
                        .collect::<Option<Vec<_>>>()
                    {
                        return Ok(restart);
                    }
                }
                if req.stage == FinalConcat {
                    if let Some(task) = self.final_task(&req.language, tasks) {
                        return Ok(vec![task]);
                    }
                }
            }
        }
        Err(StoreError::InvalidInput(
            "v1 rollback requires job_init or a whole lane with committed prerequisites".into(),
        ))
    }

    pub fn lane_result<'a>(
        &self,
        lane: &str,
        tasks: &'a [Task],
    ) -> (&'static str, Option<&'a str>) {
        if let Some(path) = tasks
            .iter()
            .find(|t| t.stage == FinalConcat && t.lane == lane)
            .and_then(Task::path)
        {
            ("ready_local", Some(path))
        } else if tasks.iter().any(|t| {
            !matches!(t.stage, Metadata | Thumbnail)
                && t.failed
                && self
                    .output(lane)
                    .map_or(t.lane.is_empty() || t.lane == lane, |o| match t.stage {
                        SeparateAudio => o.shared_separation,
                        Watermark => !o.skip_cleanup,
                        CleanChunk => !o.skip_cleanup && t.lane == o.clean_lane,
                        OverlayChunk => t.lane == o.overlay_owner(),
                        Tts => t.lane == o.tts_lane,
                        Translate => t.lane == o.target_language,
                        _ => t.lane.is_empty() || t.lane == lane,
                    })
        }) {
            ("failed", None)
        } else {
            ("pending", None)
        }
    }

    pub fn progress(&self, tasks: &[Task]) -> (JobStatus, u32) {
        let lanes: Vec<_> = self
            .lanes
            .iter()
            .map(|lane| self.lane_result(lane, tasks).0)
            .collect();
        let status = if lanes.contains(&"pending") {
            JobStatus::Running
        } else if lanes.contains(&"failed") {
            JobStatus::Failed
        } else {
            JobStatus::ReadyLocal
        };
        let owners: std::collections::HashSet<_> = self
            .lanes
            .iter()
            .map(|lane| {
                self.output(lane)
                    .map_or(lane.as_str(), ChannelOutput::overlay_owner)
            })
            .collect();
        let mut completed = std::collections::HashSet::new();
        let mut done = vec![0; self.chunks as usize];
        for task in tasks
            .iter()
            .filter(|t| t.stage == OverlayChunk && t.path().is_some())
        {
            if let Some(count) = task.chunk.and_then(|i| done.get_mut(i as usize)) {
                if owners.contains(task.lane.as_str())
                    && completed.insert((task.lane.as_str(), task.chunk))
                {
                    *count += 1;
                }
            }
        }
        (
            status,
            done.iter().filter(|&&count| count != owners.len()).count() as u32,
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{CreateJobRequest, WorkflowMode};

    fn req(source_url: &str, mode: Option<WorkflowMode>) -> CreateJobRequest {
        CreateJobRequest {
            job_id: "remote_test".into(),
            source_url: source_url.into(),
            title: "t".into(),
            target_languages: vec!["vi".into()],
            num_chunks: 1,
            priority_boost: 0,
            workflow_mode: mode,
            source_id: None,
            voice_id: None,
            target_channels: vec![],
            series_key: None,
            episode_number: None,
            subtitle_policy: None,
            render_profile_id: None,
            series_title_reuse: false,
            intro_trim_seconds: 0.0,
        }
    }

    #[test]
    fn overlay_snapshot_preserves_legacy_lanes_and_exact_visual_settings() {
        let mut profiles = (0..10)
            .map(|i| (i.to_string(), json!({"voice_id":i.to_string()})))
            .collect::<Vec<_>>();
        profiles[3].1["subtitle"] = json!({"bold":true});
        let mut outputs =
            plan_outputs(&["vi".into(), "en".into()], &profiles, Clone::clone, None).unwrap();
        outputs[2].channel_config["final_speed"] = json!(1.2);
        assert_eq!(outputs[3].channel_config["subtitle"], json!({"bold":true}));
        outputs[4].channel_config["zoom"] = json!(1.2);
        outputs[5].channel_config["platform"] = json!("web");
        outputs[6].clean_lane = "other".into();
        outputs[7].skip_cleanup = true;
        outputs[8].channel_config["flip"] = json!(false);
        outputs[9].voice_id = outputs[1].voice_id.clone();
        outputs[9].tts_lane = outputs[1].tts_lane.clone();
        share_render_lanes(&mut outputs, WorkflowMode::TtsDubbed);
        assert_eq!(outputs[9].lane, outputs[1].lane);
        let old = json!(outputs);
        assert!(old[1].get("overlay_lane").is_none());
        let legacy: Vec<ChannelOutput> = serde_json::from_value(old).unwrap();
        assert_eq!(legacy[1].overlay_owner(), "vi--c2");
        share_overlay_lanes(&mut outputs);
        assert_eq!(outputs[9].overlay_owner(), "vi");
        let mut restored: Vec<ChannelOutput> = serde_json::from_value(json!(outputs)).unwrap();
        retain_producers(&mut restored);
        assert_eq!(restored.len(), 10);
        assert_eq!(restored[1].overlay_owner(), "vi");
        assert_eq!(restored[2].overlay_owner(), "vi");
        assert!(restored[3..].iter().all(|o| o.overlay_lane.is_none()));
    }

    #[test]
    fn overlay_fanout_joins_each_voice_and_separation_independently() {
        let profiles = [
            ("a".into(), json!({"inpaint_engine":"skip","voice_id":"a"})),
            ("b".into(), json!({"inpaint_engine":"skip","voice_id":"b"})),
            (
                "c".into(),
                json!({"inpaint_engine":"skip","voice_id":"a","final_speed":1.2}),
            ),
            (
                "d".into(),
                json!({"inpaint_engine":"skip","voice_id":"b","separate_vocals":true}),
            ),
        ];
        let mut outputs = plan_outputs(&["vi".into()], &profiles, Clone::clone, None).unwrap();
        share_render_lanes(&mut outputs, WorkflowMode::TtsDubbed);
        share_overlay_lanes(&mut outputs);
        retain_producers(&mut outputs);
        let lanes: Vec<_> = outputs.iter().map(|o| o.lane.clone()).collect();
        let graph = Graph {
            job: "j",
            source: "video.mp4",
            title: "t",
            source_language: "zh",
            chunks: 2,
            auto_chunks: false,
            lanes: &lanes,
            outputs: &outputs,
            mode: Some(WorkflowMode::TtsDubbed),
            voice_id: None,
            intro_trim_seconds: 0.0,
        };
        let done = |stage, lane: &str, chunk, output| Task {
            stage,
            lane: lane.into(),
            chunk,
            output: Some(output),
            failed: false,
        };
        for overlay_first in [true, false] {
            let mut tasks = vec![done(
                JobInit,
                "",
                None,
                json!({"kind":"source_probed","path":"video.mp4","duration_ms":2000,"size_bytes":42}),
            )];
            for i in [1, 0] {
                tasks.push(done(Translate, "vi", Some(i), json!({"segments":[]})));
                let next = graph.successors(Translate, "vi", Some(i), &tasks);
                assert_eq!(
                    next.iter().map(|q| q.stage).collect::<Vec<_>>(),
                    [Tts, OverlayChunk, Tts]
                );
            }
            let req = RollbackRequest {
                idempotency_key: "k".into(),
                job_id: "j".into(),
                stage: OverlayChunk,
                language: lanes[1].clone(),
                known_languages: lanes.clone(),
                chunk_index: None,
                segment_index: None,
                reason: "retry".into(),
            };
            let restart = graph.rollback(&req, &tasks).unwrap();
            assert_eq!(restart.len(), 2);
            assert!(restart.iter().all(|q| q.language == "vi"));
            tasks.push(Task {
                stage: OverlayChunk,
                lane: "vi".into(),
                chunk: Some(1),
                failed: true,
                output: None,
            });
            assert_eq!(graph.progress(&tasks), (JobStatus::Failed, 2));
            tasks.pop();
            let stages = if overlay_first {
                [OverlayChunk, Tts]
            } else {
                [Tts, OverlayChunk]
            };
            let mut finals = Vec::new();
            for stage in stages {
                for lane in &lanes[..if stage == Tts { 2 } else { 1 }] {
                    for i in [1, 0] {
                        tasks.push(done(
                            stage,
                            lane,
                            Some(i),
                            json!({"path":format!("{lane}/{i}")}),
                        ));
                        finals.extend(graph.successors(stage, lane, Some(i), &tasks));
                    }
                }
            }
            assert_eq!(graph.progress(&tasks), (JobStatus::Running, 0));
            assert_eq!(finals.len(), 3);
            tasks.push(done(SeparateAudio, "", None, json!({"path":"music"})));
            finals.extend(graph.successors(SeparateAudio, "", None, &tasks));
            assert_eq!(finals.len(), 4);
            assert_eq!(finals[3].payload["accompaniment_artifact_path"], "music");
            for o in &outputs {
                let q = finals.iter().find(|q| q.language == o.lane).unwrap();
                assert_eq!(q.stage, FinalConcat);
                assert_eq!(q.payload["overlay_lane"], "vi");
                assert_eq!(q.payload["inputs"], json!(["vi/0", "vi/1"]));
                assert_eq!(
                    q.payload["dubbed_audio"][0]["path"],
                    format!("{}/0", o.tts_lane)
                );
                assert_eq!(q.payload["channel_config"], o.channel_config);
            }
        }
    }

    #[test]
    fn reuse_dubbed_join_is_order_independent_and_replay_safe() {
        let lanes = vec!["vi".to_owned()];
        let cfg = json!({"language":"vi","voice_id":"v","inpaint_engine":"skip"});
        let profiles = [("a".into(), cfg.clone()), ("b".into(), cfg)];
        let mut outputs = plan_outputs(&lanes, &profiles, Clone::clone, None).unwrap();
        share_render_lanes(&mut outputs, WorkflowMode::TtsDubbed);
        retain_producers(&mut outputs);
        let graph = Graph {
            job: "j",
            source: "video.mp4",
            title: "title",
            source_language: "zh",
            chunks: 1,
            auto_chunks: false,
            lanes: &lanes,
            outputs: &outputs,
            mode: Some(WorkflowMode::TtsDubbed),
            voice_id: None,
            intro_trim_seconds: 0.0,
        };
        let done = |stage, lane: &str, chunk, output| Task {
            stage,
            lane: lane.into(),
            chunk,
            output: Some(output),
            failed: false,
        };
        for (first, last) in [(Tts, OverlayChunk), (OverlayChunk, Tts)] {
            let mut tasks = vec![
                done(
                    JobInit,
                    "",
                    None,
                    json!({"kind":"source_probed","path":"video.mp4","duration_ms":1000,"size_bytes":42}),
                ),
                done(Stt, "", Some(0), json!({"segments":[]})),
            ];
            assert_eq!(graph.successors(Stt, "", Some(0), &tasks).len(), 1);
            tasks.push(done(Translate, "vi", Some(0), json!({"segments":[]})));
            let next = graph.successors(Translate, "vi", Some(0), &tasks);
            assert_eq!(
                next.iter().map(|q| q.stage).collect::<Vec<_>>(),
                [Tts, OverlayChunk]
            );
            tasks.push(done(first, "vi", Some(0), json!({"path":"first"})));
            assert!(graph.successors(first, "vi", Some(0), &tasks).is_empty());
            tasks.push(done(last, "vi", Some(0), json!({"path":"last"})));
            let finals = graph.successors(last, "vi", Some(0), &tasks);
            assert_eq!(finals.len(), 1);
            assert_eq!(finals[0].stage, FinalConcat);
            tasks.push(done(FinalConcat, "vi", None, json!({"path":"final"})));
            assert!(graph.successors(last, "vi", Some(0), &tasks).is_empty());
            assert_eq!(graph.progress(&tasks), (JobStatus::ReadyLocal, 0));
        }
    }

    #[test]
    fn reuse_snapshot_retains_destinations_and_distinct_producers() {
        let profiles = vec![
            ("a".into(), json!({"language":"vi","voice_id":"a"})),
            ("b".into(), json!({"language":"vi","voice_id":"b"})),
            ("c".into(), json!({"language":"vi","voice_id":"a"})),
            (
                "d".into(),
                json!({"language":"vi","voice_id":"a","zoom":1.2}),
            ),
            (
                "e".into(),
                json!({"language":"vi","voice_id":"a","separate_vocals":true}),
            ),
            ("f".into(), json!({"language":"en","voice_id":"a"})),
        ];
        let mut outputs =
            plan_outputs(&["vi".into(), "en".into()], &profiles, Clone::clone, None).unwrap();
        let mut legacy = outputs.clone();
        retain_producers(&mut legacy);
        assert_eq!(legacy.len(), 6);
        share_render_lanes(&mut legacy, WorkflowMode::SubtitleTranslated);
        assert_eq!(legacy[1].lane, "vi");
        share_render_lanes(&mut outputs, WorkflowMode::TtsDubbed);
        assert_eq!(outputs[2].lane, "vi");
        assert_eq!(outputs[2].channel_id.as_deref(), Some("c"));
        let mut restored: Vec<ChannelOutput> = serde_json::from_value(json!(outputs)).unwrap();
        retain_producers(&mut restored);
        assert_eq!(
            restored.iter().map(|o| o.lane.as_str()).collect::<Vec<_>>(),
            ["vi", "vi--c2", "vi--c4", "vi--c5", "en"]
        );
        assert_eq!(restored[2].tts_lane, "vi");
        assert_eq!(restored[3].tts_lane, "vi");
        assert_eq!(restored[4].tts_lane, "en");
    }

    #[test]
    fn channel_language_conflicts_fail_before_sharing() {
        for language in [json!(" EN "), json!(42)] {
            let profiles = [
                ("a".into(), json!({})),
                ("b".into(), json!({"language":language})),
            ];
            let error = plan_outputs(&["vi".into()], &profiles, Clone::clone, None).unwrap_err();
            assert!(matches!(error, StoreError::InvalidInput(msg) if msg.contains("channel b")));
        }
    }

    #[test]
    fn only_unspecified_channels_inherit_the_first_language() {
        let profiles = [
            ("a".into(), json!({})),
            ("b".into(), json!({"language":"  "})),
            ("c".into(), json!({"language":null})),
            ("d".into(), json!({"language":" EN "})),
        ];
        let mut outputs =
            plan_outputs(&["vi".into(), "en".into()], &profiles, Clone::clone, None).unwrap();
        share_render_lanes(&mut outputs, WorkflowMode::TtsDubbed);
        assert!(outputs[..3]
            .iter()
            .all(|o| o.lane == "vi" && o.tts_lane == "vi"));
        assert_eq!(outputs[3].lane, "en");
        assert_eq!(outputs[3].tts_lane, "en");
    }

    #[test]
    fn output_groups_keep_explicit_language_keys_and_do_not_capture_private_settings() {
        let langs = vec!["vi".to_string(), "vi--c2".to_string()];
        let profiles = vec![
            (
                "a".into(),
                json!({"language":"vi","cookies":"private","zoom":1.1}),
            ),
            ("b".into(), json!({"language":"vi","zoom":1.3})),
        ];
        let outputs = plan_outputs(&langs, &profiles, Clone::clone, None).unwrap();
        assert_eq!(outputs[1].lane, "vi--c3");
        assert_eq!(outputs[2].lane, "vi--c2");
        assert_eq!(outputs[1].tts_lane, "vi");
        assert_eq!(outputs[2].clean_lane, "");
        assert_eq!(
            outputs[0].channel_config,
            json!({"zoom":1.1,"inpaint_engine":"auto"})
        );
        assert_eq!(
            plan_outputs(&langs[..1], &[], Clone::clone, None).unwrap()[0].lane,
            "vi"
        );
    }

    #[test]
    fn separation_failure_only_blocks_consumers_and_disabled_cleanup_skips_intermediate() {
        let langs = vec!["vi".to_string()];
        let profiles = vec![
            (
                "a".into(),
                json!({"remove_sub":false,"remove_watermark":false}),
            ),
            ("b".into(), json!({"separate_vocals":true})),
            (
                "c".into(),
                json!({"separate_vocals":true,"remove_sub":true,"remove_watermark":true}),
            ),
        ];
        let outputs = plan_outputs(
            &langs,
            &profiles,
            |cfg| json!({"remove_sub":cfg["remove_sub"].as_bool().unwrap_or(true),"remove_watermark":cfg["remove_watermark"].as_bool().unwrap_or(true)}),
            None,
        ).unwrap();
        assert_eq!(outputs[1].clean_lane, outputs[2].clean_lane);
        let lanes: Vec<_> = outputs.iter().map(|o| o.lane.clone()).collect();
        let graph = Graph {
            job: "j",
            source: "video.mp4",
            title: "title",
            source_language: "zh",
            chunks: 1,
            auto_chunks: false,
            lanes: &lanes,
            outputs: &outputs,
            mode: Some(WorkflowMode::SubtitleOnly),
            voice_id: None,
            intro_trim_seconds: 0.0,
        };
        let task = |stage, chunk, output: Option<Value>| Task {
            stage,
            chunk,
            output: output.clone(),
            lane: String::new(),
            failed: output.is_none(),
        };
        let mut tasks = [
            task(
                JobInit,
                None,
                Some(
                    json!({"kind":"source_probed","path":"video.mp4","duration_ms":1000,"size_bytes":42}),
                ),
            ),
            task(
                Watermark,
                None,
                Some(json!({"kind":"watermark_plan","regions":[]})),
            ),
            task(
                Stt,
                Some(0),
                Some(json!({"kind":"transcribed","segments":[]})),
            ),
            task(SeparateAudio, None, None),
        ];
        assert_eq!(graph.lane_result("vi", &tasks).0, "pending");
        for l in &lanes[1..] {
            assert_eq!(graph.lane_result(l, &tasks).0, "failed");
        }
        let next = graph.successors(Stt, "", Some(0), &tasks);
        assert_eq!(next.iter().filter(|t| t.stage == CleanChunk).count(), 1);
        let direct = next.iter().find(|t| t.stage == OverlayChunk).unwrap();
        assert_eq!(direct.language, "vi");
        assert!(direct.payload.get("clean_artifact_path").is_none());
        let retry = |lane: &str| RollbackRequest {
            idempotency_key: "retry".into(),
            job_id: "j".into(),
            stage: CleanChunk,
            language: lane.into(),
            known_languages: vec![],
            chunk_index: None,
            segment_index: None,
            reason: "test".into(),
        };
        assert!(graph.rollback(&retry(&lanes[0]), &tasks).is_err());
        let restart = graph.rollback(&retry(&lanes[2]), &tasks).unwrap();
        assert_eq!(restart.len(), 1);
        assert_eq!(restart[0].language, lanes[1]);
        tasks[1] = task(Watermark, None, None);
        assert!(graph.rollback(&retry(&lanes[2]), &tasks).is_err());
        assert_eq!(graph.lane_result("vi", &tasks).0, "pending");
        let next = graph.successors(Stt, "", Some(0), &tasks);
        assert_eq!(next.len(), 1);
        assert_eq!(next[0].stage, OverlayChunk);
        assert_eq!(next[0].language, "vi");
        assert!(Graph {
            outputs: &outputs[..1],
            lanes: &lanes[..1],
            ..graph
        }
        .successors(JobInit, "", None, &tasks)
        .iter()
        .all(|t| t.stage != Watermark && t.stage != SeparateAudio));
        assert!(Graph {
            mode: Some(WorkflowMode::OriginalVocals),
            ..graph
        }
        .separation(&tasks)
        .is_none());
    }

    #[test]
    fn remote_intake_is_policy_checked_and_root_is_download() {
        assert!(validate_intake(&req(
            "https://www.bilibili.com/video/BV1xx411c7mD",
            Some(WorkflowMode::SubtitleOnly)
        ))
        .is_ok());
        assert!(
            validate_intake(&req("https://www.bilibili.com/video/BV1xx411c7mD", None)).is_err()
        );
        assert!(validate_intake(&req(
            "https://www.iqiyi.com/v_123.html",
            Some(WorkflowMode::SubtitleOnly)
        ))
        .is_err());
        assert!(validate_intake(&req(
            "https://www.hongguoduanju.com/play/1",
            Some(WorkflowMode::SubtitleOnly)
        ))
        .is_err());

        let lanes = vec!["vi".to_string()];
        let graph = Graph {
            job: "remote_test",
            source: "https://www.bilibili.com/video/BV1xx411c7mD",
            title: "Remote test",
            source_language: "zh",
            chunks: 1,
            auto_chunks: false,
            lanes: &lanes,
            outputs: &[],
            mode: Some(WorkflowMode::SubtitleOnly),
            voice_id: None,
            intro_trim_seconds: 0.0,
        };
        let root = graph.root();
        assert_eq!(root.stage, Download);
        assert_eq!(
            root.payload["source_url"],
            "https://www.bilibili.com/video/BV1xx411c7mD"
        );

        let tasks = vec![Task {
            stage: Download,
            lane: String::new(),
            chunk: None,
            output: Some(json!({
                "kind": "downloaded",
                "path": "attempts/1/0/aaaa/output.mp4",
                "size_bytes": 2048
            })),
            failed: false,
        }];
        let next = graph.successors(Download, "", None, &tasks);
        assert_eq!(next.len(), 1);
        assert_eq!(next[0].stage, JobInit);
        assert_eq!(
            next[0].payload["source_artifact_path"],
            "attempts/1/0/aaaa/output.mp4"
        );
    }

    #[test]
    fn thumbnail_requires_one_known_base_and_side_failures_preserve_media() {
        let lanes = ["EN-us".to_string(), "en_GB".to_string()];
        let profiles = [
            ("a".into(), json!({"language":"EN-us"})),
            ("b".into(), json!({"language":"EN-us"})),
        ];
        let outputs = plan_outputs(&lanes, &profiles, Clone::clone, None).unwrap();
        let aliases: Vec<_> = outputs.iter().map(|o| o.lane.clone()).collect();
        let graph = Graph {
            job: "side_tasks",
            source: "local.mp4",
            title: "Local test",
            source_language: "zh",
            chunks: 1,
            auto_chunks: false,
            lanes: &lanes,
            outputs: &[],
            mode: Some(WorkflowMode::SubtitleOnly),
            voice_id: None,
            intro_trim_seconds: 0.0,
        };
        assert_eq!(graph.thumbnail_language(), "en");
        for targets in [
            vec![],
            vec!["en", "vi"],
            vec!["en", ""],
            vec!["xx"],
            vec!["en--c2"],
        ] {
            let targets: Vec<_> = targets.into_iter().map(String::from).collect();
            let case = Graph {
                lanes: &targets,
                ..graph
            };
            assert_eq!(case.thumbnail_language(), "none");
        }
        let snapshot = Graph {
            lanes: &aliases,
            outputs: &outputs,
            ..graph
        };
        assert_eq!(snapshot.thumbnail_language(), "en");
        let partial = Graph {
            outputs: &outputs[..1],
            ..snapshot
        };
        assert_eq!(partial.thumbnail_language(), "none");
        for stage in [Metadata, Thumbnail] {
            let tasks = [Task {
                stage,
                lane: String::new(),
                chunk: None,
                output: None,
                failed: true,
            }];
            assert_eq!(thumbnail_state(&tasks), "failed");
            assert_eq!(snapshot.progress(&tasks).0, JobStatus::Running);
            for lane in &aliases {
                assert_eq!(snapshot.lane_result(lane, &tasks).0, "pending");
            }
        }
    }

    #[test]
    fn side_retries_require_global_ownership_and_preserve_completed_finals() {
        let lanes = vec!["vi".to_string()];
        let graph = Graph {
            job: "j",
            source: "local.mp4",
            title: "test",
            source_language: "zh",
            chunks: 1,
            auto_chunks: false,
            lanes: &lanes,
            outputs: &[],
            mode: Some(WorkflowMode::SubtitleOnly),
            voice_id: None,
            intro_trim_seconds: 0.0,
        };
        let mut req = RollbackRequest {
            idempotency_key: "retry".into(),
            job_id: "j".into(),
            stage: Metadata,
            language: String::new(),
            known_languages: lanes.clone(),
            chunk_index: None,
            segment_index: None,
            reason: "retry".into(),
        };
        let mut tasks = vec![
            Task {
                stage: JobInit,
                lane: String::new(),
                chunk: None,
                output: Some(json!({"kind":"source_probed", "duration_ms":2000,
                    "path":"source.mp4", "size_bytes":100})),
                failed: false,
            },
            Task {
                stage: FinalConcat,
                lane: "vi".into(),
                chunk: None,
                output: Some(json!({"path":"final.mp4"})),
                failed: false,
            },
            Task {
                stage: Metadata,
                lane: String::new(),
                chunk: None,
                output: None,
                failed: true,
            },
        ];
        assert_eq!(metadata_state(&tasks), "failed");
        assert_eq!(graph.progress(&tasks).0, JobStatus::ReadyLocal);
        assert!(graph.rollback(&req, &tasks[1..]).is_err());
        req.stage = Thumbnail;
        assert!(graph.rollback(&req, &tasks).is_err());
        tasks[2].failed = false;
        assert_eq!(metadata_state(&tasks), "pending");
        assert!(graph.rollback(&req, &tasks).is_err());
        tasks[2].output = Some(json!({"kind":"metadata", "duration_ms":2000}));
        assert_eq!(metadata_state(&tasks), "done");
        for stage in [Metadata, Thumbnail] {
            req.stage = stage;
            let restart = graph.rollback(&req, &tasks).unwrap();
            assert_eq!(restart.len(), 1);
            assert_eq!(restart[0].stage, stage);
            req.language = "vi".into();
            assert!(graph.rollback(&req, &tasks).is_err());
            req.language.clear();
            req.chunk_index = Some(0);
            assert!(graph.rollback(&req, &tasks).is_err());
            req.chunk_index = None;
            req.segment_index = Some(0);
            assert!(graph.rollback(&req, &tasks).is_err());
            req.segment_index = None;
        }
        assert_eq!(graph.lane_result("vi", &tasks).1, Some("final.mp4"));
    }

    #[test]
    fn job_init_enqueues_metadata_watermark_and_render_uses_regions() {
        let lanes = vec!["vi".to_string()];
        let graph = Graph {
            job: "mw_test",
            source: "local.mp4",
            title: "Local test",
            source_language: "zh",
            chunks: 1,
            auto_chunks: false,
            lanes: &lanes,
            outputs: &[],
            mode: Some(WorkflowMode::SubtitleOnly),
            voice_id: None,
            intro_trim_seconds: 0.0,
        };
        let probe = json!({
            "kind": "source_probed",
            "duration_ms": 2000,
            "path": "attempts/1/0/a/output.mp4",
            "size_bytes": 100
        });
        let tasks = vec![Task {
            stage: JobInit,
            lane: String::new(),
            chunk: None,
            output: Some(probe),
            failed: false,
        }];
        let next = graph.successors(JobInit, "", None, &tasks);
        let mut metadata = next.iter().filter(|t| t.stage == Metadata);
        assert_eq!(metadata.next().unwrap().payload["duration_ms"], 2000);
        assert!(metadata.next().is_none());
        assert!(next.iter().any(|t| t.stage == Watermark));
        assert!(next.iter().any(|t| t.stage == AudioChunk));
        assert!(!next.iter().any(|t| t.stage == Thumbnail));
        let mut meta_tasks = tasks.clone();
        meta_tasks.push(Task {
            stage: Metadata,
            lane: String::new(),
            chunk: None,
            output: Some(json!({
                "kind": "metadata",
                "duration_ms": 2000,
                "thumbnail_url": "https://i0.hdslb.com/test.jpg",
                "source_title": "NguÃ¡Â»â€œn"
            })),
            failed: false,
        });
        let thumb_next = graph.successors(Metadata, "", None, &meta_tasks);
        assert_eq!(thumb_next.len(), 1);
        assert_eq!(thumb_next[0].stage, Thumbnail);
        assert_eq!(thumb_next[0].payload["thumbnail_language"], "vi");
        assert_eq!(
            thumb_next[0].payload["metadata_thumbnail_url"],
            "https://i0.hdslb.com/test.jpg"
        );
        assert_eq!(thumb_next[0].payload["metadata_title"], "NguÃ¡Â»â€œn");

        let mut render_tasks = tasks;
        render_tasks.push(Task {
            stage: Stt,
            lane: String::new(),
            chunk: Some(0),
            output: Some(json!({"kind": "no_speech"})),
            failed: false,
        });
        render_tasks.push(Task {
            stage: Watermark,
            lane: String::new(),
            chunk: None,
            output: None,
            failed: false,
        });
        assert!(
            graph.render("vi", 0, &render_tasks).is_none(),
            "render must wait for watermark plan"
        );
        render_tasks.last_mut().unwrap().output = Some(json!({
            "kind": "watermark_plan",
            "regions": [{"x":1,"y":2,"width":3,"height":4,"kind":"watermark"}]
        }));
        let next = graph.successors(Watermark, "", None, &render_tasks);
        assert_eq!(next.len(), 1);
        assert_eq!(next[0].stage, OverlayChunk);
        assert_eq!(next[0].payload["watermark_engine"], "auto");
        assert_eq!(next[0].payload["blur_regions"][0]["x"], 1);
    }

    #[test]
    fn translate_payload_carries_title_source_language_and_neighbor_context() {
        let lanes = vec!["vi".to_string()];
        let graph = Graph {
            job: "ctx_test",
            source: "local.mp4",
            title: "Phim thÃ¡Â»Â­",
            source_language: "zh",
            chunks: 2,
            auto_chunks: false,
            lanes: &lanes,
            outputs: &[],
            mode: Some(WorkflowMode::TtsDubbed),
            voice_id: None,
            intro_trim_seconds: 0.0,
        };
        let tasks = vec![
            Task {
                stage: Stt,
                lane: String::new(),
                chunk: Some(0),
                output: Some(json!({
                    "kind": "transcribed",
                    "segments": [
                        {"start_ms": 0, "end_ms": 1000, "text": "Ã§Â¬Â¬Ã¤Â¸â‚¬"},
                        {"start_ms": 1000, "end_ms": 2000, "text": "Ã§Â¬Â¬Ã¤ÂºÅ’"},
                        {"start_ms": 2000, "end_ms": 3000, "text": "Ã§Â¬Â¬Ã¤Â¸â€°"}
                    ]
                })),
                failed: false,
            },
            Task {
                stage: Stt,
                lane: String::new(),
                chunk: Some(1),
                output: Some(json!({
                    "kind": "transcribed",
                    "segments": [
                        {"start_ms": 3000, "end_ms": 4000, "text": "Ã§Â¬Â¬Ã¥â€ºâ€º"}
                    ]
                })),
                failed: false,
            },
            Task {
                stage: Translate,
                lane: "vi".into(),
                chunk: Some(0),
                output: Some(json!({
                    "kind": "translated",
                    "segments": [
                        {"start_ms": 0, "end_ms": 1000, "text": "CÃƒÂ¢u mÃ¡Â»â„¢t"}
                    ]
                })),
                failed: false,
            },
        ];
        let next = graph.translate("vi", 1, &tasks).unwrap();
        assert_eq!(next.payload["source_language"], "zh");
        assert_eq!(next.payload["context_title"], "Phim thÃ¡Â»Â­");
        assert_eq!(
            next.payload["context_before"],
            json!(["CÃƒÂ¢u mÃ¡Â»â„¢t", "Ã§Â¬Â¬Ã¤ÂºÅ’", "Ã§Â¬Â¬Ã¤Â¸â€°"])
        );
        assert_eq!(next.payload["context_after"], json!([]));
    }

    #[test]
    fn tts_payload_applies_job_voice_only_to_vi_or_single_lane() {
        let tasks = vec![
            Task {
                stage: JobInit,
                lane: String::new(),
                chunk: None,
                output: Some(json!({
                    "kind": "source_probed",
                    "duration_ms": 2000,
                    "path": "attempts/1/0/a/output.mp4",
                    "size_bytes": 100
                })),
                failed: false,
            },
            Task {
                stage: Translate,
                lane: "vi".into(),
                chunk: Some(0),
                output: Some(json!({
                    "kind": "translated",
                    "segments": [{"start_ms": 0, "end_ms": 1000, "text": "CÃƒÂ¢u mÃ¡Â»â„¢t"}]
                })),
                failed: false,
            },
            Task {
                stage: Translate,
                lane: "th".into(),
                chunk: Some(0),
                output: Some(json!({
                    "kind": "translated",
                    "segments": [{"start_ms": 0, "end_ms": 1000, "text": "Ã Â¸â€ºÃ Â¸Â£Ã Â¸Â°Ã Â¹â€šÃ Â¸Â¢Ã Â¸â€žÃ Â¸Â«Ã Â¸â„¢Ã Â¸Â¶Ã Â¹Ë†Ã Â¸â€¡"}]
                })),
                failed: false,
            },
        ];
        let lanes = vec!["vi".to_string(), "th".to_string()];
        let graph = Graph {
            job: "voice_multi",
            source: "local.mp4",
            title: "Voice",
            source_language: "zh",
            chunks: 1,
            auto_chunks: false,
            lanes: &lanes,
            outputs: &[],
            mode: Some(WorkflowMode::TtsDubbed),
            voice_id: Some("job-voice"),
            intro_trim_seconds: 0.0,
        };
        assert_eq!(
            graph.tts("vi", 0, &tasks).unwrap().payload["voice_id"],
            "job-voice"
        );
        assert!(graph
            .tts("th", 0, &tasks)
            .unwrap()
            .payload
            .get("voice_id")
            .is_none());

        let single = vec!["th".to_string()];
        let single_graph = Graph {
            job: "voice_single",
            source: "local.mp4",
            title: "Voice",
            source_language: "zh",
            chunks: 1,
            auto_chunks: false,
            lanes: &single,
            outputs: &[],
            mode: Some(WorkflowMode::TtsDubbed),
            voice_id: Some("job-voice"),
            intro_trim_seconds: 0.0,
        };
        assert_eq!(
            single_graph.tts("th", 0, &tasks).unwrap().payload["voice_id"],
            "job-voice"
        );
    }
}
