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

fn parse_excluded_episodes(config: &Value) -> HashSet<i32> {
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
    if max < 1 {
        return false;
    }
    let expected: Vec<i32> = (1..=max)
        .filter(|number| !excluded.contains(number))
        .collect();
    sorted == expected
}

impl PgStore {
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
        sqlx::query("SELECT pg_advisory_xact_lock(hashtext($1))")
            .bind(series_gate_key(&series_key, language))
            .execute(&mut **tx)
            .await
            .map_err(map_err)?;
        let other_leased: bool = sqlx::query_scalar(
            "SELECT EXISTS ( \
                 SELECT 1 FROM stage_tasks t JOIN jobs j ON j.job_id = t.job_id \
                 WHERE j.series_key = $1 AND t.stage = 'final_concat' \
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
    ) -> Result<Option<Value>, StoreError> {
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

        let series_row =
            sqlx::query("SELECT content_type, config FROM series WHERE series_key = $1")
                .bind(&series_key)
                .fetch_optional(&mut **tx)
                .await
                .map_err(map_err)?;
        let Some(series_row) = series_row else {
            return Ok(None);
        };
        let content_type: String = series_row.try_get("content_type").map_err(map_err)?;
        if content_type != "short_film" {
            return Ok(None);
        }
        let config: Value = series_row.try_get("config").map_err(map_err)?;
        let excluded = parse_excluded_episodes(&config);
        if excluded.contains(&current_episode) {
            return Ok(None);
        }

        let pending: i64 = sqlx::query_scalar(
            "SELECT count(*)::bigint FROM discovery_items \
             WHERE source_id = $1 AND (status = 'discovered' OR (status = 'queued' AND job_id IS NULL))",
        )
        .bind(&series_key)
        .fetch_one(&mut **tx)
        .await
        .map_err(map_err)?;
        if pending > 0 {
            return Ok(None);
        }

        let rows = sqlx::query(
            "SELECT j.job_id, j.episode_number, j.status, l.final_video_rel_path, \
                (SELECT o->>'channel_id' FROM jsonb_array_elements(j.intake_request->'outputs') o \
                 WHERE o->>'lane' = $2 LIMIT 1) AS output_channel \
             FROM jobs j \
             LEFT JOIN job_language_states l ON l.job_id = j.job_id AND l.language = $2 \
             WHERE j.series_key = $1 AND j.episode_number IS NOT NULL \
             ORDER BY j.episode_number ASC, j.job_id ASC",
        )
        .bind(&series_key)
        .bind(language)
        .fetch_all(&mut **tx)
        .await
        .map_err(map_err)?;

        let mut seen_episodes = HashSet::new();
        let mut nums = Vec::new();
        let mut episodes = Vec::new();
        let mut series_artifacts = Vec::new();
        let mut current_jobs = 0usize;
        let mut owner: Option<Option<String>> = None;
        for row in rows {
            let episode_job_id: String = row.try_get("job_id").map_err(map_err)?;
            let episode_number: i32 = row.try_get("episode_number").map_err(map_err)?;
            if excluded.contains(&episode_number) {
                continue;
            }
            // A profile can move to a different ordinal after a playlist changes channels.
            // Never assemble a series from different owners just because their lane keys match.
            let channel: Option<String> = row.try_get("output_channel").map_err(map_err)?;
            if owner.as_ref().is_some_and(|previous| previous != &channel) {
                return Ok(None);
            }
            owner = Some(channel);
            if !seen_episodes.insert(episode_number) {
                return Ok(None);
            }
            let status: String = row.try_get("status").map_err(map_err)?;
            if matches!(status.as_str(), "failed" | "cancelled") {
                return Ok(None);
            }
            if episode_job_id == job_id {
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
                if domain::validate_relative_storage_key(&path).is_err() {
                    return Ok(None);
                }
                let refs = match Self::artifact_refs(
                    tx,
                    std::slice::from_ref(&path),
                    &episode_job_id,
                    "final_concat",
                    language,
                )
                .await
                {
                    Ok(refs) => refs,
                    Err(_) => return Ok(None),
                };
                if refs.len() != 1 {
                    return Ok(None);
                }
                if let Some(root) = &self.artifact_root {
                    if !root.join(&path).is_file() {
                        return Ok(None);
                    }
                }
                series_artifacts.extend(refs);
                episodes.push(json!({
                    "episode_number": episode_number,
                    "path": path,
                    "current": false,
                }));
            }
            nums.push(episode_number);
        }
        if nums.is_empty() || current_jobs != 1 {
            return Ok(None);
        }
        nums.sort_unstable();
        if !nums.contains(&current_episode) || !episodes_contiguous(&nums, &excluded) {
            return Ok(None);
        }
        let Some(output_path) = series_output_key(&series_key, language) else {
            return Ok(None);
        };
        Ok(Some(json!({
            "series_key": series_key,
            "language": language,
            "output_path": output_path,
            "episodes": episodes,
            "series_artifacts": series_artifacts,
        })))
    }

    /// Persist the completed full-series artifact to the series row and every episode lane.
    pub(super) async fn persist_full_series_tx(
        tx: &mut Transaction<'_, Postgres>,
        job_id: &str,
        language: &str,
        full_series_path: &str,
    ) -> Result<(), StoreError> {
        domain::validate_relative_storage_key(full_series_path)
            .map_err(|err| StoreError::InvalidInput(err.to_string()))?;
        let series_key: Option<Option<String>> = sqlx::query_scalar(
            "SELECT j.series_key FROM jobs j JOIN series s ON s.series_key = j.series_key \
             WHERE j.job_id = $1 AND s.content_type = 'short_film'",
        )
        .bind(job_id)
        .fetch_optional(&mut **tx)
        .await
        .map_err(map_err)?;
        let Some(Some(series_key)) = series_key else {
            return Err(StoreError::InvalidInput(
                "full series path requires a short_film series".into(),
            ));
        };
        sqlx::query(
            "UPDATE job_language_states l \
             SET full_series_rel_path = $3, updated_at = now() \
             FROM jobs j \
             WHERE l.job_id = j.job_id AND j.series_key = $1 AND l.language = $2",
        )
        .bind(&series_key)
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
        .bind(&series_key)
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
