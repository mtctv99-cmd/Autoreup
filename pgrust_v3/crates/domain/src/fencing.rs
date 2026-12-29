use std::collections::HashMap;

use serde::{Deserialize, Serialize};
use thiserror::Error;
use uuid::Uuid;

use crate::state_machine::{PipelineStage, PIPELINE_STAGES};

#[derive(Debug, Error, PartialEq, Eq)]
pub enum FencingError {
    #[error("stale lease: expected {expected}, got {actual}")]
    StaleLease { expected: Uuid, actual: Uuid },
    #[error("stale fencing token: expected {expected}, got {actual}")]
    StaleFencingToken { expected: u64, actual: u64 },
    #[error("obsolete stage revision for {stage:?} ({language}): current {current}, task {task}")]
    ObsoleteRevision {
        stage: PipelineStage,
        language: String,
        current: u64,
        task: u64,
    },
}

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct RevisionKey {
    pub job_id: String,
    pub stage: PipelineStage,
    pub language: String,
}

impl RevisionKey {
    pub fn new(job_id: impl Into<String>, stage: PipelineStage, language: impl AsRef<str>) -> Self {
        let lang = if stage.is_language_scoped() {
            language.as_ref().to_string()
        } else {
            String::new()
        };
        Self {
            job_id: job_id.into(),
            stage,
            language: lang,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct LeaseGuard {
    pub lease_id: Uuid,
    pub fencing_token: u64,
    pub task_revision: u64,
}

impl LeaseGuard {
    pub fn verify(
        &self,
        provided_lease_id: Uuid,
        provided_fencing_token: u64,
        current_stage_revision: u64,
        stage: PipelineStage,
        language: &str,
    ) -> Result<(), FencingError> {
        if self.lease_id != provided_lease_id {
            return Err(FencingError::StaleLease {
                expected: self.lease_id,
                actual: provided_lease_id,
            });
        }
        if self.fencing_token != provided_fencing_token {
            return Err(FencingError::StaleFencingToken {
                expected: self.fencing_token,
                actual: provided_fencing_token,
            });
        }
        if self.task_revision != current_stage_revision {
            return Err(FencingError::ObsoleteRevision {
                stage,
                language: language.to_string(),
                current: current_stage_revision,
                task: self.task_revision,
            });
        }
        Ok(())
    }
}

/// Returns stages affected by rolling back `target_stage` (inclusive).
pub fn downstream_stages_for_rollback(target_stage: PipelineStage) -> Vec<PipelineStage> {
    // This branch forks at JobInit and never feeds media or publishing.
    match target_stage {
        PipelineStage::Metadata => return vec![PipelineStage::Metadata, PipelineStage::Thumbnail],
        PipelineStage::Thumbnail => return vec![PipelineStage::Thumbnail],
        _ => {}
    }
    PIPELINE_STAGES
        .iter()
        .copied()
        .filter(|s| {
            if target_stage == PipelineStage::SeparateAudio {
                matches!(
                    s,
                    PipelineStage::SeparateAudio
                        | PipelineStage::FinalConcat
                        | PipelineStage::Publish
                )
            } else if *s == PipelineStage::SeparateAudio {
                matches!(
                    target_stage,
                    PipelineStage::JobInit | PipelineStage::Download
                )
            } else if target_stage == PipelineStage::CleanChunk {
                matches!(
                    s,
                    PipelineStage::CleanChunk
                        | PipelineStage::OverlayChunk
                        | PipelineStage::FinalConcat
                        | PipelineStage::Publish
                )
            } else if *s == PipelineStage::Thumbnail {
                target_stage == PipelineStage::JobInit
            } else {
                s.index() >= target_stage.index()
            }
        })
        .collect()
}

/// Tracks independent revisions per `(job_id, stage, language)` so rolling back
/// `tts:en` does NOT invalidate `overlay_chunk:vi` or `thumbnail`.
#[derive(Debug, Default, Clone)]
pub struct RevisionTable {
    revisions: HashMap<RevisionKey, u64>,
}

impl RevisionTable {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn current(&self, job_id: &str, stage: PipelineStage, language: &str) -> u64 {
        let key = RevisionKey::new(job_id, stage, language);
        self.revisions.get(&key).copied().unwrap_or(0)
    }

    /// Bumps revision for `target_stage` and all downstream stages.
    /// - If `target_stage` is language-scoped and `language` is non-empty,
    ///   only that language lane's revisions are bumped.
    /// - If `target_stage` is shared (e.g. `stt` or `audio_chunk`), all provided
    ///   `known_languages` have their downstream language-scoped stages bumped.
    pub fn bump_rollback(
        &mut self,
        job_id: &str,
        target_stage: PipelineStage,
        language: &str,
        known_languages: &[String],
    ) -> Vec<(RevisionKey, u64)> {
        let mut bumped = Vec::new();
        for stage in downstream_stages_for_rollback(target_stage) {
            if stage.is_language_scoped() {
                if target_stage.is_language_scoped() && !language.is_empty() {
                    let key = RevisionKey::new(job_id, stage, language);
                    let next = self.revisions.get(&key).copied().unwrap_or(0) + 1;
                    self.revisions.insert(key.clone(), next);
                    bumped.push((key, next));
                } else {
                    for lang in known_languages {
                        let key = RevisionKey::new(job_id, stage, lang);
                        let next = self.revisions.get(&key).copied().unwrap_or(0) + 1;
                        self.revisions.insert(key.clone(), next);
                        bumped.push((key, next));
                    }
                }
            } else {
                let key = RevisionKey::new(job_id, stage, "");
                let next = self.revisions.get(&key).copied().unwrap_or(0) + 1;
                self.revisions.insert(key.clone(), next);
                bumped.push((key, next));
            }
        }
        bumped
    }
}

#[test]
fn side_retries_only_bump_global_side_revisions() {
    use PipelineStage::{Metadata, Thumbnail};
    let mut table = RevisionTable::default();
    assert_eq!(
        table.bump_rollback("j", Metadata, "", &["vi".into()]),
        vec![
            (RevisionKey::new("j", Metadata, ""), 1),
            (RevisionKey::new("j", Thumbnail, ""), 1),
        ]
    );
    assert_eq!(
        table.bump_rollback("j", Thumbnail, "", &["vi".into()]),
        vec![(RevisionKey::new("j", Thumbnail, ""), 2)]
    );
}
