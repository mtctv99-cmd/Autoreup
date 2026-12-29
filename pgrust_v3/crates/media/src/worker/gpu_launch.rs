use super::WorkerExecError;
use std::{future::Future, pin::Pin};
type Check = Box<
    dyn Fn() -> Pin<Box<dyn Future<Output = Result<(), WorkerExecError>> + Send>> + Send + Sync,
>;
tokio::task_local! { static GPU_CHECK: Check; }

/// Scope the held device check to this execution, including retries.
pub async fn with_gpu_launch_check<F, C, R>(check: C, execution: F) -> F::Output
where
    F: Future,
    C: Fn() -> R + Send + Sync + 'static,
    R: Future<Output = Result<(), WorkerExecError>> + Send + 'static,
{
    GPU_CHECK
        .scope(Box::new(move || Box::pin(check())), execution)
        .await
}

pub async fn recheck_gpu_launch() -> Result<(), WorkerExecError> {
    // CPU and unguarded executions install no check.
    match GPU_CHECK.try_with(|check| check()) {
        Ok(probe) => probe.await,
        Err(_) => Ok(()),
    }
}
