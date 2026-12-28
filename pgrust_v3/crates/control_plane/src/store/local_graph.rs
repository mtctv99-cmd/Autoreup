use domain::{JobStatus, PipelineStage};
use serde::Deserialize;
use serde_json::{json, Value};
use uuid::Uuid;

use super::StoreError;
use crate::{CommitRequest, CreateJobRequest, EnqueueTaskRequest, RollbackRequest, WorkflowMode};
use PipelineStage::{
    AudioChunk, Download, FinalConcat, JobInit, Metadata, OverlayChunk, Stt, Thumbnail, Translate,
    Tts, Watermark,
};

pub(super) struct Graph<'a> {
    pub job: &'a str,
    pub source: &'a str,
    pub title: &'a str,
    pub source_language: &'a str,
    pub chunks: u32,
    pub auto_chunks: bool,
    pub lanes: &'a [String],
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
    RenderedChunk {
        path: &'a str,
        // Optional diagnostic report emitted by the real renderer. Never a storage key.
        #[serde(default, rename = "cleanup")]
        _cleanup: Option<serde_json::Map<String, Value>>,
    },
    Finalized {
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
        AudioChunk | Tts => "wav",
        Thumbnail => "jpg",
        OverlayChunk | FinalConcat => "mp4",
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
                Some(bounds) => payload["auto_chunks"] == true
                    && domain::chunking::valid_automatic_boundaries(duration_ms, &bounds),
                None => payload["auto_chunks"] != true
                    && (u64::from(num_chunks)..=86_400_000).contains(&duration_ms),
            }
                && (1..=8 * 1024_u64.pow(3)).contains(&size_bytes)
                && expected.as_deref() == Some(path)
        }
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
        (OverlayChunk, Ok(Output::RenderedChunk { path, .. })) => expected.as_deref() == Some(path),
        (FinalConcat, Ok(Output::Finalized {
            path,
            full_series_path,
        })) => {
            expected.as_deref() == Some(path)
                && full_series_path.is_none_or(|series| {
                    domain::validate_relative_storage_key(series).is_ok()
                })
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
            "v1 requires a portable relative MP4 path, 1–128 chunks (0 for automatic media) and 1–8 distinct lanes".into(),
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

pub(super) fn thumbnail_state(tasks: &[Task]) -> &'static str {
    match tasks.iter().find(|t| t.stage == Thumbnail) {
        Some(task) if task.output.is_some() => "done",
        Some(task) if task.failed => "failed",
        _ => "pending",
    }
}

impl Task {
    fn path(&self) -> Option<&str> {
        self.output.as_ref()?.get("path")?.as_str()
    }
}

impl Graph<'_> {
    fn task(
        &self,
        stage: PipelineStage,
        lane: &str,
        chunk_index: Option<i32>,
        payload: Value,
    ) -> EnqueueTaskRequest {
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

    fn thumbnail(&self, tasks: &[Task]) -> Option<EnqueueTaskRequest> {
        let mut payload = self.source_payload();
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
        Some(self.task(
            Metadata,
            "",
            None,
            json!({
                "source_artifact_path": self.probe(tasks)?.1,
                "workflow_mode": self.mode,
                "source_url": self.source,
                "title": self.title,
            }),
        ))
    }

    fn watermark(&self, tasks: &[Task]) -> Option<EnqueueTaskRequest> {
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
                .find(|t| t.stage == Translate && t.lane == lane && t.chunk == Some(c))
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
            .find(|t| t.stage == Translate && t.lane == lane && t.chunk == Some(chunk))?
            .output
            .as_ref()?;
        let mut payload = json!({"transcript":transcript, "workflow_mode":self.mode,
            "start_ms":start,"end_ms":end});
        if lane == "vi" || self.lanes.len() == 1 {
            if let Some(voice_id) = self.voice_id.map(str::trim).filter(|v| !v.is_empty()) {
                payload["voice_id"] = json!(voice_id);
            }
        }
        Some(self.task(Tts, lane, Some(chunk), payload))
    }

    fn render(&self, lane: &str, chunk: i32, tasks: &[Task]) -> Option<EnqueueTaskRequest> {
        if self.mode == Some(WorkflowMode::TtsDubbed) {
            tasks
                .iter()
                .find(|t| t.stage == Tts && t.lane == lane && t.chunk == Some(chunk))?
                .output
                .as_ref()?;
        }
        let mut payload = self.source_payload();
        if self.mode.is_some() {
            let watermark = tasks
                .iter()
                .find(|t| t.stage == Watermark)?
                .output
                .as_ref()?;
            let (_, source) = self.probe(tasks)?;
            let (start, end) = self.window_from_probe(tasks, chunk)?;
            payload["source_artifact_path"] = json!(source);
            let (stage, owner) = self.caption_source(lane);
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
        Some(self.task(OverlayChunk, lane, Some(chunk), payload))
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

    fn final_task(&self, lane: &str, tasks: &[Task]) -> Option<EnqueueTaskRequest> {
        let inputs = self.ordered(OverlayChunk, lane, tasks, Task::path)?;
        let payload = if let Some(mode) = self.mode {
            let (stage, owner) = self.caption_source(lane);
            let transcripts = self.ordered(stage, owner, tasks, |task| task.output.as_ref())?;
            let mut payload = json!({"inputs": inputs, "workflow_mode": mode,
                "source_artifact_path": self.probe(tasks)?.1, "transcripts": transcripts,
                "download_speed": self.download_speed(tasks)});
            if let Some(bounds) = tasks.iter().find(|t| t.stage == JobInit)?.output.as_ref()?.get("boundaries_ms") {
                payload["boundaries_ms"] = bounds.clone();
            }
            if mode == WorkflowMode::TtsDubbed {
                payload["dubbed_audio"] =
                    json!(self.ordered(Tts, lane, tasks, |task| task.output.as_ref())?);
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
            if req.stage == Thumbnail && req.language.is_empty() {
                if let Some(task) = self.thumbnail(tasks) {
                    return Ok(vec![task]);
                }
            }
            if self.lanes.contains(&req.language) {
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
                    if let Some(restart) = (0..self.chunks as i32)
                        .map(|chunk| self.render(&req.language, chunk, tasks))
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
        } else if tasks
            .iter()
            .any(|t| t.stage != Thumbnail && t.failed && (t.lane.is_empty() || t.lane == lane))
        {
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
        let mut done = vec![0; self.chunks as usize];
        for task in tasks
            .iter()
            .filter(|t| t.stage == OverlayChunk && t.path().is_some())
        {
            if let Some(count) = task.chunk.and_then(|i| done.get_mut(i as usize)) {
                *count += 1;
            }
        }
        (
            status,
            done.iter()
                .filter(|&&count| count != self.lanes.len())
                .count() as u32,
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
        assert!(next.iter().any(|t| t.stage == Metadata));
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
                "source_title": "Nguồn"
            })),
            failed: false,
        });
        let thumb_next = graph.successors(Metadata, "", None, &meta_tasks);
        assert_eq!(thumb_next.len(), 1);
        assert_eq!(thumb_next[0].stage, Thumbnail);
        assert_eq!(
            thumb_next[0].payload["metadata_thumbnail_url"],
            "https://i0.hdslb.com/test.jpg"
        );
        assert_eq!(thumb_next[0].payload["metadata_title"], "Nguồn");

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
            title: "Phim thử",
            source_language: "zh",
            chunks: 2,
            auto_chunks: false,
            lanes: &lanes,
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
                        {"start_ms": 0, "end_ms": 1000, "text": "第一"},
                        {"start_ms": 1000, "end_ms": 2000, "text": "第二"},
                        {"start_ms": 2000, "end_ms": 3000, "text": "第三"}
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
                        {"start_ms": 3000, "end_ms": 4000, "text": "第四"}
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
                        {"start_ms": 0, "end_ms": 1000, "text": "Câu một"}
                    ]
                })),
                failed: false,
            },
        ];
        let next = graph.translate("vi", 1, &tasks).unwrap();
        assert_eq!(next.payload["source_language"], "zh");
        assert_eq!(next.payload["context_title"], "Phim thử");
        assert_eq!(
            next.payload["context_before"],
            json!(["Câu một", "第二", "第三"])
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
                    "segments": [{"start_ms": 0, "end_ms": 1000, "text": "Câu một"}]
                })),
                failed: false,
            },
            Task {
                stage: Translate,
                lane: "th".into(),
                chunk: Some(0),
                output: Some(json!({
                    "kind": "translated",
                    "segments": [{"start_ms": 0, "end_ms": 1000, "text": "ประโยคหนึ่ง"}]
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
