use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ErrorClass {
    Transient,
    RateLimit { retry_after_ms: u64 },
    ResourceExhausted,
    InvalidInput,
    InvalidOutput,
    Permanent,
    Cancelled,
    AmbiguousExternal,
}

impl ErrorClass {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Transient => "transient",
            Self::RateLimit { .. } => "rate_limit",
            Self::ResourceExhausted => "resource_exhausted",
            Self::InvalidInput => "invalid_input",
            Self::InvalidOutput => "invalid_output",
            Self::Permanent => "permanent",
            Self::Cancelled => "cancelled",
            Self::AmbiguousExternal => "ambiguous_external",
        }
    }

    /// True if consuming this error should NOT exhaust normal retry attempts
    /// (e.g., waiting for GPU/provider capacity).
    pub fn is_capacity_wait(self) -> bool {
        matches!(self, Self::ResourceExhausted)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct RetryBudget {
    pub max_attempts: u32,
    pub max_elapsed_ms: u64,
    pub max_cost_usd: f64,
    pub base_backoff_ms: u64,
    pub max_backoff_ms: u64,
}

impl Default for RetryBudget {
    fn default() -> Self {
        Self {
            max_attempts: 5,
            max_elapsed_ms: 3_600_000,
            max_cost_usd: 10.0,
            base_backoff_ms: 2_000,
            max_backoff_ms: 300_000,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "decision", rename_all = "snake_case")]
pub enum RetryDecision {
    RetryAfter {
        delay_ms: u64,
        consume_attempt: bool,
    },
    ReconcileRequired {
        delay_ms: u64,
    },
    DeadLetter {
        reason: String,
    },
    Cancelled,
}

/// Deterministic bounded exponential backoff + jitter respecting retry budget (attempts, elapsed, cost).
pub fn evaluate_retry(
    budget: RetryBudget,
    previous_attempts: u32,
    elapsed_ms: u64,
    spent_cost_usd: f64,
    err: ErrorClass,
    jitter_seed: u64,
) -> RetryDecision {
    match err {
        ErrorClass::Cancelled => RetryDecision::Cancelled,
        ErrorClass::Permanent | ErrorClass::InvalidInput => RetryDecision::DeadLetter {
            reason: format!("non-retryable error: {}", err.as_str()),
        },
        ErrorClass::AmbiguousExternal => RetryDecision::ReconcileRequired {
            delay_ms: budget.base_backoff_ms.max(5_000),
        },
        ErrorClass::ResourceExhausted => {
            if elapsed_ms >= budget.max_elapsed_ms {
                return RetryDecision::DeadLetter {
                    reason: format!(
                        "resource wait exceeded max_elapsed_ms ({elapsed_ms} >= {})",
                        budget.max_elapsed_ms
                    ),
                };
            }
            RetryDecision::RetryAfter {
                delay_ms: 1_000 + (jitter_seed % 500),
                consume_attempt: false,
            }
        }
        ErrorClass::RateLimit { retry_after_ms } => {
            let next_attempt = previous_attempts.saturating_add(1);
            if next_attempt >= budget.max_attempts {
                return RetryDecision::DeadLetter {
                    reason: format!("rate_limit attempts exhausted ({next_attempt})"),
                };
            }
            if elapsed_ms >= budget.max_elapsed_ms || spent_cost_usd >= budget.max_cost_usd {
                return RetryDecision::DeadLetter {
                    reason: "retry budget exhausted (elapsed or cost)".into(),
                };
            }
            let delay_ms = retry_after_ms
                .max(budget.base_backoff_ms)
                .min(budget.max_backoff_ms);
            RetryDecision::RetryAfter {
                delay_ms,
                consume_attempt: true,
            }
        }
        ErrorClass::Transient | ErrorClass::InvalidOutput => {
            let next_attempt = previous_attempts.saturating_add(1);
            if next_attempt >= budget.max_attempts {
                return RetryDecision::DeadLetter {
                    reason: format!(
                        "{} attempts exhausted ({next_attempt}/{})",
                        err.as_str(),
                        budget.max_attempts
                    ),
                };
            }
            if elapsed_ms >= budget.max_elapsed_ms {
                return RetryDecision::DeadLetter {
                    reason: format!(
                        "elapsed time budget exhausted ({elapsed_ms}ms >= {}ms)",
                        budget.max_elapsed_ms
                    ),
                };
            }
            if spent_cost_usd >= budget.max_cost_usd {
                return RetryDecision::DeadLetter {
                    reason: format!(
                        "cost budget exhausted (${spent_cost_usd:.4} >= ${:.4})",
                        budget.max_cost_usd
                    ),
                };
            }
            let shift = previous_attempts.min(16);
            let exp = budget.base_backoff_ms.saturating_mul(1_u64 << shift);
            let capped = exp.min(budget.max_backoff_ms);
            let jitter_bound = (capped / 5).max(1);
            let jitter = jitter_seed % jitter_bound;
            RetryDecision::RetryAfter {
                delay_ms: capped.saturating_add(jitter).min(budget.max_backoff_ms),
                consume_attempt: true,
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FailurePolicy {
    /// Job fails if any required variant fails; optional side tasks (e.g., thumbnail) do not fail job.
    FailFastRequiredVariants,
    /// Complete remaining variants even if one language variant fails; release slot when all terminal.
    IsolateVariantFailures,
}
