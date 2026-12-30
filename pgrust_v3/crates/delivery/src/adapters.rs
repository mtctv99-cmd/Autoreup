//! External-command upload adapter for Playwright/browser/API sidecars.
//!
//! Contract: the sidecar receives one JSON object on stdin:
//! - `{"action":"submit","item":{...}}`
//! - `{"action":"reconcile","item":{...}}`
//!
//! and writes one JSON object on stdout (see `parse_submit_outcome` / `parse_reconcile_outcome`).

use std::time::Duration;

use async_trait::async_trait;
use serde_json::{json, Value};
use tokio::io::AsyncWriteExt;
use tokio::process::Command;

use crate::executor::{ReconcileOutcome, UploadAdapter, UploadOutcome};
use crate::planner::DeliveryItemRow;

#[derive(Debug, Clone)]
pub struct CommandUploadAdapter {
    pub program: String,
    pub args: Vec<String>,
    pub timeout_secs: u64,
}

impl CommandUploadAdapter {
    pub fn new(program: impl Into<String>, args: Vec<String>, timeout_secs: u64) -> Self {
        Self {
            program: program.into(),
            args,
            timeout_secs: timeout_secs.clamp(5, 3600),
        }
    }

    async fn invoke(&self, action: &str, item: &DeliveryItemRow) -> Result<Value, String> {
        let payload = json!({
            "action": action,
            "item": {
                "delivery_id": item.delivery_id,
                "job_id": item.job_id,
                "destination": item.destination,
                "profile_id": item.profile_id,
                "platform": item.platform,
                "series_key": item.series_key,
                "episode_number": item.episode_number,
                "final_revision": item.final_revision,
                "final_artifact_key": item.final_artifact_key,
                "intent_key": item.intent_key,
                "state": item.state.as_str(),
                "external_id": item.external_id,
                "retry_count": item.retry_count,
                "publish_authorization": item.publish_authorization,
            }
        });
        let mut child = Command::new(&self.program)
            .args(&self.args)
            // upload_worker constructs this adapter only for explicit --live.
            .env("PGRUST_SEVER_WORKER_LIVE", "1")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .map_err(|e| format!("spawn {}: {e}", self.program))?;
        if let Some(mut stdin) = child.stdin.take() {
            let bytes = serde_json::to_vec(&payload).map_err(|e| e.to_string())?;
            stdin
                .write_all(&bytes)
                .await
                .map_err(|e| format!("write stdin: {e}"))?;
        }
        let output = tokio::time::timeout(
            Duration::from_secs(self.timeout_secs),
            child.wait_with_output(),
        )
        .await
        .map_err(|_| format!("{} timed out after {}s", self.program, self.timeout_secs))?
        .map_err(|e| format!("wait {}: {e}", self.program))?;
        if !output.status.success() {
            return Err(format!(
                "{} exited {:?}: {}",
                self.program,
                output.status.code(),
                String::from_utf8_lossy(&output.stderr).trim()
            ));
        }
        serde_json::from_slice(&output.stdout).map_err(|e| format!("invalid adapter JSON: {e}"))
    }
}

#[async_trait]
impl UploadAdapter for CommandUploadAdapter {
    fn timeout_secs(&self) -> u64 {
        self.timeout_secs
    }

    async fn submit(&self, item: &DeliveryItemRow) -> UploadOutcome {
        match self.invoke("submit", item).await {
            Ok(v) => parse_submit_outcome(&v),
            Err(reason) => UploadOutcome::AmbiguousUnknown {
                reason: format!("adapter error after spawn: {reason}"),
            },
        }
    }

    async fn reconcile(&self, item: &DeliveryItemRow) -> ReconcileOutcome {
        match self.invoke("reconcile", item).await {
            Ok(v) => parse_reconcile_outcome(&v),
            Err(reason) => ReconcileOutcome::RetryLater { reason },
        }
    }
}

fn valid_confirmation(v: &Value) -> bool {
    v["external_id"]
        .as_str()
        .is_some_and(|id| !id.trim().is_empty() && !id.trim().starts_with("dryrun:"))
        && [v, &v["evidence"]]
            .iter()
            .all(|value| value["dry_run"] != true && value["dry_run_reconciled"] != true)
}

pub fn parse_submit_outcome(v: &Value) -> UploadOutcome {
    match v["outcome"].as_str().unwrap_or("") {
        "confirmed" if valid_confirmation(v) => UploadOutcome::Confirmed {
            external_id: v["external_id"].as_str().unwrap_or_default().to_string(),
            evidence: v.get("evidence").cloned().unwrap_or(Value::Null),
        },
        "retryable" => UploadOutcome::Retryable {
            reason: v["reason"]
                .as_str()
                .unwrap_or("adapter_retryable")
                .to_string(),
            retry_after_ms: v["retry_after_ms"].as_i64().unwrap_or(5_000).max(1_000),
        },
        "permanent" => UploadOutcome::Permanent {
            reason: v["reason"]
                .as_str()
                .unwrap_or("adapter_permanent")
                .to_string(),
        },
        other => UploadOutcome::AmbiguousUnknown {
            reason: if other.is_empty() {
                "adapter returned unknown outcome".into()
            } else {
                format!("adapter outcome: {other}")
            },
        },
    }
}

pub fn parse_reconcile_outcome(v: &Value) -> ReconcileOutcome {
    match v["outcome"].as_str().unwrap_or("") {
        "confirmed" if valid_confirmation(v) => ReconcileOutcome::Confirmed {
            external_id: v["external_id"].as_str().unwrap_or_default().to_string(),
            evidence: v.get("evidence").cloned().unwrap_or(Value::Null),
        },
        "not_found_on_remote" => ReconcileOutcome::NotFoundOnRemote,
        "retry_later" => ReconcileOutcome::RetryLater {
            reason: v["reason"]
                .as_str()
                .unwrap_or("adapter_reconcile_retry_later")
                .to_string(),
        },
        other => ReconcileOutcome::RetryLater {
            reason: format!("adapter reconcile outcome: {other}"),
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_command_adapter_outcomes() {
        for id in ["", " ", "dryrun:fake"] {
            let result = json!({"outcome":"confirmed","external_id":id});
            assert!(matches!(
                parse_submit_outcome(&result),
                UploadOutcome::AmbiguousUnknown { .. }
            ));
            assert!(matches!(
                parse_reconcile_outcome(&result),
                ReconcileOutcome::RetryLater { .. }
            ));
        }
        assert!(matches!(
            parse_submit_outcome(&json!({"outcome":"confirmed","external_id":"yt_1","evidence":{"via":"api"}})),
            UploadOutcome::Confirmed { external_id, .. } if external_id == "yt_1"
        ));
        assert!(matches!(
            parse_submit_outcome(&json!({"outcome":"retryable","retry_after_ms":12000})),
            UploadOutcome::Retryable {
                retry_after_ms: 12000,
                ..
            }
        ));
        assert!(matches!(
            parse_submit_outcome(&json!({"outcome":"ambiguous_unknown","reason":"timeout"})),
            UploadOutcome::AmbiguousUnknown { .. }
        ));
        assert!(matches!(
            parse_submit_outcome(&json!({"outcome":"weird"})),
            UploadOutcome::AmbiguousUnknown { .. }
        ));
        assert!(matches!(
            parse_reconcile_outcome(&json!({"outcome":"not_found_on_remote"})),
            ReconcileOutcome::NotFoundOnRemote
        ));
        assert!(matches!(
            parse_reconcile_outcome(&json!({"outcome":"confirmed","external_id":"x"})),
            ReconcileOutcome::Confirmed { external_id, .. } if external_id == "x"
        ));
    }
}
