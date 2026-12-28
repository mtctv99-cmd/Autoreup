use serde_json::json;
use uuid::Uuid;

use domain::{
    compute_priority_score, compute_priority_with_aging, content_fingerprint,
    evaluate_backpressure, evaluate_backpressure_with_disk, evaluate_retry, fingerprint_matches,
    redact_secrets, validate_delivery_transition, validate_job_transition, validate_outbound_url,
    validate_relative_storage_key, validate_stage_transition, validate_task_state_transition,
    AudioMode, BackpressureConfig, BackpressureDecision, BackpressureSnapshot, BarrierSpec,
    DeliveryState, DeviceCapacity, ErrorClass, FencingError, JobStatus, LaneKey, LeaseGuard,
    NodeCapacity, NodeResourcePool, NvencError, NvencGovernor, PipelineStage, PriorityInput,
    PublishIntentKey, ResourceError, ResourceRequest, RetryBudget, RetryDecision, RevisionTable,
    SecurityError, SlotKind, StageState, SubtitlePolicy, TaskState, TransitionError,
    PIPELINE_STAGES,
};

#[test]
fn main_pipeline_and_thumbnail_have_independent_ends() {
    assert_eq!(PIPELINE_STAGES.len(), 14);
    assert_eq!(PIPELINE_STAGES[0], PipelineStage::JobInit);
    assert_eq!(PipelineStage::Stt.next(), Some(PipelineStage::CleanChunk));
    assert_eq!(
        PipelineStage::FinalConcat.next(),
        Some(PipelineStage::Publish)
    );
    assert_eq!(PipelineStage::Publish.next(), None);
    assert_eq!(PipelineStage::Thumbnail.next(), None);
    assert_eq!(
        domain::downstream_stages_for_rollback(PipelineStage::Thumbnail),
        [PipelineStage::Thumbnail]
    );
    assert!(
        !domain::downstream_stages_for_rollback(PipelineStage::OverlayChunk)
            .contains(&PipelineStage::Thumbnail)
    );
}

#[test]
fn multi_lang_lanes_keep_non_lang_stages_shared() {
    let stt_lane = LaneKey::new("job1", PipelineStage::Stt, "en", Some(2), None);
    assert_eq!(stt_lane.language, "");
    assert_eq!(stt_lane.item_key(), "job1:c2");

    let tts_lane = LaneKey::new("job1", PipelineStage::Tts, "en", Some(2), Some(5));
    assert_eq!(tts_lane.language, "en");
    assert_eq!(tts_lane.item_key(), "job1:c2:s5:en");
}

#[test]
fn forward_stage_transitions_treat_done_as_terminal() {
    assert!(validate_stage_transition(StageState::Pending, StageState::Running).is_ok());
    assert!(validate_stage_transition(StageState::Running, StageState::Done).is_ok());
    assert!(validate_stage_transition(StageState::Failed, StageState::RetryScheduled).is_ok());
    assert_eq!(
        validate_stage_transition(StageState::Done, StageState::Pending),
        Err(TransitionError::InvalidStageTransition {
            from: StageState::Done,
            to: StageState::Pending,
        })
    );
}

#[test]
fn job_status_transitions_match_contract() {
    assert!(validate_job_transition(JobStatus::Pending, JobStatus::Running).is_ok());
    assert!(validate_job_transition(JobStatus::Running, JobStatus::ReadyForUpload).is_ok());
    assert!(validate_job_transition(JobStatus::UploadFailed, JobStatus::Uploaded).is_ok());
    assert!(validate_job_transition(JobStatus::Completed, JobStatus::Running).is_err());
}

#[test]
fn independent_language_revisions_do_not_invalidate_other_lanes() {
    let mut revs = RevisionTable::new();
    let known = vec!["vi".to_string(), "en".to_string()];

    // Rollback only tts:en -> bumps tts:en, overlay_chunk:en, final_concat:en, publish:en.
    revs.bump_rollback("job1", PipelineStage::Tts, "en", &known);

    assert_eq!(revs.current("job1", PipelineStage::Tts, "en"), 1);
    assert_eq!(revs.current("job1", PipelineStage::OverlayChunk, "en"), 1);
    assert_eq!(revs.current("job1", PipelineStage::FinalConcat, "en"), 1);
    assert_eq!(revs.current("job1", PipelineStage::Publish, "en"), 1);

    // Vietnamese lane and shared STT remain unaffected at revision 0.
    assert_eq!(revs.current("job1", PipelineStage::Tts, "vi"), 0);
    assert_eq!(revs.current("job1", PipelineStage::OverlayChunk, "vi"), 0);
    assert_eq!(revs.current("job1", PipelineStage::Stt, ""), 0);

    // Shared upstream rollback bumps both languages downstream.
    revs.bump_rollback("job1", PipelineStage::Stt, "", &known);
    assert_eq!(revs.current("job1", PipelineStage::Stt, ""), 1);
    assert_eq!(revs.current("job1", PipelineStage::Tts, "vi"), 1);
    assert_eq!(revs.current("job1", PipelineStage::Tts, "en"), 2);
}

#[test]
fn lease_guard_fencing_errors_explicit() {
    let lease = Uuid::new_v4();
    let other_lease = Uuid::new_v4();
    let guard = LeaseGuard {
        lease_id: lease,
        fencing_token: 4,
        task_revision: 2,
    };

    assert!(matches!(
        guard.verify(other_lease, 4, 2, PipelineStage::Tts, "en"),
        Err(FencingError::StaleLease { .. })
    ));
    assert_eq!(
        guard.verify(lease, 3, 2, PipelineStage::Tts, "en"),
        Err(FencingError::StaleFencingToken {
            expected: 4,
            actual: 3,
        })
    );
    assert_eq!(
        guard.verify(lease, 4, 3, PipelineStage::Tts, "en"),
        Err(FencingError::ObsoleteRevision {
            stage: PipelineStage::Tts,
            language: "en".to_string(),
            current: 3,
            task: 2,
        })
    );
}

#[test]
fn priority_scoring_favors_near_complete_jobs_to_avoid_99_pct_stall() {
    let near_done = compute_priority_score(PriorityInput {
        stage: PipelineStage::OverlayChunk,
        total_chunks: 100,
        remaining_chunks: 1,
        priority_boost: 0,
        active_tasks_for_job: 1,
    });
    let freshly_started = compute_priority_score(PriorityInput {
        stage: PipelineStage::OverlayChunk,
        total_chunks: 100,
        remaining_chunks: 90,
        priority_boost: 0,
        active_tasks_for_job: 1,
    });
    assert!(
        near_done > freshly_started + 200.0,
        "near_done={near_done} should strongly beat freshly_started={freshly_started}"
    );

    let final_concat = compute_priority_score(PriorityInput {
        stage: PipelineStage::FinalConcat,
        total_chunks: 10,
        remaining_chunks: 1,
        priority_boost: 0,
        active_tasks_for_job: 0,
    });
    assert!(final_concat > near_done);
}

#[test]
fn backpressure_throttles_tts_producers_without_stalling_consumers() {
    let cfg = BackpressureConfig {
        max_pending_tts_segments: 100,
        tts_resume_watermark: 70,
        max_pending_overlay_chunks: 50,
        max_active_jobs: 8,
    };
    let high_tts = BackpressureSnapshot {
        pending_tts_segments: 120,
        pending_overlay_chunks: 10,
        active_jobs: 4,
    };

    assert!(evaluate_backpressure(PipelineStage::Tts, cfg, high_tts, false).is_admitted());
    assert!(!evaluate_backpressure(PipelineStage::Translate, cfg, high_tts, false).is_admitted());
    assert!(!evaluate_backpressure(PipelineStage::Download, cfg, high_tts, false).is_admitted());

    // Downstream stages MUST remain admitted (zero Head-of-Line blocking).
    assert_eq!(
        evaluate_backpressure(PipelineStage::OverlayChunk, cfg, high_tts, false),
        BackpressureDecision::Admit
    );
    assert_eq!(
        evaluate_backpressure(PipelineStage::FinalConcat, cfg, high_tts, false),
        BackpressureDecision::Admit
    );
    assert_eq!(
        evaluate_backpressure(PipelineStage::Publish, cfg, high_tts, false),
        BackpressureDecision::Admit
    );

    // Hysteresis: still throttled at 80 (< 100, >= 70) when previously throttled.
    let mid_tts = BackpressureSnapshot {
        pending_tts_segments: 80,
        pending_overlay_chunks: 10,
        active_jobs: 4,
    };
    assert!(!evaluate_backpressure(PipelineStage::Translate, cfg, mid_tts, true).is_admitted());
    assert!(evaluate_backpressure(PipelineStage::Translate, cfg, mid_tts, false).is_admitted());
    assert!(evaluate_backpressure(PipelineStage::Tts, cfg, mid_tts, true).is_admitted());
    let full_render = BackpressureSnapshot {
        pending_overlay_chunks: 50,
        ..mid_tts
    };
    assert!(!evaluate_backpressure(PipelineStage::Tts, cfg, full_render, false).is_admitted());
    let below_resume = BackpressureSnapshot {
        pending_tts_segments: 69,
        ..mid_tts
    };
    assert!(evaluate_backpressure(PipelineStage::Translate, cfg, below_resume, true).is_admitted());
}

#[test]
fn nvenc_governor_balances_multi_gpu_and_isolates_oom() {
    let mut gov = NvencGovernor::new();
    gov.configure_gpu(0, "RTX 3080", 10240, SlotKind::Nvenc, 2);
    gov.configure_gpu(1, "RTX 3060 Ti", 8192, SlotKind::Nvenc, 2);

    let l1 = Uuid::new_v4();
    let l2 = Uuid::new_v4();
    let l3 = Uuid::new_v4();

    // First acquire goes to gpu 0 (or least loaded), second goes to gpu 1 for load balance.
    let a1 = gov
        .acquire(1, l1, 1, "w1", SlotKind::Nvenc, None, 1_000, 30_000)
        .unwrap();
    let a2 = gov
        .acquire(2, l2, 1, "w2", SlotKind::Nvenc, None, 1_000, 30_000)
        .unwrap();
    assert_ne!(a1.gpu_index, a2.gpu_index);

    // OOM on GPU 0 puts only GPU 0 in cooldown; GPU 1 keeps serving.
    gov.mark_oom(0, 60_000, 2_000, "CUDA_ERROR_OUT_OF_MEMORY");
    assert!(!gov.is_gpu_healthy(0, 10_000));
    assert!(gov.is_gpu_healthy(1, 10_000));

    let a3 = gov
        .acquire(3, l3, 1, "w3", SlotKind::Nvenc, Some(0), 10_000, 30_000)
        .unwrap();
    assert_eq!(a3.gpu_index, 1);

    // Now GPU 1 is full (2 slots) and GPU 0 is in cooldown -> NoSlotAvailable.
    let l4 = Uuid::new_v4();
    assert_eq!(
        gov.acquire(4, l4, 1, "w4", SlotKind::Nvenc, None, 10_000, 30_000),
        Err(NvencError::NoSlotAvailable {
            slot_kind: SlotKind::Nvenc
        })
    );

    // Renewing & releasing lease frees the slot.
    assert_eq!(gov.renew_for_lease(l3, 1, 50_000), 1);
    assert_eq!(gov.release_for_lease(l3, 1), 1);
    assert!(gov
        .acquire(4, l4, 1, "w4", SlotKind::Nvenc, None, 10_000, 30_000)
        .is_ok());

    // After cooldown expires, GPU 0 becomes eligible again.
    assert!(gov.is_gpu_healthy(0, 65_000));
}

#[test]
fn task_and_delivery_state_machines_enforce_invariants() {
    assert!(validate_task_state_transition(TaskState::Waiting, TaskState::Ready).is_ok());
    assert!(validate_task_state_transition(TaskState::Ready, TaskState::Leased).is_ok());
    assert!(validate_task_state_transition(TaskState::Leased, TaskState::Running).is_ok());
    assert!(validate_task_state_transition(TaskState::Running, TaskState::Committing).is_ok());
    assert!(validate_task_state_transition(TaskState::Committing, TaskState::Succeeded).is_ok());
    assert!(validate_task_state_transition(TaskState::Succeeded, TaskState::Ready).is_err());

    assert!(validate_delivery_transition(DeliveryState::Planned, DeliveryState::Ready).is_ok());
    assert!(validate_delivery_transition(DeliveryState::Ready, DeliveryState::Submitting).is_ok());
    assert!(
        validate_delivery_transition(DeliveryState::Submitting, DeliveryState::Unknown).is_ok()
    );
    // Unknown must be reconciled to Confirmed / RetryWait / Failed â€” never jump back to Submitting.
    assert!(
        validate_delivery_transition(DeliveryState::Unknown, DeliveryState::Submitting).is_err()
    );
    assert!(validate_delivery_transition(DeliveryState::Unknown, DeliveryState::Confirmed).is_ok());
    assert!(
        validate_delivery_transition(DeliveryState::Confirmed, DeliveryState::RetryWait).is_err()
    );

    let intent = PublishIntentKey {
        destination: "ch-yt-1".into(),
        final_revision: 2,
        publication_intent: "ep-03".into(),
    };
    assert_eq!(intent.canonical(), "ch-yt-1:rev2:ep-03");
    assert_eq!(
        SubtitlePolicy::for_platform("youtube"),
        SubtitlePolicy::Boxblur
    );
    assert_eq!(
        SubtitlePolicy::for_platform("facebook"),
        SubtitlePolicy::Keep
    );
    assert!(AudioMode::OriginalVocals.requires_demucs());
    assert!(!AudioMode::OriginalVocals.requires_tts());
}

#[test]
fn barrier_requires_frozen_generation_and_exact_ids() {
    let mut b = BarrierSpec::new(3);
    assert!(b.register_expected("c0"));
    assert!(b.register_expected("c1"));
    b.freeze();
    assert!(!b.register_expected("c2"));

    // Stale generation 2 is ignored even if ID matches.
    assert!(!b.mark_completed("c0", 2));
    assert!(!b.is_satisfied());

    assert!(b.mark_completed("c0", 3));
    assert_eq!(b.missing_ids(), vec!["c1".to_string()]);
    assert!(!b.is_satisfied());

    assert!(b.mark_completed("c1", 3));
    assert!(b.missing_ids().is_empty());
    assert!(b.is_satisfied());
}

#[test]
fn retry_budget_respects_attempts_elapsed_cost_and_capacity_exemptions() {
    let budget = RetryBudget {
        max_attempts: 4,
        max_elapsed_ms: 60_000,
        max_cost_usd: 1.50,
        base_backoff_ms: 1_000,
        max_backoff_ms: 10_000,
    };

    // Capacity wait does not burn attempts.
    assert!(matches!(
        evaluate_retry(budget, 3, 5_000, 0.2, ErrorClass::ResourceExhausted, 7),
        RetryDecision::RetryAfter {
            consume_attempt: false,
            ..
        }
    ));

    // Rate limit honors retry_after_ms.
    assert_eq!(
        evaluate_retry(
            budget,
            0,
            1_000,
            0.0,
            ErrorClass::RateLimit {
                retry_after_ms: 7_500
            },
            0
        ),
        RetryDecision::RetryAfter {
            delay_ms: 7_500,
            consume_attempt: true
        }
    );

    // Ambiguous external result demands reconciliation.
    assert!(matches!(
        evaluate_retry(budget, 0, 1_000, 0.0, ErrorClass::AmbiguousExternal, 0),
        RetryDecision::ReconcileRequired { .. }
    ));

    // Cost exhaustion -> dead-letter.
    assert!(matches!(
        evaluate_retry(budget, 0, 1_000, 1.50, ErrorClass::Transient, 0),
        RetryDecision::DeadLetter { .. }
    ));

    // Elapsed time exhaustion -> dead-letter.
    assert!(matches!(
        evaluate_retry(budget, 0, 60_000, 0.0, ErrorClass::Transient, 0),
        RetryDecision::DeadLetter { .. }
    ));
}

#[test]
fn multi_node_resource_pool_isolates_gpus_and_quarantines_unexited_leases() {
    let mut pool = NodeResourcePool::new();
    for node_id in ["node-a", "node-b"] {
        pool.upsert_node(NodeCapacity {
            node_id: node_id.into(),
            total_cpu_millicores: 8_000,
            used_cpu_millicores: 0,
            total_ram_mb: 16_384,
            used_ram_mb: 0,
            free_disk_mb: 20_000,
            min_disk_headroom_mb: 2_048,
            devices: vec![DeviceCapacity {
                device_id: "gpu-0".into(),
                kind: SlotKind::Nvenc,
                total_slots: 1,
                total_vram_mb: 4_096,
                free_vram_mb: 4_096,
                cooldown_until_ms: None,
                quarantine_until_ms: None,
            }],
        });
    }

    let req = ResourceRequest {
        gpu_slot_kind: Some(SlotKind::Nvenc),
        vram_mb: 1_500,
        ..Default::default()
    };
    let l_a = Uuid::new_v4();
    let l_b = Uuid::new_v4();
    let a = pool
        .reserve(l_a, 1, Some("node-a"), req.clone(), 1_000, 10_000)
        .unwrap();
    let b = pool
        .reserve(l_b, 1, Some("node-b"), req.clone(), 1_000, 10_000)
        .unwrap();
    assert_eq!(a.node_id, "node-a");
    assert_eq!(b.node_id, "node-b");

    // Expire node-a lease WITHOUT confirmed process exit -> quarantined, slot stays blocked.
    assert!(pool.expire_lease(l_a, false, 30_000, 12_000));
    assert_eq!(
        pool.reserve(
            Uuid::new_v4(),
            1,
            Some("node-a"),
            req.clone(),
            12_500,
            10_000
        ),
        Err(ResourceError::CapacityExhausted)
    );

    // Once process exit is confirmed, slot becomes reusable.
    assert!(pool.confirm_process_exited(l_a));
    assert!(pool
        .reserve(Uuid::new_v4(), 1, Some("node-a"), req, 13_000, 10_000)
        .is_ok());
}

#[test]
fn aging_backpressure_fingerprint_and_security_guards() {
    let input = PriorityInput {
        stage: PipelineStage::Download,
        total_chunks: 10,
        remaining_chunks: 10,
        priority_boost: 0,
        active_tasks_for_job: 0,
    };
    assert!(compute_priority_with_aging(input, 3_600) > compute_priority_score(input) + 300.0);

    let disk_denied = evaluate_backpressure_with_disk(
        PipelineStage::Download,
        BackpressureConfig::default(),
        BackpressureSnapshot::default(),
        false,
        500,
        1_024,
    );
    assert!(!disk_denied.is_admitted());

    let fp1 = content_fingerprint(
        "stt",
        "authorized_local",
        "funasr-1.4",
        &json!({"b": 2, "a": 1}),
        &json!({"lang": "zh"}),
        &["deadbeef".into()],
    );
    let fp2 = content_fingerprint(
        "stt",
        "authorized_local",
        "funasr-1.4",
        &json!({"a": 1, "b": 2}),
        &json!({"lang": "zh"}),
        &["deadbeef".into()],
    );
    assert_eq!(fp1, fp2);
    assert!(fingerprint_matches(Some(&fp1), &fp2));

    assert!(validate_relative_storage_key("attempts/1/0/abc/output.mp4").is_ok());
    assert!(matches!(
        validate_relative_storage_key("../secret.txt"),
        Err(SecurityError::InvalidStorageKey(_))
    ));
    assert!(matches!(
        validate_relative_storage_key("attempts/CON.mp4"),
        Err(SecurityError::InvalidStorageKey(_))
    ));
    assert!(validate_outbound_url("https://www.bilibili.com/video/BV1xx", false).is_ok());
    assert!(validate_outbound_url("http://169.254.169.254/latest/meta-data", false).is_err());
    assert!(validate_outbound_url("http://127.0.0.1:8088/v1", false).is_err());
    assert!(validate_outbound_url("http://127.0.0.1:8088/v1", true).is_ok());

    let redacted =
        redact_secrets("Authorization: Bearer super_secret_token api_key=sk-1234567890abcd");
    assert!(!redacted.contains("super_secret_token"));
    assert!(!redacted.contains("sk-1234567890abcd"));
}
