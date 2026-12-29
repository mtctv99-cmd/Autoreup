use std::collections::HashMap;
use std::time::{Duration, Instant};

use domain::security::{redact_secrets, validate_outbound_url};
use serde::{Deserialize, Serialize};
use thiserror::Error;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RoleTier {
    Economical,
    Balanced,
    HighReasoning,
    Reviewer,
    Speech,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProviderErrorClass {
    Quota,
    Authentication,
    Configuration,
    Transient,
    InvalidResponse,
    /// Local admission only.
    #[serde(skip)]
    TtsCapacityBusy,
}

impl ProviderErrorClass {
    pub fn cooldown(self) -> Duration {
        match self {
            Self::Quota => Duration::from_secs(1800),
            Self::Authentication | Self::Configuration => Duration::from_secs(3600),
            Self::TtsCapacityBusy => Duration::ZERO,
            Self::Transient => Duration::from_secs(45),
            Self::InvalidResponse => Duration::from_secs(10),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TierConfig {
    pub tier_id: String,
    pub role_tier: RoleTier,
    pub base_url: String,
    pub model_id: String,
    /// Name of env var holding API key (never serialized or logged in plaintext).
    #[serde(default)]
    pub secret_env: String,
    /// Direct test-only token (redacted from Debug/errors).
    #[serde(skip_serializing, default)]
    pub inline_secret: Option<String>,
    pub timeout_ms: u64,
    pub priority: i32,
    pub enabled: bool,
    pub allow_loopback: bool,
}

impl TierConfig {
    pub fn validate(&self) -> Result<(), RouterError> {
        validate_outbound_url(&self.base_url, self.allow_loopback)
            .map_err(|e| RouterError::InvalidConfig(e.to_string()))?;
        if self.model_id.trim().is_empty() {
            return Err(RouterError::InvalidConfig(
                "model_id cannot be empty".into(),
            ));
        }
        Ok(())
    }

    pub fn resolve_secret(&self) -> Option<String> {
        if let Some(ref s) = self.inline_secret {
            if !s.is_empty() {
                return Some(s.clone());
            }
        }
        if !self.secret_env.is_empty() {
            if let Ok(val) = std::env::var(&self.secret_env) {
                if !val.is_empty() {
                    return Some(val);
                }
            }
        }
        None
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TierAttempt {
    pub tier_id: String,
    pub role_tier: RoleTier,
    pub model_id: String,
    pub succeeded: bool,
    pub error_class: Option<ProviderErrorClass>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub retry_after_ms: Option<u64>,
    pub detail: Option<String>,
}

#[derive(Debug, Error)]
pub enum RouterError {
    #[error("invalid tier configuration: {0}")]
    InvalidConfig(String),
    #[error("no eligible tier available for {0:?}")]
    NoEligibleTier(RoleTier),
    #[error("provider request failed: {0}")]
    ProviderFailed(String),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Cooldown {
    until: Instant,
    class: ProviderErrorClass,
    hinted: bool,
}

pub struct TierRouter {
    tiers: Vec<TierConfig>,
    cooldowns: HashMap<String, Cooldown>,
}

impl TierRouter {
    pub fn new(mut tiers: Vec<TierConfig>) -> Result<Self, RouterError> {
        for t in &tiers {
            if t.enabled {
                t.validate()?;
            }
        }
        tiers.sort_by_key(|t| t.priority);
        Ok(Self {
            tiers,
            cooldowns: HashMap::new(),
        })
    }

    /// Selects ordered eligible tiers for `requested_role`. If `allow_failover` is false,
    /// strictly only tiers matching `requested_role` are returned (no silent downgrade).
    pub fn candidates(
        &mut self,
        requested_role: RoleTier,
        allow_failover: bool,
    ) -> Vec<TierConfig> {
        let now = Instant::now();
        self.cooldowns.retain(|_, cooldown| cooldown.until > now);

        let mut matching: Vec<TierConfig> = self
            .tiers
            .iter()
            .filter(|t| {
                t.enabled
                    && t.role_tier == requested_role
                    && !self.cooldowns.contains_key(&t.tier_id)
            })
            .cloned()
            .collect();

        if allow_failover {
            for t in &self.tiers {
                if t.enabled
                    && t.role_tier != requested_role
                    && !self.cooldowns.contains_key(&t.tier_id)
                {
                    matching.push(t.clone());
                }
            }
        }
        matching
    }

    pub fn mark_cooldown(&mut self, tier_id: &str, class: ProviderErrorClass) {
        self.mark_failure(tier_id, class, None);
    }

    pub(crate) fn mark_failure(
        &mut self,
        tier_id: &str,
        class: ProviderErrorClass,
        delay: Option<u64>,
    ) {
        let delay = if class == ProviderErrorClass::Quota {
            delay.map(|ms| ms.clamp(1_000, 300_000))
        } else {
            delay
        };
        let wait = delay
            .map(Duration::from_millis)
            .unwrap_or_else(|| class.cooldown());
        self.cooldowns.insert(
            tier_id.to_string(),
            Cooldown {
                until: Instant::now() + wait,
                class,
                hinted: delay.is_some(),
            },
        );
    }

    /// A fresh router can select any tier. Report active quota and the longest
    /// remaining explicit hint. Unhinted quotas use scheduler backoff.
    pub fn reschedule_quota(&self) -> (bool, Option<u64>) {
        self.reschedule_quota_at(Instant::now())
    }

    fn reschedule_quota_at(&self, now: Instant) -> (bool, Option<u64>) {
        let mut active = false;
        let mut longest = None;
        for cooldown in self.cooldowns.values() {
            if cooldown.class != ProviderErrorClass::Quota || cooldown.until <= now {
                continue;
            }
            active = true;
            if cooldown.hinted {
                let ms = (cooldown.until - now).as_nanos().div_ceil(1_000_000) as u64;
                longest = longest.max(Some(ms.clamp(1_000, 300_000)));
            }
        }
        (active, longest)
    }

    /// After batch backoff, release only local transient cooldowns from this attempt.
    pub fn retry_transient_attempts(&mut self, attempts: &[TierAttempt]) {
        for attempt in attempts {
            if attempt.error_class == Some(ProviderErrorClass::Transient)
                && attempt.retry_after_ms.is_none()
                && self.cooldowns.get(&attempt.tier_id).is_some_and(|current| {
                    current.class == ProviderErrorClass::Transient && !current.hinted
                })
            {
                self.cooldowns.remove(&attempt.tier_id);
            }
        }
    }

    pub fn redact_error(&self, msg: &str) -> String {
        let mut out = redact_secrets(msg);
        for t in &self.tiers {
            if let Some(secret) = t.resolve_secret() {
                if !secret.is_empty() {
                    out = out.replace(&secret, "[REDACTED]");
                }
            }
        }
        out
    }
}

#[test]
fn batch_retry_preserves_prior_quota_and_explicit_delays() {
    use ProviderErrorClass::{Quota, Transient};
    let tiers = ["primary", "backup", "busy"].map(|id| TierConfig {
        tier_id: id.into(),
        role_tier: RoleTier::Balanced,
        base_url: "https://example.com".into(),
        model_id: "model".into(),
        secret_env: String::new(),
        inline_secret: None,
        timeout_ms: 1000,
        priority: 0,
        enabled: true,
        allow_loopback: false,
    });
    let mut router = TierRouter::new(tiers.into()).unwrap();
    // Batch one fails over successfully to the backup.
    router.mark_failure("primary", Quota, Some(60_000));
    let deadline = router.cooldowns["primary"];
    assert_eq!(
        router.candidates(RoleTier::Balanced, true)[0].tier_id,
        "backup"
    );
    // Batch two exhausts the remaining providers.
    let attempts = [("backup", None), ("busy", Some(30_000))].map(|(id, delay)| {
        router.mark_failure(id, Transient, delay);
        TierAttempt {
            tier_id: id.into(),
            role_tier: RoleTier::Balanced,
            model_id: "model".into(),
            succeeded: false,
            error_class: Some(Transient),
            retry_after_ms: delay,
            detail: None,
        }
    });
    assert!(router.candidates(RoleTier::Balanced, true).is_empty());
    router.retry_transient_attempts(&attempts);
    let retry = router.candidates(RoleTier::Balanced, true);
    assert_eq!(retry.len(), 1);
    assert_eq!(retry[0].tier_id, "backup");
    assert_eq!(router.cooldowns["primary"], deadline);
    assert!(router.cooldowns.contains_key("busy"));
    assert!(!router.cooldowns.contains_key("backup"));
    let later = deadline.until - Duration::from_secs(50);
    assert_eq!(router.reschedule_quota_at(later), (true, Some(50_000)));
    router.mark_failure("backup", Quota, Some(10_000));
    router.retry_transient_attempts(&attempts);
    assert!(router.cooldowns.contains_key("backup"));
    assert_eq!(router.reschedule_quota_at(later), (true, Some(50_000)));
}

#[test]
fn fresh_router_waits_for_longest_remaining_quota_only() {
    use ProviderErrorClass::{Authentication, Quota, Transient};
    let mut router = TierRouter::new(vec![]).unwrap();
    router.mark_failure("primary", Quota, Some(120_000));
    let end = router.cooldowns["primary"].until;
    router.mark_failure("backup", Quota, Some(10_000));
    router.mark_failure("busy", Transient, Some(250_000));
    router.mark_cooldown("disabled", Authentication);
    let later = end - Duration::from_secs(110);
    assert_eq!(router.reschedule_quota_at(later), (true, Some(110_000)));
    assert_eq!(
        router.reschedule_quota_at(end - Duration::from_millis(1)),
        (true, Some(1_000))
    );
    assert_eq!(router.reschedule_quota_at(end), (false, None));
    router.mark_cooldown("unknown", Quota);
    assert_eq!(router.reschedule_quota_at(end), (true, None));
}
