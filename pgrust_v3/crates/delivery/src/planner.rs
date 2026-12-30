use domain::delivery::{DeliveryState, PublishIntentKey};
use serde::{Deserialize, Serialize};
use sqlx::{PgPool, Postgres, Row, Transaction};
use thiserror::Error;

#[derive(Debug, Error)]
pub enum PlannerError {
    #[error("database error: {0}")]
    Db(#[from] sqlx::Error),
    #[error("invalid delivery request: {0}")]
    Invalid(String),
    #[error("state transition error: {0}")]
    Transition(String),
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DeliveryDestination {
    pub destination: String, // channel_id
    pub profile_id: String,
    pub platform: String,
    pub publication_intent: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SeriesContext {
    pub series_key: String,
    pub episode_number: i32,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DeliveryItemRow {
    pub delivery_id: i64,
    pub job_id: String,
    pub destination: String,
    pub profile_id: String,
    pub platform: String,
    pub series_key: Option<String>,
    pub episode_number: Option<i32>,
    pub final_revision: i64,
    pub final_artifact_key: String,
    pub intent_key: String,
    pub state: DeliveryState,
    pub external_id: Option<String>,
    pub retry_count: i32,
    #[serde(default)]
    pub publish_authorization: Option<serde_json::Value>,
}

pub(crate) fn parse_delivery_state(raw: &str) -> Result<DeliveryState, PlannerError> {
    match raw {
        "planned" => Ok(DeliveryState::Planned),
        "blocked" => Ok(DeliveryState::Blocked),
        "ready" => Ok(DeliveryState::Ready),
        "submitting" => Ok(DeliveryState::Submitting),
        "confirmed" => Ok(DeliveryState::Confirmed),
        "unknown" => Ok(DeliveryState::Unknown),
        "retry_wait" => Ok(DeliveryState::RetryWait),
        "failed" => Ok(DeliveryState::Failed),
        "cancelled" => Ok(DeliveryState::Cancelled),
        other => Err(PlannerError::Transition(format!(
            "unknown delivery state {other}"
        ))),
    }
}

pub(crate) fn delivery_state_str(state: DeliveryState) -> &'static str {
    match state {
        DeliveryState::Planned => "planned",
        DeliveryState::Blocked => "blocked",
        DeliveryState::Ready => "ready",
        DeliveryState::Submitting => "submitting",
        DeliveryState::Confirmed => "confirmed",
        DeliveryState::Unknown => "unknown",
        DeliveryState::RetryWait => "retry_wait",
        DeliveryState::Failed => "failed",
        DeliveryState::Cancelled => "cancelled",
    }
}

pub(crate) async fn previous_episode_confirmed(
    tx: &mut Transaction<'_, Postgres>,
    destination: &str,
    series_key: &str,
    episode_number: i32,
) -> Result<bool, sqlx::Error> {
    if episode_number <= 1 {
        return Ok(true);
    }
    let state: Option<String> = sqlx::query_scalar(
        "SELECT state FROM delivery_items \
         WHERE destination = $1 AND series_key = $2 AND episode_number = $3 \
         ORDER BY delivery_id DESC LIMIT 1 FOR SHARE",
    )
    .bind(destination)
    .bind(series_key)
    .bind(episode_number - 1)
    .fetch_optional(&mut **tx)
    .await?;
    Ok(matches!(state.as_deref(), Some("confirmed" | "cancelled")))
}

/// Plans idempotent delivery items inside a PostgreSQL transaction with series episode ordering
/// and atomic outbox insertion (`T11` intent deduplication).
pub async fn plan_delivery_items(
    pool: &PgPool,
    job_id: &str,
    final_revision: i64,
    final_artifact_key: &str,
    destinations: &[DeliveryDestination],
    series: Option<&SeriesContext>,
) -> Result<Vec<DeliveryItemRow>, PlannerError> {
    if destinations.is_empty() || final_artifact_key.trim().is_empty() {
        return Err(PlannerError::Invalid(
            "destinations and final_artifact_key must be non-empty".into(),
        ));
    }
    let mut tx = pool.begin().await?;
    let result = plan_tx(
        &mut tx,
        job_id,
        final_revision,
        final_artifact_key,
        destinations,
        series,
        false,
        None,
    )
    .await?;
    tx.commit().await?;
    Ok(result)
}

/// Record operator-review drafts only for explicitly selected and opted-in channels.
/// No worker may promote a draft as a side effect of another episode finishing.
pub async fn plan_final_for_review(
    tx: &mut Transaction<'_, Postgres>,
    job_id: &str,
    language: &str,
    revision: i64,
    key: &str,
) -> Result<(), PlannerError> {
    let rows = sqlx::query("SELECT p.profile_id,p.platform,p.config->'publish_metadata' AS publish_metadata,j.series_key,j.episode_number, coalesce(p.config->'auto_publish_enabled'='true'::jsonb,false) AS auto_publish
        FROM jobs j JOIN browser_profiles p ON j.target_channels @> jsonb_build_array(p.profile_id)
        WHERE j.job_id=$1 AND p.profile_type='upload' AND trim(p.profile_id)<>'' AND trim(p.platform)<>''
        AND p.config->'delivery_plan_enabled'='true'::jsonb AND CASE WHEN j.intake_request->'outputs' IS NULL THEN p.config->>'language'=$2
 ELSE j.intake_request->'outputs' @> jsonb_build_array(jsonb_build_object('lane',$2::text,'channel_id',p.profile_id)) END
        ORDER BY p.profile_id")
        .bind(job_id).bind(language).fetch_all(&mut **tx).await?;
    for row in rows {
        let profile: String = row.try_get("profile_id")?;
        let dest = DeliveryDestination {
            destination: profile.clone(),
            profile_id: profile,
            platform: row.try_get("platform")?,
            publication_intent: format!("review:{language}"),
        };
        let series = match (
            row.try_get::<Option<String>, _>("series_key")?,
            row.try_get::<Option<i32>, _>("episode_number")?,
        ) {
            (Some(series_key), Some(episode_number)) => Some(SeriesContext {
                series_key,
                episode_number,
            }),
            (None, None) => None,
            _ => continue,
        };
        let auto_publish: bool = row.try_get("auto_publish")?;
        let authorization = if auto_publish {
            let artifact = sqlx::query("SELECT encode(a.sha256,'hex') AS sha256,j.title FROM artifacts a JOIN stage_tasks t ON t.id=a.task_id JOIN jobs j ON j.job_id=t.job_id WHERE t.job_id=$1 AND t.stage='final_concat' AND t.task_revision=$2 AND a.storage_key=$3")
                .bind(job_id).bind(revision).bind(key).fetch_optional(&mut **tx).await?;
            let artifact = artifact.ok_or_else(|| {
                PlannerError::Invalid("auto publication requires registered final".into())
            })?;
            let title: String = artifact.try_get("title")?;
            if title.trim().is_empty() {
                return Err(PlannerError::Invalid("publication title required".into()));
            }
            let mut snapshot = serde_json::json!({"source":"profile_auto","channel_id":dest.destination,"platform":dest.platform,
                "final_artifact_key":key,"final_revision":revision,"sha256":artifact.try_get::<String,_>("sha256")?,"title":title});
            if let Some(metadata) =
                row.try_get::<Option<serde_json::Value>, _>("publish_metadata")?
            {
                let metadata: crate::approval::PublishMetadata =
                    serde_json::from_value(metadata)
                        .map_err(|e| PlannerError::Invalid(e.to_string()))?;
                metadata.apply(&mut snapshot)?;
            }
            Some(snapshot)
        } else {
            None
        };
        plan_tx(
            tx,
            job_id,
            revision,
            key,
            &[dest],
            series.as_ref(),
            !auto_publish,
            authorization,
        )
        .await?;
    }
    Ok(())
}

async fn plan_tx(
    tx: &mut Transaction<'_, Postgres>,
    job_id: &str,
    final_revision: i64,
    final_artifact_key: &str,
    destinations: &[DeliveryDestination],
    series: Option<&SeriesContext>,
    review_only: bool,
    authorization: Option<serde_json::Value>,
) -> Result<Vec<DeliveryItemRow>, PlannerError> {
    let mut out = Vec::with_capacity(destinations.len());

    for dest in destinations {
        let intent = PublishIntentKey {
            destination: dest.destination.clone(),
            final_revision: final_revision.max(0) as u64,
            publication_intent: dest.publication_intent.clone(),
        };
        let intent_key = format!("{job_id}:{}", intent.canonical());

        let ready = !review_only
            && match series {
                Some(s) => {
                    previous_episode_confirmed(
                        tx,
                        &dest.destination,
                        &s.series_key,
                        s.episode_number,
                    )
                    .await?
                }
                None => true,
            };
        let initial_state = if review_only {
            DeliveryState::Planned
        } else if ready {
            DeliveryState::Ready
        } else {
            DeliveryState::Blocked
        };
        let state_str = delivery_state_str(initial_state);

        let inserted = sqlx::query(
            "INSERT INTO delivery_items \
             (job_id, destination, profile_id, platform, series_key, episode_number, \
              final_revision, final_artifact_key, publication_intent, intent_key, state) \
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11) \
             ON CONFLICT (intent_key) DO NOTHING",
        )
        .bind(job_id)
        .bind(&dest.destination)
        .bind(&dest.profile_id)
        .bind(&dest.platform)
        .bind(series.map(|s| s.series_key.as_str()))
        .bind(series.map(|s| s.episode_number))
        .bind(final_revision)
        .bind(final_artifact_key)
        .bind(&dest.publication_intent)
        .bind(&intent_key)
        .bind(state_str)
        .execute(&mut **tx)
        .await?
        .rows_affected()
            == 1;
        // Only the newly inserted final can inherit an opt-in profile policy.
        // Replaying a final commit never authorizes a historical draft or ready item.
        if inserted {
            if let Some(mut snapshot) = authorization.clone() {
                snapshot["intent_key"] = serde_json::json!(intent_key);
                sqlx::query("INSERT INTO outbox(topic,aggregate_id,dedup_key,payload) VALUES('delivery.authorized',$1,$2,$3) ON CONFLICT(dedup_key) DO NOTHING")
                    .bind(&intent_key).bind(format!("delivery.authorized:{intent_key}"))
                    .bind(snapshot).execute(&mut **tx).await?;
            }
        }

        let row = sqlx::query(
            "SELECT delivery_id, job_id, destination, profile_id, platform, series_key, \
                    episode_number, final_revision, final_artifact_key, intent_key, state, \
                    external_id, retry_count \
             FROM delivery_items WHERE intent_key = $1",
        )
        .bind(&intent_key)
        .fetch_one(&mut **tx)
        .await?;

        let delivery_id: i64 = row.get("delivery_id");
        sqlx::query(
            "INSERT INTO outbox (topic, aggregate_id, dedup_key, payload) \
             VALUES ('delivery.planned', $1, $2, $3) ON CONFLICT (dedup_key) DO NOTHING",
        )
        .bind(delivery_id.to_string())
        .bind(format!("delivery.planned:{intent_key}"))
        .bind(serde_json::json!({
            "delivery_id": delivery_id,
            "job_id": job_id,
            "destination": dest.destination,
            "platform": dest.platform,
            "state": row.get::<String, _>("state"),
        }))
        .execute(&mut **tx)
        .await?;

        out.push(DeliveryItemRow {
            delivery_id,
            job_id: row.get("job_id"),
            destination: row.get("destination"),
            profile_id: row.get("profile_id"),
            platform: row.get("platform"),
            series_key: row.get("series_key"),
            episode_number: row.get("episode_number"),
            final_revision: row.get("final_revision"),
            final_artifact_key: row.get("final_artifact_key"),
            intent_key: row.get("intent_key"),
            state: parse_delivery_state(row.get("state"))?,
            external_id: row.get("external_id"),
            retry_count: row.get("retry_count"),
            publish_authorization: None,
        });
    }

    Ok(out)
}
