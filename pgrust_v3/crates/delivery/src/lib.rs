//! Delivery / Upload ledger core for the separate **Upload Worker** role.
//!
//! Responsibilities: idempotent publish planning (`intent_key`), series episode gating,
//! exclusive `profile_leases`, and mandatory `reconcile` before retrying `unknown` outcomes.
//! Note: browser automation (Playwright) and live platform adapters stay outside `pgrust_v3`
//! (`DryRunUploadAdapter` only) until the final cutover phase.

pub mod adapters;
pub mod approval;
pub mod executor;
pub mod planner;
pub mod profile_lease;

pub use adapters::{parse_reconcile_outcome, parse_submit_outcome, CommandUploadAdapter};
pub use executor::{
    execute_delivery_item, export_manifest_compat, DryRunUploadAdapter, ReconcileOutcome,
    UploadAdapter, UploadOutcome,
};
pub use planner::{
    plan_delivery_items, DeliveryDestination, DeliveryItemRow, PlannerError, SeriesContext,
};
pub use profile_lease::{acquire_profile_lease, release_profile_lease, ProfileLease};
