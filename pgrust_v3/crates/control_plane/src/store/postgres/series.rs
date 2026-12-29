use std::collections::HashSet;

use domain::PipelineStage;
use serde_json::{json, Value};
use sqlx::{Postgres, Row, Transaction};

use super::{map_err, PgStore};
use crate::StoreError;

fn series_output_key(series_key: &str, language: &str) -> Option<String> {
    if series_key.is_empty() || series_key.contains('/') {
        return None;
    }
    let suffix = if language == "vi" {
        String::new()
    } else {
        format!("_{language}")
    };
    let key = format!("series/{series_key}/{series_key}_full_series{suffix}.mp4");
    domain::validate_relative_storage_key(&key).ok()?;
    Some(key)
}

fn series_gate_key(series_key: &str, language: &str) -> String {
    format!("sf-final:{series_key}:{language}")
}

pub(super) fn parse_excluded_episodes(config: &Value) -> HashSet<i32> {
    let mut out = HashSet::new();
    let Some(items) = config.get("excluded_episodes").and_then(Value::as_array) else {
        return out;
    };
    for item in items {
        let parsed = match item {
            Value::Number(number) => number.as_i64().and_then(|value| i32::try_from(value).ok()),
            Value::String(text) if !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit()) => {
                text.parse::<i32>().ok()
            }
            _ => None,
        };
        if let Some(number) = parsed.filter(|number| *number >= 0) {
            out.insert(number);
        }
    }
    out
}

fn episodes_contiguous(nums: &[i32], excluded: &HashSet<i32>) -> bool {
    let mut sorted = nums.to_vec();
    sorted.sort_unstable();
    let Some(&max) = sorted.last() else {
        return false;
    };
    if max < 1 || max as usize > nums.len() + excluded.len() {
        return false;
    }
    let expected: Vec<i32> = (1..=max)
        .filter(|number| !excluded.contains(number))
        .collect();
    sorted == expected
}

// Producer references can change between episodes without changing the final render.
fn final_profile(output: &Value) -> Value {
    let mut profile = output.clone();
    if let Some(fields) = profile.as_object_mut() {
        fields.remove("overlay_lane");
        fields.remove("clean_lane");
        fields.remove("tts_lane");
    }
    profile
}

// An empty set denotes a legacy job. None rejects an invalid snapshot.
fn membership(outputs: &Value, lane: &str) -> Option<Vec<(String, Option<String>)>> {
    let outputs = outputs.as_array()?;
    let mut owners: Vec<(String, Option<String>)> = Vec::new();
    for output in outputs {
        if output.get("lane")?.as_str()? != lane {
            continue;
        }
        let target = output.get("target_language")?.as_str()?;
        let channel = match output.get("channel_id")? {
            Value::Null => None,
            Value::String(id) if !id.trim().is_empty() => Some(id.clone()),
            _ => return None,
        };
        if target.trim().is_empty()
            || owners
                .iter()
                .any(|(lang, id)| lang != target || id == &channel)
        {
            return None;
        }
        owners.push((target.to_owned(), channel));
    }
    owners.sort_unstable();
    (outputs.is_empty() || !owners.is_empty()).then_some(owners)
}

impl PgStore {
    pub(super) async fn lock_series_tx(
        tx: &mut Transaction<'_, Postgres>,
        key: &str,
    ) -> Result<(), StoreError> {
        sqlx::query("SELECT pg_advisory_xact_lock(hashtext($1))")
            .bind(format!("sf-plan:{key}"))
            .execute(&mut **tx)
            .await
            .map_err(map_err)?;
        Ok(())
    }

    pub(super) async fn clear_series_tx(
        tx: &mut Transaction<'_, Postgres>,
        key: &str,
    ) -> Result<(), StoreError> {
        sqlx::query("UPDATE job_language_states l SET full_series_rel_path=NULL, updated_at=now() FROM jobs j WHERE j.job_id=l.job_id AND j.series_key=$1 AND j.episode_number IS NOT NULL AND l.full_series_rel_path IS NOT NULL")
            .bind(key).execute(&mut **tx).await.map_err(map_err)?;
        sqlx::query("UPDATE series SET full_series_artifact_key=NULL, config=CASE WHEN config->>'status'='ready' THEN config || jsonb_build_object('status','queued') ELSE config END, updated_at=now() WHERE series_key=$1 AND content_type='short_film'")
            .bind(key).execute(&mut **tx).await.map_err(map_err)?;
        Ok(())
    }

    pub(super) async fn series_config_tx(
        tx: &mut Transaction<'_, Postgres>,
        key: &str,
    ) -> Result<Option<Value>, StoreError> {
        Self::lock_series_tx(tx, key).await?;
        sqlx::query_scalar("SELECT config FROM series WHERE series_key=$1 AND content_type='short_film' FOR UPDATE")
            .bind(key).fetch_optional(&mut **tx).await.map_err(map_err)
    }

    pub(super) async fn series_sharing_tx(
        tx: &mut Transaction<'_, Postgres>,
        key: &str,
    ) -> Result<bool, StoreError> {
        let config = Self::series_config_tx(tx, key).await?;
        let episodes_only = config.is_some();
        let excluded = parse_excluded_episodes(&config.unwrap_or_default());
        // Replay only in memory. Preserve separate equivalent producers from older plans.
        let rows = sqlx::query("SELECT episode_number, workflow_mode, intake_request->'outputs' AS outputs FROM jobs WHERE series_key = $1 AND (NOT $2 OR episode_number IS NOT NULL) AND intake_request->'outputs' IS NOT NULL")
            .bind(key).bind(episodes_only).fetch_all(&mut **tx).await.map_err(map_err)?;
        for row in rows {
            if row
                .try_get::<Option<i32>, _>("episode_number")
                .map_err(map_err)?
                .is_some_and(|n| excluded.contains(&n))
            {
                continue;
            }
            let Some(mode) = super::graph::GraphJob::mode_from_row(&row)? else {
                continue;
            };
            let mut outputs = row
                .try_get::<sqlx::types::Json<Vec<super::local_graph::ChannelOutput>>, _>("outputs")
                .map_err(map_err)?
                .0;
            let lanes: Vec<_> = outputs.iter().map(|o| o.lane.clone()).collect();
            super::local_graph::share_render_lanes(&mut outputs, mode);
            if outputs.iter().zip(lanes).any(|(o, lane)| o.lane != lane) {
                return Ok(false);
            }
        }
        Ok(true)
    }

    pub(super) async fn invalidate_series_tx(
        tx: &mut Transaction<'_, Postgres>,
        job: &str,
        lane: &str,
    ) -> Result<(), StoreError> {
        let key: Option<String> = sqlx::query_scalar("SELECT s.series_key FROM series s JOIN jobs j ON j.series_key=s.series_key WHERE j.job_id=$1 AND j.episode_number IS NOT NULL AND s.content_type='short_film'")
            .bind(job).fetch_optional(&mut **tx).await.map_err(map_err)?;
        let Some(key) = key else { return Ok(()) };
        Self::lock_series_tx(tx, &key).await?;
        let path: Option<String> = sqlx::query_scalar("SELECT full_series_rel_path FROM job_language_states WHERE job_id=$1 AND language=$2 AND full_series_rel_path IS NOT NULL")
            .bind(job).bind(lane).fetch_optional(&mut **tx).await.map_err(map_err)?;
        if let Some(path) = path {
            sqlx::query("UPDATE job_language_states SET full_series_rel_path=NULL, updated_at=now() WHERE language=$1 AND full_series_rel_path=$2 AND job_id IN (SELECT job_id FROM jobs WHERE series_key=$3)")
                .bind(lane).bind(&path).bind(&key).execute(&mut **tx).await.map_err(map_err)?;
            sqlx::query("UPDATE series SET full_series_artifact_key=NULL, config=CASE WHEN config->>'status'='ready' THEN config || jsonb_build_object('status','queued') ELSE config END, updated_at=now() WHERE series_key=$1 AND full_series_artifact_key=$2")
                .bind(key).bind(path).execute(&mut **tx).await.map_err(map_err)?;
        }
        Ok(())
    }

    /// Serialize `final_concat` claims per short-film series+language. Returns false when
    /// another episode's `final_concat` task for the same series+language is already leased.
    pub(super) async fn series_final_concat_gate_tx(
        tx: &mut Transaction<'_, Postgres>,
        task_id: i64,
        job_id: &str,
        stage: PipelineStage,
        language: &str,
    ) -> Result<bool, StoreError> {
        if stage != PipelineStage::FinalConcat {
            return Ok(true);
        }
        let row = sqlx::query("SELECT series_key, episode_number FROM jobs WHERE job_id = $1")
            .bind(job_id)
            .fetch_optional(&mut **tx)
            .await
            .map_err(map_err)?;
        let Some(row) = row else {
            return Ok(true);
        };
        let series_key: Option<String> = row.try_get("series_key").map_err(map_err)?;
        let episode_number: Option<i32> = row.try_get("episode_number").map_err(map_err)?;
        let Some(series_key) = series_key.filter(|key| !key.is_empty()) else {
            return Ok(true);
        };
        if episode_number.is_none() {
            return Ok(true);
        }
        let content_type: Option<String> =
            sqlx::query_scalar("SELECT content_type FROM series WHERE series_key = $1")
                .bind(&series_key)
                .fetch_optional(&mut **tx)
                .await
                .map_err(map_err)?;
        if content_type.as_deref() != Some("short_film") {
            return Ok(true);
        }
        // Claims can span multiple series. Skip a busy series instead of waiting
        // while holding other jobs and locks in the batch.
        let available: bool = sqlx::query_scalar("SELECT pg_try_advisory_xact_lock(hashtext($1))")
            .bind(format!("sf-plan:{series_key}"))
            .fetch_one(&mut **tx)
            .await
            .map_err(map_err)?;
        if !available {
            return Ok(false);
        }
        sqlx::query("SELECT pg_advisory_xact_lock(hashtext($1))")
            .bind(series_gate_key(&series_key, language))
            .execute(&mut **tx)
            .await
            .map_err(map_err)?;
        let other_leased: bool = sqlx::query_scalar(
            "SELECT EXISTS ( \
                 SELECT 1 FROM stage_tasks t JOIN jobs j ON j.job_id = t.job_id \
                 WHERE j.series_key = $1 AND j.episode_number IS NOT NULL AND t.stage = 'final_concat' \
                   AND t.language = $2 AND t.status = 'leased' AND t.id <> $3 \
             )",
        )
        .bind(&series_key)
        .bind(language)
        .bind(task_id)
        .fetch_one(&mut **tx)
        .await
        .map_err(map_err)?;
        Ok(!other_leased)
    }

    /// Readiness + payload for short-film full-series concatenation at final_concat lease time.
    pub(super) async fn series_concat_payload_tx(
        &self,
        tx: &mut Transaction<'_, Postgres>,
        job_id: &str,
        language: &str,
        lease: uuid::Uuid,
    ) -> Result<Option<Value>, StoreError> {
        Ok(
            Self::series_plan_tx(tx, job_id, language, lease, self.artifact_root.as_deref())
                .await?
                .map(|(payload, _)| payload),
        )
    }

    async fn series_plan_tx(
        tx: &mut Transaction<'_, Postgres>,
        job_id: &str,
        language: &str,
        lease: uuid::Uuid,
        root: Option<&std::path::Path>,
    ) -> Result<Option<(Value, Vec<String>)>, StoreError> {
        let current =
            sqlx::query("SELECT series_key, episode_number, status FROM jobs WHERE job_id = $1")
                .bind(job_id)
                .fetch_optional(&mut **tx)
                .await
                .map_err(map_err)?;
        let Some(current) = current else {
            return Ok(None);
        };
        let series_key: Option<String> = current.try_get("series_key").map_err(map_err)?;
        let current_episode: Option<i32> = current.try_get("episode_number").map_err(map_err)?;
        let current_status: String = current.try_get("status").map_err(map_err)?;
        let Some(series_key) = series_key.filter(|key| !key.is_empty()) else {
            return Ok(None);
        };
        let Some(current_episode) = current_episode else {
            return Ok(None);
        };
        if matches!(current_status.as_str(), "failed" | "cancelled") {
            return Ok(None);
        }

        Self::archive_plan_tx(
            tx,
            &series_key,
            language,
            lease,
            Some((job_id, current_episode)),
            root,
        )
        .await
    }

    pub(super) async fn archive_plan_tx(
        tx: &mut Transaction<'_, Postgres>,
        series_key: &str,
        language: &str,
        lease: uuid::Uuid,
        current: Option<(&str, i32)>,
        root: Option<&std::path::Path>,
    ) -> Result<Option<(Value, Vec<String>)>, StoreError> {
        let Some(config) = Self::series_config_tx(tx, series_key).await? else {
            return Ok(None);
        };
        sqlx::query("SELECT pg_advisory_xact_lock(hashtext($1))")
            .bind(series_gate_key(series_key, language))
            .execute(&mut **tx)
            .await
            .map_err(map_err)?;
        let excluded = parse_excluded_episodes(&config);
        if current.is_some_and(|(_, n)| excluded.contains(&n)) {
            return Ok(None);
        }
        if current.is_none() && sqlx::query_scalar::<_,bool>("SELECT EXISTS(SELECT 1 FROM stage_tasks t JOIN jobs j USING(job_id) WHERE j.series_key=$1 AND j.episode_number IS NOT NULL AND t.language=$2 AND t.stage='final_concat' AND t.status='leased')")
            .bind(series_key).bind(language).fetch_one(&mut **tx).await.map_err(map_err)? {return Ok(None)}

        if sqlx::query_scalar::<_,bool>("SELECT EXISTS(SELECT FROM discovery_items WHERE source_id=$1 AND (status='discovered' OR (status='queued' AND job_id IS NULL)))")
            .bind(series_key).fetch_one(&mut **tx).await.map_err(map_err)? {return Ok(None)}

        let rows = sqlx::query(
            "SELECT j.job_id, j.episode_number, j.status, j.workflow_mode, j.edit_revision, l.final_video_rel_path, \
                COALESCE(j.intake_request->'outputs','[]'::jsonb) AS outputs, l.job_id AS lane_job,
                CASE WHEN v.task_id IS NOT NULL THEN jsonb_build_array(v.task_id,v.task_revision,v.lease_id) END AS identity_json,
                jsonb_build_object('path',v.storage_key,'size_bytes',v.size_bytes,'sha256',encode(v.sha256,'hex')) AS artifact_json
             FROM (SELECT * FROM jobs WHERE series_key=$1 AND episode_number IS NOT NULL LIMIT 4097) j
             LEFT JOIN job_language_states l ON l.job_id=j.job_id AND l.language=$2
             LEFT JOIN v_current_artifacts v ON v.storage_key=l.final_video_rel_path AND v.job_id=j.job_id
                AND v.stage='final_concat' AND v.language=$2 AND EXISTS
                (SELECT FROM artifacts a WHERE a.storage_key=v.storage_key AND a.deleted_at IS NULL)
             ORDER BY j.episode_number,j.job_id",
        )
        .bind(&series_key)
        .bind(language)
        .fetch_all(&mut **tx)
        .await
        .map_err(map_err)?;

        if rows.len() > 4096 {
            return Ok(None);
        }
        let mut seen_episodes = HashSet::new();
        let mut nums = Vec::new();
        let mut episodes = Vec::new();
        let mut identities = Vec::new();
        let mut series_artifacts = Vec::new();
        let mut current_jobs = 0usize;
        let mut owner = None;
        let mut settings = None;
        let mut revisions = Vec::new();
        let mut participants = Vec::new();
        for row in rows {
            let episode_job_id: String = row.try_get("job_id").map_err(map_err)?;
            let episode_number: i32 = row.try_get("episode_number").map_err(map_err)?;
            if excluded.contains(&episode_number) {
                continue;
            }
            // A profile can move to a different ordinal after a playlist changes channels.
            // Never assemble a series from different owners just because their lane keys match.
            let outputs: Value = row.try_get("outputs").map_err(map_err)?;
            let Some(group) = membership(&outputs, language) else {
                return Ok(None);
            };
            if owner.as_ref().is_some_and(|previous| previous != &group)
                || row
                    .try_get::<Option<String>, _>("lane_job")
                    .map_err(map_err)?
                    .is_none()
            {
                return Ok(None);
            }
            let mode: Option<String> = row.try_get("workflow_mode").map_err(map_err)?;
            let mut profiles: Vec<_> = outputs
                .as_array()
                .unwrap()
                .iter()
                .filter(|o| o["lane"] == language)
                .map(final_profile)
                .collect();
            profiles.sort_by_key(|o| o["channel_id"].to_string());
            let digest = hex::encode(<sha2::Sha256 as sha2::Digest>::digest(
                json!([mode, profiles]).to_string().as_bytes(),
            ));
            if settings.as_ref().is_some_and(|old| old != &digest) {
                return Ok(None);
            }
            settings = Some(digest);
            revisions.push(row.try_get::<i64, _>("edit_revision").map_err(map_err)?);
            owner = Some(group);
            participants.push(episode_job_id.clone());
            if !seen_episodes.insert(episode_number) {
                return Ok(None);
            }
            let status: String = row.try_get("status").map_err(map_err)?;
            if matches!(status.as_str(), "failed" | "cancelled") {
                return Ok(None);
            }
            if current.is_some_and(|(id, _)| episode_job_id == id) {
                current_jobs += 1;
                episodes.push(json!({
                    "episode_number": episode_number,
                    "path": Value::Null,
                    "current": true,
                }));
            } else {
                let path: Option<String> = row.try_get("final_video_rel_path").map_err(map_err)?;
                let Some(path) = path.filter(|path| !path.is_empty()) else {
                    return Ok(None);
                };
                if !(current.is_none() && std::path::Path::new(&path).is_absolute())
                    && domain::validate_relative_storage_key(&path).is_err()
                {
                    return Ok(None);
                }
                let Some(identity) = row
                    .try_get::<Option<Value>, _>("identity_json")
                    .map_err(map_err)?
                else {
                    return Ok(None);
                };
                let artifact: Value = row.try_get("artifact_json").map_err(map_err)?;
                identities.push(identity);
                if let Some(root) = root {
                    if !root.join(&path).is_file() {
                        return Ok(None);
                    }
                }
                series_artifacts.push(artifact);
                episodes.push(json!({
                    "episode_number": episode_number,
                    "path": path,
                    "current": false,
                }));
            }
            nums.push(episode_number);
        }
        if nums.is_empty() || current_jobs != usize::from(current.is_some()) {
            return Ok(None);
        }
        nums.sort_unstable();
        if current.is_some_and(|(_, n)| !nums.contains(&n))
            || !episodes_contiguous(&nums, &excluded)
        {
            return Ok(None);
        }
        let Some(output_path) = series_output_key(&series_key, language) else {
            return Ok(None);
        };
        // The worker writes before commit. Never reuse a published attempt's path.
        let output_path = if current.is_none() {
            format!("series-repairs/{lease}/full.mp4")
        } else {
            format!("{}_{lease}.mp4", output_path.trim_end_matches(".mp4"))
        };
        if domain::validate_relative_storage_key(&output_path).is_err() {
            return Ok(None);
        }
        let mut exclusions: Vec<_> = excluded.into_iter().collect();
        exclusions.sort_unstable();
        Ok(Some((
            json!({
                "participants": participants,
                "owners": owner,
                "settings_digest": settings,
                "job_revisions": revisions,
                "excluded": exclusions,
                "artifact_ids": identities,
                "series_key": series_key,
                "language": language,
                "output_path": output_path,
                "episodes": episodes,
                "series_artifacts": series_artifacts,
            }),
            participants,
        )))
    }

    /// Persist the completed full-series artifact to the series row and every episode lane.
    pub(super) async fn persist_full_series_tx(
        &self,
        tx: &mut Transaction<'_, Postgres>,
        job_id: &str,
        language: &str,
        lease: uuid::Uuid,
        leased: &Value,
        full_series_path: &str,
        archive: Option<super::series_repair::Verified>,
        task_id: i64,
    ) -> Result<bool, StoreError> {
        if leased.is_null() {
            return Ok(false);
        }
        if leased["output_path"] != full_series_path {
            return Err(StoreError::InvalidInput(
                "unexpected full series path".into(),
            ));
        }
        let Some((plan, participants)) =
            Self::series_plan_tx(tx, job_id, language, lease, self.artifact_root.as_deref())
                .await?
        else {
            return Ok(false);
        };
        if &plan != leased {
            return Ok(false);
        }
        let series_key = plan["series_key"].as_str().expect("series plan key");
        if let Some(root) = self.artifact_root.as_deref() {
            let Some(output) = archive.filter(|v| v.unchanged(root, full_series_path)) else {
                return Ok(false);
            };
            // Fill the current placeholder using the episode artifact inserted by this transaction.
            let (identity,artifact):(Value,Value)=sqlx::query_as("SELECT jsonb_build_array(a.task_id,t.task_revision,a.lease_id),jsonb_build_object('path',a.storage_key,'size_bytes',a.size_bytes,'sha256',encode(a.sha256,'hex')) FROM artifacts a JOIN stage_tasks t ON t.id=a.task_id WHERE a.task_id=$1 AND a.lease_id=$2").bind(task_id).bind(lease).fetch_one(&mut **tx).await.map_err(map_err)?;
            let mut normalized = plan.clone();
            let i = participants
                .iter()
                .position(|id| id == job_id)
                .expect("current participant");
            normalized["episodes"][i]["current"] = json!(false);
            normalized["episodes"][i]["path"] = artifact["path"].clone();
            normalized["artifact_ids"]
                .as_array_mut()
                .unwrap()
                .insert(i, identity);
            normalized["series_artifacts"]
                .as_array_mut()
                .unwrap()
                .insert(i, artifact);
            sqlx::query("INSERT INTO series_archive_repairs(series_key,language,published_path,published_digest) VALUES ($1,$2,$3,$4) ON CONFLICT(series_key,language) DO UPDATE SET published_path=excluded.published_path,published_digest=excluded.published_digest,lease_id=NULL,lease_until=NULL,due_at=now(),failures=0,last_result='published'")
                .bind(series_key).bind(language).bind(full_series_path).bind(output.encode(&normalized)).execute(&mut **tx).await.map_err(map_err)?;
        }
        Self::publish_archive_tx(tx, series_key, language, &participants, full_series_path).await?;
        Ok(true)
    }

    pub(super) async fn publish_archive_tx(
        tx: &mut Transaction<'_, Postgres>,
        series_key: &str,
        language: &str,
        participants: &[String],
        full_series_path: &str,
    ) -> Result<(), StoreError> {
        sqlx::query("UPDATE series SET full_series_artifact_key=NULL WHERE series_key=$1 AND full_series_artifact_key IN (SELECT l.full_series_rel_path FROM job_language_states l JOIN jobs j USING(job_id) WHERE j.series_key=$1 AND j.episode_number IS NOT NULL AND l.language=$2)")
            .bind(series_key).bind(language).execute(&mut **tx).await.map_err(map_err)?;
        sqlx::query("UPDATE job_language_states l SET full_series_rel_path=NULL, updated_at=now() FROM jobs j WHERE j.job_id=l.job_id AND j.series_key=$1 AND j.episode_number IS NOT NULL AND l.language=$2 AND l.full_series_rel_path IS NOT NULL")
            .bind(series_key).bind(language).execute(&mut **tx).await.map_err(map_err)?;
        sqlx::query(
            "UPDATE job_language_states SET full_series_rel_path = $3, updated_at = now() \
             WHERE job_id = ANY($1) AND language = $2",
        )
        .bind(participants)
        .bind(language)
        .bind(full_series_path)
        .execute(&mut **tx)
        .await
        .map_err(map_err)?;
        sqlx::query(
            "UPDATE series \
             SET full_series_artifact_key = CASE \
                     WHEN $2 = 'vi' OR full_series_artifact_key IS NULL OR full_series_artifact_key = '' \
                     THEN $3 ELSE full_series_artifact_key END, \
                 config = jsonb_set(COALESCE(config, '{}'::jsonb), '{status}', '\"ready\"'::jsonb, true), \
                 updated_at = now() \
             WHERE series_key = $1 AND content_type = 'short_film'",
        )
        .bind(series_key)
        .bind(language)
        .bind(full_series_path)
        .execute(&mut **tx)
        .await
        .map_err(map_err)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn final_profiles_ignore_producers_but_keep_render_settings() {
        let old = json!({"lane":"vi2", "voice_id":"a", "clean_lane":"vi2",
            "tts_lane":"vi2", "channel_config":{"final_speed":1}});
        let mut new = old.clone();
        new["overlay_lane"] = json!("vi");
        new["clean_lane"] = json!("vi");
        new["tts_lane"] = json!("vi");
        assert_eq!(final_profile(&old), final_profile(&new));
        new["channel_config"]["final_speed"] = json!(2);
        assert_ne!(final_profile(&old), final_profile(&new));
    }

    #[test]
    fn excluded_episodes_parse_ints_and_digits_only() {
        let excluded = parse_excluded_episodes(&json!({
            "excluded_episodes": [2, "4", "bad", -1, 3.5, null, ""]
        }));
        assert_eq!(excluded, HashSet::from([2, 4]));
        assert!(parse_excluded_episodes(&json!({})).is_empty());
    }

    #[test]
    fn contiguous_episodes_allow_excluded_gaps_only() {
        let excluded = HashSet::from([2]);
        assert!(episodes_contiguous(&[1, 3, 4], &excluded));
        assert!(!episodes_contiguous(&[1, 2, 4], &excluded));
        assert!(!episodes_contiguous(&[1, 3], &HashSet::new()));
        assert!(episodes_contiguous(&[1, 2, 3], &HashSet::new()));
        assert!(!episodes_contiguous(&[], &excluded));
        assert!(!episodes_contiguous(&[1, 1, 2], &HashSet::new()));
    }

    #[test]
    fn output_key_uses_language_suffix_except_vi() {
        assert_eq!(
            series_output_key("sf-abc123", "vi").as_deref(),
            Some("series/sf-abc123/sf-abc123_full_series.mp4")
        );
        assert_eq!(
            series_output_key("sf-abc123", "th").as_deref(),
            Some("series/sf-abc123/sf-abc123_full_series_th.mp4")
        );
    }

    #[test]
    fn output_key_rejects_invalid_series_key() {
        assert_eq!(series_output_key("../evil", "vi"), None);
        assert_eq!(series_output_key("sf/abc", "vi"), None);
        assert_eq!(series_output_key("", "vi"), None);
    }

    #[test]
    fn gate_key_is_series_and_language_scoped() {
        assert_eq!(series_gate_key("sf-x", "vi"), "sf-final:sf-x:vi");
        assert_ne!(series_gate_key("sf-x", "vi"), series_gate_key("sf-x", "th"));
    }
}
