use serde::{Deserialize, Serialize};

use crate::state_machine::TransitionError;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DeliveryState {
    Planned,
    Blocked,
    Ready,
    Submitting,
    Confirmed,
    Unknown,
    RetryWait,
    Failed,
    Cancelled,
}

impl DeliveryState {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Planned => "planned",
            Self::Blocked => "blocked",
            Self::Ready => "ready",
            Self::Submitting => "submitting",
            Self::Confirmed => "confirmed",
            Self::Unknown => "unknown",
            Self::RetryWait => "retry_wait",
            Self::Failed => "failed",
            Self::Cancelled => "cancelled",
        }
    }

    pub fn is_terminal(self) -> bool {
        matches!(self, Self::Confirmed | Self::Failed | Self::Cancelled)
    }
}

/// Central delivery transition table (`CONTRACTS.md`).
/// Confirmed, Failed, and Cancelled are terminal; UNKNOWN cannot blind-retry without
/// reconciliation transitioning it to Confirmed, RetryWait, or Failed.
pub fn validate_delivery_transition(
    from: DeliveryState,
    to: DeliveryState,
) -> Result<(), TransitionError> {
    let allowed = match from {
        DeliveryState::Planned => matches!(
            to,
            DeliveryState::Blocked | DeliveryState::Ready | DeliveryState::Cancelled
        ),
        DeliveryState::Blocked => matches!(
            to,
            DeliveryState::Ready | DeliveryState::Failed | DeliveryState::Cancelled
        ),
        DeliveryState::Ready => matches!(
            to,
            DeliveryState::Submitting | DeliveryState::Blocked | DeliveryState::Cancelled
        ),
        DeliveryState::Submitting => matches!(
            to,
            DeliveryState::Confirmed
                | DeliveryState::Unknown
                | DeliveryState::RetryWait
                | DeliveryState::Failed
        ),
        DeliveryState::Unknown => matches!(
            to,
            DeliveryState::Confirmed | DeliveryState::RetryWait | DeliveryState::Failed
        ),
        DeliveryState::RetryWait => matches!(
            to,
            DeliveryState::Ready
                | DeliveryState::Submitting
                | DeliveryState::Failed
                | DeliveryState::Cancelled
        ),
        DeliveryState::Confirmed | DeliveryState::Failed | DeliveryState::Cancelled => false,
    };
    if allowed {
        Ok(())
    } else {
        Err(TransitionError::InvalidDeliveryTransition { from, to })
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct PublishIntentKey {
    pub destination: String,
    pub final_revision: u64,
    pub publication_intent: String,
}

impl PublishIntentKey {
    pub fn canonical(&self) -> String {
        format!(
            "{}:rev{}:{}",
            self.destination, self.final_revision, self.publication_intent
        )
    }
}
