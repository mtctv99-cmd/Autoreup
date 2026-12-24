use std::collections::HashSet;

use discovery::{
    classify_source, filter_unseen_episodes, parse_episode_range, AccessScope, DiscoveredEpisode,
    DiscoveryCursorRecord, PgDiscoveryRepo, SourceError, SourceProvider,
};

#[test]
fn discovery_source_classification_and_ssrf_and_policy_guards() {
    let local = classify_source("dramas/ep_01.mp4").unwrap();
    assert_eq!(local.provider, SourceProvider::Local);
    assert_eq!(local.access_scope, AccessScope::AuthorizedLocal);

    let bili = classify_source("https://www.bilibili.com/video/BV1xx411c7mD?p=3&spm=abc").unwrap();
    assert_eq!(bili.provider, SourceProvider::Bilibili);
    assert_eq!(bili.external_id, "BV1xx411c7mD");
    assert_eq!(bili.part_number, Some(3));
    assert_eq!(
        bili.canonical_url,
        "https://www.bilibili.com/video/BV1xx411c7mD?p=3"
    );

    let iqiyi = classify_source("https://www.iqiyi.com/v_12345.html?from=home").unwrap();
    assert_eq!(iqiyi.provider, SourceProvider::Iqiyi);
    assert_eq!(iqiyi.access_scope, AccessScope::PublicMetadata);

    assert!(matches!(
        classify_source("https://hongguoduanju.com/play/123"),
        Err(SourceError::PolicyDenied(_))
    ));
    assert!(matches!(
        classify_source("http://127.0.0.1:8080/internal.mp4"),
        Err(SourceError::Invalid(_))
    ));
    assert!(matches!(
        classify_source("../escape.mp4"),
        Err(SourceError::Invalid(_))
    ));
}

#[test]
fn t13_episode_range_and_unseen_filtering() {
    let allowed = parse_episode_range("1-2,4").unwrap();
    assert_eq!(allowed, vec![1, 2, 4]);
    let seen = HashSet::from([("ep1".to_string(), "keep".to_string())]);
    let candidates = vec![
        DiscoveredEpisode {
            external_episode_id: "ep1".into(),
            episode_number: Some(1),
            title: "E1".into(),
            episode_url: "https://example.com/1".into(),
            subtitle_policy: "keep".into(),
            duration_ms: None,
        },
        DiscoveredEpisode {
            external_episode_id: "ep2".into(),
            episode_number: Some(2),
            title: "E2".into(),
            episode_url: "https://example.com/2".into(),
            subtitle_policy: "keep".into(),
            duration_ms: None,
        },
        DiscoveredEpisode {
            external_episode_id: "ep3".into(),
            episode_number: Some(3),
            title: "E3".into(),
            episode_url: "https://example.com/3".into(),
            subtitle_policy: "keep".into(),
            duration_ms: None,
        },
    ];
    let filtered = filter_unseen_episodes(&candidates, &seen, Some(&allowed));
    assert_eq!(filtered.len(), 1);
    assert_eq!(filtered[0].external_episode_id, "ep2");
}

#[tokio::test]
async fn t13_pg_discovery_cursor_restart_does_not_duplicate_items() {
    let Ok(url) = std::env::var("PGRUST_TEST_DATABASE_URL") else {
        return;
    };
    let pool = sqlx::postgres::PgPoolOptions::new()
        .max_connections(4)
        .connect(&url)
        .await
        .unwrap();
    let repo = PgDiscoveryRepo::new(pool.clone());
    let desc = classify_source("https://www.bilibili.com/video/BV1ab411c7xy").unwrap();
    let rev = repo
        .upsert_source_revision(&desc, "Test Series", None, Some(120_000), None)
        .await
        .unwrap();
    assert!(rev > 0);

    let cursor_id = format!("cur_{}", std::process::id());
    repo.upsert_cursor(&DiscoveryCursorRecord {
        source_id: cursor_id.clone(),
        source_type: "playlist".into(),
        canonical_url: desc.canonical_url.clone(),
        anchor_url: desc.canonical_url.clone(),
        cursor_token: "p1".into(),
        drip_interval_secs: 60,
    })
    .await
    .unwrap();

    let eps = vec![
        DiscoveredEpisode {
            external_episode_id: "ep_1".into(),
            episode_number: Some(1),
            title: "Ep 1".into(),
            episode_url: "https://www.bilibili.com/video/BV1ab411c7xy?p=1".into(),
            subtitle_policy: "keep".into(),
            duration_ms: None,
        },
        DiscoveredEpisode {
            external_episode_id: "ep_2".into(),
            episode_number: Some(2),
            title: "Ep 2".into(),
            episode_url: "https://www.bilibili.com/video/BV1ab411c7xy?p=2".into(),
            subtitle_policy: "keep".into(),
            duration_ms: None,
        },
    ];
    let n1 = repo
        .record_scan_results(&cursor_id, "p2", &eps)
        .await
        .unwrap();
    assert_eq!(n1, 2);
    let n2 = repo
        .record_scan_results(&cursor_id, "p2", &eps)
        .await
        .unwrap();
    assert_eq!(n2, 0);

    let loaded = repo.load_cursor(&cursor_id).await.unwrap().unwrap();
    assert_eq!(loaded.cursor_token, "p2");
    let counts = repo.count_items_by_status(&cursor_id).await.unwrap();
    assert_eq!(counts["discovered"], 2);
}
