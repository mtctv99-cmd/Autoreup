use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sqlx::{PgPool, Row};

use crate::cursor::DiscoveredEpisode;
use crate::source::SourceDescriptor;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DiscoveryCursorRecord {
    pub source_id: String,
    pub source_type: String,
    pub canonical_url: String,
    pub anchor_url: String,
    pub cursor_token: String,
    pub drip_interval_secs: i32,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DueDiscoveryCursor {
    pub source_id: String,
    pub source_type: String,
    pub canonical_url: String,
    pub anchor_url: String,
    pub cursor_token: String,
    pub drip_interval_secs: i32,
    pub config: Value,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DiscoveryItemRecord {
    pub source_id: String,
    pub external_episode_id: String,
    pub episode_number: Option<i32>,
    pub title: String,
    pub episode_url: String,
    pub subtitle_policy: String,
    pub status: String,
    pub job_id: Option<String>,
    pub duration_ms: Option<u64>,
}

pub struct PgDiscoveryRepo {
    pool: PgPool,
}

impl PgDiscoveryRepo {
    pub fn new(pool: PgPool) -> Self {
        Self { pool }
    }

    pub async fn upsert_source_revision(
        &self,
        desc: &SourceDescriptor,
        title: &str,
        content_sha256: Option<&[u8]>,
        duration_ms: Option<i64>,
        storage_key: Option<&str>,
    ) -> Result<i64, sqlx::Error> {
        let mut tx = self.pool.begin().await?;
        sqlx::query(
            "INSERT INTO sources (source_id, provider, canonical_url, external_id, access_scope, title) \
             VALUES ($1, $2, $3, $4, $5, $6) \
             ON CONFLICT (source_id) DO UPDATE SET title = CASE WHEN EXCLUDED.title <> '' THEN EXCLUDED.title ELSE sources.title END, updated_at = now()",
        )
        .bind(&desc.source_id)
        .bind(desc.provider.as_str())
        .bind(&desc.canonical_url)
        .bind(&desc.external_id)
        .bind(desc.access_scope.as_str())
        .bind(title)
        .execute(&mut *tx)
        .await?;

        let rev_id: i64 = sqlx::query_scalar(
            "INSERT INTO source_revisions (source_id, content_sha256, duration_ms, storage_key) \
             VALUES ($1, $2, $3, $4) RETURNING revision_id",
        )
        .bind(&desc.source_id)
        .bind(content_sha256)
        .bind(duration_ms)
        .bind(storage_key)
        .fetch_one(&mut *tx)
        .await?;

        tx.commit().await?;
        Ok(rev_id)
    }

    pub async fn upsert_cursor(&self, cursor: &DiscoveryCursorRecord) -> Result<(), sqlx::Error> {
        sqlx::query(
            "INSERT INTO discovery_cursors (source_id, source_type, canonical_url, anchor_url, cursor_token, drip_interval_secs) \
             VALUES ($1, $2, $3, $4, $5, $6) \
             ON CONFLICT (source_id) DO UPDATE SET \
               source_type = EXCLUDED.source_type, \
               canonical_url = EXCLUDED.canonical_url, \
               anchor_url = EXCLUDED.anchor_url, \
               drip_interval_secs = EXCLUDED.drip_interval_secs, \
               updated_at = now()",
        )
        .bind(&cursor.source_id)
        .bind(&cursor.source_type)
        .bind(&cursor.canonical_url)
        .bind(&cursor.anchor_url)
        .bind(&cursor.cursor_token)
        .bind(cursor.drip_interval_secs.max(10))
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    /// Atomically inserts newly discovered episodes (`ON CONFLICT DO NOTHING`) and updates
    /// the durable cursor checkpoint so watcher restarts never duplicate (`T13`).
    pub async fn record_scan_results(
        &self,
        source_id: &str,
        next_cursor_token: &str,
        episodes: &[DiscoveredEpisode],
    ) -> Result<usize, sqlx::Error> {
        let mut tx = self.pool.begin().await?;
        let mut inserted = 0usize;
        for ep in episodes {
            let payload = json!({ "duration_ms": ep.duration_ms });
            let res = sqlx::query(
                "INSERT INTO discovery_items \
                 (source_id, external_episode_id, episode_number, title, episode_url, subtitle_policy, status, payload) \
                 VALUES ($1, $2, $3, $4, $5, $6, 'discovered', $7::jsonb) \
                 ON CONFLICT (source_id, external_episode_id, subtitle_policy) DO NOTHING",
            )
            .bind(source_id)
            .bind(&ep.external_episode_id)
            .bind(ep.episode_number)
            .bind(&ep.title)
            .bind(&ep.episode_url)
            .bind(&ep.subtitle_policy)
            .bind(payload.to_string())
            .execute(&mut *tx)
            .await?;
            if res.rows_affected() > 0 {
                inserted += 1;
            }
        }
        sqlx::query(
            "UPDATE discovery_cursors SET \
             cursor_token = $2, \
             last_scanned_at = clock_timestamp(), \
             next_scan_at = clock_timestamp() + (drip_interval_secs * interval '1 second'), \
             config = config - 'last_scan_error' - 'last_scan_failed_at', \
             updated_at = now() \
             WHERE source_id = $1",
        )
        .bind(source_id)
        .bind(next_cursor_token)
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        Ok(inserted)
    }

    /// Atomically claims one `discovered` item and marks it `queued`; call `mark_item_job`
    /// after the control plane creates the job (`job_id` FK requires the job row first).
    pub async fn claim_next_item_for_job(
        &self,
        source_id: &str,
        job_id: &str,
    ) -> Result<Option<DiscoveryItemRecord>, sqlx::Error> {
        let row = sqlx::query(
            "WITH next_item AS ( \
               SELECT source_id, external_episode_id, subtitle_policy \
               FROM discovery_items \
               WHERE source_id = $1 AND status = 'discovered' \
               ORDER BY episode_number ASC NULLS LAST, discovered_at ASC, external_episode_id ASC \
               LIMIT 1 \
               FOR UPDATE SKIP LOCKED \
             ) \
             UPDATE discovery_items d SET status = 'queued', job_id = NULL \
             FROM next_item n \
             WHERE d.source_id = n.source_id \
               AND d.external_episode_id = n.external_episode_id \
               AND d.subtitle_policy = n.subtitle_policy \
             RETURNING d.source_id, d.external_episode_id, d.episode_number, d.title, \
                       d.episode_url, d.subtitle_policy, d.status, d.payload",
        )
        .bind(source_id)
        .fetch_optional(&self.pool)
        .await?;
        Ok(row.map(|r| DiscoveryItemRecord {
            source_id: r.get("source_id"),
            external_episode_id: r.get("external_episode_id"),
            episode_number: r.get("episode_number"),
            title: r.get("title"),
            episode_url: r.get("episode_url"),
            subtitle_policy: r.get("subtitle_policy"),
            status: r.get("status"),
            job_id: Some(job_id.to_string()),
            duration_ms: r
                .get::<Value, _>("payload")
                .get("duration_ms")
                .and_then(Value::as_u64),
        }))
    }

    /// Loads enabled cursors whose drip scan is due (for the Discovery/Watcher daemon).
    pub async fn due_cursors(&self, limit: usize) -> Result<Vec<DueDiscoveryCursor>, sqlx::Error> {
        let rows = sqlx::query(
            "SELECT source_id, source_type, canonical_url, anchor_url, cursor_token, \
                    drip_interval_secs, config \
             FROM discovery_cursors \
             WHERE enabled = true AND next_scan_at <= clock_timestamp() \
             ORDER BY next_scan_at ASC, source_id ASC LIMIT $1",
        )
        .bind(limit.clamp(1, 100) as i64)
        .fetch_all(&self.pool)
        .await?;
        Ok(rows
            .into_iter()
            .map(|r| DueDiscoveryCursor {
                source_id: r.get("source_id"),
                source_type: r.get("source_type"),
                canonical_url: r.get("canonical_url"),
                anchor_url: r.get("anchor_url"),
                cursor_token: r.get("cursor_token"),
                drip_interval_secs: r.get("drip_interval_secs"),
                config: r.get("config"),
            })
            .collect())
    }

    /// Atomically claims the next `discovered` item with a caller-computed job id.
    pub async fn claim_next_discovered<F>(
        &self,
        source_id: &str,
        make_job_id: F,
    ) -> Result<Option<DiscoveryItemRecord>, sqlx::Error>
    where
        F: Fn(&DiscoveryItemRecord) -> String,
    {
        let mut tx = self.pool.begin().await?;
        let row = sqlx::query(
            "SELECT source_id, external_episode_id, episode_number, title, \
                    episode_url, subtitle_policy, status, job_id, payload \
             FROM discovery_items \
             WHERE source_id = $1 AND status = 'discovered' \
             ORDER BY episode_number ASC NULLS LAST, discovered_at ASC, external_episode_id ASC \
             LIMIT 1 FOR UPDATE SKIP LOCKED",
        )
        .bind(source_id)
        .fetch_optional(&mut *tx)
        .await?;
        let Some(r) = row else {
            tx.commit().await?;
            return Ok(None);
        };
        let mut item = DiscoveryItemRecord {
            source_id: r.get("source_id"),
            external_episode_id: r.get("external_episode_id"),
            episode_number: r.get("episode_number"),
            title: r.get("title"),
            episode_url: r.get("episode_url"),
            subtitle_policy: r.get("subtitle_policy"),
            status: r.get("status"),
            job_id: r.get("job_id"),
            duration_ms: r
                .get::<Value, _>("payload")
                .get("duration_ms")
                .and_then(Value::as_u64),
        };
        let job_id = make_job_id(&item);
        sqlx::query(
            "UPDATE discovery_items SET status = 'queued', job_id = NULL \
             WHERE source_id = $1 AND external_episode_id = $2 AND subtitle_policy = $3",
        )
        .bind(&item.source_id)
        .bind(&item.external_episode_id)
        .bind(&item.subtitle_policy)
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        item.status = "queued".into();
        item.job_id = Some(job_id);
        Ok(Some(item))
    }

    /// Records the created job id after intake succeeds (FK requires the job row first).
    pub async fn mark_item_job(
        &self,
        source_id: &str,
        external_episode_id: &str,
        subtitle_policy: &str,
        job_id: &str,
    ) -> Result<(), sqlx::Error> {
        sqlx::query(
            "UPDATE discovery_items SET job_id = $4 \
             WHERE source_id = $1 AND external_episode_id = $2 AND subtitle_policy = $3 \
               AND status = 'queued'",
        )
        .bind(source_id)
        .bind(external_episode_id)
        .bind(subtitle_policy)
        .bind(job_id)
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    /// Moves a claimed item back to `discovered` if job intake failed.
    pub async fn revert_queued_item(
        &self,
        source_id: &str,
        external_episode_id: &str,
        subtitle_policy: &str,
    ) -> Result<(), sqlx::Error> {
        sqlx::query(
            "UPDATE discovery_items SET status = 'discovered', job_id = NULL \
             WHERE source_id = $1 AND external_episode_id = $2 AND subtitle_policy = $3 \
               AND status = 'queued'",
        )
        .bind(source_id)
        .bind(external_episode_id)
        .bind(subtitle_policy)
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    /// Defers a source after scanner failure so a broken source never hot-loops.
    pub async fn defer_cursor(
        &self,
        source_id: &str,
        delay_secs: i64,
        error: &str,
    ) -> Result<(), sqlx::Error> {
        sqlx::query(
            "UPDATE discovery_cursors SET \
               next_scan_at = clock_timestamp() + ($2::double precision * interval '1 second'), \
               config = config || jsonb_build_object('last_scan_error', $3::text, 'last_scan_failed_at', clock_timestamp()), \
               updated_at = now() \
             WHERE source_id = $1",
        )
        .bind(source_id)
        .bind(delay_secs.clamp(10, 86_400))
        .bind(error.chars().take(500).collect::<String>())
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    pub async fn load_cursor(
        &self,
        source_id: &str,
    ) -> Result<Option<DiscoveryCursorRecord>, sqlx::Error> {
        let row = sqlx::query(
            "SELECT source_id, source_type, canonical_url, anchor_url, cursor_token, drip_interval_secs \
             FROM discovery_cursors WHERE source_id = $1",
        )
        .bind(source_id)
        .fetch_optional(&self.pool)
        .await?;
        Ok(row.map(|r| DiscoveryCursorRecord {
            source_id: r.get("source_id"),
            source_type: r.get("source_type"),
            canonical_url: r.get("canonical_url"),
            anchor_url: r.get("anchor_url"),
            cursor_token: r.get("cursor_token"),
            drip_interval_secs: r.get("drip_interval_secs"),
        }))
    }

    pub async fn count_items_by_status(&self, source_id: &str) -> Result<Value, sqlx::Error> {
        let rows = sqlx::query(
            "SELECT status, count(*)::bigint AS cnt FROM discovery_items WHERE source_id = $1 GROUP BY status",
        )
        .bind(source_id)
        .fetch_all(&self.pool)
        .await?;
        let mut map = serde_json::Map::new();
        for r in rows {
            let status: String = r.get("status");
            let cnt: i64 = r.get("cnt");
            map.insert(status, Value::from(cnt));
        }
        Ok(Value::Object(map))
    }
}
