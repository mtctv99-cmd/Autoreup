//! Discovery / Intake core library for the **Discovery / Watcher Worker** role.
//!
//! Responsibilities: classify source URLs (enforcing DRM/policy denials), maintain drip-scan
//! cursors, deduplicate episodes, and persist `discovery_cursors` / `discovery_items`.
//! Note: this crate does NOT download media (that belongs to the separate Download Worker
//! operating `aria2`/`bbdown`/`yt-dlp`) and currently has no standalone daemon binary yet.

pub mod cursor;
pub mod health;
pub mod repo;
pub mod source;
pub mod worker;

pub use cursor::{
    compute_drip_due_epoch_secs, filter_unseen_episodes, parse_episode_range, DiscoveredEpisode,
};
pub use repo::{DiscoveryCursorRecord, DiscoveryItemRecord, DueDiscoveryCursor, PgDiscoveryRepo};
pub use source::{classify_source, AccessScope, SourceDescriptor, SourceError, SourceProvider};
pub use worker::{
    filter_allowed_episodes, make_job_id, parse_scanner_output, run_daemon, run_discovery_cycle,
    DiscoveryWorkerConfig, ScannerOutput,
};
