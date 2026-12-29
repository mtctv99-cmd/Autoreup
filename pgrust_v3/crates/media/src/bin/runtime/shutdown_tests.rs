use super::claim_until_stop;
use std::future::{pending, ready};
use tokio::sync::oneshot;

#[tokio::test]
async fn stop_before_dispatch_skips_request() {
    assert_eq!(
        claim_until_stop::<u8, ()>(ready(()), false, async { panic!("sent") }).await,
        None
    );
}

#[tokio::test]
async fn stop_during_claim_drains_batch_then_skips_next_request() {
    let (signal, received) = oneshot::channel();
    let stop = async { received.await.unwrap() };
    tokio::pin!(stop);
    let (send, reply) = oneshot::channel();
    let (started, dispatched) = oneshot::channel();
    let request = async {
        started.send(()).unwrap();
        Ok(reply.await.unwrap())
    };
    let controller = async {
        dispatched.await.unwrap();
        signal.send(()).unwrap();
        tokio::task::yield_now().await;
        send.send(vec![1, 2, 3]).unwrap();
    };
    let (batch, ()) =
        tokio::join!(biased; claim_until_stop::<u8, ()>(&mut stop, false, request), controller);
    assert_eq!(batch.unwrap().unwrap(), [1, 2, 3]);
    assert_eq!(
        claim_until_stop::<u8, ()>(&mut stop, false, async { panic!("sent") }).await,
        None
    );
}

#[tokio::test]
async fn stop_after_response_prevents_next_claim() {
    let (signal, received) = oneshot::channel();
    let stop = async { received.await.unwrap() };
    tokio::pin!(stop);
    let batch = claim_until_stop::<u8, ()>(&mut stop, false, ready(Ok(vec![42]))).await;
    signal.send(()).unwrap();
    assert_eq!(batch.unwrap().unwrap(), [42]);
    assert_eq!(
        claim_until_stop::<u8, ()>(&mut stop, false, ready(Ok(vec![1]))).await,
        None
    );
}

#[tokio::test]
async fn idle_and_normal_completion_leave_no_signal_task() {
    assert_eq!(
        claim_until_stop::<u8, ()>(pending(), true, async { panic!("sent") }).await,
        Some(Ok(vec![]))
    );
    assert_eq!(
        claim_until_stop::<u8, ()>(pending(), false, ready(Ok(vec![7]))).await,
        Some(Ok(vec![7]))
    );
}

#[test]
fn repeated_stages_keep_permits_until_last_use() {
    use std::sync::Arc;
    let lock = Arc::new(());
    let mut permits = std::collections::HashMap::from([
        ("gpu".into(), lock.clone()),
        ("unused".into(), Arc::new(())),
    ]);
    let stages = ["gpu", "cpu", "gpu"];
    for (index, stage) in stages.iter().enumerate() {
        let permit = super::take_permit(
            &mut permits,
            stage,
            stages[index + 1..].iter().copied(),
            || {},
        );
        assert_eq!(permit.is_some(), *stage == "gpu");
        assert!(!permits.contains_key("unused"));
        drop(permit);
        assert_eq!(Arc::strong_count(&lock), if index == 2 { 1 } else { 2 });
    }
}
