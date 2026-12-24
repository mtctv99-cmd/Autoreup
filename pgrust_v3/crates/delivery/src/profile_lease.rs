use serde::{Deserialize, Serialize};
use sqlx::{PgPool, Row};
use uuid::Uuid;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProfileLease {
    pub profile_id: String,
    pub owner_worker_id: String,
    pub lease_id: Uuid,
    pub fencing_token: i64,
}

/// Acquires an exclusive fenced lease on an upload/browser profile (`T12`).
/// Returns `Ok(None)` if the profile is currently held by another unexpired worker.
pub async fn acquire_profile_lease(
    pool: &PgPool,
    profile_id: &str,
    worker_id: &str,
    ttl_secs: i64,
) -> Result<Option<ProfileLease>, sqlx::Error> {
    let mut tx = pool.begin().await?;
    let exists: Option<String> = sqlx::query_scalar(
        "SELECT profile_id FROM browser_profiles WHERE profile_id = $1 FOR UPDATE",
    )
    .bind(profile_id)
    .fetch_optional(&mut *tx)
    .await?;
    if exists.is_none() {
        tx.rollback().await?;
        return Ok(None);
    }

    let current = sqlx::query(
        "SELECT owner_worker_id, fencing_token, (expires_at > clock_timestamp()) AS active \
         FROM profile_leases WHERE profile_id = $1 FOR UPDATE",
    )
    .bind(profile_id)
    .fetch_optional(&mut *tx)
    .await?;

    let next_fencing = match current {
        Some(row) => {
            let active: bool = row.get("active");
            let owner: String = row.get("owner_worker_id");
            if active && owner != worker_id {
                tx.commit().await?;
                return Ok(None);
            }
            row.get::<i64, _>("fencing_token") + 1
        }
        None => 1,
    };

    let lease_id = Uuid::new_v4();
    let ttl = ttl_secs.clamp(10, 3600);
    sqlx::query(
        "INSERT INTO profile_leases (profile_id, owner_worker_id, lease_id, fencing_token, expires_at) \
         VALUES ($1, $2, $3, $4, clock_timestamp() + ($5::bigint * interval '1 second')) \
         ON CONFLICT (profile_id) DO UPDATE SET \
           owner_worker_id = EXCLUDED.owner_worker_id, \
           lease_id = EXCLUDED.lease_id, \
           fencing_token = EXCLUDED.fencing_token, \
           expires_at = EXCLUDED.expires_at",
    )
    .bind(profile_id)
    .bind(worker_id)
    .bind(lease_id)
    .bind(next_fencing)
    .bind(ttl)
    .execute(&mut *tx)
    .await?;

    tx.commit().await?;
    Ok(Some(ProfileLease {
        profile_id: profile_id.to_string(),
        owner_worker_id: worker_id.to_string(),
        lease_id,
        fencing_token: next_fencing,
    }))
}

pub async fn release_profile_lease(
    pool: &PgPool,
    lease: &ProfileLease,
) -> Result<bool, sqlx::Error> {
    let res = sqlx::query(
        "DELETE FROM profile_leases \
         WHERE profile_id = $1 AND lease_id = $2 AND fencing_token = $3",
    )
    .bind(&lease.profile_id)
    .bind(lease.lease_id)
    .bind(lease.fencing_token)
    .execute(pool)
    .await?;
    Ok(res.rows_affected() > 0)
}
