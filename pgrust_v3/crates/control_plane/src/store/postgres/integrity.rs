use super::{artifacts, map_err, parse_stage, PgStore};
use crate::{RollbackRequest, StoreError};
use domain::PipelineStage;
use serde_json::{json, Value};
use sqlx::{PgConnection, Postgres, Transaction};
use std::{
    fs, io,
    path::{Path, PathBuf},
};
use uuid::Uuid;

type Record = (i64, String, String, String, i64, Vec<u8>, bool);
pub(super) struct Proof {
    revision: i64,
    source: String,
    rows: Vec<Record>,
    damaged: usize,
}
async fn snapshot(db: &mut PgConnection, job: &str) -> Result<Vec<Record>, StoreError> {
    sqlx::query_as("SELECT t.id,t.stage,t.language,t.artifacts->>'path',coalesce(a.size_bytes,0),coalesce(a.sha256,''::bytea),
        coalesce(a.storage_key=t.artifacts->>'path' AND a.retention_policy='standard' AND a.deleted_at IS NULL AND a.validation_status='validated',false)
        FROM stage_tasks t LEFT JOIN stage_revisions r USING(job_id,stage,language)
        LEFT JOIN artifacts a ON a.task_id=t.id WHERE t.job_id=$1 AND t.task_revision=coalesce(r.revision,0)
        AND t.status='done' AND t.artifacts->>'path' IS NOT NULL ORDER BY t.id")
        .bind(job).fetch_all(db).await.map_err(map_err)
}
fn matches(root: &Path, row: &Record) -> io::Result<bool> {
    match artifacts::read_artifact(root, &row.3) {
        Ok((size, hash)) => Ok(size == row.4 && hash == row.5),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e),
    }
}
fn check_marker(root: &Path, id: Uuid) -> bool {
    let marker = root.join(".pgrust-volume-id");
    !id.is_nil()
        && fs::symlink_metadata(&marker)
            .is_ok_and(|m| m.is_file() && !m.is_symlink() && m.len() <= 64)
        && fs::read_to_string(marker).is_ok_and(|s| s.trim().parse::<Uuid>() == Ok(id))
}
impl PgStore {
    pub fn with_artifact_recovery(mut self, volume: Uuid, source_root: Option<PathBuf>) -> Self {
        self.volume_id = Some(volume);
        self.source_root = source_root;
        self
    }
    pub(super) fn require_configured_volume(&self) -> Result<(), StoreError> {
        if self.volume_id.is_some() {
            self.verify_volume()?;
        }
        Ok(())
    }
    pub(super) fn verify_volume(&self) -> Result<(), StoreError> {
        if self
            .artifact_root
            .as_ref()
            .zip(self.volume_id)
            .is_some_and(|(root, id)| check_marker(root, id))
        {
            Ok(())
        } else {
            Err(StoreError::Conflict(
                "artifact volume marker mismatch".into(),
            ))
        }
    }
    pub(super) async fn verify_repair(
        &self,
        tx: &mut Transaction<'_, Postgres>,
        req: &RollbackRequest,
        proof: &Proof,
    ) -> Result<(), StoreError> {
        let eligible:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM jobs j WHERE j.job_id=$1 AND j.graph_v1 AND j.edit_revision=$2 AND j.source_url=$3
            AND j.status IN ('running','waiting_retry','interrupted','ready_local') AND NOT j.draining AND NOT j.is_paused
            AND NOT EXISTS(SELECT 1 FROM control_plane_flags WHERE key='draining_all' AND value='true'::jsonb)
            AND NOT EXISTS(SELECT 1 FROM stage_tasks t LEFT JOIN stage_leases l ON t.id=l.task_id WHERE t.job_id=j.job_id AND (t.status='leased' OR l.lease_id IS NOT NULL)))")
            .bind(&req.job_id).bind(proof.revision).bind(&proof.source).fetch_one(&mut **tx).await.map_err(map_err)?;
        if !eligible || snapshot(tx, &req.job_id).await? != proof.rows {
            return Err(StoreError::Conflict(
                "job changed, drained, paused or leased".into(),
            ));
        }
        self.verify_volume()?;
        let root = self.artifact_root.clone().unwrap();
        let row = proof.rows[proof.damaged].clone();
        if !tokio::task::spawn_blocking(move || matches!(matches(&root, &row), Ok(false)))
            .await
            .unwrap_or(false)
        {
            return Err(StoreError::Conflict("damage no longer confirmed".into()));
        }
        self.verify_volume()
    }
    pub async fn artifact_integrity(&self, heal: bool) -> Result<Value, StoreError> {
        if self.volume_id.is_none() {
            return Ok(json!({"status":"disabled","issues":[]}));
        }
        if self.verify_volume().is_err() {
            return Ok(json!({"status":"mount_mismatch","issues":[]}));
        }
        let root = self.artifact_root.as_ref().unwrap();
        let jobs:Vec<(String,i64,String)>=sqlx::query_as("SELECT job_id,edit_revision,source_url FROM jobs WHERE graph_v1 AND workflow_mode IS NOT NULL AND status IN ('running','waiting_retry','interrupted','ready_local') ORDER BY job_id")
            .fetch_all(&self.pool).await.map_err(map_err)?;
        let mut issues = Vec::new();
        let mut checked = 0;
        let mut repaired = 0;
        let mut held = 0;
        for (job_id, revision, source) in jobs {
            let mut conn = self.pool.acquire().await.map_err(map_err)?;
            let rows = snapshot(&mut conn, &job_id).await?;
            drop(conn);
            if rows.is_empty() {
                continue;
            }
            checked += rows.len();
            let path = root.clone();
            let sources = self.source_root.clone();
            let input = source.clone();
            let (rows, damaged, safe) = tokio::task::spawn_blocking(move || {
                let mut safe = true;
                let mut damaged = Vec::new();
                for (i, row) in rows.iter().enumerate() {
                    if !row.6 {
                        safe = false;
                        damaged.push(i);
                        continue;
                    }
                    match matches(&path, row) {
                        Ok(true) => (),
                        Ok(false) => damaged.push(i),
                        Err(_) => {
                            safe = false;
                            damaged.push(i)
                        }
                    }
                }
                if damaged.len() == 1 {
                    let row = &rows[damaged[0]];
                    safe &= match row.1.as_str() {
                        "download" => false,
                        "job_init"
                            if input.starts_with("http://") || input.starts_with("https://") =>
                        {
                            rows.iter()
                                .any(|r| r.1 == "download" && r.4 == row.4 && r.5 == row.5)
                        }
                        "job_init" => sources.as_ref().is_some_and(|dir| {
                            artifacts::read_artifact(dir, &input)
                                .is_ok_and(|(n, sha)| n == row.4 && sha == row.5)
                        }),
                        _ => rows.iter().any(|r| r.1 == "job_init"),
                    };
                }
                (rows, damaged, safe)
            })
            .await
            .map_err(|e| StoreError::Unavailable(e.to_string()))?;
            if damaged.is_empty() {
                continue;
            }
            let i = damaged[0];
            let row = &rows[i];
            let stage = parse_stage(&row.1)?;
            let mut issue = json!({"job_id":job_id,"task_id":row.0,"stage":stage,"count":damaged.len(),"action":"report_only"});
            if heal && safe && damaged.len() == 1 && stage != PipelineStage::Download {
                let req = RollbackRequest {
                    idempotency_key: format!("repair-{}-{revision}", row.0),
                    job_id,
                    stage,
                    // Cleanup rollback regenerates every cleanup group, preserving translation/audio.
                    language: if stage == PipelineStage::CleanChunk {
                        String::new()
                    } else {
                        row.2.clone()
                    },
                    known_languages: vec![],
                    chunk_index: None,
                    segment_index: None,
                    reason: "verified missing or corrupt artifact".into(),
                };
                let proof = Proof {
                    rows,
                    damaged: i,
                    revision,
                    source,
                };
                match self.rollback_checked(req, Some(&proof)).await {
                    Ok(_) => {
                        issue["action"] = json!("requeued");
                        repaired += 1;
                    }
                    Err(StoreError::Conflict(s) | StoreError::InvalidInput(s)) => {
                        issue["hold"] = json!(s)
                    }
                    Err(e) => return Err(e),
                }
            }
            if issue["action"] != "requeued" {
                held += 1;
            }
            if issues.len() < 100 {
                issues.push(issue);
            }
        }
        let status = if self.verify_volume().is_ok() {
            "checked"
        } else {
            "mount_mismatch"
        };
        Ok(
            json!({"status":status,"checked":checked,"repaired":repaired,"held":held,"issues":issues}),
        )
    }
}
#[test]
fn marker_requires_matching_non_nil_volume() {
    let id = Uuid::new_v4();
    let root = std::env::temp_dir().join(id.to_string());
    fs::create_dir(&root).unwrap();
    let path = root.join(".pgrust-volume-id");
    assert!(!check_marker(&root, id));
    fs::write(&path, id.to_string()).unwrap();
    assert!(check_marker(&root, id));
    assert!(!check_marker(&root, Uuid::new_v4()));
    fs::write(&path, Uuid::nil().to_string()).unwrap();
    assert!(!check_marker(&root, Uuid::nil()));
    fs::remove_file(path).unwrap();
    fs::remove_dir(root).unwrap();
}
