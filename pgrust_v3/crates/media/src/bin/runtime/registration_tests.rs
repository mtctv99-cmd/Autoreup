use super::*;

#[test]
fn cadence_and_bounded_retry() {
    let now = Instant::now();
    let mut schedule = Schedule::default();
    assert!(schedule.due(now, false));
    schedule.last = Some(now);
    assert!(!schedule.due(now, true));
    assert!(schedule.due(now + Duration::from_secs(1), true));
    assert!(!schedule.due(now + Duration::from_secs(14), false));
    assert!(schedule.due(now + Duration::from_secs(15), false));
    for secs in [2, 4, 8, 16, 30, 30] {
        schedule.finish(now, false);
        assert!(!schedule.due(now + Duration::from_secs(secs - 1), true));
        assert!(schedule.due(now + Duration::from_secs(secs), false));
    }
    schedule.finish(now, true);
    assert!(schedule.due(now + Duration::from_secs(1), true));
}

#[test]
fn ready_partial_blocked_and_recovered() {
    let mut cfg = WorkerConfig::new("worker", &["download", "stt"]);
    cfg.max_tasks = 9;
    let cfg = sequential(cfg);
    assert_eq!(cfg.max_tasks, 1);
    let all = &cfg.stages;
    let ready = snapshot(all, all, |_| panic!());
    assert_eq!(ready["reasons"], json!({}));
    assert_eq!(
        snapshot(all, &all[..1], |_| Some("gpu_busy")),
        json!({"configured_stages":["download","stt"],"admitted_stages":["download"],"reasons":{"stt":"gpu_busy"}})
    );
    assert_eq!(
        snapshot(&all[1..], &[], |_| None)["reasons"],
        json!({"stt":"gpu_unavailable"})
    );
    assert_eq!(snapshot(all, all, |_| Some("gpu_memory")), ready);
}

#[test]
fn registration_errors_never_trigger_identity_fallback() {
    let api = |status| {
        outcome(Err(SdkError::Api {
            status,
            message: String::new(),
        }))
    };
    assert_eq!(api(404), Outcome::Unsupported);
    assert_eq!(api(405), Outcome::Unsupported);
    assert_eq!(api(500), Outcome::Failed);
    assert_eq!(
        outcome(Err(SdkError::LeaseConflict(String::new()))),
        Outcome::Fenced
    );
}

#[tokio::test]
async fn pending_registration_does_not_wait_or_dispatch_twice_and_fence_stops_loop() {
    let client = ControlPlaneClient::new("invalid://unused", None).unwrap();
    let cfg = WorkerConfig::new("worker", &["stt"]);
    let (send, receive) = tokio::sync::oneshot::channel();
    let mut reporter = Reporter::default();
    reporter.pending = Some(tokio::spawn(async move { receive.await.unwrap() }));
    let report = snapshot(&cfg.stages, &[], |_| Some("gpu_memory"));
    assert!(tokio::time::timeout(
        Duration::from_secs(1),
        reporter.observe(&client, &cfg, None, report.clone())
    )
    .await
    .unwrap());
    send.send(Outcome::Fenced).unwrap();
    while !reporter.pending.as_ref().unwrap().is_finished() {
        tokio::task::yield_now().await;
    }
    assert!(!reporter.observe(&client, &cfg, None, report).await);
    assert!(reporter.pending.is_none());
    assert!(reporter.schedule.last.is_none());
}

#[tokio::test]
async fn unsupported_registration_is_retried_after_upgrade() {
    let client = ControlPlaneClient::new("invalid://unused", None).unwrap();
    let cfg = WorkerConfig::new("worker", &["stt"]);
    let mut reporter = Reporter::default();
    reporter.pending = Some(tokio::spawn(async { Outcome::Unsupported }));
    while !reporter.pending.as_ref().unwrap().is_finished() {
        tokio::task::yield_now().await;
    }
    assert!(
        reporter
            .observe(&client, &cfg, None, snapshot(&cfg.stages, &[], |_| None))
            .await
    );
    let now = Instant::now();
    assert!(!reporter.schedule.due(now + Duration::from_secs(290), true));
    assert!(reporter.schedule.due(now + Duration::from_secs(301), false));
}
