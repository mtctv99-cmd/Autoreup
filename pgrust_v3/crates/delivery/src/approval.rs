//! Exact operator approval of a current registered final. No historical queue sweep.
use crate::planner::{previous_episode_confirmed, PlannerError};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sqlx::{PgPool, Row};

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ApproveDelivery {
    pub delivery_id: i64,
    pub intent_key: String,
    pub final_revision: i64,
    pub final_artifact_key: String,
    pub sha256: String,
    #[serde(default)]
    pub metadata: Option<PublishMetadata>,
}
/// Optional legacy gateway metadata. Account identity always comes from the delivery.
#[derive(Debug, Clone, Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PublishMetadata {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub caption: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tags: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub publish_mode: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub scheduled_time: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub thumbnail_path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub thumbnail_sha256: Option<String>,
}
impl PublishMetadata {
    pub(crate) fn apply(&self, snapshot: &mut Value) -> Result<(), PlannerError> {
        if self.title.as_ref().is_some_and(|t| t.trim().is_empty())
            || self
                .publish_mode
                .as_deref()
                .is_some_and(|m| !matches!(m, "schedule" | "immediately"))
            || self.thumbnail_path.is_some() != self.thumbnail_sha256.is_some()
        {
            return Err(PlannerError::Invalid("invalid publication metadata".into()));
        }
        for (key, value) in serde_json::to_value(self)
            .map_err(|e| PlannerError::Invalid(e.to_string()))?
            .as_object()
            .unwrap()
        {
            snapshot[key] = value.clone();
        }
        Ok(())
    }
}
impl ApproveDelivery {
    pub fn validate(&self) -> Result<(), PlannerError> {
        if self.delivery_id <= 0
            || self.final_revision < 0
            || self.intent_key.trim().is_empty()
            || self.final_artifact_key.trim().is_empty()
            || self.sha256.len() != 64
            || !self.sha256.bytes().all(|b| b.is_ascii_hexdigit())
        {
            return Err(PlannerError::Invalid(
                "exact delivery, intent, revision, artifact and SHA-256 required".into(),
            ));
        }
        Ok(())
    }
}

/// Change only the future draft policy. Never backfill completed jobs or convert an auto profile.
pub async fn manual_drafts(
    pool: &PgPool,
    profile_id: &str,
    enabled: Option<bool>,
) -> Result<Value, PlannerError> {
    if profile_id.trim().is_empty() {
        return Err(PlannerError::Invalid("profile required".into()));
    }
    let mut tx = pool.begin().await?;
    let config: Value = sqlx::query_scalar(
        "SELECT config FROM browser_profiles WHERE profile_id=$1 AND profile_type='upload'
         AND platform IN ('youtube','tiktok','facebook') FOR UPDATE",
    )
    .bind(profile_id)
    .fetch_optional(&mut *tx)
    .await?
    .ok_or_else(|| PlannerError::Invalid("upload profile unavailable".into()))?;
    let flag = |key: &str| match config.get(key) {
        None if config.is_object() => Ok(false),
        Some(Value::Bool(value)) => Ok(*value),
        _ => Err(PlannerError::Invalid("invalid profile policy".into())),
    };
    let auto = flag("auto_publish_enabled")?;
    let current = flag("delivery_plan_enabled")?;
    if let Some(value) = enabled {
        if auto {
            return Err(PlannerError::Transition(
                "automatic publishing already enabled".into(),
            ));
        }
        sqlx::query(
            "UPDATE browser_profiles SET config=config || jsonb_build_object(
            'delivery_plan_enabled',$2::boolean,'auto_publish_enabled',false),updated_at=now()
            WHERE profile_id=$1",
        )
        .bind(profile_id)
        .bind(value)
        .execute(&mut *tx)
        .await?;
    }
    tx.commit().await?;
    Ok(
        json!({"profile_id":profile_id,"delivery_plan_enabled":enabled.unwrap_or(current),"auto_publish_enabled":auto}),
    )
}

/// Called behind the existing operator HTTP middleware. Approval and audit commit atomically.
pub async fn review_action(
    pool: &PgPool,
    approval: Option<ApproveDelivery>,
) -> Result<Value, PlannerError> {
    let Some(req) = approval else {
        let rows = sqlx::query("SELECT d.delivery_id,d.job_id,d.destination,d.profile_id,d.platform,d.intent_key,d.final_revision,d.final_artifact_key,j.title,encode(a.sha256,'hex') AS sha256 FROM delivery_items d JOIN jobs j USING(job_id) LEFT JOIN v_current_artifacts a ON a.job_id=d.job_id AND a.stage='final_concat' AND a.task_revision=d.final_revision AND a.storage_key=d.final_artifact_key WHERE d.state='planned' ORDER BY d.delivery_id LIMIT 500")
            .fetch_all(pool).await?;
        let items: Vec<Value> = rows.iter().map(|r| json!({
            "delivery_id":r.get::<i64,_>("delivery_id"), "job_id":r.get::<String,_>("job_id"),
            "destination":r.get::<String,_>("destination"), "profile_id":r.get::<String,_>("profile_id"),
            "platform":r.get::<String,_>("platform"), "intent_key":r.get::<String,_>("intent_key"),
            "final_revision":r.get::<i64,_>("final_revision"), "final_artifact_key":r.get::<String,_>("final_artifact_key"),
            "sha256":r.get::<Option<String>,_>("sha256"), "title":r.get::<Option<String>,_>("title"), "state":"planned"
        })).collect();
        return Ok(json!({"items":items,"limit":500}));
    };
    req.validate()?;
    let mut tx = pool.begin().await?;
    sqlx::query("SELECT pg_advisory_xact_lock_shared(712190001)")
        .execute(&mut *tx)
        .await?;
    let job: Option<String> =
        sqlx::query_scalar("SELECT job_id FROM delivery_items WHERE delivery_id=$1")
            .bind(req.delivery_id)
            .fetch_optional(&mut *tx)
            .await?;
    let job = job.ok_or_else(|| PlannerError::Invalid("delivery does not exist".into()))?;
    let job_row = sqlx::query("SELECT status,title FROM jobs WHERE job_id=$1 FOR SHARE")
        .bind(&job)
        .fetch_one(&mut *tx)
        .await?;
    let status: String = job_row.try_get("status")?;
    let title: String = job_row.try_get("title")?;
    if title.trim().is_empty() {
        return Err(PlannerError::Invalid("publication title required".into()));
    }
    if matches!(status.as_str(), "cancelled" | "failed") {
        return Err(PlannerError::Transition("job cannot publish".into()));
    }
    let row = sqlx::query("SELECT d.*,encode(a.sha256,'hex') AS artifact_sha256 FROM delivery_items d LEFT JOIN v_current_artifacts a ON a.job_id=d.job_id AND a.stage='final_concat' AND a.task_revision=d.final_revision AND a.storage_key=d.final_artifact_key WHERE d.delivery_id=$1 FOR UPDATE OF d")
        .bind(req.delivery_id).fetch_one(&mut *tx).await?;
    let state: String = row.try_get("state")?;
    let hash: Option<String> = row.try_get("artifact_sha256")?;
    if row.try_get::<String, _>("intent_key")? != req.intent_key
        || row.try_get::<i64, _>("final_revision")? != req.final_revision
        || row.try_get::<String, _>("final_artifact_key")? != req.final_artifact_key
        || hash.as_deref() != Some(req.sha256.to_ascii_lowercase().as_str())
    {
        return Err(PlannerError::Transition(
            "approval snapshot is stale or final is not registered/current".into(),
        ));
    }
    if state != "planned" {
        let audited: bool =
            sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM outbox WHERE dedup_key=$1)")
                .bind(format!("delivery.approved:{}", req.intent_key))
                .fetch_one(&mut *tx)
                .await?;
        if !audited
            || !matches!(
                state.as_str(),
                "ready" | "blocked" | "submitting" | "unknown" | "retry_wait" | "confirmed"
            )
        {
            return Err(PlannerError::Transition(
                "delivery is not awaiting approval".into(),
            ));
        }
        tx.commit().await?;
        return Ok(json!({"delivery_id":req.delivery_id,"state":state,"replayed":true}));
    }
    let destination: String = row.try_get("destination")?;
    let profile: String = row.try_get("profile_id")?;
    let platform: String = row.try_get("platform")?;
    let eligible: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM browser_profiles WHERE profile_id=$1 AND platform=$2 AND profile_type='upload')")
        .bind(&profile).bind(&platform).fetch_one(&mut *tx).await?;
    if destination != profile
        || !eligible
        || !matches!(platform.as_str(), "youtube" | "tiktok" | "facebook")
    {
        return Err(PlannerError::Transition(
            "explicit upload target is unavailable".into(),
        ));
    }
    let ready = match (
        row.try_get::<Option<String>, _>("series_key")?,
        row.try_get::<Option<i32>, _>("episode_number")?,
    ) {
        (Some(series), Some(episode)) => {
            previous_episode_confirmed(&mut tx, &destination, &series, episode).await?
        }
        (None, None) => true,
        _ => return Err(PlannerError::Invalid("incomplete series identity".into())),
    };
    let next = if ready { "ready" } else { "blocked" };
    sqlx::query("UPDATE delivery_items SET state=$2,updated_at=clock_timestamp() WHERE delivery_id=$1 AND state='planned'")
        .bind(req.delivery_id).bind(next).execute(&mut *tx).await?;
    sqlx::query("INSERT INTO outbox(topic,aggregate_id,dedup_key,payload) VALUES('delivery.approved',$1,$2,$3) ON CONFLICT(dedup_key) DO NOTHING")
        .bind(req.delivery_id.to_string()).bind(format!("delivery.approved:{}",req.intent_key))
        .bind(json!({"approval":req,"actor_role":"operator","state":next})).execute(&mut *tx).await?;
    let mut snapshot = json!({"source":"operator","intent_key":req.intent_key,"channel_id":destination,"platform":platform,
        "final_artifact_key":req.final_artifact_key,"final_revision":req.final_revision,"sha256":req.sha256.to_ascii_lowercase(),"title":title});
    if let Some(metadata) = &req.metadata {
        metadata.apply(&mut snapshot)?;
    }
    sqlx::query("INSERT INTO outbox(topic,aggregate_id,dedup_key,payload) VALUES('delivery.authorized',$1,$2,$3) ON CONFLICT(dedup_key) DO NOTHING")
        .bind(&req.intent_key).bind(format!("delivery.authorized:{}",req.intent_key)).bind(snapshot).execute(&mut *tx).await?;
    tx.commit().await?;
    Ok(json!({"delivery_id":req.delivery_id,"state":next,"replayed":false}))
}

/// Check the same approval pair when polling and locking the delivery (alias d).
pub const OPERATOR_AUTHORIZED_SQL: &str = r#"EXISTS (
    SELECT 1 FROM outbox a JOIN outbox audit ON audit.dedup_key='delivery.approved:'||d.intent_key
    WHERE a.dedup_key='delivery.authorized:'||d.intent_key AND a.topic='delivery.authorized'
      AND a.aggregate_id=d.intent_key AND audit.topic='delivery.approved'
      AND audit.aggregate_id=d.delivery_id::text AND audit.payload->>'actor_role'='operator'
      AND d.destination=d.profile_id
      AND a.payload @> jsonb_build_object('source','operator','intent_key',d.intent_key,
          'final_revision',d.final_revision,'channel_id',d.profile_id,'platform',d.platform,
          'final_artifact_key',d.final_artifact_key)
      AND audit.payload->'approval' @> jsonb_build_object('delivery_id',d.delivery_id,
          'intent_key',d.intent_key,'final_revision',d.final_revision,'final_artifact_key',d.final_artifact_key)
      AND lower(audit.payload->'approval'->>'sha256')=a.payload->>'sha256'
      AND a.payload->>'sha256' ~ '^[0-9a-f]{64}$'
)"#;

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_snapshot_required() {
        let mut req = ApproveDelivery {
            delivery_id: 1,
            intent_key: "i".into(),
            final_revision: 0,
            final_artifact_key: "f.mp4".into(),
            sha256: "ab".repeat(32),
            metadata: None,
        };
        assert!(req.validate().is_ok());
        req.sha256 = "x".repeat(64);
        assert!(req.validate().is_err());
        assert!(serde_json::from_value::<ApproveDelivery>(
            json!({"delivery_id":1,"approve_all":true})
        )
        .is_err());
    }
}
