use std::collections::BTreeSet;

use serde::{Deserialize, Serialize};
use thiserror::Error;

use crate::delivery::DeliveryState;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum TransitionError {
    #[error("invalid stage transition: {from:?} -> {to:?}")]
    InvalidStageTransition { from: StageState, to: StageState },
    #[error("invalid job transition: {from:?} -> {to:?}")]
    InvalidJobTransition { from: JobStatus, to: JobStatus },
    #[error("invalid task state transition: {from:?} -> {to:?}")]
    InvalidTaskStateTransition { from: TaskState, to: TaskState },
    #[error("invalid delivery transition: {from:?} -> {to:?}")]
    InvalidDeliveryTransition {
        from: DeliveryState,
        to: DeliveryState,
    },
    #[error("unknown pipeline stage: {0}")]
    UnknownStage(String),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PipelineStage {
    JobInit,
    Metadata,
    Download,
    Watermark,
    SeparateAudio,
    AudioChunk,
    Stt,
    CleanChunk,
    Translate,
    Tts,
    OverlayChunk,
    FinalConcat,
    Publish,
    Thumbnail,
}

pub const PIPELINE_STAGES: [PipelineStage; 14] = [
    PipelineStage::JobInit,
    PipelineStage::Metadata,
    PipelineStage::Download,
    PipelineStage::Watermark,
    PipelineStage::SeparateAudio,
    PipelineStage::AudioChunk,
    PipelineStage::Stt,
    PipelineStage::CleanChunk,
    PipelineStage::Translate,
    PipelineStage::Tts,
    PipelineStage::OverlayChunk,
    PipelineStage::FinalConcat,
    PipelineStage::Publish,
    PipelineStage::Thumbnail,
];

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum StageScope {
    Job,
    Chunk,
    Segment,
}

impl PipelineStage {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::JobInit => "job_init",
            Self::Metadata => "metadata",
            Self::Download => "download",
            Self::Watermark => "watermark",
            Self::SeparateAudio => "separate_audio",
            Self::AudioChunk => "audio_chunk",
            Self::Stt => "stt",
            Self::CleanChunk => "clean_chunk",
            Self::Translate => "translate",
            Self::Tts => "tts",
            Self::OverlayChunk => "overlay_chunk",
            Self::FinalConcat => "final_concat",
            Self::Publish => "publish",
            Self::Thumbnail => "thumbnail",
        }
    }

    pub fn parse(raw: &str) -> Result<Self, TransitionError> {
        let base = raw.split(':').next().unwrap_or(raw);
        match base {
            "job_init" => Ok(Self::JobInit),
            "metadata" => Ok(Self::Metadata),
            "download" => Ok(Self::Download),
            "watermark" => Ok(Self::Watermark),
            "separate_audio" => Ok(Self::SeparateAudio),
            "audio_chunk" => Ok(Self::AudioChunk),
            "stt" => Ok(Self::Stt),
            "clean_chunk" => Ok(Self::CleanChunk),
            "translate" => Ok(Self::Translate),
            "tts" => Ok(Self::Tts),
            "overlay_chunk" => Ok(Self::OverlayChunk),
            "final_concat" => Ok(Self::FinalConcat),
            "publish" => Ok(Self::Publish),
            "thumbnail" => Ok(Self::Thumbnail),
            other => Err(TransitionError::UnknownStage(other.to_string())),
        }
    }

    pub fn index(self) -> usize {
        PIPELINE_STAGES
            .iter()
            .position(|&s| s == self)
            .expect("all variants are in PIPELINE_STAGES")
    }

    pub fn next(self) -> Option<Self> {
        if self == Self::Publish || self == Self::Thumbnail {
            return None;
        }
        PIPELINE_STAGES.get(self.index() + 1).copied()
    }

    pub fn scope(self) -> StageScope {
        match self {
            Self::JobInit
            | Self::Metadata
            | Self::Download
            | Self::Watermark
            | Self::SeparateAudio
            | Self::AudioChunk
            | Self::FinalConcat
            | Self::Thumbnail
            | Self::Publish => StageScope::Job,
            Self::Stt | Self::CleanChunk | Self::Translate | Self::OverlayChunk => {
                StageScope::Chunk
            }
            Self::Tts => StageScope::Segment,
        }
    }

    /// True if this stage fans out independently per target language lane.
    pub fn is_language_scoped(self) -> bool {
        matches!(
            self,
            Self::CleanChunk
                | Self::Translate
                | Self::Tts
                | Self::OverlayChunk
                | Self::FinalConcat
                | Self::Publish
        )
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct LaneKey {
    pub job_id: String,
    pub stage: PipelineStage,
    pub language: String,
    pub chunk_index: Option<i32>,
    pub segment_index: Option<i32>,
}

impl LaneKey {
    pub fn new(
        job_id: impl Into<String>,
        stage: PipelineStage,
        language: impl Into<String>,
        chunk_index: Option<i32>,
        segment_index: Option<i32>,
    ) -> Self {
        let lang = if stage.is_language_scoped() {
            let l = language.into();
            if l.is_empty() && stage != PipelineStage::CleanChunk {
                "vi".to_string()
            } else {
                l
            }
        } else {
            String::new()
        };
        Self {
            job_id: job_id.into(),
            stage,
            language: lang,
            chunk_index,
            segment_index,
        }
    }

    pub fn item_key(&self) -> String {
        let mut key = self.job_id.clone();
        if let Some(c) = self.chunk_index {
            key.push_str(&format!(":c{c}"));
        }
        if let Some(s) = self.segment_index {
            key.push_str(&format!(":s{s}"));
        }
        if !self.language.is_empty() {
            key.push_str(&format!(":{}", self.language));
        }
        key
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum StageState {
    Pending,
    Running,
    Done,
    Failed,
    RetryScheduled,
    Skipped,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum JobStatus {
    Pending,
    Running,
    WaitingRetry,
    Completed,
    Failed,
    Cancelled,
    Interrupted,
    ReadyLocal,
    ReadyForUpload,
    Uploading,
    Uploaded,
    UploadFailed,
}

impl JobStatus {
    pub fn is_terminal(self) -> bool {
        matches!(
            self,
            Self::Completed
                | Self::Failed
                | Self::Cancelled
                | Self::ReadyLocal
                | Self::ReadyForUpload
                | Self::Uploading
                | Self::Uploaded
                | Self::UploadFailed
        )
    }
}

/// Forward stage transition matrix (1:1 parity with sever/core/transitions.py).
/// Done and Skipped are terminal on forward worker path; rollback uses RevisionTable.
pub fn validate_stage_transition(from: StageState, to: StageState) -> Result<(), TransitionError> {
    let allowed = match from {
        StageState::Pending => matches!(
            to,
            StageState::Running
                | StageState::Failed
                | StageState::Skipped
                | StageState::RetryScheduled
        ),
        StageState::Running => matches!(
            to,
            StageState::Done | StageState::Failed | StageState::RetryScheduled
        ),
        StageState::Failed => matches!(to, StageState::RetryScheduled | StageState::Skipped),
        StageState::RetryScheduled => {
            matches!(
                to,
                StageState::Running | StageState::Failed | StageState::Skipped
            )
        }
        StageState::Done | StageState::Skipped => false,
    };

    if allowed {
        Ok(())
    } else {
        Err(TransitionError::InvalidStageTransition { from, to })
    }
}

/// Forward job status transition matrix (1:1 parity with sever/core/transitions.py).
/// Pause is tracked via `is_paused` boolean so this matrix stays intact.
pub fn validate_job_transition(from: JobStatus, to: JobStatus) -> Result<(), TransitionError> {
    let allowed = match from {
        JobStatus::Pending => matches!(
            to,
            JobStatus::Running
                | JobStatus::Cancelled
                | JobStatus::ReadyForUpload
                | JobStatus::Uploading
                | JobStatus::Failed
        ),
        JobStatus::Running => matches!(
            to,
            JobStatus::WaitingRetry
                | JobStatus::Completed
                | JobStatus::Failed
                | JobStatus::Cancelled
                | JobStatus::Interrupted
                | JobStatus::ReadyForUpload
        ),
        JobStatus::WaitingRetry => matches!(
            to,
            JobStatus::Running
                | JobStatus::Failed
                | JobStatus::Cancelled
                | JobStatus::ReadyForUpload
        ),
        JobStatus::Interrupted => matches!(
            to,
            JobStatus::Running
                | JobStatus::WaitingRetry
                | JobStatus::Failed
                | JobStatus::Cancelled
                | JobStatus::ReadyForUpload
        ),
        JobStatus::ReadyForUpload => {
            matches!(to, JobStatus::Uploading | JobStatus::Cancelled)
        }
        JobStatus::Uploading => matches!(to, JobStatus::Uploaded | JobStatus::UploadFailed),
        JobStatus::UploadFailed => matches!(to, JobStatus::Uploading | JobStatus::Uploaded),
        JobStatus::Completed
        | JobStatus::Failed
        | JobStatus::Cancelled
        | JobStatus::Uploaded
        | JobStatus::ReadyLocal => false,
    };

    if allowed {
        Ok(())
    } else {
        Err(TransitionError::InvalidJobTransition { from, to })
    }
}

/// Durable task execution states (`CONTRACTS.md`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskState {
    Waiting,
    Ready,
    Leased,
    Running,
    Committing,
    Succeeded,
    RetryWait,
    Failed,
    Cancelled,
}

impl TaskState {
    pub fn is_terminal(self) -> bool {
        matches!(self, Self::Succeeded | Self::Failed | Self::Cancelled)
    }

    pub fn from_db_status(status: &str) -> Option<Self> {
        match status {
            "waiting" => Some(Self::Waiting),
            "pending" | "ready" => Some(Self::Ready),
            "leased" => Some(Self::Leased),
            "running" => Some(Self::Running),
            "committing" => Some(Self::Committing),
            "done" | "succeeded" => Some(Self::Succeeded),
            "retry_wait" => Some(Self::RetryWait),
            "failed" | "dead_letter" => Some(Self::Failed),
            "cancelled" => Some(Self::Cancelled),
            _ => None,
        }
    }
}

pub fn validate_task_state_transition(
    from: TaskState,
    to: TaskState,
) -> Result<(), TransitionError> {
    let allowed = match from {
        TaskState::Waiting => matches!(to, TaskState::Ready | TaskState::Cancelled),
        TaskState::Ready => matches!(to, TaskState::Leased | TaskState::Cancelled),
        TaskState::Leased => matches!(
            to,
            TaskState::Running
                | TaskState::Committing
                | TaskState::Succeeded
                | TaskState::RetryWait
                | TaskState::Failed
                | TaskState::Cancelled
        ),
        TaskState::Running => matches!(
            to,
            TaskState::Committing
                | TaskState::Succeeded
                | TaskState::RetryWait
                | TaskState::Failed
                | TaskState::Cancelled
        ),
        TaskState::Committing => matches!(
            to,
            TaskState::Succeeded | TaskState::RetryWait | TaskState::Failed | TaskState::Cancelled
        ),
        TaskState::RetryWait => matches!(
            to,
            TaskState::Ready | TaskState::Failed | TaskState::Cancelled
        ),
        TaskState::Succeeded | TaskState::Failed | TaskState::Cancelled => false,
    };
    if allowed {
        Ok(())
    } else {
        Err(TransitionError::InvalidTaskStateTransition { from, to })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AudioMode {
    TtsDubbed,
    SubtitleOnly,
    OriginalVocals,
}

impl AudioMode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::TtsDubbed => "tts_dubbed",
            Self::SubtitleOnly => "subtitle_only",
            Self::OriginalVocals => "original_vocals",
        }
    }

    pub fn requires_tts(self) -> bool {
        matches!(self, Self::TtsDubbed)
    }

    pub fn requires_demucs(self) -> bool {
        matches!(self, Self::OriginalVocals)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SubtitlePolicy {
    Boxblur,
    Keep,
}

impl SubtitlePolicy {
    pub fn for_platform(platform: &str) -> Self {
        if platform.eq_ignore_ascii_case("youtube") {
            Self::Boxblur
        } else {
            Self::Keep
        }
    }
}

/// Explicit barrier keyed by expected task/item IDs and frozen expansion generation.
/// Never relies on count alone (prevents premature fan-in on duplicate/missing chunks).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BarrierSpec {
    pub generation: u64,
    pub frozen: bool,
    pub expected_ids: BTreeSet<String>,
    pub completed_ids: BTreeSet<String>,
}

impl BarrierSpec {
    pub fn new(generation: u64) -> Self {
        Self {
            generation,
            frozen: false,
            expected_ids: BTreeSet::new(),
            completed_ids: BTreeSet::new(),
        }
    }

    pub fn register_expected(&mut self, id: impl Into<String>) -> bool {
        if self.frozen {
            return false;
        }
        self.expected_ids.insert(id.into());
        true
    }

    pub fn freeze(&mut self) {
        self.frozen = true;
    }

    pub fn mark_completed(&mut self, id: &str, generation: u64) -> bool {
        if generation != self.generation || !self.expected_ids.contains(id) {
            return false;
        }
        self.completed_ids.insert(id.to_string())
    }

    pub fn missing_ids(&self) -> Vec<String> {
        self.expected_ids
            .difference(&self.completed_ids)
            .cloned()
            .collect()
    }

    pub fn is_satisfied(&self) -> bool {
        self.frozen
            && !self.expected_ids.is_empty()
            && self.expected_ids.is_subset(&self.completed_ids)
    }
}
