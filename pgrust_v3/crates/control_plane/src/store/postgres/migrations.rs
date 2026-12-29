use sha2::{Digest, Sha256};
use sqlx::PgPool;

use super::map_err;
use crate::StoreError;

pub const CURRENT_SCHEMA_VERSION: i32 = 22;

pub struct Migration {
    pub version: i32,
    pub name: &'static str,
    pub sql: &'static str,
}

pub const MIGRATIONS: &[Migration] = &[
    Migration {
        version: 1,
        name: "0001_init.sql",
        sql: include_str!("../../../../../migrations/0001_init.sql"),
    },
    Migration {
        version: 2,
        name: "0002_thorough_schema.sql",
        sql: include_str!("../../../../../migrations/0002_thorough_schema.sql"),
    },
    Migration {
        version: 3,
        name: "0003_local_graph.sql",
        sql: include_str!("../../../../../migrations/0003_local_graph.sql"),
    },
    Migration {
        version: 4,
        name: "0004_current_progress.sql",
        sql: include_str!("../../../../../migrations/0004_current_progress.sql"),
    },
    Migration {
        version: 5,
        name: "0005_workflow_mode.sql",
        sql: include_str!("../../../../../migrations/0005_workflow_mode.sql"),
    },
    Migration {
        version: 6,
        name: "0006_artifacts.sql",
        sql: include_str!("../../../../../migrations/0006_artifacts.sql"),
    },
    Migration {
        version: 7,
        name: "0007_intake_identity.sql",
        sql: include_str!("../../../../../migrations/0007_intake_identity.sql"),
    },
    Migration {
        version: 8,
        name: "0008_config_versions.sql",
        sql: include_str!("../../../../../migrations/0008_config_versions.sql"),
    },
    Migration {
        version: 9,
        name: "0009_worker_registry.sql",
        sql: include_str!("../../../../../migrations/0009_worker_registry.sql"),
    },
    Migration {
        version: 10,
        name: "0010_stage_event_cursor.sql",
        sql: include_str!("../../../../../migrations/0010_stage_event_cursor.sql"),
    },
    Migration {
        version: 11,
        name: "0011_translated_subtitles.sql",
        sql: include_str!("../../../../../migrations/0011_translated_subtitles.sql"),
    },
    Migration {
        version: 12,
        name: "0012_dubbed_audio.sql",
        sql: include_str!("../../../../../migrations/0012_dubbed_audio.sql"),
    },
    Migration {
        version: 13,
        name: "0013_v2_contracts.sql",
        sql: include_str!("../../../../../migrations/0013_v2_contracts.sql"),
    },
    Migration {
        version: 14,
        name: "0014_delivery_and_discovery.sql",
        sql: include_str!("../../../../../migrations/0014_delivery_and_discovery.sql"),
    },
    Migration {
        version: 15,
        name: "0015_schema_migrations_and_indexes.sql",
        sql: include_str!("../../../../../migrations/0015_schema_migrations_and_indexes.sql"),
    },
    Migration {
        version: 16,
        name: "0016_series_intro_trim.sql",
        sql: include_str!("../../../../../migrations/0016_series_intro_trim.sql"),
    },
    Migration {
        version: 17,
        name: "0017_scheduler_fifo.sql",
        sql: include_str!("../../../../../migrations/0017_scheduler_fifo.sql"),
    },
    Migration {
        version: 18,
        name: "0018_worker_boot_slots.sql",
        sql: include_str!("../../../../../migrations/0018_worker_boot_slots.sql"),
    },
    Migration {
        version: 19,
        name: "0019_scheduler_scale.sql",
        sql: include_str!("../../../../../migrations/0019_scheduler_scale.sql"),
    },
    Migration {
        version: 20,
        name: "0020_worker_gpu_inventory.sql",
        sql: include_str!("../../../../../migrations/0020_worker_gpu_inventory.sql"),
    },
    Migration {
        version: 21,
        name: "0021_worker_admission.sql",
        sql: include_str!("../../../../../migrations/0021_worker_admission.sql"),
    },
    Migration {
        version: 22,
        name: "0022_series_archive_repair.sql",
        sql: include_str!("../../../../../migrations/0022_series_archive_repair.sql"),
    },
];

pub fn migration_checksum(sql: &str) -> String {
    hex::encode(Sha256::digest(sql.as_bytes()))
}

/// Applies pending numbered migrations sequentially on a fresh or existing database
/// and records applied versions/checksums in `schema_migrations`.
pub async fn run_migrations(pool: &PgPool) -> Result<i32, StoreError> {
    let existing_version: Option<i32> =
        sqlx::query_scalar("SELECT version FROM v_pgrust_schema_version LIMIT 1")
            .fetch_optional(pool)
            .await
            .ok()
            .flatten();

    let mut applied = existing_version.unwrap_or(0);
    for m in MIGRATIONS {
        if m.version <= applied {
            continue;
        }
        sqlx::raw_sql(m.sql).execute(pool).await.map_err(map_err)?;
        applied = m.version;
    }

    // Backfill/verify schema_migrations records for all applied migrations.
    for m in MIGRATIONS {
        let checksum = migration_checksum(m.sql);
        let existing: Option<String> =
            sqlx::query_scalar("SELECT checksum FROM schema_migrations WHERE version = $1")
                .bind(m.version)
                .fetch_optional(pool)
                .await
                .map_err(map_err)?;
        if let Some(prev) = existing {
            if prev != checksum {
                return Err(StoreError::Conflict(format!(
                    "migration {} checksum mismatch: expected {}, found {}",
                    m.name, checksum, prev
                )));
            }
        } else {
            sqlx::query(
                "INSERT INTO schema_migrations (version, name, checksum) VALUES ($1, $2, $3) \
                 ON CONFLICT (version) DO NOTHING",
            )
            .bind(m.version)
            .bind(m.name)
            .bind(checksum)
            .execute(pool)
            .await
            .map_err(map_err)?;
        }
    }
    Ok(applied)
}
