use super::{ControlPlaneClient, Duration, Instant, SdkError, WorkerConfig};
use serde_json::{json, Value};
use tokio::task::JoinHandle;

pub(super) fn sequential(mut cfg: WorkerConfig) -> WorkerConfig {
    // A queued lease would have no heartbeat until its predecessor completed.
    cfg.max_tasks = 1;
    cfg
}

pub(super) fn snapshot(
    configured: &[String],
    admitted: &[String],
    reason: impl Fn(&str) -> Option<&'static str>,
) -> Value {
    let mut reasons = json!({});
    for stage in configured {
        if !admitted.contains(stage) {
            reasons[stage.as_str()] = json!(reason(stage).unwrap_or("gpu_unavailable"));
        }
    }
    json!({"configured_stages":configured,"admitted_stages":admitted,"reasons":reasons})
}

#[derive(Default)]
struct Schedule {
    last: Option<Instant>,
    retry: Option<Instant>,
    failures: u32,
}
impl Schedule {
    fn due(&self, now: Instant, changed: bool) -> bool {
        if let Some(retry) = self.retry {
            return now >= retry;
        }
        // Coalesce rapid alternation caused by voluntary GPU lock yields.
        self.last.is_none_or(|last| {
            now.duration_since(last) >= Duration::from_secs(if changed { 1 } else { 15 })
        })
    }
    fn finish(&mut self, now: Instant, success: bool) {
        if success {
            self.failures = 0;
            self.retry = None;
        } else {
            self.failures = (self.failures + 1).min(5);
            self.retry = Some(now + Duration::from_secs((1u64 << self.failures).min(30)));
        }
    }
}

#[derive(Debug, PartialEq)]
enum Outcome {
    Sent,
    Unsupported,
    Fenced,
    Failed,
}
fn outcome(result: Result<(), SdkError>) -> Outcome {
    match result {
        Ok(()) => Outcome::Sent,
        Err(SdkError::Api {
            status: 404 | 405, ..
        }) => Outcome::Unsupported,
        Err(SdkError::LeaseConflict(_) | SdkError::Api { status: 409, .. }) => Outcome::Fenced,
        Err(_) => Outcome::Failed,
    }
}

#[derive(Default)]
pub(super) struct Reporter {
    schedule: Schedule,
    previous: Option<Value>,
    pending: Option<JoinHandle<Outcome>>,
    sequence: i64,
    session: Option<uuid::Uuid>,
}
impl Drop for Reporter {
    fn drop(&mut self) {
        if let Some(task) = &self.pending {
            task.abort();
        }
    }
}
impl Reporter {
    // Only join completed requests. Neither permits nor shutdown enter the task.
    pub(super) async fn observe(
        &mut self,
        client: &ControlPlaneClient,
        cfg: &WorkerConfig,
        identity: Option<&Value>,
        mut report: Value,
    ) -> bool {
        report["stt_profile"] = json!(cfg.stt_profile);
        if let Some(task) = &self.pending {
            if !task.is_finished() {
                return true;
            }
            match self
                .pending
                .take()
                .unwrap()
                .await
                .unwrap_or(Outcome::Failed)
            {
                Outcome::Fenced => return false,
                Outcome::Unsupported => {
                    self.schedule.retry = Some(Instant::now() + Duration::from_secs(300));
                    return true;
                }
                Outcome::Sent => self.schedule.finish(Instant::now(), true),
                Outcome::Failed => {
                    self.schedule.finish(Instant::now(), false);
                    eprintln!("[{}] admission registration failed", cfg.worker_id);
                }
            }
        }
        let now = Instant::now();
        if self
            .schedule
            .due(now, self.previous.as_ref() != Some(&report))
        {
            self.schedule.last = Some(now);
            self.previous = Some(report.clone());
            let (client, cfg, identity) = (client.clone(), cfg.clone(), identity.cloned());
            self.sequence += 1;
            let sequence = self.sequence;
            let session = *self.session.get_or_insert_with(uuid::Uuid::new_v4);
            self.pending = Some(tokio::spawn(async move {
                match tokio::time::timeout(
                    Duration::from_secs(3),
                    client.register_sequenced(&cfg, identity.as_ref(), report, sequence, session),
                )
                .await
                {
                    Ok(result) => outcome(result),
                    Err(_) => Outcome::Failed,
                }
            }));
        }
        true
    }
}

// Refresh only returns on a registration fence. Keep polling the same lease
// future so the SDK alone decides when execution must stop.
pub(super) async fn drain<T>(
    work: impl std::future::Future<Output = T>,
    refresh: impl std::future::Future<Output = ()>,
    fenced: &mut bool,
) -> T {
    tokio::pin!(work);
    tokio::select! {
        biased;
        result = &mut work => result,
        _ = refresh => {
            *fenced = true;
            work.await
        }
    }
}

#[cfg(test)]
mod drain_tests {
    use super::*;

    #[tokio::test]
    async fn pending_refresh_does_not_delay_completion() {
        let mut fenced = false;
        tokio::time::timeout(
            Duration::from_secs(1),
            drain(
                tokio::task::yield_now(),
                std::future::pending(),
                &mut fenced,
            ),
        )
        .await
        .unwrap();
        assert!(!fenced);
    }

    #[tokio::test]
    async fn fence_drains_the_original_work_once() {
        let (send, receive) = tokio::sync::oneshot::channel();
        let mut fenced = false;
        let work = async { receive.await.unwrap() };
        let refresh = async { send.send(42).unwrap() };
        let result =
            tokio::time::timeout(Duration::from_secs(1), drain(work, refresh, &mut fenced))
                .await
                .unwrap();
        assert_eq!(result, 42);
        assert!(fenced);
    }
}

#[cfg(test)]
#[path = "registration_tests.rs"]
mod registration_tests;
