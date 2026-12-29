use super::*;

#[tokio::test]
async fn drain_keeps_contention_and_completed_audio_across_ready_cancellation() {
    let mut set = tokio::task::JoinSet::<SpeechTask>::new();
    // Stage the fast-abort interleaving without racing the runtime scheduler.
    let cancelled = set.spawn(std::future::pending());
    cancelled.abort();
    let completed = set.spawn(async { Ok(("clip".into(), vec![1, 2], 42, false, None)) });
    while !cancelled.is_finished() || !completed.is_finished() {
        tokio::task::yield_now().await;
    }
    let busy = crate::ProviderFailure {
        class: ProviderErrorClass::TtsCapacityBusy,
        message: String::new(),
        retry_after_ms: None,
    };
    let mut left = 10;
    let mut fetched = HashMap::new();
    let err = drain_ready(
        Ok(Err(busy)),
        &mut set,
        None,
        &mut left,
        &HashMap::from([("clip".into(), 2)]),
        &mut fetched,
    )
    .await
    .unwrap_err();
    assert_eq!(err.class, ProviderErrorClass::TtsCapacityBusy);
    assert_eq!(fetched["clip"], (vec![1, 2], 42, false));
    assert_eq!(left, 6);
    assert!(set.is_empty());
}

#[tokio::test]
async fn drain_reports_unexpected_initial_cancellation() {
    let mut set = tokio::task::JoinSet::<SpeechTask>::new();
    set.spawn(std::future::pending()).abort();
    let first = set.join_next().await.unwrap();
    let err = drain_ready(
        first,
        &mut set,
        None,
        &mut 10,
        &HashMap::new(),
        &mut HashMap::new(),
    )
    .await
    .unwrap_err();
    assert_eq!(err.class, ProviderErrorClass::Transient);
}

#[test]
fn tts_http_status_redacts_response_and_preserves_quota_hints() {
    use ProviderErrorClass::*;
    for (statuses, class, delay) in [
        (&[400, 404, 405, 413, 415, 422][..], Configuration, None),
        (&[401, 403], Authentication, None),
        (&[408, 425, 500, 502, 504], Transient, None),
        (&[402, 429, 503], Quota, Some(12_500)),
    ] {
        for &status in statuses {
            let response = axum::http::Response::builder()
                .status(status as u16)
                .header("retry-after", "12.5")
                .header("x-detail", "private header")
                .body("private response body")
                .unwrap()
                .into();
            let error = check_tts_status(&response).unwrap_err();
            assert_eq!(error.class, class, "HTTP {status}");
            assert_eq!(error.retry_after_ms, delay);
            assert_eq!(error.message, format!("TTS HTTP {status}"));
        }
    }
}

#[test]
fn tts_503_requires_a_valid_retry_hint() {
    for hint in [None, Some("invalid")] {
        let mut builder = axum::http::Response::builder().status(503);
        if let Some(value) = hint {
            builder = builder.header("retry-after", value);
        }
        let response = builder.body("").unwrap().into();
        let error = check_tts_status(&response).unwrap_err();
        assert_eq!(error.class, ProviderErrorClass::Transient);
        assert_eq!(error.retry_after_ms, None);
    }
}

#[test]
fn compatibility_and_limits() {
    assert_eq!(batch_policy(None), (6, false));
    for raw in ["", "0", "1", "bad", "-2"] {
        assert_eq!(batch_policy(Some(raw)), (1, true));
    }
    assert_eq!(batch_policy(Some(" 2 ")), (2, true));
    assert_eq!(batch_policy(Some("20")), (6, true));
}

#[test]
fn stable_cost_order_only_for_parallel_backlogs() {
    let original = ["a", "bbb", "ccc", "dd"].map(|s| (String::new(), String::new(), s.to_owned()));
    let mut jobs = original.clone();
    for (limit, rolling) in [(1, true), (2, false), (4, true)] {
        order_pending(&mut jobs, limit, rolling);
        assert_eq!(jobs, original);
    }
    order_pending(&mut jobs, 2, true);
    assert_eq!(jobs.map(|j| j.2), ["bbb", "ccc", "dd", "a"]);
}

#[tokio::test]
async fn bounded_refill_and_failure() {
    tokio::time::timeout(Duration::from_secs(10), check_mock_batch())
        .await
        .expect("mock scheduler stalled");
}
async fn check_mock_batch() {
    use axum::{routing::post, Json, Router};
    use std::sync::Arc;
    use tokio::sync::{mpsc, Semaphore};
    let (tx, mut rx) = mpsc::unbounded_channel();
    let gate = Arc::new(Semaphore::new(0));
    let permits = gate.clone();
    let app = Router::new().route("/v1/audio/speech", post(move |Json(body): Json<serde_json::Value>| {
        let tx = tx.clone();
        let permits = permits.clone();
        async move {
            tx.send(body["input"].as_str().unwrap().to_owned()).unwrap();
            permits.acquire().await.unwrap().forget();
            let mut wav = b"RIFF\x26\0\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0\x80>\0\0\0}\0\0\x02\0\x10\0data\x02\0\0\0\x01\0".to_vec();
            wav[44] = body["input"].as_str().unwrap().len() as u8;
            if body["input"] == "fail" { (axum::http::StatusCode::TOO_MANY_REQUESTS, [("retry-after", "2.5")], Vec::new()) } else { (axum::http::StatusCode::OK, [("retry-after", "9")], wav) }
        }
    }));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let tier = TierConfig {
        tier_id: "mock".into(),
        role_tier: crate::RoleTier::Speech,
        base_url: format!("http://{}", listener.local_addr().unwrap()),
        model_id: "mock".into(),
        secret_env: String::new(),
        inline_secret: None,
        timeout_ms: 5000,
        priority: 1,
        enabled: true,
        allow_loopback: true,
    };
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    let client = RemoteTtsClient {
        http: reqwest::Client::builder().no_proxy().build().unwrap(),
    };
    let items = ["hi", "longest", "medium", "hi"]
        .into_iter()
        .enumerate()
        .map(|(i, text)| TtsBatchItem {
            id: i.to_string(),
            voice_id: "mock".into(),
            language: "en".into(),
            text: text.into(),
        })
        .collect::<Vec<_>>();
    let mut cache = HashMap::new();
    let (result, ()) = tokio::join!(
        synthesize_scheduled(&client, &tier, &items, &mut cache, "unused", (2, true)),
        async {
            let mut first = [rx.recv().await.unwrap(), rx.recv().await.unwrap()];
            first.sort();
            assert_eq!(first, ["longest", "medium"]);
            assert!(tokio::time::timeout(Duration::from_millis(50), rx.recv())
                .await
                .is_err());
            gate.add_permits(1);
            assert_eq!(rx.recv().await.unwrap(), "hi");
            gate.add_permits(2);
        }
    );
    let out = result.unwrap();
    assert_eq!(out.len(), 4);
    for (i, r) in out.iter().enumerate() {
        assert_eq!(r.id, i.to_string());
        assert_eq!(r.wav_bytes[44] as usize, items[i].text.len());
        assert_eq!(r.from_cache, i == 3);
    }
    let mut alternate = tier.clone();
    let other = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    alternate.base_url = format!("http://{}", other.local_addr().unwrap());
    let mut sample = out[0].wav_bytes.clone();
    sample[44] = 99;
    let app = Router::new().route("/v1/audio/speech", post(move || async move { sample }));
    let second = tokio::spawn(async move { axum::serve(other, app).await.unwrap() });
    let different = synthesize_scheduled(
        &client,
        &alternate,
        &items[..1],
        &mut cache,
        "unused",
        (1, true),
    )
    .await
    .unwrap();
    assert_ne!(out[0].cache_key, different[0].cache_key);
    assert_eq!(different[0].wav_bytes[44], 99);
    second.abort();
    alternate.base_url.push_str("/v1/");
    let cached = synthesize_scheduled(
        &client,
        &alternate,
        &items[..1],
        &mut cache,
        "unused",
        (1, true),
    )
    .await
    .unwrap();
    assert!(cached[0].from_cache);
    let digest = |t: &TierConfig, rev: &str| cache_namespace(t, rev).unwrap().finalize();
    assert_ne!(digest(&tier, "a"), digest(&tier, "b"));
    alternate.base_url = format!("{}/nested", tier.base_url);
    assert_ne!(digest(&tier, ""), digest(&alternate, ""));
    alternate.base_url = tier.base_url.replace("127.0.0.1", "localhost");
    assert_ne!(digest(&tier, ""), digest(&alternate, ""));
    let mut retry = items;
    retry[0].text = "fail".into();
    retry[1].text = "later".into();
    gate.add_permits(1);
    assert!(
        synthesize_scheduled(&client, &tier, &retry, &mut cache, "unused", (1, true))
            .await
            .unwrap_err()
            .contains("429")
    );
    assert_eq!(rx.recv().await.unwrap(), "fail");
    assert!(rx.try_recv().is_err());
    assert_eq!(cache.len(), 4);
    let before = cache.clone();
    retry[1].text = "fail".into();
    for text in ["alpha", "beta", "gamma"] {
        retry[0].text = text.into();
        gate.add_permits(2);
        let err = synthesize_scheduled(&client, &tier, &retry, &mut cache, "unused", (1, true))
            .await
            .unwrap_err();
        assert_eq!(err.class, ProviderErrorClass::Quota);
        assert_eq!(err.retry_after_ms, Some(2500));
        assert_eq!(rx.recv().await.unwrap(), text);
        assert_eq!(rx.recv().await.unwrap(), "fail");
        assert_eq!(cache, before);
    }
    // Third dispatch proves one parallel result was staged before cancellation.
    retry[1].text = "delta".into();
    retry[2].text = "epsilon".into();
    gate.add_permits(1);
    tokio::select! {
        _ = synthesize_scheduled(&client, &tier, &retry, &mut cache, "unused", (2, true)) => panic!("unexpected completion"),
        () = async { for _ in 0..3 { rx.recv().await.unwrap(); } } => {}
    }
    assert_eq!(cache, before);
    gate.add_permits(3);
    cache.insert(out[0].cache_key.clone(), vec![0]);
    let corrupt = cache.clone();
    let mixed = [retry[0].clone(), retry[3].clone()];
    assert!(
        synthesize_scheduled(&client, &tier, &mixed, &mut cache, "unused", (1, true))
            .await
            .is_err()
    );
    assert_eq!(rx.recv().await.unwrap(), "gamma");
    assert_eq!(cache, corrupt);
    server.abort();
}

#[test]
fn staged_wav_budget_counts_duplicates_and_rejects_overflow() {
    let mut left = MAX_WAV;
    charge_batch(&mut left, MAX_WAV / 2, 2).unwrap();
    assert_eq!(left, 0);
    assert!(charge_batch(&mut left, 1, 1).is_err());
    assert!(charge_batch(&mut left, usize::MAX, 2).is_err());
}

#[tokio::test]
async fn response_and_decoder_limits() {
    assert_eq!(bounded_output(&b"abcd"[..], 4).await.unwrap(), b"abcd");
    assert_eq!(
        bounded_output(&b"abcde"[..], 4).await.unwrap_err().0,
        ProviderErrorClass::InvalidResponse
    );
    for headers in [
        "Content-Length: 5\r\n\r\nabcde",
        "Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n",
    ] {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            let mut header = [0u8; 4];
            while &header != b"\r\n\r\n" {
                header.rotate_left(1);
                stream.read_exact(&mut header[3..]).await.unwrap();
            }
            stream
                .write_all(format!("HTTP/1.1 200 OK\r\n{headers}").as_bytes())
                .await
                .unwrap();
        });
        let mut resp = reqwest::Client::builder()
            .no_proxy()
            .build()
            .unwrap()
            .get(format!("http://{addr}"))
            .timeout(Duration::from_secs(3))
            .send()
            .await
            .unwrap();
        assert_eq!(
            read_response(&mut resp, 4).await.unwrap_err().0,
            ProviderErrorClass::InvalidResponse
        );
        server.await.unwrap();
    }
}

#[test]
#[ignore = "subprocess fixture for decoder cancellation"]
fn decoder_fixture() {
    let port: u16 = std::env::var("TTS_TEST_PORT").unwrap().parse().unwrap();
    let _signal = std::net::TcpStream::connect((std::net::Ipv4Addr::LOCALHOST, port)).unwrap();
    std::thread::sleep(Duration::from_secs(15));
}

#[tokio::test]
async fn decoder_abort_and_timeout_close_child() {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let command = || {
        let mut cmd = Command::new(std::env::current_exe().unwrap());
        cmd.args([
            "--ignored",
            "--exact",
            "tts::scheduling_tests::decoder_fixture",
        ])
        .env(
            "TTS_TEST_PORT",
            listener.local_addr().unwrap().port().to_string(),
        );
        cmd
    };
    let mut jobs = tokio::task::JoinSet::new();
    jobs.spawn(run_decoder(
        command(),
        vec![0; 1024 * 1024],
        Duration::from_secs(30),
    ));
    let (mut signal, _) = tokio::time::timeout(Duration::from_secs(5), listener.accept())
        .await
        .unwrap()
        .unwrap();
    jobs.shutdown().await;
    let closed = tokio::time::timeout(Duration::from_secs(3), signal.read(&mut [0]))
        .await
        .unwrap();
    assert!(
        matches!(closed, Ok(0))
            || closed.is_err_and(|e| e.kind() == std::io::ErrorKind::ConnectionReset)
    );
    assert_eq!(
        run_decoder(command(), vec![], Duration::from_millis(100))
            .await
            .unwrap_err()
            .0,
        ProviderErrorClass::Transient
    );
}
