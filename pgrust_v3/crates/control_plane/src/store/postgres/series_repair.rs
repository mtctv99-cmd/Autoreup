use super::{map_err, series_archive_io as media, PgStore};
use crate::StoreError;
use serde_json::Value;
use sha2::{Digest, Sha256};
use sqlx::{Postgres, Transaction};
use std::{path::Path, time::Duration};
use uuid::Uuid;

struct Claim {
    key: String,
    lane: String,
    id: Uuid,
}

#[derive(PartialEq)]
struct Snapshot {
    plan: Value,
    participants: Vec<String>,
    paths: Vec<(String, Option<String>)>,
    canonical: Option<String>,
    recorded: Option<String>,
    digest: Option<Vec<u8>>,
}

// Store a versioned record in the existing bytea column. Legacy plan hashes lack proof.
fn fingerprint(plan: &Value) -> String {
    let mut p = plan.clone();
    p["output_path"] = Value::Null;
    hex::encode(Sha256::digest(p.to_string().as_bytes()))
}
fn now() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}
fn stamp(root: &Path, key: &str) -> Option<(i64, String)> {
    domain::validate_relative_storage_key(key).ok()?;
    let root = root.canonicalize().ok()?;
    let file = root.join(key).canonicalize().ok()?;
    if !file.starts_with(&root) {
        return None;
    }
    let m = file.metadata().ok()?;
    if !m.is_file() || m.len() == 0 {
        return None;
    }
    let modified = m
        .modified()
        .ok()?
        .duration_since(std::time::UNIX_EPOCH)
        .ok()?
        .as_nanos();
    #[cfg(unix)]
    let identity = {
        use std::os::unix::fs::MetadataExt;
        format!("{}:{}:{}:{}", m.dev(), m.ino(), m.ctime(), m.ctime_nsec())
    };
    #[cfg(not(unix))]
    let identity = m
        .created()
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .unwrap_or_default()
        .as_nanos();
    Some((m.len() as i64, format!("{identity}:{modified}")))
}
pub(super) struct Verified {
    pub bytes: i64,
    pub hash: Vec<u8>,
    modified: String,
}
impl Verified {
    pub(super) fn unchanged(&self, root: &Path, key: &str) -> bool {
        stamp(root, key) == Some((self.bytes, self.modified.clone()))
    }
    pub(super) fn encode(&self, plan: &Value) -> Vec<u8> {
        serde_json::json!({"v":1,"inputs":fingerprint(plan),"bytes":self.bytes,"sha256":hex::encode(&self.hash),"modified":self.modified,"checked":now()}).to_string().into_bytes()
    }
    pub(super) async fn read(root: &Path, key: &str) -> Result<Self, StoreError> {
        domain::validate_relative_storage_key(key)
            .map_err(|e| StoreError::InvalidInput(e.to_string()))?;
        let root = root.to_owned();
        let key = key.to_owned();
        tokio::task::spawn_blocking(move || {
            let old = stamp(&root, &key);
            let (bytes, hash) = super::artifacts::inspect(&root, &key)?;
            if old == stamp(&root, &key) {
                if let Some((size, modified)) = old {
                    if size == bytes {
                        return Ok(Self {
                            bytes,
                            hash,
                            modified,
                        });
                    }
                }
            }
            Err(StoreError::Unavailable(
                "artifact changed during verification".into(),
            ))
        })
        .await
        .map_err(|_| StoreError::Unavailable("verification interrupted".into()))?
    }
}
impl Snapshot {
    async fn published(&self, root: &Path, lane: &str) -> Result<Option<Vec<u8>>, StoreError> {
        let Some(path) = self.paths.iter().find_map(|(_, p)| p.as_deref()) else {
            return Ok(None);
        };
        let members: std::collections::HashSet<_> = self.participants.iter().collect();
        if self
            .paths
            .iter()
            .any(|(job, p)| p.as_deref() != members.contains(job).then_some(path))
            || self.canonical.as_deref().unwrap_or_default().is_empty()
            || (lane == "vi" && self.canonical.as_deref() != Some(path))
            || self.recorded.as_deref() != Some(path)
            || domain::validate_relative_storage_key(path).is_err()
        {
            return Ok(None);
        }
        let Some(proof) = self
            .digest
            .as_deref()
            .and_then(|d| serde_json::from_slice::<Value>(d).ok())
        else {
            return Ok(None);
        };
        let Some((size, modified)) = stamp(root, path) else {
            return Ok(None);
        };
        if proof["v"] != 1 || proof["inputs"] != fingerprint(&self.plan) || proof["bytes"] != size {
            return Ok(None);
        }
        if size > 64 * 1024 * 1024
            && proof["modified"] == modified
            && matches!(
                now().checked_sub(proof["checked"].as_u64().unwrap_or_default()),
                Some(0..=86399)
            )
        {
            return Ok(self.digest.clone());
        }
        let actual = Verified::read(root, path).await?;
        Ok(
            (actual.bytes == size && proof["sha256"] == hex::encode(&actual.hash))
                .then(|| actual.encode(&self.plan)),
        )
    }
}

impl PgStore {
    // PgRust cannot execute the nested discovery CTE. Keep the singleton locked
    // until both the seeds and cursor commit, independently of lease acquisition.
    async fn discover_archives(&self) -> Result<(), StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let cursor = sqlx::query_as::<_, (String, String)>(
            "SELECT job_id, language FROM series_archive_cursor
             WHERE next_scan <= now() FOR UPDATE SKIP LOCKED",
        )
        .fetch_optional(&mut *tx)
        .await
        .map_err(map_err)?;
        if let Some((job, language)) = cursor {
            // Both joins are at most one-to-one. Count every lane, even on a
            // page with no eligible episodes, and resume within a job if needed.
            let page = sqlx::query_as::<_, (String, String, Option<String>)>(
                "SELECT l.job_id, l.language, s.series_key FROM job_language_states l
                 LEFT JOIN jobs j ON j.job_id = l.job_id AND j.episode_number IS NOT NULL
                 LEFT JOIN series s ON s.series_key = j.series_key AND s.content_type = 'short_film'
                 WHERE l.job_id >= $1 AND (l.job_id > $1 OR l.language > $2)
                 ORDER BY l.job_id, l.language LIMIT 128",
            )
            .bind(job)
            .bind(language)
            .fetch_all(&mut *tx)
            .await
            .map_err(map_err)?;
            let seeds = page
                .iter()
                .filter_map(|(_, lane, key)| key.as_ref().map(|key| (key, lane)))
                .collect::<std::collections::BTreeSet<_>>();
            if !seeds.is_empty() {
                sqlx::QueryBuilder::<Postgres>::new(
                    "INSERT INTO series_archive_repairs(series_key, language) ",
                )
                .push_values(seeds, |mut row, (key, lane)| {
                    row.push_bind(key).push_bind(lane);
                })
                .push(" ON CONFLICT DO NOTHING")
                .build()
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
            }
            let (job, lane, full) = match page.last() {
                Some((job, lane, _)) if page.len() == 128 => (job.as_str(), lane.as_str(), true),
                _ => ("", "", false),
            };
            sqlx::query(
                "UPDATE series_archive_cursor SET job_id=$1, language=$2,
                 next_scan=now()+CASE WHEN $3 THEN interval '1 second' ELSE interval '30 seconds' END
                 WHERE singleton=true",
            )
            .bind(job)
            .bind(lane)
            .bind(full)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;
        }
        tx.commit().await.map_err(map_err)
    }

    async fn claim_archive(&self) -> Result<Option<Claim>, StoreError> {
        self.discover_archives().await?;
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let id = Uuid::new_v4();
        let row = sqlx::query_as::<_, (String, String)>(
            "SELECT series_key, language FROM series_archive_repairs WHERE due_at<=now()
             AND (lease_until IS NULL OR lease_until<=now())
             ORDER BY due_at, series_key, language LIMIT 1 FOR UPDATE SKIP LOCKED",
        )
        .fetch_optional(&mut *tx)
        .await
        .map_err(map_err)?;
        if let Some((key, lane)) = &row {
            sqlx::query(
                "UPDATE series_archive_repairs SET lease_id=$1, lease_until=now()+interval '2 minutes'
                 WHERE series_key=$2 AND language=$3",
            )
            .bind(id)
            .bind(key)
            .bind(lane)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;
        }
        tx.commit().await.map_err(map_err)?;
        Ok(row.map(|(key, lane)| Claim { key, lane, id }))
    }

    async fn snapshot(
        tx: &mut Transaction<'_, Postgres>,
        c: &Claim,
    ) -> Result<Option<Snapshot>, StoreError> {
        let Some((plan, participants)) =
            Self::archive_plan_tx(tx, &c.key, &c.lane, c.id, None, None).await?
        else {
            return Ok(None);
        };
        // archive_plan_tx locks the series. Leave the repair row available to heartbeats
        // and compare its prior proof and live claim atomically at publication.
        let Some((canonical,recorded,digest))=sqlx::query_as::<_,(Option<String>,Option<String>,Option<Vec<u8>>)>("SELECT s.full_series_artifact_key,r.published_path,r.published_digest FROM series_archive_repairs r JOIN series s USING(series_key) WHERE series_key=$1 AND language=$2 AND lease_id=$3 AND lease_until>clock_timestamp()")
        .bind(&c.key).bind(&c.lane).bind(c.id).fetch_optional(&mut **tx).await.map_err(map_err)? else {return Ok(None)};
        let paths=sqlx::query_as("SELECT l.job_id,l.full_series_rel_path FROM job_language_states l JOIN jobs j USING(job_id) WHERE j.series_key=$1 AND j.episode_number IS NOT NULL AND l.language=$2 ORDER BY l.job_id LIMIT 4097")
        .bind(&c.key).bind(&c.lane).fetch_all(&mut **tx).await.map_err(map_err)?;
        Ok(Some(Snapshot {
            plan,
            participants,
            paths,
            canonical,
            recorded,
            digest,
        }))
    }

    async fn defer_archive(&self, c: &Claim, result: &str) -> Result<(), StoreError> {
        sqlx::query("UPDATE series_archive_repairs SET lease_id=NULL,lease_until=NULL,last_result=$4,
          failures=CASE WHEN $4='current' THEN 0 ELSE least(failures+1,7) END,
          due_at=now()+interval '1 second' * CASE WHEN $4='current' THEN 600 WHEN $4='oversized' THEN 900 ELSE least(900,10*(1<<failures)) END
          WHERE series_key=$1 AND language=$2 AND lease_id=$3 AND lease_until>clock_timestamp()")
        .bind(&c.key).bind(&c.lane).bind(c.id).bind(result).execute(&self.pool).await.map_err(map_err)?;
        Ok(())
    }

    async fn publish_repair(
        &self,
        c: &Claim,
        before: &Snapshot,
        path: &str,
        output: &Verified,
        root: &Path,
    ) -> Result<bool, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        if Self::snapshot(&mut tx, c).await?.as_ref() != Some(before)
            || !output.unchanged(root, path)
        {
            tx.rollback().await.map_err(map_err)?;
            return Ok(false);
        }
        Self::publish_archive_tx(&mut tx, &c.key, &c.lane, &before.participants, path).await?;
        let updated=sqlx::query("UPDATE series_archive_repairs SET lease_id=NULL,lease_until=NULL,
          last_result='published',failures=0,due_at=now()+interval '10 minutes',published_path=$4,published_digest=$5
          WHERE series_key=$1 AND language=$2 AND lease_id=$3 AND lease_until>clock_timestamp()
          AND published_path IS NOT DISTINCT FROM $6 AND published_digest IS NOT DISTINCT FROM $7")
          .bind(&c.key).bind(&c.lane).bind(c.id).bind(path).bind(output.encode(&before.plan))
          .bind(&before.recorded).bind(&before.digest)
          .execute(&mut *tx).await.map_err(map_err)?;
        if updated.rows_affected() != 1 {
            tx.rollback().await.map_err(map_err)?;
            return Ok(false);
        }
        tx.commit().await.map_err(map_err)?;
        Ok(true)
    }

    /// True only if this call committed a new archive. A deferred candidate returns false.
    pub async fn repair_series_archive_once(&self) -> Result<bool, StoreError> {
        self.verify_volume()?;
        let root = self
            .artifact_root
            .as_deref()
            .ok_or_else(|| StoreError::Conflict("missing archive volume".into()))?;
        let Some(c) = self.claim_archive().await? else {
            return Ok(false);
        };
        // A pending renewal must never block polling the publication transaction.
        tokio::select! {
            biased;
            result = self.repair_claim(&c, root) => result,
            result = self.renew_archive_claim(&c) => result,
        }
    }

    async fn renew_archive_claim(&self, c: &Claim) -> Result<bool, StoreError> {
        loop {
            tokio::time::sleep(Duration::from_secs(30)).await;
            self.verify_volume()?;
            let renewed = sqlx::query("UPDATE series_archive_repairs SET lease_until=clock_timestamp()+interval '2 minutes' WHERE series_key=$1 AND language=$2 AND lease_id=$3 AND lease_until>clock_timestamp()")
                .bind(&c.key).bind(&c.lane).bind(c.id).execute(&self.pool).await.map_err(map_err)?;
            if renewed.rows_affected() != 1 {
                return Ok(false);
            }
        }
    }

    async fn repair_claim(&self, c: &Claim, root: &Path) -> Result<bool, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        if sqlx::query_scalar::<_,bool>("SELECT EXISTS(SELECT FROM jobs WHERE series_key=$1 AND episode_number IS NOT NULL LIMIT 1 OFFSET 4096)").bind(&c.key).fetch_one(&mut *tx).await.map_err(map_err)? {
            tx.commit().await.map_err(map_err)?;
            self.defer_archive(c,"oversized").await?;
            return Ok(false)
        }
        let snapshot = Self::snapshot(&mut tx, c).await?;
        tx.commit().await.map_err(map_err)?;
        let Some(before) = snapshot else {
            self.defer_archive(c, "waiting").await?;
            return Ok(false);
        };
        if let Some(proof) = before.published(root, &c.lane).await? {
            sqlx::query("UPDATE series_archive_repairs SET published_digest=$4,lease_id=NULL,lease_until=NULL,last_result='current',failures=0,due_at=now()+interval '10 minutes' WHERE series_key=$1 AND language=$2 AND lease_id=$3 AND lease_until>clock_timestamp() AND published_path=$5 AND published_digest=$6")
                .bind(&c.key).bind(&c.lane).bind(c.id).bind(proof).bind(&before.recorded).bind(&before.digest).execute(&self.pool).await.map_err(map_err)?;
            return Ok(false);
        }
        let path = before.plan["output_path"]
            .as_str()
            .expect("archive plan output");
        let inputs: Vec<_> = before.plan["series_artifacts"]
            .as_array()
            .expect("archive inputs")
            .iter()
            .map(|a| {
                (
                    a["path"].as_str().expect("artifact key").to_owned(),
                    a["size_bytes"].as_i64().expect("artifact size"),
                    hex::decode(a["sha256"].as_str().expect("encoded digest"))
                        .expect("postgres hex"),
                )
            })
            .collect();
        if media::assemble(root, &inputs, path).await.is_err() {
            eprintln!("series archive assembly failed, retry scheduled");
            self.defer_archive(c, "assembly_failed").await?;
            return Ok(false);
        }
        self.verify_volume()?;
        // Never unlink after an error. A lost commit acknowledgement can mean success.
        let output = Verified::read(root, path).await?;
        if !self.publish_repair(c, &before, path, &output, root).await? {
            media::discard(root, path).await;
            self.defer_archive(c, "changed").await?;
            return Ok(false);
        }
        Ok(true)
    }

    pub async fn run_series_archive_repairs(&self) {
        if self.verify_volume().is_err() {
            eprintln!("series archive repair disabled, verify artifact volume and marker");
            return;
        }
        if media::preflight().await.is_err() {
            eprintln!("series archive repair disabled, check ffmpeg and ffprobe");
            return;
        }
        loop {
            let delay = match self.repair_series_archive_once().await {
                Ok(true) => 1,
                Ok(false) => 2,
                Err(StoreError::Conflict(_)) => {
                    eprintln!("series archive repair stopped, verify artifact volume");
                    return;
                }
                Err(_) => {
                    eprintln!("series archive database operation failed, retrying in 30s");
                    30
                }
            };
            tokio::time::sleep(Duration::from_secs(delay)).await;
        }
    }
}

#[test]
fn archive_fingerprint_tracks_order_and_inputs_but_ignores_destination() {
    let mut plan = serde_json::json!({"output_path":"first","participants":["a","b"],"series_artifacts":[{"sha256":"abc"}]});
    let old = fingerprint(&plan);
    plan["output_path"] = Value::from("retry");
    assert_eq!(old, fingerprint(&plan));
    plan["participants"] = serde_json::json!(["b", "a"]);
    assert_ne!(old, fingerprint(&plan));
    plan["participants"] = serde_json::json!(["a", "b"]);
    plan["series_artifacts"][0]["sha256"] = Value::from("def");
    assert_ne!(old, fingerprint(&plan));
}
